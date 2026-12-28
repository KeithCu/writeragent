# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for pure-Python save-diff slide matching in :mod:`tests.edit_checks.impress`."""

from __future__ import annotations

import copy
import random
from typing import Any

import pytest

from tests.edit_checks.impress import (
    NO_CHANGE,
    SHAPE_TEXT_COLOR,
    UNDO_VIEW_ONLY,
    ImpressSnap,
    _is_dark_color,
    impress_differences,
    impress_save_differences,
)


def _shape(
    name: str,
    *,
    text: str | None = None,
    fill_color: int = 0x336699,
    alt_text: tuple[str, str] = ("", ""),
    page_index: int = 0,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": "RectangleShape",
        "name": name,
        "pos": (2000, 3000),
        "size": (5000, 3000),
        "rotation": 0,
        "fill": {"style": "SOLID", "transparency": 0, "color": fill_color},
        "outline": {"style": "SOLID", "color": 0, "width": 50, "transparency": 0},
        "alt_text": alt_text,
        "placeholder": None,
        "page_index": page_index,
    }
    if text is not None:
        out["text"] = [{"text": text, "align": 0, "left_margin": 0, "numbering_level": None, "runs": [(text, ())]}]
    return out


def _slide(
    name: str | None,
    *,
    notes: str = "",
    footer: str = "",
    shapes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "size": (28000, 15750),
        "layout": 20,
        "master": 0,
        "visible": True,
        "background": None,
        "dark_background": False,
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
        "comments": [],
        "notes": notes,
        "shapes": list(shapes or []),
    }


def _snap(slides: list[dict[str, Any]]) -> ImpressSnap:
    return {
        "slide_count": len(slides),
        "current_slide": 0,
        "masters": [{"name": "Default", "used_by": list(range(len(slides))), "shapes": []}],
        "slides": slides,
    }


def _pptx(snap: ImpressSnap) -> ImpressSnap:
    out = copy.deepcopy(snap)
    out["masters"] = []
    for slide in out["slides"]:
        del slide["name"], slide["master"]
    return out


def test_impress_save_matches_slides_across_add_remove_move_and_multi_add() -> None:
    """Save check matches slides by content/name across +2 adds, removes, and moves with edits."""
    s0 = _slide("Overview", footer="Confidential Deck", shapes=[_shape("Title", text="Quarterly Review")])
    s1 = _slide("Visuals", shapes=[_shape("SampleImage", alt_text=("Alt Title", "Alt Desc"))])
    s2 = _slide("Diagram", shapes=[_shape("BoxA", text="Start", fill_color=0x336699)])
    open_0 = _snap([s0, s1, s2])

    # Simulate .pptx export differences on untouched slides (alt text, color, footer) present in initial_saved.
    saved_0 = _pptx(open_0)
    saved_0["slides"][0]["header_footer"]["IsFooterVisible"] = False
    saved_0["slides"][1]["shapes"][0]["alt_text"] = ("Alt Title", "")
    saved_0["slides"][2]["shapes"][0]["fill"]["color"] = 0x112233

    # 1. Edit slide 0 notes AND insert a slide at index 1 (shifting Visuals and Diagram): no false alarm.
    open_1 = copy.deepcopy(open_0)
    open_1["slides"][0]["notes"] = "Updated notes"
    open_2 = copy.deepcopy(open_1)
    open_2["slides"].insert(1, _slide(None, shapes=[]))
    saved_2 = copy.deepcopy(saved_0)
    saved_2["slides"][0]["notes"] = "Updated notes"
    saved_2["slides"].insert(1, _pptx(_snap([_slide(None, shapes=[])]) )["slides"][0])
    assert impress_save_differences([open_0, open_1, open_2], saved_0, saved_2) == []

    # 2. Move Overview to the end AND edit Visuals notes: shifted slides match their own baseline.
    moved_1 = _snap([copy.deepcopy(s1), copy.deepcopy(s2), copy.deepcopy(s0)])
    moved_2 = copy.deepcopy(moved_1)
    moved_2["slides"][0]["notes"] = "New visuals notes"
    saved_moved = _snap([])
    saved_moved["masters"] = []
    saved_moved["slides"] = [
        copy.deepcopy(saved_0["slides"][1]),
        copy.deepcopy(saved_0["slides"][2]),
        copy.deepcopy(saved_0["slides"][0]),
    ]
    saved_moved["slides"][0]["notes"] = "New visuals notes"
    assert impress_save_differences([open_0, moved_1, moved_2], saved_0, saved_moved) == []

    # Real corruption on a moved slide is still caught.
    corrupt_moved = copy.deepcopy(saved_moved)
    corrupt_moved["slides"][1]["shapes"][0]["fill"]["color"] = 0xFF0000
    assert impress_save_differences([open_0, moved_1, moved_2], saved_0, corrupt_moved) != []

    # 3. Edit slide 0 notes AND remove slide 1 (shifting Diagram from index 2 to 1): Diagram matches its baseline.
    rem_1 = copy.deepcopy(open_0)
    rem_1["slides"][0]["notes"] = "Edited before delete"
    rem_2 = _snap([copy.deepcopy(rem_1["slides"][0]), copy.deepcopy(rem_1["slides"][2])])
    saved_rem = _snap([])
    saved_rem["masters"] = []
    saved_rem["slides"] = [copy.deepcopy(saved_0["slides"][0]), copy.deepcopy(saved_0["slides"][2])]
    saved_rem["slides"][0]["notes"] = "Edited before delete"
    assert impress_save_differences([open_0, rem_1, rem_2], saved_0, saved_rem) == []

    # 4. Chain adding two slides passes cleanly (no "not supported"), while losing an added slide's text fails.
    add_1 = _snap([copy.deepcopy(s0), copy.deepcopy(s1), copy.deepcopy(s2), _slide("Extra1", notes="N1")])
    add_2 = _snap([
        copy.deepcopy(s0),
        copy.deepcopy(s1),
        copy.deepcopy(s2),
        _slide("Extra1", notes="N1"),
        _slide("Extra2", notes="N2"),
    ])
    assert impress_save_differences([open_0, add_1, add_2], copy.deepcopy(open_0), copy.deepcopy(add_2)) == []
    lost_added = copy.deepcopy(add_2)
    lost_added["slides"][4]["notes"] = ""
    assert impress_save_differences([open_0, add_1, add_2], copy.deepcopy(open_0), lost_added) != []


def test_impress_save_layout_and_transition_format_limits() -> None:
    """Format-limited layout (5/34 -> 20) and transition reloads pass while real layout/transition losses fail."""
    s0 = _slide("Overview")
    open_0 = _snap([s0])

    # Layout 5 (org_chart) -> 20 passes on both .odp and .pptx; layout 34 (six_objects) -> 20 passes only on .pptx.
    for lid, odp_ok, pptx_ok in ((5, True, True), (34, False, True), (1, False, False)):
        added_slide = _slide(None)
        added_slide["layout"] = lid
        open_1 = _snap([copy.deepcopy(s0), added_slide])
        odp_1 = copy.deepcopy(open_1)
        odp_1["slides"][1]["layout"] = 20
        assert (impress_save_differences([open_0, open_1], copy.deepcopy(open_0), odp_1) == []) is odp_ok
        pptx_1 = _pptx(open_1)
        pptx_1["slides"][1]["layout"] = 20
        assert (impress_save_differences([open_0, open_1], _pptx(open_0), pptx_1) == []) is pptx_ok

    # Layout 5 reloading as an unrelated layout (1) still fails.
    org_open = _snap([copy.deepcopy(s0), {**_slide(None), "layout": 5}])
    org_wrong = copy.deepcopy(org_open)
    org_wrong["slides"][1]["layout"] = 1
    assert impress_save_differences([open_0, org_open], copy.deepcopy(open_0), org_wrong) != []

    # Manual-advance Duration (Change=0) is omitted on both .odp and .pptx; Change=1 (auto) stays strict.
    tr_manual = copy.deepcopy(open_0)
    tr_manual["slides"][0]["transition"].update(Speed="FAST", TransitionDuration=1.0, Duration=5)
    odp_manual = copy.deepcopy(tr_manual)
    odp_manual["slides"][0]["transition"]["Duration"] = 1
    assert impress_save_differences([open_0, tr_manual], copy.deepcopy(open_0), odp_manual) == []
    # On .pptx with Effect=NONE and standard 1.0s duration, <p:transition> is omitted so baseline stays.
    assert impress_save_differences([open_0, tr_manual], _pptx(open_0), _pptx(open_0)) == []

    # Fail: auto-advance (Change=1) losing Duration fails on both .odp and .pptx.
    tr_auto = copy.deepcopy(open_0)
    tr_auto["slides"][0]["transition"].update(Change=1, Duration=5)
    odp_auto_lost = copy.deepcopy(tr_auto)
    odp_auto_lost["slides"][0]["transition"]["Duration"] = 1
    assert impress_save_differences([open_0, tr_auto], copy.deepcopy(open_0), odp_auto_lost) != []
    assert impress_save_differences([open_0, tr_auto], _pptx(open_0), _pptx(odp_auto_lost)) != []

    # An added slide has no saved copy from before the edit: a manual-advance Duration reloads as 1.
    for change, ok in ((0, True), (1, False)):
        added = _slide(None)
        added["transition"].update(Change=change, Duration=5)
        open_added = _snap([copy.deepcopy(s0), added])
        saved_added = copy.deepcopy(open_added)
        saved_added["slides"][1]["transition"]["Duration"] = 1
        assert (impress_save_differences([open_0, open_added], copy.deepcopy(open_0), saved_added) == []) is ok
        assert (impress_save_differences([open_0, open_added], _pptx(open_0), _pptx(saved_added)) == []) is ok

    # .odp with Effect=NONE quantizes TransitionDuration (1.5 -> 1.0 for FAST), while wrong Speed or Effect!=NONE fails.
    tr_dur = copy.deepcopy(open_0)
    tr_dur["slides"][0]["transition"].update(Speed="FAST", TransitionDuration=1.5)
    odp_dur = copy.deepcopy(tr_dur)
    odp_dur["slides"][0]["transition"]["TransitionDuration"] = 1.0
    assert impress_save_differences([open_0, tr_dur], copy.deepcopy(open_0), odp_dur) == []

    odp_wrong_speed = copy.deepcopy(odp_dur)
    odp_wrong_speed["slides"][0]["transition"].update(Speed="SLOW", TransitionDuration=3.0)
    assert impress_save_differences([open_0, tr_dur], copy.deepcopy(open_0), odp_wrong_speed) != []

    dissolve_0 = copy.deepcopy(open_0)
    dissolve_0["slides"][0]["transition"]["Effect"] = "DISSOLVE"
    dissolve_1 = copy.deepcopy(dissolve_0)
    dissolve_1["slides"][0]["transition"].update(Speed="FAST", TransitionDuration=1.5)
    dissolve_odp_lost = copy.deepcopy(dissolve_1)
    dissolve_odp_lost["slides"][0]["transition"]["TransitionDuration"] = 1.0
    assert impress_save_differences([dissolve_0, dissolve_1], copy.deepcopy(dissolve_0), dissolve_odp_lost) != []

    # On .pptx, non-standard 1.5s TransitionDuration even with Effect=NONE is exported and must not be lost.
    assert impress_save_differences([open_0, tr_dur], _pptx(open_0), _pptx(open_0)) != []


def test_impress_save_pptx_hidden_footer_and_fixed_date_shape() -> None:
    """On .pptx, hidden footer text loss is tolerated (while visible or .odp loss fails), and fixed-date DateTimeShape reload works."""
    s0 = _slide("Overview", footer="Confidential Deck")
    open_0 = _snap([s0])

    # Hidden footer: .pptx omits the footer placeholder when hidden, so dropped FooterText passes on .pptx.
    hide_open = copy.deepcopy(open_0)
    hide_open["slides"][0]["header_footer"]["IsFooterVisible"] = False
    hide_pptx_kept = _pptx(hide_open)
    assert impress_save_differences([open_0, hide_open], _pptx(open_0), hide_pptx_kept) == []

    hide_pptx_lost = _pptx(hide_open)
    hide_pptx_lost["slides"][0]["header_footer"]["FooterText"] = ""
    assert impress_save_differences([open_0, hide_open], _pptx(open_0), hide_pptx_lost) == []

    # Fail: visible footer text dropped on .pptx, visibility not saved, or hidden footer text dropped on .odp.
    vis_pptx_lost = _pptx(open_0)
    vis_pptx_lost["slides"][0]["header_footer"]["FooterText"] = ""
    assert impress_save_differences([open_0, open_0], _pptx(open_0), vis_pptx_lost) != []

    hide_pptx_still_vis = copy.deepcopy(hide_pptx_lost)
    hide_pptx_still_vis["slides"][0]["header_footer"]["IsFooterVisible"] = True
    assert impress_save_differences([open_0, hide_open], _pptx(open_0), hide_pptx_still_vis) != []

    hide_odp_lost = copy.deepcopy(hide_open)
    hide_odp_lost["slides"][0]["header_footer"]["FooterText"] = ""
    assert impress_save_differences([open_0, hide_open], copy.deepcopy(open_0), hide_odp_lost) != []

    # Fixed date: .pptx reloads fixed DateTimeText as a DateTimeShape; missing or wrong date text still fails.
    date_open = copy.deepcopy(open_0)
    date_open["slides"][0]["header_footer"].update(DateTimeText="2026-12-22", IsDateTimeVisible=True, IsDateTimeFixed=True)
    date_pptx = _pptx(date_open)
    date_pptx["slides"][0]["header_footer"].update(DateTimeText="", IsDateTimeVisible=False)
    dt_shape = {**_shape("PlaceHolder 2", text="2026-12-22"), "type": "DateTimeShape"}
    date_pptx["slides"][0]["shapes"].append(dt_shape)
    assert impress_save_differences([open_0, date_open], _pptx(open_0), date_pptx) == []

    # Fail: date genuinely lost (no DateTimeShape) or wrong text in DateTimeShape or lost in .odp.
    date_pptx_lost = copy.deepcopy(date_pptx)
    date_pptx_lost["slides"][0]["shapes"].pop()
    assert impress_save_differences([open_0, date_open], _pptx(open_0), date_pptx_lost) != []

    date_pptx_wrong = copy.deepcopy(date_pptx)
    date_pptx_wrong["slides"][0]["shapes"][-1]["text"][0]["text"] = "1999-01-01"
    assert impress_save_differences([open_0, date_open], _pptx(open_0), date_pptx_wrong) != []

    date_odp_lost = copy.deepcopy(date_open)
    date_odp_lost["slides"][0]["header_footer"]["DateTimeText"] = ""
    assert impress_save_differences([open_0, date_open], copy.deepcopy(open_0), date_odp_lost) != []


def test_impress_save_odp_allows_new_master_shape_theme_when_rgb_matches() -> None:
    """In .odp, a newly added master shape with theme -1 reloading as theme 4 passes when RGB color matches and fails on color drift."""
    open_0 = _snap([_slide("Overview")])
    new_shape = _shape("BgDecor", fill_color=0x336699)
    new_shape["fill"]["theme"] = -1
    new_shape["outline"]["theme"] = -1
    open_1 = copy.deepcopy(open_0)
    open_1["masters"].append({"name": "Beehive", "used_by": [0], "shapes": [new_shape]})
    open_1["slides"][0]["master"] = 1

    odp_saved = copy.deepcopy(open_1)
    odp_saved["masters"][1]["shapes"][0]["fill"]["theme"] = 4
    odp_saved["masters"][1]["shapes"][0]["outline"]["theme"] = 4
    assert impress_save_differences([open_0, open_1], copy.deepcopy(open_0), odp_saved) == []

    # Real RGB color drift on that master shape still fails.
    odp_bad_color = copy.deepcopy(odp_saved)
    odp_bad_color["masters"][1]["shapes"][0]["fill"]["color"] = 0x112233
    assert impress_save_differences([open_0, open_1], copy.deepcopy(open_0), odp_bad_color) != []

    # Open theme != -1 changing on save still fails.
    open_themed = copy.deepcopy(open_1)
    open_themed["masters"][1]["shapes"][0]["fill"]["theme"] = 5
    assert impress_save_differences([open_0, open_themed], copy.deepcopy(open_0), odp_saved) != []


def test_impress_save_odf_allows_theme_when_before_style_was_none() -> None:
    """In ODF, a fill or outline that was NONE before the edit allows theme -1 reloading as the style theme when RGB matches."""
    before_shape = _shape("ObjText")
    before_shape["fill"] = {"style": "NONE"}
    before_shape["outline"] = {"style": "NONE"}
    open_0 = _snap([_slide("Canvas", shapes=[before_shape])])

    after_shape = _shape("ObjText", fill_color=0xCC3300)
    after_shape["fill"]["theme"] = -1
    after_shape["outline"] = {"style": "SOLID", "color": 0xCC3300, "theme": -1, "width": 50, "transparency": 0}
    open_1 = _snap([_slide("Canvas", shapes=[after_shape])])

    saved_after = copy.deepcopy(open_1)
    saved_after["slides"][0]["shapes"][0]["fill"]["theme"] = 4
    saved_after["slides"][0]["shapes"][0]["outline"]["theme"] = 4
    assert impress_save_differences([open_0, open_1], copy.deepcopy(open_0), saved_after) == []

    # RGB drift, open theme != -1, non-NONE pre-edit theme drift, and .pptx still fail.
    bad_rgb = copy.deepcopy(saved_after)
    bad_rgb["slides"][0]["shapes"][0]["fill"]["color"] = 0x112233
    assert impress_save_differences([open_0, open_1], copy.deepcopy(open_0), bad_rgb) != []

    open_themed = copy.deepcopy(open_1)
    open_themed["slides"][0]["shapes"][0]["fill"]["theme"] = 5
    assert impress_save_differences([open_0, open_themed], copy.deepcopy(open_0), saved_after) != []

    solid_before = copy.deepcopy(open_0)
    solid_before["slides"][0]["shapes"][0]["fill"] = {"style": "SOLID", "transparency": 0, "color": 0x336699, "theme": 3}
    assert impress_save_differences([solid_before, open_1], copy.deepcopy(solid_before), saved_after) != []

    assert impress_save_differences([open_0, open_1], _pptx(open_0), _pptx(saved_after)) != []


def test_impress_undo_tolerates_small_table_size_rounding_only() -> None:
    """UNDO_VIEW_ONLY tolerates <=2 unit TableShape size rounding on undo, rejecting >2, non-tables, and non-undo checks."""
    tbl = {**_shape("Table1"), "type": "TableShape", "size": (21000, 9000)}
    rect = _shape("BoxA")
    before = _snap([_slide("Metrics", shapes=[rect, tbl])])

    undone_ok = copy.deepcopy(before)
    undone_ok["slides"][0]["shapes"][1]["size"] = (20999, 8999)
    assert impress_differences(before, undone_ok, UNDO_VIEW_ONLY) == []

    undone_2 = copy.deepcopy(before)
    undone_2["slides"][0]["shapes"][1]["size"] = (20998, 9002)
    assert impress_differences(before, undone_2, UNDO_VIEW_ONLY) == []

    # Fail: 3-unit TableShape drift, 1-unit RectangleShape drift, or 1-unit TableShape drift outside undo.
    undone_3 = copy.deepcopy(before)
    undone_3["slides"][0]["shapes"][1]["size"] = (20997, 9000)
    assert impress_differences(before, undone_3, UNDO_VIEW_ONLY) != []

    rect_drift = copy.deepcopy(before)
    rect_drift["slides"][0]["shapes"][0]["size"] = (4999, 3000)
    assert impress_differences(before, rect_drift, UNDO_VIEW_ONLY) != []

    assert impress_differences(before, undone_ok, NO_CHANGE) != []


def test_shape_text_color_landed_accepts_merged_recolored_runs() -> None:
    """A correct recolor may merge neighbouring runs that differed only in color."""
    look_a = (("CharColor", 0x111111), ("CharColorTheme", 1), ("CharWeight", 100.0))
    look_b = (("CharColor", 0x222222), ("CharColorTheme", 2), ("CharWeight", 100.0))
    shape = _shape("Label")
    shape["text"] = [{
        "text": "HelloWorld",
        "align": 0,
        "left_margin": 0,
        "numbering_level": None,
        "runs": [("Hello", look_a), ("World", look_b)],
    }]
    before = _snap([_slide("Colors", shapes=[shape])])
    call = SHAPE_TEXT_COLOR.make(before, random.Random(0))
    assert call is not None
    merged = copy.deepcopy(before)
    merged["slides"][0]["shapes"][0]["text"][0]["runs"] = [
        ("HelloWorld", (("CharColor", 0xCC3300), ("CharColorTheme", -1), ("CharWeight", 100.0))),
    ]
    assert call.landed(before, merged)
    changed = copy.deepcopy(merged)
    changed["slides"][0]["shapes"][0]["text"][0]["runs"] = [
        ("HelloWorld", (("CharColor", 0xCC3300), ("CharColorTheme", -1), ("CharWeight", 150.0))),
    ]
    assert not call.landed(before, changed)


def test_impress_save_pptx_writes_automatic_text_color_as_shown_on_a_dark_background() -> None:
    """A dark design leaves the text colour automatic; the .pptx holds the white it shows."""

    def deck(color: int, *, dark: bool) -> ImpressSnap:
        shape = _shape("Title", text="Results")
        shape["text"][0]["runs"] = [("Results", (("CharColor", color),))]
        del shape["fill"]["color"]
        return _snap([{**_slide("One", shapes=[shape]), "dark_background": dark}])

    def saved_as(color: int) -> list[str]:
        open_0, open_1 = deck(-1, dark=False), deck(-1, dark=True)
        return impress_save_differences([open_0, open_1], _pptx(deck(0, dark=False)), _pptx(deck(color, dark=True)))

    assert saved_as(0xFFFFFF) == []
    assert saved_as(0xFF0000) != []
    assert saved_as(0) != []


@pytest.mark.parametrize(
    ("color", "dark"),
    [(0x729FCF, False), (0x000000, True), (0xFFFFFF, False), (0x00A8F3, True)],  # 0x00A8F3: luminance 87.9
)
def test_is_dark_color_follows_libreoffice(color: int, dark: bool) -> None:
    assert _is_dark_color(color) is dark


@pytest.mark.parametrize("kind", ["group", "gradient"])
def test_impress_save_pptx_takes_automatic_text_color_from_each_shapes_own_fill(kind: str) -> None:
    """On a dark page, a light box keeps black text, whether it sits in a group or has a gradient fill."""

    def deck(color: int, *, dark: bool) -> ImpressSnap:
        box = _shape("Box", text="Results", fill_color=0xEEEEEE)
        box["text"][0]["runs"] = [("Results", (("CharColor", color),))]
        box["dark_fill"] = False
        if kind == "gradient":
            box["fill"] = {"style": "GRADIENT", "gradient": "Blue Touch", "transparency": 0}
            shape = box
        else:
            shape = {**_shape("Group"), "type": "GroupShape", "fill": None, "children": [box]}
        return _snap([{**_slide("One", shapes=[shape]), "dark_background": dark}])

    def saved_as(color: int) -> list[str]:
        open_0, open_1 = deck(-1, dark=False), deck(-1, dark=True)
        return impress_save_differences([open_0, open_1], _pptx(deck(0, dark=False)), _pptx(deck(color, dark=True)))

    assert saved_as(0) == []
    assert saved_as(0xFFFFFF) != []
