# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Fake edits on the sample Writer snapshot, shared by the page, note, section and comment tests."""

from __future__ import annotations

import copy
import random
from collections.abc import Callable
from typing import Any

from tests.edit_checks.core import Call
from tests.edit_checks.writer import sample_writer_snapshot_for
from tests.edit_checks.writer_catalog import ACTIONS_BY_NAME
from tests.edit_checks.writer_types import Allowed, WriterSnap


def pair(
    name: str, seed: int = 0, prep: Callable[[WriterSnap], None] | None = None
) -> tuple[WriterSnap, WriterSnap, Call[WriterSnap, Allowed] | None]:
    """``(before, after, call)`` for action *name*; *after* starts as an unedited copy of *before*."""
    before = sample_writer_snapshot_for(name)
    if prep is not None:
        prep(before)
    call = ACTIONS_BY_NAME[name].make(before, random.Random(seed))
    after = {key: copy.deepcopy(value) for key, value in before.items() if not callable(value)}
    return before, after, call


def wipe(snap: WriterSnap, idx: int, *runs: tuple[Any, ...]) -> None:
    """Damage paragraph *idx*: drop its text, restyle it and leave only *runs*."""
    snap["body"][idx] = {**snap["body"][idx], "text": "", "ParaStyleName": "Title", "runs": list(runs)}


def index_of(snap: WriterSnap, phrase: str) -> int:
    return next(i for i, block in enumerate(snap["body"]) if phrase in block.get("text", ""))
