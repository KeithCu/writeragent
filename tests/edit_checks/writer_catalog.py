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

# About half of the first-job actions skip the save check in CI; one action per kind of
# saved content keeps it. Themed first-job actions keep save so their KNOWN_FAILURES
# save lines cannot become unexpected passes. Remaining-job names below also skip save.
# RUNNER_ONLY is built from the text, table, and style lists only, so first-job names
# in CI_SAVE_SKIP stay in CI.
CI_SAVE_SKIP: frozenset[str] = frozenset(
    {
        "rewrite one paragraph",
        "replace all matches",
        "delete a paragraph",
        "add a paragraph before",
        "add a paragraph after",
        "add a paragraph at the start",
        "add a paragraph at the end",
        "set a cell",
        "delete a row",
        "insert a column",
        "delete a column",
        "apply a paragraph style",
        "set the header text",
        "change one word in the footer",
        "merge a block of cells",
        "split a cell into rows",
        "update a paragraph style",
        "clone a paragraph style",
        "create a paragraph style",
        "import only missing styles",
    }
)
CI_FRESH_DOC: frozenset[str] = frozenset(
    {
        "update a paragraph style",
        "clone a paragraph style",
        "create a paragraph style",
        "import only missing styles",
    }
)
RUNNER_ONLY: frozenset[str] = frozenset(
    action.name
    for action in (*TEXT_ACTIONS, *TABLE_ACTIONS, *STYLE_ACTIONS)
    if action.name not in CI_SAVE_SKIP
)
CI_ACTIONS: list[Action[WriterSnap, Allowed]] = [action for action in ACTIONS if action.name not in RUNNER_ONLY]

ACTIONS_BY_NAME: dict[str, Action[WriterSnap, Allowed]] = {action.name: action for action in ACTIONS}
AREAS: tuple[str, ...] = tuple(dict.fromkeys(action.area for action in ACTIONS))

__all__ = [
    "ACTIONS",
    "ACTIONS_BY_NAME",
    "AREAS",
    "CI_ACTIONS",
    "CI_FRESH_DOC",
    "CI_SAVE_SKIP",
    "KNOWN_FAILURES",
    "LEFT_OUT",
    "RUNNER_ONLY",
]
