# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Make a failing chain of edits, and the recipe it runs on, as short as it can be (``run.py --shrink``)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import TypeVar

from tests.edit_checks.recipes import Recipe

DEFAULT_TRIES = 40

_T = TypeVar("_T")


@dataclass(frozen=True)
class Shrunk:
    """The shortest chain and recipe found that still fail the same way."""

    names: list[str]
    recipe: Recipe | None
    tries: int
    # False when the chain did not fail again as it was, so nothing was dropped.
    reproduced: bool
    # True when the limit on tries left a candidate untried, so a shorter result may exist.
    limited: bool


def _drop(items: list[_T], still_fails: Callable[[list[_T]], bool]) -> list[_T]:
    """Return a shorter list that *still_fails*: drop halves first, then single items until none can go.

    The list never gets empty, because a chain needs an edit and a recipe needs a part.
    """
    while len(items) > 1:
        middle = len(items) // 2
        for half in (items[:middle], items[middle:]):
            if still_fails(half):
                items = half
                break
        else:
            break
    dropped = True
    while dropped:
        dropped = False
        idx = 0
        while idx < len(items) and len(items) > 1:
            rest = items[:idx] + items[idx + 1 :]
            if still_fails(rest):
                items = rest
                dropped = True
            else:
                idx += 1
    return items


def shrink(
    names: Sequence[str],
    recipe: Recipe | None,
    fails: Callable[[list[str], Recipe | None], bool],
    max_tries: int = DEFAULT_TRIES,
) -> Shrunk:
    """Drop edits, then recipe parts, then edits again, keeping only what *fails* still needs.

    *fails* says whether the same failure still happens. It is called at most *max_tries* times,
    and never twice for the same chain and recipe.
    """
    tries = 0
    limited = False
    answers: dict[tuple[tuple[str, ...], str], bool] = {}

    def check(edits: list[str], document: Recipe | None) -> bool:
        nonlocal tries, limited
        key = (tuple(edits), "" if document is None else document.to_json())
        if key not in answers:
            if tries >= max_tries:
                limited = True
                return False
            tries += 1
            answers[key] = fails(edits, document)
        return answers[key]

    edits = list(names)
    if not check(edits, recipe):
        return Shrunk(edits, recipe, tries, False, limited)
    edits = _drop(edits, lambda kept: check(kept, recipe))
    if recipe is not None:
        parts = _drop(list(recipe.parts), lambda kept: check(edits, replace(recipe, parts=tuple(kept))))
        recipe = replace(recipe, parts=tuple(parts))
        # A smaller document can make another edit needless.
        edits = _drop(edits, lambda kept: check(kept, recipe))
    return Shrunk(edits, recipe, tries, True, limited)
