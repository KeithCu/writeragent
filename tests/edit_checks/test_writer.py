# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for pure-Python comparison helpers in :mod:`tests.edit_checks.writer`."""

from __future__ import annotations

from typing import Any

from tests.edit_checks.writer import EMPTY_ANCHORS, writer_differences
from tests.edit_checks.writer_actions import Allowed


def _para(
    text: str,
    *,
    break_type: str = "NONE",
    page_desc: str | None = None,
) -> dict[str, Any]:
    return {
        "text": text,
        "ParaStyleName": "Text body",
        "NumberingStyleName": "",
        "NumberingLevel": None,
        "ListLabelString": "",
        "PageDescName": page_desc,
        "PageNumberOffset": None,
        "BreakType": break_type,
        "runs": [("text", (), text)] if text else [],
        "anchored": [],
    }


def _snap(body: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "body": body,
        "first_page_style": "Standard",
        "parts": {
            "header": {"on": {"Standard": False}, "regions": {}, "objects": {}},
            "footer": {"on": {"Standard": False}, "regions": {}, "objects": {}},
            "page": {"first": ("Standard", None), "styles": {"Standard": {"LeftMargin": 2000}}},
            "notes": [],
            "comments": [],
            "bookmarks": {},
            "sections": [],
            "frames": [],
            "graphics": [],
            "embedded": [],
            "shapes": (),
            "indexes": 0,
            "redlines": 0,
        },
        "anchor_blocks": EMPTY_ANCHORS,
        "region_heights": {},
    }


def test_writer_differences_allows_break_transfer_to_added_block() -> None:
    """A newly added block may take BreakType and PageDescName from the block immediately after it."""
    before = _snap([
        _para("Intro."),
        _para("Chapter Two", break_type="PAGE_BEFORE", page_desc="Landscape"),
        _para("Closing."),
    ])
    transferred = _snap([
        _para("Intro."),
        _para("Inserted before.", break_type="PAGE_BEFORE", page_desc="Landscape"),
        _para("Chapter Two", break_type="NONE", page_desc=None),
        _para("Closing."),
    ])
    assert writer_differences(before, transferred, Allowed(added=1)) == []

    # Dropping the page break instead of transferring it onto the new block still fails.
    dropped_break = _snap([
        _para("Intro."),
        _para("Inserted before.", break_type="NONE", page_desc=None),
        _para("Chapter Two", break_type="NONE", page_desc=None),
        _para("Closing."),
    ])
    assert writer_differences(before, dropped_break, Allowed(added=1)) != []

    # Corrupting the following block's text while transferring its break still fails.
    mutated_next = _snap([
        _para("Intro."),
        _para("Inserted before.", break_type="PAGE_BEFORE", page_desc="Landscape"),
        _para("Chapter Corrupted", break_type="NONE", page_desc=None),
        _para("Closing."),
    ])
    assert writer_differences(before, mutated_next, Allowed(added=1)) != []
