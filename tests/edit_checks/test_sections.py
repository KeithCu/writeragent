# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the landed checks and target picking in :mod:`tests.edit_checks.sections`."""

from __future__ import annotations

from typing import Any

import pytest

from tests.edit_checks.part_fakes import pair
from tests.edit_checks.writer_helpers import unique_word_candidates


def _state(**changes: bool) -> Any:
    return lambda snap: snap["parts"]["section_names"]["CharterSection"].update(changes)


@pytest.mark.parametrize(
    ("name", "state"),
    [
        ("rename a section", {"password": True}),
        ("delete a section", {"password": True}),
        ("set section margins", {"password": True}),
        ("protect a section", {"protected": True}),
        ("hide a section", {"visible": False}),
        ("hide a section on a condition", {"visible": False}),
    ],
)
def test_section_edits_skip_a_section_they_cannot_change(name: str, state: dict[str, bool]) -> None:
    assert pair(name, prep=_state(**state))[2] is None


@pytest.mark.parametrize("state", [{"protected": True}, {"visible": False}])
def test_text_in_a_locked_section_is_no_target(state: dict[str, bool]) -> None:
    before = pair("protect a section", prep=_state(**state))[0]
    charter = {i for i, name in enumerate(before["body_sections"]) if name == "CharterSection"}
    assert not charter & {idx for idx, _word in unique_word_candidates(before)}
    section_words = {word for i in charter for word in before["body"][i]["text"].split()}
    for seed in range(100):
        call = pair("replace all matches", seed, prep=_state(**state))[2]
        assert call is None or call.args["old_content"] not in section_words, call.args


def test_repeating_the_margins_a_section_has_lands() -> None:
    before, after, call = pair("set section margins")
    assert not call.landed(before, after)
    values = {"SectionLeftMargin": round(call.args["left_mm"] * 100), "SectionRightMargin": round(call.args["right_mm"] * 100)}
    before["parts"]["sections"][0].update(values)
    after["parts"]["sections"][0].update(values)
    assert call.landed(before, after)


def test_password_removal_rejects_other_section_changes() -> None:
    before, after, call = pair("remove a section password")
    after["parts"]["section_names"]["CharterSection"]["password"] = False
    assert call.landed(before, after)
    after["parts"]["sections"][0].update(IsVisible=False, TextColumns={"count": 9})
    assert not call.landed(before, after)


def test_section_columns_check_the_gap() -> None:
    before, after, call = pair("set section columns")
    count, gap = call.args["column_count"], round(call.args["spacing_mm"] * 100)
    cells = [(100, 0 if i == 0 else gap // 2, 0 if i == count - 1 else gap - gap // 2) for i in range(count)]
    after["parts"]["sections"][0]["TextColumns"] = {"count": count, "columns": tuple(cells)}
    assert call.landed(before, after)
    after["parts"]["sections"][0]["TextColumns"]["columns"] = tuple((100, 999, 999) for _cell in cells)
    assert not call.landed(before, after)
