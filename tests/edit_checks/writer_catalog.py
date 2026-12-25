# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Combined Writer edit-action catalog: first-job actions plus text, tables, and styles."""

from __future__ import annotations

from tests.edit_checks.core import Action
from tests.edit_checks.styles import LEFT_OUT as STYLE_LEFT_OUT
from tests.edit_checks.styles import STYLE_ACTIONS
from tests.edit_checks.tables import LEFT_OUT as TABLE_LEFT_OUT
from tests.edit_checks.tables import TABLE_ACTIONS
from tests.edit_checks.text import LEFT_OUT as TEXT_LEFT_OUT
from tests.edit_checks.text import TEXT_ACTIONS
from tests.edit_checks.writer_actions import ACTIONS as FIRST_ACTIONS
from tests.edit_checks.writer_actions import KNOWN_FAILURES
from tests.edit_checks.writer_types import Allowed, WriterSnap

ACTIONS: list[Action[WriterSnap, Allowed]] = [*FIRST_ACTIONS, *TEXT_ACTIONS, *TABLE_ACTIONS, *STYLE_ACTIONS]

LEFT_OUT: dict[str, str] = {**TEXT_LEFT_OUT, **TABLE_LEFT_OUT, **STYLE_LEFT_OUT}

# One or two remaining actions per tool run in CI without the save check; the rest stay on the runner.
CI_NOSAVE_NAMES: frozenset[str] = frozenset(
    {
        "insert text at the beginning",
        "search by regex",
        "search delete",
        "search in a table cell",
        "insert a field",
        "merge a block of cells",
        "split a cell into rows",
        "insert a row at the start",
        "apply a paragraph style by selection",
        "apply a character style",
        "format paragraph properties by search",
        "reset direct formatting",
        "update a paragraph style",
        "create a paragraph style",
        "clone a paragraph style",
        "import only missing styles",
    }
)

RUNNER_ONLY: frozenset[str] = frozenset(
    action.name
    for action in (*TEXT_ACTIONS, *TABLE_ACTIONS, *STYLE_ACTIONS)
    if action.name not in CI_NOSAVE_NAMES
)
CI_ACTIONS: list[Action[WriterSnap, Allowed]] = [action for action in ACTIONS if action.name not in RUNNER_ONLY]
CI_SAVE_NAMES: frozenset[str] = frozenset(action.name for action in FIRST_ACTIONS)

ACTIONS_BY_NAME: dict[str, Action[WriterSnap, Allowed]] = {action.name: action for action in ACTIONS}
AREAS: tuple[str, ...] = tuple(dict.fromkeys(action.area for action in ACTIONS))

__all__ = [
    "ACTIONS",
    "ACTIONS_BY_NAME",
    "AREAS",
    "CI_ACTIONS",
    "CI_NOSAVE_NAMES",
    "CI_SAVE_NAMES",
    "KNOWN_FAILURES",
    "LEFT_OUT",
    "RUNNER_ONLY",
]
