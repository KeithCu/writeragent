# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Writer style edit-action makers."""

from __future__ import annotations

import random

from tests.edit_checks.styles import STYLE_ACTIONS
from tests.edit_checks.writer_actions import ACTIONS_BY_NAME


def test_style_actions_are_registered() -> None:
    names = {action.name for action in STYLE_ACTIONS}
    assert "create a conditional paragraph style" in names
    assert "format character properties by selection" in names
    assert "import only missing styles" in names
    assert names <= set(ACTIONS_BY_NAME)


def test_style_create_returns_none_without_a_style_catalog() -> None:
    empty = {"body": [], "parts": {}}
    assert ACTIONS_BY_NAME["create a paragraph style"].make(empty, random.Random(0)) is None
