# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for remaining Writer text edit-action makers."""

from __future__ import annotations

import random

from tests.edit_checks.text import LEFT_OUT, TEXT_ACTIONS
from tests.edit_checks.writer_actions import ACTIONS_BY_NAME


def test_text_actions_are_registered_and_left_out_full_document_shapes() -> None:
    names = {action.name for action in TEXT_ACTIONS}
    assert "replace the full document starting with a paragraph" in names
    assert "insert blocks at the beginning" in names
    assert names <= set(ACTIONS_BY_NAME)
    assert "full_document starting with a table" in LEFT_OUT
    assert "full_document starting with a section" in LEFT_OUT
    assert "search in a drawing shape" in LEFT_OUT


def test_text_actions_return_none_without_a_body() -> None:
    empty = {"body": [], "parts": {"notes": [], "header": {"regions": {}}, "footer": {"regions": {}}, "frames": [], "shapes": (), "graphics": [], "embedded": [], "bookmarks": {}}}
    rng = random.Random(0)
    assert ACTIONS_BY_NAME["insert text at the end"].make(empty, rng) is None
    assert ACTIONS_BY_NAME["replace the full document starting with a paragraph"].make(empty, rng) is None
