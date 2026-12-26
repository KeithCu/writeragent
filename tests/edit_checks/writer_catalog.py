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

# Remaining text, table, and style actions stay on the runner so the CI suite stays short.
RUNNER_ONLY: frozenset[str] = frozenset(
    action.name for action in (*TEXT_ACTIONS, *TABLE_ACTIONS, *STYLE_ACTIONS)
)
CI_ACTIONS: list[Action[WriterSnap, Allowed]] = [action for action in ACTIONS if action.name not in RUNNER_ONLY]

ACTIONS_BY_NAME: dict[str, Action[WriterSnap, Allowed]] = {action.name: action for action in ACTIONS}
AREAS: tuple[str, ...] = tuple(dict.fromkeys(action.area for action in ACTIONS))

__all__ = [
    "ACTIONS",
    "ACTIONS_BY_NAME",
    "AREAS",
    "CI_ACTIONS",
    "KNOWN_FAILURES",
    "LEFT_OUT",
    "RUNNER_ONLY",
]
