# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for :mod:`tests.edit_checks.recipes`."""

from __future__ import annotations

import random
from typing import Any

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.recipes import BASIC_RECIPE, RECIPES, build, problems, random_recipe
from tests.edit_checks.writer import writer_snapshot


# All 15 recipes + BASIC_RECIPE normally finish well under a minute; 180 s leaves headroom on busy machines.
@native_test(timeout=180)
def test_handwritten_recipes_build_without_problems_uno(ctx: Any) -> None:
    """All 15 hand-written recipes (plus BASIC_RECIPE) build cleanly with zero problems()."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        for recipe in (*RECIPES, BASIC_RECIPE):
            build(ctx, doc, recipe)
            snap = writer_snapshot(doc)
            found = problems(snap, recipe)
            assert not found, f"recipe {recipe.name!r} failed problems():\n" + "\n".join(found)

            # Structural spot checks on edge-layout recipes.
            if recipe.name == "empty_paragraph":
                assert len(snap["body"]) == 1 and "cells" not in snap["body"][0] and snap["body"][0]["text"] == ""
            elif recipe.name == "table_first":
                assert "cells" in snap["body"][0], snap["body"]
            elif recipe.name == "two_adjacent_tables":
                assert "cells" in snap["body"][0] and "cells" in snap["body"][1], snap["body"]
            elif recipe.name == "table_last":
                assert "cells" in snap["body"][-2] and snap["body"][-1]["text"] == "", snap["body"]


@native_test(timeout=180)
def test_five_random_recipes_build_without_problems_uno(ctx: Any) -> None:
    """Five seeded random recipes build cleanly and pass problems()."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        for seed in (101, 202, 303, 404, 505):
            recipe = random_recipe(random.Random(seed), 8)
            build(ctx, doc, recipe)
            snap = writer_snapshot(doc)
            found = problems(snap, recipe)
            assert not found, f"random recipe seed={seed} ({recipe.to_json()}) failed:\n" + "\n".join(found)
