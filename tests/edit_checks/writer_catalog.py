# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Combined Writer edit-action catalog: first-job actions, text, tables, styles, and document parts."""

from __future__ import annotations

from tests.edit_checks.comments import COMMENT_ACTIONS
from tests.edit_checks.comments import FIXTURE_KEYS as COMMENT_FIXTURES
from tests.edit_checks.comments import LEFT_OUT as COMMENT_LEFT_OUT
from tests.edit_checks.core import Action
from tests.edit_checks.notes import FIXTURE_KEYS as NOTE_FIXTURES
from tests.edit_checks.notes import LEFT_OUT as NOTE_LEFT_OUT
from tests.edit_checks.notes import NOTE_ACTIONS
from tests.edit_checks.pages import FIXTURE_KEYS as PAGE_FIXTURES
from tests.edit_checks.pages import LEFT_OUT as PAGE_LEFT_OUT
from tests.edit_checks.pages import PAGE_ACTIONS
from tests.edit_checks.sections import FIXTURE_KEYS as SECTION_FIXTURES
from tests.edit_checks.sections import LEFT_OUT as SECTION_LEFT_OUT
from tests.edit_checks.sections import SECTION_ACTIONS
from tests.edit_checks.styles import LEFT_OUT as STYLE_LEFT_OUT
from tests.edit_checks.styles import STYLE_ACTIONS
from tests.edit_checks.tables import LEFT_OUT as TABLE_LEFT_OUT
from tests.edit_checks.tables import TABLE_ACTIONS
from tests.edit_checks.text import LEFT_OUT as TEXT_LEFT_OUT
from tests.edit_checks.text import TEXT_ACTIONS
from tests.edit_checks.writer_actions import ACTIONS as FIRST_ACTIONS
from tests.edit_checks.writer_actions import KNOWN_FAILURES
from tests.edit_checks.writer_types import Allowed, WriterSnap

# Page, note, section and comment actions. Their own native test runs PART_CI_ACTIONS.
PART_ACTIONS: list[Action[WriterSnap, Allowed]] = [*PAGE_ACTIONS, *NOTE_ACTIONS, *SECTION_ACTIONS, *COMMENT_ACTIONS]
ACTIONS: list[Action[WriterSnap, Allowed]] = [
    *FIRST_ACTIONS,
    *TEXT_ACTIONS,
    *TABLE_ACTIONS,
    *STYLE_ACTIONS,
    *PART_ACTIONS,
]

LEFT_OUT: dict[str, str] = {
    **TEXT_LEFT_OUT,
    **TABLE_LEFT_OUT,
    **STYLE_LEFT_OUT,
    **PAGE_LEFT_OUT,
    **NOTE_LEFT_OUT,
    **SECTION_LEFT_OUT,
    **COMMENT_LEFT_OUT,
}
# Actions that need more than ``basic_document``, mapped to the fixture writer.py builds for them.
FIXTURE_KEYS: dict[str, str] = {**PAGE_FIXTURES, **NOTE_FIXTURES, **SECTION_FIXTURES, **COMMENT_FIXTURES}

# About half of the first-job actions skip the save check in CI; one action per kind of
# saved content keeps it. Themed first-job actions keep the save check. Remaining-job
# names below also skip save.
# RUNNER_ONLY is built from the text, table, style and part lists only, so first-job names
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

def _one_per_tool(actions: list[Action[WriterSnap, Allowed]]) -> list[Action[WriterSnap, Allowed]]:
    """The first action of each tool, taking those on basic_document before those with their own fixture."""
    by_tool: dict[str, Action[WriterSnap, Allowed]] = {}
    for action in sorted(actions, key=lambda a: a.name in FIXTURE_KEYS):
        by_tool.setdefault(action.tool, action)
    return list(by_tool.values())


# The part actions CI runs, without the save check.
PART_CI_ACTIONS: list[Action[WriterSnap, Allowed]] = _one_per_tool(PART_ACTIONS)
RUNNER_ONLY: frozenset[str] = frozenset(
    action.name
    for action in (*TEXT_ACTIONS, *TABLE_ACTIONS, *STYLE_ACTIONS, *PART_ACTIONS)
    if action.name not in CI_SAVE_SKIP and action not in PART_CI_ACTIONS
)
# The actions on the shared first-job native tests.
CI_ACTIONS: list[Action[WriterSnap, Allowed]] = [
    action for action in ACTIONS if action.name not in RUNNER_ONLY and action not in PART_ACTIONS
]

ACTIONS_BY_NAME: dict[str, Action[WriterSnap, Allowed]] = {action.name: action for action in ACTIONS}
AREAS: tuple[str, ...] = tuple(dict.fromkeys(action.area for action in ACTIONS))

__all__ = [
    "ACTIONS",
    "ACTIONS_BY_NAME",
    "AREAS",
    "CI_ACTIONS",
    "CI_FRESH_DOC",
    "CI_SAVE_SKIP",
    "FIXTURE_KEYS",
    "KNOWN_FAILURES",
    "LEFT_OUT",
    "PART_ACTIONS",
    "PART_CI_ACTIONS",
    "RUNNER_ONLY",
]
