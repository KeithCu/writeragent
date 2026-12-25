# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for pure-Python save-diff slide matching in :mod:`tests.edit_checks.impress`."""

from __future__ import annotations

import copy
from typing import Any

from tests.edit_checks.impress import ImpressSnap, impress_save_differences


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
