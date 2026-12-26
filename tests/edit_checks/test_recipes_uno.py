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
from tests.edit_checks.recipes import BASIC_RECIPE, RECIPES, Part, Recipe, build, problems, random_recipe
from tests.edit_checks.writer import writer_snapshot
from tests.writer.doc_builders import body_paragraphs, wipe_writer_doc

# Named regression recipes covering every edge shape found in review.
_REGRESSION_RECIPES: tuple[Recipe, ...] = (
    # Host paragraph claiming and non-empty hosts (finding 3).
    Recipe("R1_pic_then_section", (Part("picture", "body"), Part("section", "body"))),
    Recipe("R2_link_then_list_in_footer", (Part("link", "footer"), Part("bullet_list", "footer"))),
    Recipe(
        "T1_section_footnote_toc_toc",
        (
            Part("numbered_list", "section", {"levels": [0, 0, 1]}),
            Part("paragraph", "footnote"),
            Part("toc", "body"),
            Part("toc", "body"),
        ),
    ),
    # List level reset after level-1 list item (finding 4).
    Recipe(
        "num_then_num",
        (Part("numbered_list", "body", {"levels": [0, 1]}), Part("numbered_list", "body", {"levels": [0, 1]})),
    ),
    Recipe(
        "num_then_bullet",
        (Part("numbered_list", "body", {"levels": [0, 1]}), Part("bullet_list", "body", {"items": 2})),
    ),
    # Two-paragraph comments avoiding tables and sections (finding 6).
    Recipe(
        "R5_para_table_para_comment2",
        (
            Part("paragraph", "body"),
            Part("table", "body"),
            Part("paragraph", "body"),
            Part("comment", "body", {"paragraphs": 2}),
        ),
    ),
    Recipe("R6_section_then_comment2", (Part("section", "body"), Part("comment", "body", {"paragraphs": 2}))),
    # Comment/bookmark anchors skipping trailing footnote markers (finding 7).
    Recipe("B1_para_footnote_comment", (Part("paragraph", "body"), Part("footnote", "body"), Part("comment", "body"))),
    Recipe("B4_para_footnote_bookmark", (Part("paragraph", "body"), Part("footnote", "body"), Part("bookmark", "body"))),
    # list_item stays outside sections (finding 8).
    Recipe("R3_section_list_then_pic_in_list_item", (Part("bullet_list", "section"), Part("picture", "list_item"))),
    # Styled page_break preserves Standard as first-page style (finding 9).
    Recipe(
        "R7_pagenum_header_then_break_landscape",
        (Part("page_number", "header"), Part("page_break", "body", {"page_style": "Landscape"})),
    ),
    Recipe(
        "R7c_table_then_break_landscape",
        (
            Part("page_number", "header"),
            Part("table", "body"),
            Part("page_break", "body", {"page_style": "Landscape"}),
        ),
    ),
    # Header frame does not hijack subsequent text_frame parts (finding 10).
    Recipe("C1_header_frame_then_picture_in_text_frame", (Part("frame", "header"), Part("picture", "text_frame"))),
)

# One regression seed per root cause found across size-8 (0..119) and size-20 (0..29) sweeps.
_REGRESSION_SEEDS: tuple[tuple[int, int], ...] = (
    (22, 8),
    (19, 8),
    (34, 8),
    (28, 8),
    (58, 8),
    (60, 8),
    (107, 8),
    (112, 8),
    (28, 20),
)


# All 15 recipes + BASIC_RECIPE normally finish well under a minute; 180 s leaves headroom on busy machines.
@native_test(timeout=180)
def test_handwritten_recipes_build_without_problems_uno(ctx: Any) -> None:
    """All 15 hand-written recipes (plus BASIC_RECIPE) build cleanly with zero problems()."""
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        for recipe in (*RECIPES, BASIC_RECIPE):
            build(doc, recipe)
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
            elif recipe.name == "frame_table_and_two_para_comment":
                # Comment spans the two existing trailing body paragraphs rather than appending synthetic hosts.
                assert len(snap["body"]) == 3, snap["body"]


@native_test(timeout=240)
def test_recipe_edge_regressions_and_wipe_uno(ctx: Any) -> None:
    """Named edge recipes, two-page watermark rebuild, and page-break wipe all pass in fresh documents."""
    # Finding 2: watermark shown on two pages survives wipe + rebuild without IndexOutOfBoundsException.
    wm_recipe = Recipe(
        "wm_two_page_rebuild",
        (Part("paragraph", "body"), Part("page_break", "body"), Part("watermark", "header")),
    )
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        build(doc, wm_recipe)
        writer_snapshot(doc)
        build(doc, wm_recipe)
        wm_found = problems(writer_snapshot(doc), wm_recipe)
        assert not wm_found, "watermark rebuild failed:\n" + "\n".join(wm_found)

    # Finding 5: wipe_writer_doc clears BreakType and PageDescName on a first-paragraph break.
    pb_recipe = Recipe("table_then_break", (Part("table", "body"), Part("page_break", "body")))
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        build(doc, pb_recipe)
        # Put Landscape on the first body paragraph (after the table) so both RES_BREAK and RES_PAGEDESC sit on para 0.
        body_paragraphs(doc.getText())[0].setPropertyValue("PageDescName", "Landscape")
        wipe_writer_doc(doc)
        paras = body_paragraphs(doc.getText())
        assert len(paras) == 1
        assert paras[0].getPropertyValue("BreakType").value == "NONE"
        assert (paras[0].getPropertyValue("PageDescName") or "") == ""

    for recipe in _REGRESSION_RECIPES:
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            build(doc, recipe)
            found = problems(writer_snapshot(doc), recipe)
            assert not found, f"regression recipe {recipe.name!r} failed:\n" + "\n".join(found)


@native_test(timeout=240)
def test_random_regression_seeds_build_without_problems_uno(ctx: Any) -> None:
    """Seeded random recipes covering every reported failure shape build cleanly in fresh documents."""
    for seed, size in _REGRESSION_SEEDS:
        recipe = random_recipe(random.Random(seed), size)
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
            build(doc, recipe)
            found = problems(writer_snapshot(doc), recipe)
            assert not found, f"random recipe seed={seed} size={size} ({recipe.to_json()}) failed:\n" + "\n".join(found)
