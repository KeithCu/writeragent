# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python unit tests (no LibreOffice) for :mod:`tests.edit_checks.recipes`."""

from __future__ import annotations

import copy
import random
from typing import Any

import pytest

from tests.edit_checks.recipes import (
    ALLOWED_PLACES,
    BASIC_RECIPE,
    KINDS,
    PLACES,
    RECIPES,
    Part,
    Recipe,
    _WORDS,
    _recipe_specs,
    parse_recipe_spec,
    problems,
    random_recipe,
)
from tests.edit_checks.run import main as run_main
from tests.edit_checks.writer import EMPTY_ANCHORS


def _para(
    text: str,
    *,
    style: str = "Standard",
    numbering: str = "",
    level: int | None = None,
    list_label: str = "",
    runs: list[tuple[Any, ...]] | None = None,
    anchored: list[tuple[Any, ...]] | None = None,
    bottom_margin: int = 0,
    adjust: int = 0,
    break_type: str = "NONE",
    page_desc: str | None = None,
) -> dict[str, Any]:
    return {
        "text": text,
        "ParaStyleName": style,
        "NumberingStyleName": numbering,
        "NumberingLevel": level,
        "ListLabelString": list_label,
        "ParaBottomMargin": bottom_margin,
        "ParaAdjust": adjust,
        "PageDescName": page_desc,
        "PageNumberOffset": None,
        "BreakType": break_type,
        "runs": [("text", (), text)] if runs is None and text else ([] if runs is None else runs),
        "anchored": [] if anchored is None else anchored,
    }


def _make_snap(
    *,
    body: list[dict[str, Any]],
    body_sections: tuple[str | None, ...] = (),
    header_regions: dict[str, list[dict[str, Any]]] | None = None,
    header_objects: dict[str, tuple[Any, ...]] | None = None,
    header_props: dict[str, dict[str, Any]] | None = None,
    footer_regions: dict[str, list[dict[str, Any]]] | None = None,
    notes: list[tuple[str, str, list[dict[str, Any]]]] | None = None,
    comments: list[tuple[Any, ...]] | None = None,
    bookmarks: dict[str, tuple[bool, str]] | None = None,
    sections: list[dict[str, Any]] | None = None,
    frames: list[Any] | None = None,
    graphics: list[Any] | None = None,
    shapes: tuple[dict[str, Any], ...] = (),
    indexes: int = 0,
    index_section_count: int = 0,
) -> dict[str, Any]:
    resolved_body_sections = body_sections if body_sections else (None,) * len(body)
    return {
        "body": body,
        "body_sections": resolved_body_sections,
        "index_section_count": index_section_count,
        "first_page_style": "Standard",
        "parts": {
            "header": {
                "on": {"Standard": bool(header_regions or header_objects)},
                "props": header_props or {"Standard": {"FirstIsShared": True}},
                "regions": header_regions or {},
                "objects": header_objects or {},
            },
            "footer": {
                "on": {"Standard": bool(footer_regions)},
                "props": {"Standard": {"FirstIsShared": True}},
                "regions": footer_regions or {},
                "objects": {},
            },
            "page": {"first": ("Standard", None), "styles": {"Standard": {"IsLandscape": False}}},
            "notes": notes or [],
            "note_settings": {"footnote": {}, "endnote": {}},
            "comments": comments or [],
            "bookmarks": bookmarks or {},
            "sections": sections or [],
            "frames": frames or [],
            "graphics": graphics or [],
            "embedded": [],
            "shapes": shapes,
            "indexes": indexes,
            "styles": {
                "ParagraphStyles": {},
                "CharacterStyles": {},
                "FrameStyles": {},
                "PageStyles": {},
                "NumberingStyles": {},
            },
            "document": {"Title": "", "Subject": "", "Keywords": (), "Description": "", "custom": {}},
            "redlines": 0,
        },
        "anchor_blocks": EMPTY_ANCHORS,
        "region_heights": {},
    }


def test_recipe_json_roundtrip_without_loss() -> None:
    """All 15 hand-written recipes, BASIC_RECIPE, and random recipes round-trip through single-line JSON."""
    assert len(RECIPES) == 15
    assert len({r.name for r in RECIPES}) == len(RECIPES)

    samples = [*RECIPES, BASIC_RECIPE, *(random_recipe(random.Random(s), 8) for s in range(10))]
    for recipe in samples:
        encoded = recipe.to_json()
        assert "\n" not in encoded
        decoded = Recipe.from_json(encoded)
        assert decoded == recipe
        assert decoded.to_json() == encoded


def test_refused_pairs_and_invalid_recipes() -> None:
    """Recipe itself refuses every disallowed (kind, place) pair from ALLOWED_PLACES with a clear message."""
    for kind in KINDS:
        disallowed = [p for p in PLACES if p not in ALLOWED_PLACES[kind]]
        for place in disallowed:
            with pytest.raises(ValueError, match="cannot hold"):
                Recipe("bad", (Part(kind, place),))

    # Specific pairs called out by the spec.
    with pytest.raises(ValueError, match="footnote.*header"):
        Recipe("fn_in_header", (Part("footnote", "header"),))
    with pytest.raises(ValueError, match="cannot hold"):
        Recipe("tbl_in_fn", (Part("table", "footnote"),))
    with pytest.raises(ValueError, match="cannot hold"):
        Recipe("wm_in_body", (Part("watermark", "body"),))

    # Unknown kind/place and invalid option combinations are also refused.
    with pytest.raises(ValueError, match="unknown part kind"):
        Recipe("bad_kind", (Part("chart", "body"),))
    with pytest.raises(ValueError, match="unknown place"):
        Recipe("bad_place", (Part("paragraph", "margin"),))
    with pytest.raises(ValueError, match="cols >= 2"):
        Recipe("bad_merge", (Part("table", "body", {"rows": 2, "cols": 1, "merged": True}),))
    with pytest.raises(ValueError, match="rows >= 2"):
        Recipe("bad_repeat", (Part("table", "body", {"rows": 1, "cols": 2, "repeat_heading": True}),))
    with pytest.raises(ValueError, match="cannot be placed"):
        Recipe("bad_comment", (Part("comment", "list_item", {"paragraphs": 2}),))
    with pytest.raises(ValueError, match="at least one part"):
        Recipe("empty", ())

    # Invalid JSON is also refused on load.
    bad_json = '{"name":"bad","parts":[{"kind":"footnote","place":"header"}]}'
    with pytest.raises(ValueError, match="cannot hold"):
        Recipe.from_json(bad_json)


def test_validation_rejects_bad_option_types_empty_cells_and_numbered_list_mismatches(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Bad option types raise ValueError (not TypeError), and numbered_list / cells invariants are enforced."""
    bad_json_specs = (
        '{"name":"x","parts":[{"kind":"table","options":{"rows":[2]}}]}',
        '{"name":"x","parts":[{"kind":"table","options":{"cols":null}}]}',
        '{"name":"x","parts":[{"kind":"table","options":{"cells":{}}}]}',
        '{"name":"x","parts":[{"kind":"heading","options":{"level":true}}]}',
        '{"name":"x","parts":[{"kind":"numbered_list","options":{"levels":[null]}}]}',
        '{"name":"x","parts":[{"kind":"numbered_list","options":{"items":4}}]}',
        '{"name":"x","parts":[{"kind":"numbered_list","options":{"items":["a","b","c"],"levels":[0,1]}}]}',
        '{"name":"x","parts":[{"kind":"picture","options":{"width":null}}]}',
        '{"name":"x","parts":[{"kind":"frame","options":{"height":0}}]}',
        '{"name":"x","parts":[{"kind":"bullet_list","options":{"items":null}}]}',
    )
    for raw in bad_json_specs:
        with pytest.raises(ValueError):
            Recipe.from_json(raw)
        assert run_main(["--actions", "replace a word", "--recipe", raw]) == 2
        assert "error:" in capsys.readouterr().err


def test_random_recipe_200_seeds_valid_deterministic_and_full_coverage() -> None:
    """200 seeds produce only valid recipes, repeat identically per seed, and cover every kind and place."""
    seen_kinds: set[str] = set()
    seen_places: set[str] = set()

    for seed in range(200):
        rec_a = random_recipe(random.Random(seed), 6)
        rec_b = random_recipe(random.Random(seed), 6)
        assert rec_a == rec_b
        assert len(rec_a.parts) == 6
        # Re-validates on JSON round trip.
        assert Recipe.from_json(rec_a.to_json()) == rec_a
        for part in rec_a.parts:
            assert part.place in ALLOWED_PLACES[part.kind]
            seen_kinds.add(part.kind)
            seen_places.add(part.place)

    assert seen_kinds == set(KINDS), f"missing kinds: {set(KINDS) - seen_kinds}"
    assert seen_places == set(PLACES), f"missing places: {set(PLACES) - seen_places}"


def test_word_list_is_substring_free_and_part_texts_are_unique() -> None:
    """No generated word is a substring of another, and generated recipe parts never duplicate words."""
    assert len(set(_WORDS)) == len(_WORDS)
    for i, w1 in enumerate(_WORDS):
        for j, w2 in enumerate(_WORDS):
            if i != j:
                assert w1 not in w2, f"{w1!r} is a substring of {w2!r}"

    rec = Recipe(
        "many",
        (
            Part("paragraph", "body"),
            Part("heading", "body", {"level": 2}),
            Part("bullet_list", "body", {"items": 3}),
            Part("table", "body", {"rows": 2, "cols": 2}),
            Part("footnote", "body"),
        ),
    )
    texts: list[str] = []
    for spec in _recipe_specs(rec):
        if spec.text:
            texts.append(spec.text)
        texts.extend(spec.items)
        texts.extend(spec.cells.values())
    assert len(set(texts)) == len(texts)


def test_parse_recipe_spec_name_json_random_and_errors() -> None:
    by_name = parse_recipe_spec("table_first")
    assert by_name.name == "table_first"

    by_json = parse_recipe_spec(by_name.to_json())
    assert by_json == by_name

    by_rand = parse_recipe_spec("random:17:5")
    assert by_rand == random_recipe(random.Random(17), 5)

    with pytest.raises(ValueError, match="unknown recipe"):
        parse_recipe_spec("does_not_exist")
    with pytest.raises(ValueError, match="random:SEED:SIZE"):
        parse_recipe_spec("random:17")
    with pytest.raises(ValueError, match="integers"):
        parse_recipe_spec("random:abc:5")


def _sample_two_place_recipe_and_snap() -> tuple[Recipe, dict[str, Any]]:
    recipe = Recipe(
        "two_place_check",
        (
            Part("paragraph", "body"),
            Part("heading", "body", {"level": 2}),
            Part("paragraph", "header"),
        ),
    )
    specs = _recipe_specs(recipe)
    snap = _make_snap(
        body=[
            _para(specs[0].text, style="Standard"),
            _para(specs[1].text, style="Heading 2"),
        ],
        header_regions={"Standard/HeaderText": [_para(specs[2].text, style="Header")]},
    )
    assert problems(snap, recipe) == []
    return recipe, snap


def test_problems_detects_missing_part() -> None:
    """Deleting a required part from the snapshot is reported by problems()."""
    recipe, base_snap = _sample_two_place_recipe_and_snap()
    missing_snap = copy.deepcopy(base_snap)
    missing_snap["body"].pop(1)  # Drop the heading.

    errs = problems(missing_snap, recipe)
    assert errs
    assert any("missing" in e and "heading@body" in e for e in errs), errs


def test_problems_detects_doubled_part() -> None:
    """Duplicating a part in the snapshot is reported by problems()."""
    recipe, base_snap = _sample_two_place_recipe_and_snap()
    doubled_snap = copy.deepcopy(base_snap)
    doubled_snap["body"].append(copy.deepcopy(doubled_snap["body"][0]))
    doubled_snap["body_sections"] = (*doubled_snap["body_sections"], None)

    errs = problems(doubled_snap, recipe)
    assert errs
    assert any("doubled" in e and "paragraph@body" in e for e in errs), errs


def test_problems_detects_wrong_place() -> None:
    """Moving a part from header to body (wrong place) is reported by problems()."""
    recipe, base_snap = _sample_two_place_recipe_and_snap()
    moved_snap = copy.deepcopy(base_snap)
    hdr_para = moved_snap["parts"]["header"]["regions"]["Standard/HeaderText"].pop(0)
    moved_snap["body"].append(hdr_para)
    moved_snap["body_sections"] = (*moved_snap["body_sections"], None)

    errs = problems(moved_snap, recipe)
    assert errs
    assert any("wrong place" in e and "paragraph@header" in e for e in errs), errs


def test_problems_keeps_section_lists_out_of_list_item_and_header_frames_out_of_text_frame() -> None:
    """A list inside a section does not count as list_item, and a header frame's text does not count as text_frame."""
    # Finding 8: list item inside a section is classified under section, not list_item.
    sec_list_recipe = Recipe("sec_list_pic", (Part("bullet_list", "section"), Part("picture", "list_item")))
    sec_specs = _recipe_specs(sec_list_recipe)
    pic_spec = sec_specs[1]
    sec_snap = _make_snap(
        body=[
            _para(
                sec_specs[0].items[0],
                numbering="List 1",
                level=0,
                list_label="•",
                anchored=[("graphic", "AT_PARAGRAPH", pic_spec.width, pic_spec.height, "")],
            ),
            _para(sec_specs[0].items[1], numbering="List 1", level=0, list_label="•"),
        ],
        body_sections=("Sec1", "Sec1"),
        sections=[{"IsVisible": True, "TextColumns": {"count": 2}}],
        graphics=[("AT_PARAGRAPH", pic_spec.width, pic_spec.height, {"Title": pic_spec.title, "graphic": ("image/png", (32, 32), "abc")})],
    )
    sec_errs = problems(sec_snap, sec_list_recipe)
    assert any("picture@list_item" in e and "wrong place" in e and "section" in e for e in sec_errs), sec_errs

    # Finding 10: paragraph inside a header-anchored frame does not satisfy paragraph@text_frame.
    hdr_frame_recipe = Recipe("hdr_frame", (Part("frame", "header"), Part("paragraph", "text_frame")))
    hf_specs = _recipe_specs(hdr_frame_recipe)
    hdr_frame_snap = _make_snap(
        body=[_para("Body host")],
        header_objects={
            "Standard/HeaderText": (
                ("frame", ("AT_PARAGRAPH", {}, [_para(hf_specs[0].text), _para(hf_specs[1].text)])),
            )
        },
    )
    hf_errs = problems(hdr_frame_snap, hdr_frame_recipe)
    assert any("paragraph@text_frame" in e and "missing" in e for e in hf_errs), hf_errs


def test_problems_reports_missing_empty_paragraph_outside_body() -> None:
    recipe = Recipe("header", (Part("paragraph", "header", {"empty": True}),))
    errs = problems(_make_snap(body=[_para("")]), recipe)
    assert any("missing empty paragraph" in e and "header" in e for e in errs), errs


def test_recipe_specs_name_writer_column_27_as_a1() -> None:
    """Writer names column 27 ``a1``, so a 27-column recipe table uses that cell name."""
    recipe = Recipe("wide", (Part("table", "body", {"rows": 1, "cols": 27}),))
    cells = _recipe_specs(recipe)[0].cells
    assert "a1" in cells


def test_problems_accepts_empty_paragraph_in_table_cell() -> None:
    """A single empty paragraph in a table cell is valid even when a body paragraph follows the host table."""
    recipe = Recipe("empty_cell", (Part("paragraph", "table_cell", {"empty": True}),))
    snap = _make_snap(
        body=[
            {
                "table_name": "Host",
                "rows": 1,
                "cols": 1,
                "cell_names": ("A1",),
                "cells": [("A1", {}, [_para("")])],
            },
            _para("After table"),
        ],
    )
    assert problems(snap, recipe) == []


def test_problems_detects_swapped_table_cells() -> None:
    """Swapped cell texts fail the named-cell check on an unmerged table."""
    recipe = Recipe(
        "swap_cells",
        (Part("table", "body", {"rows": 1, "cols": 2, "cells": {"A1": "Left", "B1": "Right"}}),),
    )
    snap = _make_snap(
        body=[
            {
                "table_name": "Swap",
                "rows": 1,
                "cols": 2,
                "cell_names": ("A1", "B1"),
                "cells": [("A1", {}, [_para("Right")]), ("B1", {}, [_para("Left")])],
            },
        ],
    )
    errs = problems(snap, recipe)
    assert any("A1" in e for e in errs) and any("B1" in e for e in errs), errs


def test_problems_detects_heading_moved_before_paragraph() -> None:
    """Reversing body blocks reports a body-order problem when a heading moves before its paragraph."""
    recipe, base_snap = _sample_two_place_recipe_and_snap()
    reversed_snap = copy.deepcopy(base_snap)
    reversed_snap["body"] = list(reversed(reversed_snap["body"]))
    reversed_snap["body_sections"] = tuple(reversed(reversed_snap["body_sections"]))
    errs = problems(reversed_snap, recipe)
    assert any("body order" in e for e in errs), errs
