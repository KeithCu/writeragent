# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the Word-files read-then-write helpers."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from plugin.writer.page import REGION_PROPS
from tests.writer.test_word_files_uno import (
    _at_most,
    _batches,
    _blank_region_holds_only_objects,
    _html_is_blank,
    _regions_in_use,
    _stable_snapshot,
)


def test_at_most_keeps_every_nth_the_same_way() -> None:
    items = list(range(61))
    assert _at_most(items, 60) == list(range(0, 61, 2))[:60]
    assert _at_most(list(range(10)), 60) == list(range(10))
    assert _at_most(items, 60) == _at_most(items, 60)


def test_batches_of_fifteen() -> None:
    assert list(_batches(list(range(16)), 15)) == [list(range(15)), [15]]
    assert list(_batches([], 15)) == []


def test_html_is_blank_for_empty_header_markup() -> None:
    assert _html_is_blank("") is True
    assert _html_is_blank("<p></p>") is True
    assert _html_is_blank("<p>Title</p>") is False
    assert _html_is_blank('<p><img src="x"/></p>') is False
    assert _html_is_blank('<p><span title="page-number">1</span></p>') is False


def test_blank_region_with_only_a_watermark_is_left_unwritten() -> None:
    snap: dict[str, Any] = {"page_regions": {"Standard/HeaderText": [{"text": "", "anchored": [("shape", "Watermark", None)]}]}}
    read = {"content": "<p></p>", "images": ["Watermark"]}
    assert _blank_region_holds_only_objects(read, snap, "Standard", "header") is True
    assert _blank_region_holds_only_objects({"content": "<p>Hi</p>"}, snap, "Standard", "header") is False
    empty = {"page_regions": {"Standard/HeaderText": [{"text": "", "anchored": []}]}}
    assert _blank_region_holds_only_objects({"content": ""}, empty, "Standard", "header") is False


def test_page_numbers_compare_as_a_fixed_sign() -> None:
    def snap(shown: str) -> dict[str, Any]:
        return {
            "page_regions": {
                "Standard/HeaderText": [
                    {
                        "text": f"Page {shown}",
                        "runs": [("TextField", ("PageNumber",), shown, ())],
                    }
                ]
            },
            "fields": [(("PageNumber",), shown, ())],
            "embedded": [],
        }

    assert _stable_snapshot(snap("1")) == _stable_snapshot(snap("7"))
    assert _stable_snapshot(snap("1"))["page_regions"]["Standard/HeaderText"][0]["text"] == "Page #"


def test_missing_chart_subtitle_matches_an_empty_one() -> None:
    def snap(sub: str | None) -> dict[str, Any]:
        chart = {"titles": {"main": "T", "sub": sub, "x": None, "y": None}}
        return {
            "page_regions": {},
            "fields": [],
            "embedded": [("Chart", None, "clsid", (1, 1), {}, chart)],
        }

    assert _stable_snapshot(snap(None)) == _stable_snapshot(snap(""))
    kept = _stable_snapshot(snap("Notes"))
    assert kept["embedded"][0][5]["titles"]["sub"] == "Notes"


def _style(*, in_use: bool, header: bool, footer: bool, first_shared: bool, header_shared: bool, footer_shared: bool) -> MagicMock:
    style = MagicMock()
    style.isInUse.return_value = in_use
    props = {
        "HeaderIsOn": header,
        "FooterIsOn": footer,
        "FirstIsShared": first_shared,
        "HeaderIsShared": header_shared,
        "FooterIsShared": footer_shared,
    }
    style.getPropertyValue.side_effect = props.__getitem__
    return style


def test_regions_in_use_skip_a_first_or_left_mirror() -> None:
    styles = MagicMock()
    styles.getElementNames.return_value = ("Standard", "Unused")
    styles.getByName.side_effect = lambda name: {
        "Standard": _style(in_use=True, header=True, footer=True, first_shared=True, header_shared=True, footer_shared=False),
        "Unused": _style(in_use=False, header=True, footer=True, first_shared=False, header_shared=False, footer_shared=False),
    }[name]
    doc = MagicMock()
    doc.getStyleFamilies.return_value.getByName.return_value = styles
    found = _regions_in_use(doc)
    assert found == [("Standard", "header"), ("Standard", "footer"), ("Standard", "footer_left")]
    assert "header_first" not in {region for _style, region in found}
    assert set(REGION_PROPS) >= {region for _style, region in found}
