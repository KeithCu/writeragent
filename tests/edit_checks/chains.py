# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Plain-data planner for random chains of edits on random Writer documents (``run.py --chains``)."""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tests.edit_checks.core import Action
from tests.edit_checks.recipes import Recipe, random_recipe


@dataclass(frozen=True)
class Chain:
    """One planned chain: its own seed, the edits to run in order, and the document to run them on."""

    seed: int
    names: tuple[str, ...]
    recipe: Recipe


def plan_chains(
    actions: Sequence[Action[Any, Any]],
    count: int,
    seed: int,
    min_length: int = 2,
    max_length: int = 8,
) -> list[Chain]:
    """Return *count* chains of *min_length* to *max_length* edits drawn from *actions*.

    A chain depends only on *seed* and its own number, not on *count*. Each chain draws from
    a random half of the actions, so that common edits do not hide rare ones.
    """
    names = [action.name for action in actions]
    chains: list[Chain] = []
    for number in range(count):
        chain_seed = random.Random(f"chain:{seed}:{number}").randrange(1, 2**31)
        rng = random.Random(chain_seed)
        kinds = rng.sample(names, max(1, len(names) // 2))
        picked = tuple(rng.choice(kinds) for _idx in range(rng.randint(min_length, max_length)))
        chains.append(Chain(chain_seed, picked, random_recipe(rng, rng.randint(2, 8))))
    return chains
