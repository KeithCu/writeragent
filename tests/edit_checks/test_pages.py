# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the landed checks and target picking in :mod:`tests.edit_checks.pages`."""

from __future__ import annotations

from typing import Any

import pytest

from tests.edit_checks.part_fakes import pair


def test_page_columns_check_the_gap() -> None:
    before, after, call = pair("set the page columns")
    count, gap = call.args["column_count"], round(call.args["spacing_mm"] * 100)
    after["parts"]["page"]["styles"]["Standard"]["TextColumns"] = {
        "count": count,
        "columns": tuple((100, 999, 999) for _i in range(count)),
    }
    assert not call.landed(before, after)
    after["parts"]["page"]["styles"]["Standard"]["TextColumns"]["columns"] = tuple(
        (100, 0 if i == 0 else gap // 2, 0 if i == count - 1 else gap - gap // 2) for i in range(count)
    )
    assert call.landed(before, after)


@pytest.mark.parametrize("name", ["set the header or footer height", "stop sharing a header or footer"])
def test_settings_of_a_header_or_footer_that_is_off_are_not_drawn(name: str) -> None:
    def footer_off(snap: Any) -> None:
        snap["parts"]["footer"]["on"]["Standard"] = False

    for seed in range(20):
        call = pair(name, seed, prep=footer_off)[2]
        assert call is not None
        assert not {"footer_height_mm", "footer_is_shared", "first_is_shared"} & set(call.args), call.args


def test_watermark_is_found_by_name_not_by_header_text() -> None:
    def text_box(snap: Any) -> None:
        snap["parts"]["header"]["objects"] = {"Standard/HeaderText": (("shape", {"text": "Letterhead box"}),)}

    before, after, call = pair("add a watermark", prep=text_box)
    assert call is not None
    after["parts"]["watermarks"] = (call.args["text"],)
    assert call.landed(before, after)
