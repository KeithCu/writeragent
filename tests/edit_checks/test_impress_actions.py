# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python unit tests for :mod:`tests.edit_checks.impress_actions`."""

from __future__ import annotations

import copy
import random
from typing import Any

from tests.edit_checks import impress, impress_actions as ia


def _slide_snap(title_text: str = "Quarterly Review") -> dict[str, Any]:
    return {
        "slide_count": 1,
        "current_slide": 0,
        "masters": [{"name": "Default", "used_by": [0], "shapes": []}],
        "slides": [
            {
                "name": "S1",
                "layout": 0,
                "visible": True,
                "master": 0,
                "notes": "n",
                "comments": [],
                "transition": {"Effect": "DISSOLVE"},
                "header_footer": {},
                "shapes": [
                    {
                        "type": "TitleTextShape",
                        "name": "T",
                        "page_index": 0,
                        "pos": (1000, 628),
                        "size": (20000, 2629),
                        "placeholder": ("TitleTextShape", False),
                        "text": [{"text": title_text, "runs": []}],
                    }
                ],
            }
        ],
    }


def test_ppt_master_template_fill_isolates_plan_paths_across_seeds() -> None:
    snap = _slide_snap()
    c1 = ia.PPT_MASTER_TEMPLATE_FILL.make(snap, random.Random(1))
    c2 = ia.PPT_MASTER_TEMPLATE_FILL.make(snap, random.Random(2))
    assert c1 is not None and c2 is not None
    assert c1.args["fill_plan_path"] != c2.args["fill_plan_path"]


def test_ppt_master_native_enhance_isolates_project_dirs_across_seeds() -> None:
    snap = _slide_snap()
    c1 = ia.PPT_MASTER_NATIVE_ENHANCE.make(snap, random.Random(1))
    c2 = ia.PPT_MASTER_NATIVE_ENHANCE.make(snap, random.Random(2))
    assert c1 is not None and c2 is not None
    assert c1.args["project_path"] != c2.args["project_path"]


def test_placeholder_set_by_index_tightens_geometry_for_short_single_line_text() -> None:
    snap = _slide_snap("Quarterly Review")

    # When both old and new text are single-line <= 20 chars, pos/size changes are caught.
    short_call = None
    for sd in range(60):
        cand = ia.PLACEHOLDER_SET_BY_INDEX.make(snap, random.Random(sd))
        assert cand is not None
        if cand.args["text"].startswith("ok"):
            short_call = cand
            break
    assert short_call is not None
    moved = copy.deepcopy(snap)
    moved["slides"][0]["shapes"][0].update(pos=(9000, 9000), size=(100, 100))
    assert impress.impress_differences(snap, moved, short_call.allowed) != []

    # Multi-line new text (seed 7) or long old text still permits auto-grow pos/size changes.
    multiline_call = ia.PLACEHOLDER_SET_BY_INDEX.make(snap, random.Random(7))
    assert multiline_call is not None and "\n" in multiline_call.args["text"]
    assert impress.impress_differences(snap, moved, multiline_call.allowed) == []

    long_old_snap = _slide_snap("A very long title that previously wrapped across two lines")
    shrink_call = None
    for sd in range(60):
        cand = ia.PLACEHOLDER_SET_BY_INDEX.make(long_old_snap, random.Random(sd))
        assert cand is not None
        if cand.args["text"].startswith("ok"):
            shrink_call = cand
            break
    assert shrink_call is not None
    shrunk = copy.deepcopy(long_old_snap)
    shrunk["slides"][0]["shapes"][0].update(pos=(1000, 628), size=(20000, 2000))
    assert impress.impress_differences(long_old_snap, shrunk, shrink_call.allowed) == []
