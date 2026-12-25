# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for remaining Writer table edit-action makers."""

from __future__ import annotations

import random

from tests.edit_checks.tables import TABLE_ACTIONS
from tests.edit_checks.writer_actions import ACTIONS_BY_NAME


def test_table_actions_are_registered() -> None:
    names = {action.name for action in TABLE_ACTIONS}
    assert "insert a table at the caret" in names
    assert "delete a nested table" in names
    assert names <= set(ACTIONS_BY_NAME)


def test_table_actions_return_none_without_tables() -> None:
    empty = {"body": [], "parts": {}}
    rng = random.Random(0)
    assert ACTIONS_BY_NAME["merge a block of cells"].make(empty, rng) is None
    assert ACTIONS_BY_NAME["delete a nested table"].make(empty, rng) is None
