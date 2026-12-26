# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Combination map of Writer edit squares: sides, rules, greedy planner, recipes, edits, and report."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import itertools
import json
from pathlib import Path
import random
import shlex
from typing import Any, Literal, cast

from tests.edit_checks.core import Action, Call
from tests.edit_checks.recipes import ALLOWED_PLACES, PLACES, Part, Recipe, partition_snapshot, table_all_texts
from tests.edit_checks.writer_actions import Allowed, NO_CHANGE, WriterSnap
from tests.testing_utils import logo_32_path

# Placeholder content value for actions that carry no content (delete, restyle).
NO_CONTENT = "none"

# Content kinds placed by before/after/replace edits. Names match recipes.KINDS where
# recipes.py defines them; two_paragraphs and nested_list are multi-block variants.
CONTENTS: tuple[str, ...] = (
    "paragraph",
    "formatted_paragraph",
    "two_paragraphs",
    "bullet_list",
    "numbered_list",
    "nested_list",
    "table",
    "heading",
    "picture",
    "link",
    "page_number",
    "footnote",
    "page_break",
)

ACTIONS: tuple[str, ...] = ("before", "after", "replace", "delete", "restyle")
CONTENT_ACTIONS: frozenset[str] = frozenset({"before", "after", "replace"})
CONTENTLESS_ACTIONS: frozenset[str] = frozenset({"delete", "restyle"})

SURROUNDINGS: tuple[str, ...] = (
    "plain",
    "table_next",
    "table_elsewhere",
    "formatted_next",
    "list_around",
    "sections",
    "watermark",
    "empty_doc",
)

_PLACES_SET: frozenset[str] = frozenset(PLACES)
_CONTENTS_SET: frozenset[str] = frozenset(CONTENTS)
_ACTIONS_SET: frozenset[str] = frozenset(ACTIONS)
_SURROUNDINGS_SET: frozenset[str] = frozenset(SURROUNDINGS)

# Each content maps to the recipes.ALLOWED_PLACES key(s) defining where LibreOffice can hold it.
# "table" unions both "table" and "nested_table" so table_cell stays possible in LibreOffice and
# reaches the refused_by_design rule for HTML table writes.
_CONTENT_RECIPE_KINDS: dict[str, tuple[str, ...]] = {
    "paragraph": ("paragraph",),
    "formatted_paragraph": ("formatted_paragraph",),
    "two_paragraphs": ("paragraph",),
    "bullet_list": ("bullet_list",),
    "numbered_list": ("numbered_list",),
    "nested_list": ("numbered_list",),
    "table": ("table", "nested_table"),
    "heading": ("heading",),
    "picture": ("picture",),
    "link": ("link",),
    "page_number": ("page_number",),
    "footnote": ("footnote",),
    "page_break": ("page_break",),
}

# Alphabetic per-place tags (no digits, no overlap with recipes._WORDS) so search targets are
# unique across body, headers, footers, footnotes, frames, tables, and sections.
_PLACE_TAGS: dict[str, str] = {
    "body": "Mapbody",
    "list_item": "Maplist",
    "table_cell": "Mapcell",
    "nested_table_cell": "Mapnest",
    "header": "Maphead",
    "first_page_header": "Mapfirst",
    "footer": "Mapfoot",
    "footnote": "Mapnote",
    "text_frame": "Mapframe",
    "section": "Mapsect",
}

RuleVerdict = Literal["not_possible", "refused_by_design", "known_bug"]
ReportVerdict = Literal["passed", "refused_by_design", "known_bug", "not_possible", "failed", "not_tried"]

REPORT_VERDICTS: tuple[ReportVerdict, ...] = (
    "passed",
    "refused_by_design",
    "known_bug",
    "not_possible",
    "failed",
    "not_tried",
)

# Worst-verdict ordering for the place x content grid: failures, known bugs, refusals, and
# untried squares all outrank passed so a partially covered cell stays "." until fully covered.
_VERDICT_SEVERITY: dict[ReportVerdict, int] = {
    "not_possible": 0,
    "passed": 1,
    "not_tried": 2,
    "refused_by_design": 3,
    "known_bug": 4,
    "failed": 5,
}

_VERDICT_CELL_TAG: dict[ReportVerdict, str] = {
    "not_possible": "--",
    "not_tried": ".",
    "passed": "OK",
    "refused_by_design": "REF",
    "known_bug": "BUG",
    "failed": "FAIL",
}

_VERDICT_LABELS: dict[ReportVerdict, str] = {
    "passed": "passed",
    "refused_by_design": "refused by design",
    "known_bug": "known bug",
    "not_possible": "not possible",
    "failed": "failed",
    "not_tried": "not tried",
}


@dataclass(frozen=True)
class Square:
    """One coordinate in the Writer combination map: ``(place, content, action, surroundings)``."""

    place: str
    content: str
    action: str
    surroundings: str

    def __post_init__(self) -> None:
        if self.place not in _PLACES_SET:
            raise ValueError(f"unknown place {self.place!r}; valid places: {', '.join(PLACES)}")
        if self.action not in _ACTIONS_SET:
            raise ValueError(f"unknown action {self.action!r}; valid actions: {', '.join(ACTIONS)}")
        if self.action in CONTENTLESS_ACTIONS:
            if self.content != NO_CONTENT:
                raise ValueError(
                    f"action {self.action!r} takes no content (expected {NO_CONTENT!r}, got {self.content!r})"
                )
        elif self.content not in _CONTENTS_SET:
            raise ValueError(f"unknown content {self.content!r}; valid contents: {', '.join(CONTENTS)}")
        if self.surroundings not in _SURROUNDINGS_SET:
            raise ValueError(
                f"unknown surroundings {self.surroundings!r}; valid surroundings: {', '.join(SURROUNDINGS)}"
            )

    @property
    def id(self) -> str:
        """Canonical slash-separated identifier accepted by ``--square``."""
        return f"{self.place}/{self.content}/{self.action}/{self.surroundings}"

    @classmethod
    def parse(cls, text: str) -> Square:
        """Parse ``place/content/action/surroundings`` into a :class:`Square`."""
        parts = [piece.strip() for piece in text.strip().split("/")]
        if len(parts) != 4:
            raise ValueError(
                f"invalid square {text!r}; expected place/content/action/surroundings "
                f"(e.g. body/bullet_list/after/table_next)"
            )
        return cls(place=parts[0], content=parts[1], action=parts[2], surroundings=parts[3])


def all_squares() -> list[Square]:
    """Return every square in the combination map (delete and restyle counted once each)."""
    squares: list[Square] = []
    for place in PLACES:
        for action in ACTIONS:
            contents: Sequence[str] = CONTENTS if action in CONTENT_ACTIONS else (NO_CONTENT,)
            for content in contents:
                for surroundings in SURROUNDINGS:
                    squares.append(Square(place, content, action, surroundings))
    return squares


# --- Rules table (first match wins) -----------------------------------------


@dataclass(frozen=True)
class Rule:
    """One classification rule in :data:`RULES`."""

    verdict: RuleVerdict
    reason: str
    match: Callable[[Square], bool]
    bug_id: str = ""
    code: str = ""
    check: str = ""
    save_format: str = ""


def _disallowed_by_recipes(square: Square) -> bool:
    """True when :data:`recipes.ALLOWED_PLACES` does not place *square.content* in *square.place*."""
    if square.content == NO_CONTENT:
        return False
    # A list item is a body paragraph to Writer's edit tools, even though recipes.ALLOWED_PLACES
    # excludes list_item as a block-builder container.
    place = "body" if square.place == "list_item" else square.place
    kinds = _CONTENT_RECIPE_KINDS[square.content]
    return not any(place in ALLOWED_PLACES[kind] for kind in kinds)


# Single rule table, evaluated top-to-bottom (first match wins).
# Heading squares in header, first_page_header, footer, and footnote passed when tried and are
# left not_possible here until recipes.ALLOWED_PLACES["heading"] is widened.
# No rule is needed for .docx footnotes gaining a leading space/tab because
# tests/edit_checks/writer.py (_note_key) already normalizes it in save comparisons.
RULES: tuple[Rule, ...] = (
    # Evaluated before ALLOWED_PLACES so nested_table_cell and footnote still run and verify that
    # apply_content refuses HTML table writes with TABLE_INSERT_FAILED and leaves the doc intact.
    Rule(
        verdict="refused_by_design",
        code="TABLE_INSERT_FAILED",
        reason=(
            "apply_content refuses HTML table writes into table cells, nested cells, and footnotes "
            "(sits before ALLOWED_PLACES so nested_table_cell and footnote refusals are tested)"
        ),
        match=lambda sq: (
            sq.place in ("table_cell", "nested_table_cell", "footnote")
            and sq.content == "table"
            and sq.action == "replace"
        ),
    ),
    Rule(
        verdict="not_possible",
        reason="recipes.ALLOWED_PLACES does not place this content here",
        match=_disallowed_by_recipes,
    ),
    Rule(
        verdict="not_possible",
        reason="page_insert_break inserts before or after a paragraph, not replacing text",
        match=lambda sq: sq.content == "page_break" and sq.action == "replace",
    ),
    Rule(
        verdict="not_possible",
        reason="page_insert_break refuses a break after the last paragraph, which an empty_doc target is",
        match=lambda sq: (
            sq.content == "page_break"
            and sq.action == "after"
            and sq.surroundings == "empty_doc"
            and sq.place in ("body", "list_item")
        ),
    ),
    Rule(
        verdict="not_possible",
        reason="footnote_insert attaches a footnote anchor beside text, not replacing it",
        match=lambda sq: sq.content == "footnote" and sq.action == "replace",
    ),
    Rule(
        verdict="refused_by_design",
        code="INVALID_PARAM",
        reason="apply_content refuses position='before'/'after' inside table cells (INVALID_PARAM: not supported yet)",
        match=lambda sq: (
            sq.place in ("table_cell", "nested_table_cell")
            and sq.action in ("before", "after")
            and sq.content != "footnote"
        ),
    ),
    Rule(
        verdict="known_bug",
        bug_id="LO-DOCX-FRAME",
        check="save",
        save_format=".docx",
        reason="After saving as .docx, LibreOffice reloads text frames as drawing shapes so frames cannot be found again",
        match=lambda sq: sq.place == "text_frame",
    ),
)


def classify_square(square: Square) -> Rule | None:
    """Return the first matching :class:`Rule` for *square*, or ``None`` when it is expected to pass."""
    for rule in RULES:
        if rule.match(square):
            return rule
    return None


def is_not_possible(square: Square) -> bool:
    """True when *square* matches a ``not_possible`` rule and must never be planned or executed."""
    rule = classify_square(square)
    return rule is not None and rule.verdict == "not_possible"


def _failure_matches_known_bug(fail: Mapping[str, Any], rule: Rule) -> bool:
    if rule.check and str(fail.get("check", "")) != rule.check:
        return False
    if rule.save_format:
        prefix = f"[{rule.save_format}]"
        lines = [line for line in str(fail.get("details", "")).splitlines() if line]
        if not lines or not all(line.startswith(prefix) for line in lines):
            return False
    return True


def verdict_for_square(
    square: Square,
    failures: list[dict[str, Any]],
) -> tuple[ReportVerdict, list[dict[str, Any]], str, str]:
    """Combine *square*'s rule with observed *failures* into ``(verdict, final_failures, bug_id, reason)``."""
    rule = classify_square(square)
    if rule is None:
        return ("passed" if not failures else "failed"), failures, "", ""
    if rule.verdict == "not_possible":
        return "not_possible", [], "", rule.reason
    if rule.verdict == "refused_by_design":
        return ("refused_by_design" if not failures else "failed"), failures, "", rule.reason
    # known_bug: expected to fail only on the rule's check/format; passing reports XPASS so the
    # rule can be removed, and any other failure (such as landed or .odt save) reports failed.
    if not failures:
        xpass_fail = [
            {
                "check": "xpass",
                "action": square.id,
                "details": f"XPASS: known bug {rule.bug_id} passed; remove rule ({rule.reason})",
            }
        ]
        return "failed", xpass_fail, rule.bug_id, rule.reason
    if all(_failure_matches_known_bug(f, rule) for f in failures):
        return "known_bug", failures, rule.bug_id, rule.reason
    return "failed", failures, rule.bug_id, rule.reason


# --- Greedy combinatorial planner -------------------------------------------

_PLAN_SAMPLE_SIZE = 128


def _square_groups(square: Square, combos: Sequence[tuple[int, ...]]) -> tuple[tuple[tuple[int, ...], tuple[str, ...]], ...]:
    sides = (square.place, square.content, square.action, square.surroundings)
    return tuple((combo, tuple(sides[i] for i in combo)) for combo in combos)


def plan(squares: Sequence[Square], strength: int, seed: int = 0) -> list[Square]:
    """Return an ordered subset of possible *squares* covering every *strength*-tuple of side values.

    - ``strength=2`` covers every possible pair of values across two sides.
    - ``strength=3`` covers every possible triple of values across three sides.
    - ``strength=4`` returns every possible square in *squares*.

    Squares classified as ``not_possible`` are never returned. The same *seed* always yields the
    exact same plan.
    """
    if strength not in (2, 3, 4):
        raise ValueError(f"strength must be 2, 3, or 4, got {strength!r}")
    eligible = [sq for sq in squares if not is_not_possible(sq)]
    if not eligible or strength == 4:
        return list(eligible)

    rng = random.Random(seed)
    combos = tuple(itertools.combinations(range(4), strength))
    sq_groups = [_square_groups(sq, combos) for sq in eligible]
    uncovered: set[tuple[tuple[int, ...], tuple[str, ...]]] = {g for groups in sq_groups for g in groups}

    # Inverted index used only when a random sample happens to miss the last few rare groups.
    by_group: dict[tuple[tuple[int, ...], tuple[str, ...]], list[int]] = {}
    for idx, groups in enumerate(sq_groups):
        for g in groups:
            by_group.setdefault(g, []).append(idx)

    remaining: list[int] = list(range(len(eligible)))
    chosen: list[Square] = []
    chosen_set: set[int] = set()

    while uncovered:
        candidates = remaining if len(remaining) <= _PLAN_SAMPLE_SIZE else rng.sample(remaining, _PLAN_SAMPLE_SIZE)
        best_idx = -1
        best_gain = 0
        for idx in candidates:
            gain = sum(1 for g in sq_groups[idx] if g in uncovered)
            if gain > best_gain:
                best_gain = gain
                best_idx = idx
        if best_idx < 0:
            # No sampled square covered an uncovered group; pick the smallest in sort order so the
            # plan is identical across processes regardless of PYTHONHASHSEED.
            target_group = min(uncovered)
            fallback_pool = [idx for idx in by_group[target_group] if idx not in chosen_set]
            rng.shuffle(fallback_pool)
            for idx in fallback_pool:
                gain = sum(1 for g in sq_groups[idx] if g in uncovered)
                if gain > best_gain:
                    best_gain = gain
                    best_idx = idx
        assert best_idx >= 0
        chosen.append(eligible[best_idx])
        chosen_set.add(best_idx)
        uncovered.difference_update(sq_groups[best_idx])
        remaining.remove(best_idx)

    return chosen


# --- Document recipe builder: document_for(square) --------------------------


def target_words_for(place: str) -> tuple[str, str, str]:
    """Return ``(lead, needle, tail)`` words unique to *place*'s target paragraph."""
    tag = _PLACE_TAGS[place]
    return f"Lead{tag}", f"Target{tag}", f"Tail{tag}"


def target_text_for(place: str) -> str:
    """Return the full target paragraph text placed in *place* by :func:`document_for`."""
    lead, needle, tail = target_words_for(place)
    return f"{lead} {needle} {tail}"


def _host_parts_for_place(place: str, target_text: str, *, minimal: bool) -> list[Part]:
    """Return the minimal recipe parts that create *place* containing *target_text*."""
    if place == "body":
        if minimal:
            return [Part("paragraph", "body", {"text": target_text})]
        return [
            Part("paragraph", "body"),
            Part("paragraph", "body", {"text": target_text}),
            Part("paragraph", "body"),
        ]
    if place == "list_item":
        items = [target_text] if minimal else ["ListLeadItem", target_text, "ListTailItem"]
        return [Part("bullet_list", "body", {"items": items})]
    if place == "table_cell":
        table = Part(
            "table",
            "body",
            {
                "rows": 2,
                "cols": 2,
                "cells": {"A1": target_text, "B1": "CellBetaOne", "A2": "CellAlphaTwo", "B2": "CellBetaTwo"},
            },
        )
        return [table] if minimal else [Part("paragraph", "body"), table, Part("paragraph", "body")]
    if place == "nested_table_cell":
        outer = Part("table", "body", {"rows": 2, "cols": 2})
        inner = Part(
            "nested_table",
            "table_cell",
            {
                "rows": 2,
                "cols": 2,
                "cells": {"A1": target_text, "B1": "NestBetaOne", "A2": "NestAlphaTwo", "B2": "NestBetaTwo"},
            },
        )
        return [outer, inner] if minimal else [Part("paragraph", "body"), outer, inner, Part("paragraph", "body")]
    if place == "header":
        body = Part("paragraph", "body", {"empty": True}) if minimal else Part("paragraph", "body")
        return [body, Part("paragraph", "header", {"text": target_text})]
    if place == "first_page_header":
        # A first-page header needs a second page so both HeaderTextFirst and HeaderText stay live.
        p1 = Part("paragraph", "body", {"empty": True}) if minimal else Part("paragraph", "body")
        return [
            p1,
            Part("page_break", "body"),
            Part("paragraph", "first_page_header", {"text": target_text}),
            Part("paragraph", "header", {"text": "SecondPageHeaderBanner"}),
        ]
    if place == "footer":
        body = Part("paragraph", "body", {"empty": True}) if minimal else Part("paragraph", "body")
        return [body, Part("paragraph", "footer", {"text": target_text})]
    if place == "footnote":
        # recipes._host_para_for requires one non-empty host paragraph, so minimal keeps just that host.
        host = [Part("paragraph", "body"), Part("footnote", "body", {"text": target_text})]
        return host if minimal else [*host, Part("paragraph", "body")]
    if place == "text_frame":
        host = [Part("paragraph", "body"), Part("frame", "body", {"text": target_text})]
        return host if minimal else [*host, Part("paragraph", "body")]
    if place == "section":
        sec = Part("section", "body", {"columns": 2, "text": target_text})
        return [sec] if minimal else [Part("paragraph", "body"), sec, Part("paragraph", "body")]
    raise ValueError(f"unsupported place {place!r}")


def document_for(square: Square) -> Recipe:
    """Turn *square*'s ``(place, surroundings)`` into a deterministic :class:`Recipe`."""
    place = square.place
    surroundings = square.surroundings
    target_text = target_text_for(place)
    name = f"map_{place}_{surroundings}"

    if surroundings == "empty_doc":
        return Recipe(name, tuple(_host_parts_for_place(place, target_text, minimal=True)))

    if surroundings == "plain":
        return Recipe(name, tuple(_host_parts_for_place(place, target_text, minimal=False)))

    if surroundings == "table_next":
        if place == "body":
            parts = [
                Part("table", "body", {"rows": 2, "cols": 2}),
                Part("paragraph", "body", {"text": target_text}),
                Part("table", "body", {"rows": 2, "cols": 2}),
            ]
        elif place in ("table_cell", "nested_table_cell"):
            parts = [
                Part("table", "body", {"rows": 2, "cols": 2}),
                *_host_parts_for_place(place, target_text, minimal=True),
                Part("paragraph", "body"),
            ]
        elif place in ALLOWED_PLACES["table"]:
            parts = [*_host_parts_for_place(place, target_text, minimal=False), Part("table", place, {"rows": 2, "cols": 2})]
        else:
            parts = [Part("table", "body", {"rows": 2, "cols": 2}), *_host_parts_for_place(place, target_text, minimal=False)]
        return Recipe(name, tuple(parts))

    if surroundings == "table_elsewhere":
        parts = [
            *_host_parts_for_place(place, target_text, minimal=False),
            Part("paragraph", "body"),
            Part("table", "body", {"rows": 2, "cols": 2}),
        ]
        return Recipe(name, tuple(parts))

    if surroundings == "formatted_next":
        if place == "body":
            parts = [
                Part("formatted_paragraph", "body"),
                Part("paragraph", "body", {"text": target_text}),
                Part("formatted_paragraph", "body"),
            ]
        elif place in ALLOWED_PLACES["formatted_paragraph"]:
            parts = [*_host_parts_for_place(place, target_text, minimal=False), Part("formatted_paragraph", place)]
        else:
            parts = [
                Part("formatted_paragraph", "body"),
                *_host_parts_for_place(place, target_text, minimal=False),
                Part("formatted_paragraph", "body"),
            ]
        return Recipe(name, tuple(parts))

    if surroundings == "list_around":
        if place == "body":
            parts = [
                Part("bullet_list", "body", {"items": 2}),
                Part("paragraph", "body", {"text": target_text}),
                Part("bullet_list", "body", {"items": 2}),
            ]
        elif place == "list_item":
            parts = [Part("bullet_list", "body", {"items": ["AroundLeadItem", target_text, "AroundTailItem"]})]
        elif place in ALLOWED_PLACES["bullet_list"]:
            parts = [*_host_parts_for_place(place, target_text, minimal=False), Part("bullet_list", place, {"items": 2})]
        else:
            parts = [
                Part("bullet_list", "body", {"items": 2}),
                *_host_parts_for_place(place, target_text, minimal=False),
                Part("bullet_list", "body", {"items": 2}),
            ]
        return Recipe(name, tuple(parts))

    if surroundings == "sections":
        if place == "section":
            parts = [
                Part("section", "body", {"columns": 2}),
                Part("section", "body", {"columns": 2, "text": target_text}),
                Part("paragraph", "body"),
            ]
        else:
            parts = [
                Part("section", "body", {"columns": 2}),
                *_host_parts_for_place(place, target_text, minimal=False),
                Part("section", "body", {"columns": 2}),
            ]
        return Recipe(name, tuple(parts))

    if surroundings == "watermark":
        parts = [*_host_parts_for_place(place, target_text, minimal=False), Part("watermark", "header")]
        return Recipe(name, tuple(parts))

    raise ValueError(f"unsupported surroundings {surroundings!r}")


# --- Edit action builder: edit_for(square) ----------------------------------


def _place_elements(snap: WriterSnap, place: str, *, body_for_list: bool = False) -> list[dict[str, Any]]:
    by_place, _objs, _idx = partition_snapshot(snap)
    key = "body" if body_for_list and place == "list_item" else place
    return by_place[key]


def _place_paras(snap: WriterSnap, place: str, *, body_for_list: bool = False) -> list[dict[str, Any]]:
    return [el for el in _place_elements(snap, place, body_for_list=body_for_list) if "cells" not in el]


def _place_texts(snap: WriterSnap, place: str, *, body_for_list: bool = False) -> list[str]:
    return [p["text"] for p in _place_paras(snap, place, body_for_list=body_for_list)]


def _blocks_on_side(
    elements: Sequence[dict[str, Any]],
    is_new: Callable[[dict[str, Any]], bool],
    needle: str,
    action: str,
) -> bool:
    """Verify new block(s) landed immediately on *action*'s side of the paragraph holding *needle*."""
    target_idxs = [i for i, el in enumerate(elements) if "cells" not in el and needle in el["text"]]
    new_idxs = [i for i, el in enumerate(elements) if is_new(el)]
    if not target_idxs or not new_idxs:
        return False
    if action == "before":
        return max(new_idxs) == min(target_idxs) - 1
    if action == "after":
        return min(new_idxs) == max(target_idxs) + 1
    return True


def _two_blocks_landed(
    elements: Sequence[dict[str, Any]],
    first: str,
    second: str,
    needle: str,
    action: str,
) -> bool:
    """Verify *first* and *second* landed once each, adjacent and in that order, on *action*'s side of *needle*."""
    first_idxs = [i for i, el in enumerate(elements) if "cells" not in el and first in el["text"]]
    second_idxs = [i for i, el in enumerate(elements) if "cells" not in el and second in el["text"]]
    if len(first_idxs) != 1 or len(second_idxs) != 1 or second_idxs[0] != first_idxs[0] + 1:
        return False
    # A replace removes the target paragraph, so there is no side of it to check.
    if action == "replace":
        return True
    return _blocks_on_side(
        elements,
        lambda el: "cells" not in el and (first in el["text"] or second in el["text"]),
        needle,
        action,
    )


def _run_on_side(
    paras: Sequence[dict[str, Any]],
    is_new_run: Callable[[tuple[Any, ...]], bool],
    needle: str,
    action: str,
) -> bool:
    """Verify inline content landed on *action*'s side of *needle* inside the target paragraph's runs."""
    for para in paras:
        if needle not in para["text"]:
            continue
        runs = para.get("runs", ())
        target_idxs = [i for i, run in enumerate(runs) if run[0] == "text" and needle in run[2]]
        new_idxs = [i for i, run in enumerate(runs) if is_new_run(run)]
        if not target_idxs or not new_idxs:
            continue
        if action == "before" and max(new_idxs) < min(target_idxs):
            return True
        if action == "after" and min(new_idxs) > max(target_idxs):
            return True
    return False


def _para_has_bold_and_italic(para: Mapping[str, Any], bold_word: str, italic_word: str) -> bool:
    has_bold = False
    has_italic = False
    for run in para.get("runs", ()):
        if run[0] != "text":
            continue
        look = dict(run[1])
        if bold_word in run[2] and float(look.get("CharWeight", 100.0)) >= 150.0:
            has_bold = True
        if italic_word in run[2] and str(look.get("CharPosture", "NONE")) != "NONE":
            has_italic = True
    return has_bold and has_italic


def _place_has_bold_and_italic(snap: WriterSnap, place: str, bold_word: str, italic_word: str) -> bool:
    return any(_para_has_bold_and_italic(para, bold_word, italic_word) for para in _place_paras(snap, place))


def _place_has_link(snap: WriterSnap, place: str, label: str, url: str) -> bool:
    want_url = url.rstrip("/")
    for para in _place_paras(snap, place):
        buf: list[str] = []
        for run in para.get("runs", ()):
            if run[0] == "text" and str(dict(run[1]).get("HyperLinkURL", "")).rstrip("/") == want_url:
                buf.append(run[2])
            else:
                if label in "".join(buf):
                    return True
                buf.clear()
        if label in "".join(buf):
            return True
    return False


def _place_page_number_count(snap: WriterSnap, place: str) -> int:
    total = 0
    for para in _place_paras(snap, place):
        total += sum(1 for run in para.get("runs", ()) if run[0] == "TextField" and "PageNumber" in str(run[1]))
    return total


def _is_graphic_run(run: tuple[Any, ...]) -> bool:
    return run[0] == "object" and len(run) > 1 and run[1] == "graphic"


def _place_picture_count(snap: WriterSnap, place: str) -> int:
    if place in ("header", "first_page_header", "footer"):
        _by_place, objs_by_place, _idx = partition_snapshot(snap)
        return sum(1 for obj_kind, _obj in objs_by_place[place] if obj_kind == "graphic")
    total = 0
    for para in _place_paras(snap, place):
        total += sum(1 for anc in para.get("anchored", ()) if anc[0] == "graphic")
        total += sum(1 for run in para.get("runs", ()) if _is_graphic_run(run))
    return total


def _allowed_for(square: Square, *, body_replaced: int = 0, body_added: int = 0, extra_parts: frozenset[str] = frozenset()) -> Allowed:
    place = square.place
    if place in ("header", "first_page_header"):
        return Allowed(parts=frozenset({"header"}) | extra_parts)
    if place == "footer":
        return Allowed(parts=frozenset({"footer"}) | extra_parts)
    if place == "footnote":
        # The body paragraph hosting the footnote anchor embeds ('Footnote', note_text) in its runs.
        return Allowed(replaced=1, parts=frozenset({"notes"}) | extra_parts)
    if place == "text_frame":
        # The body paragraph hosting the frame embeds its text in anchored[i][4].
        return Allowed(replaced=1, parts=frozenset({"frames"}) | extra_parts)
    if place in ("table_cell", "nested_table_cell"):
        # Editing inside a table cell modifies its enclosing body table block.
        return Allowed(replaced=1, parts=extra_parts)
    return Allowed(replaced=body_replaced, added=body_added, parts=extra_parts)


def edit_for(square: Square) -> Action[WriterSnap, Allowed]:
    """Return the :class:`Action` that executes *square* and checks it landed in *square.place*."""
    rule = classify_square(square)
    if rule is not None and rule.verdict == "not_possible":
        raise ValueError(f"square {square.id!r} is not possible: {rule.reason}")
    expect_refused = rule is not None and rule.verdict == "refused_by_design"
    expect_code = rule.code if expect_refused and rule is not None else ""

    place = square.place
    content = square.content
    action = square.action
    lead, needle, _tail = target_words_for(place)
    target_text = target_text_for(place)

    def _make_action(
        tool: str,
        raw_make: Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed]],
    ) -> Action[WriterSnap, Allowed]:
        """Single owner for refusal wrapping and replace-removes-target checking across all edit branches."""

        def wrapped_make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed]:
            call = raw_make(view, rng)
            if expect_refused:
                return Call(
                    args=call.args,
                    allowed=NO_CHANGE,
                    landed=lambda _b, _a: False,
                    expect_refused=True,
                    expect_code=expect_code,
                )
            if action == "replace":
                base_landed = call.landed

                def landed_replaced(before: WriterSnap, after: WriterSnap) -> bool:
                    if any(needle in t for t in _place_texts(after, place, body_for_list=True)):
                        return False
                    return base_landed(before, after)

                return Call(
                    args=call.args,
                    allowed=call.allowed,
                    landed=landed_replaced,
                    expect_refused=call.expect_refused,
                    expect_code=call.expect_code,
                    expect_undo=call.expect_undo,
                    skip_save_formats=call.skip_save_formats,
                )
            return call

        return Action(square.id, tool, "map", wrapped_make)

    # 1. Restyle (apply_style, matching writer_actions.py)
    if action == "restyle":
        target_style = "Quotations"

        def make_restyle(_view: WriterSnap, _rng: random.Random) -> Call[WriterSnap, Allowed]:
            args = {"target": "search", "old_content": needle, "style": target_style}

            def landed(_before: WriterSnap, after: WriterSnap) -> bool:
                return any(
                    needle in p["text"] and p.get("ParaStyleName") == target_style
                    for p in _place_paras(after, place)
                )

            return Call(args=args, allowed=_allowed_for(square, body_replaced=1), landed=landed)

        return _make_action("apply_style", make_restyle)

    # 2. Delete (apply_content with empty replacement)
    if action == "delete":

        def make_delete(_view: WriterSnap, _rng: random.Random) -> Call[WriterSnap, Allowed]:
            args = {"target": "search", "old_content": needle, "content": "", "position": "replace"}

            def landed(before: WriterSnap, after: WriterSnap) -> bool:
                had = any(needle in t for t in _place_texts(before, place))
                gone = not any(needle in t for t in _place_texts(after, place))
                kept_lead = any(lead in t for t in _place_texts(after, place))
                return had and gone and kept_lead

            return Call(args=args, allowed=_allowed_for(square, body_replaced=1), landed=landed)

        return _make_action("apply_content", make_delete)

    # 3. Footnote (footnote_insert, matching writer_actions.py)
    if content == "footnote":

        def make_footnote(_view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed]:
            note_text = f"Map footnote {rng.randrange(1000, 9999)}."
            anchor_word = lead if action == "before" else needle
            args = {"note": "footnote", "text": note_text, "insert_after": anchor_word}

            def landed(before: WriterSnap, after: WriterSnap) -> bool:
                if len(after["parts"]["notes"]) != len(before["parts"]["notes"]) + 1:
                    return False
                has_note = any(
                    kind == "Footnotes" and len(els) == 1 and "cells" not in els[0] and els[0]["text"] == note_text
                    for kind, _lbl, els in after["parts"]["notes"]
                )
                has_anchor = any(f"{anchor_word}\x00fn\x00" in t for t in _place_texts(after, place))
                return has_note and has_anchor

            return Call(
                args=args,
                allowed=_allowed_for(square, body_replaced=1, extra_parts=frozenset({"notes"})),
                landed=landed,
            )

        return _make_action("footnote_insert", make_footnote)

    # 4. Page break (page_insert_break, matching writer_actions.py)
    if content == "page_break":

        def make_page_break(_view: WriterSnap, _rng: random.Random) -> Call[WriterSnap, Allowed]:
            key = "before_text" if action == "before" else "after_text"
            args = {key: needle}

            def landed(before: WriterSnap, after: WriterSnap) -> bool:
                before_breaks = sum(
                    1 for p in _place_paras(before, place, body_for_list=True) if p.get("BreakType") == "PAGE_BEFORE"
                )
                after_els = _place_elements(after, place, body_for_list=True)
                after_breaks = sum(1 for el in after_els if "cells" not in el and el.get("BreakType") == "PAGE_BEFORE")
                if after_breaks != before_breaks + 1:
                    return False
                target_idxs = [i for i, el in enumerate(after_els) if "cells" not in el and needle in el["text"]]
                if not target_idxs:
                    return False
                t_idx = target_idxs[0]
                if action == "before":
                    return after_els[t_idx].get("BreakType") == "PAGE_BEFORE"
                return (
                    after_els[t_idx].get("BreakType") != "PAGE_BEFORE"
                    and t_idx + 1 < len(after_els)
                    and after_els[t_idx + 1].get("BreakType") == "PAGE_BEFORE"
                )

            return Call(
                args=args,
                allowed=_allowed_for(square, body_replaced=1, body_added=1 if action == "after" else 0),
                landed=landed,
            )

        return _make_action("page_insert_break", make_page_break)

    # 5. Page number field (field_insert for replace; apply_content titled span for before/after)
    if content == "page_number":
        if action == "replace":

            def make_field_replace(_view: WriterSnap, _rng: random.Random) -> Call[WriterSnap, Allowed]:
                args = {"field": "PageNumber", "target": "search", "old_content": needle}

                def landed(before: WriterSnap, after: WriterSnap) -> bool:
                    return _place_page_number_count(after, place) == _place_page_number_count(before, place) + 1

                return Call(args=args, allowed=_allowed_for(square, body_replaced=1), landed=landed)

            return _make_action("field_insert", make_field_replace)

        def make_field_insert(_view: WriterSnap, _rng: random.Random) -> Call[WriterSnap, Allowed]:
            args = {
                "target": "search",
                "old_content": needle,
                "content": '<span title="page-number"/>',
                "position": action,
            }

            def landed(before: WriterSnap, after: WriterSnap) -> bool:
                if _place_page_number_count(after, place) != _place_page_number_count(before, place) + 1:
                    return False
                return _run_on_side(
                    _place_paras(after, place),
                    lambda run: run[0] == "TextField" and "PageNumber" in str(run[1]),
                    needle,
                    action,
                )

            return Call(args=args, allowed=_allowed_for(square, body_replaced=1), landed=landed)

        return _make_action("apply_content", make_field_insert)

    # 6. All remaining content types via apply_content(target="search")
    def make_apply_content(_view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed]:
        tag = rng.randrange(1000, 9999)
        if content == "paragraph":
            tok = f"PlainText{tag}"
            html = tok if action == "replace" else f"<p>{tok}</p>"
            args = {"target": "search", "old_content": needle, "content": html, "position": action}

            def landed_plain(_b: WriterSnap, a: WriterSnap) -> bool:
                if action == "replace":
                    return any(tok in t for t in _place_texts(a, place))
                return _blocks_on_side(
                    _place_elements(a, place, body_for_list=True),
                    lambda el: "cells" not in el and tok in el["text"],
                    needle,
                    action,
                )

            return Call(
                args=args,
                allowed=_allowed_for(
                    square,
                    body_replaced=1 if action == "replace" else 0,
                    body_added=0 if action == "replace" else 1,
                ),
                landed=landed_plain,
            )

        if content == "formatted_paragraph":
            b_tok = f"BoldWord{tag}"
            i_tok = f"ItalWord{tag}"
            inner = f"<b>{b_tok}</b> <i>{i_tok}</i>"
            html = inner if action == "replace" else f"<p>{inner}</p>"
            args = {"target": "search", "old_content": needle, "content": html, "position": action}

            def landed_fmt(_b: WriterSnap, a: WriterSnap) -> bool:
                if action == "replace":
                    return _place_has_bold_and_italic(a, place, b_tok, i_tok)
                return _blocks_on_side(
                    _place_elements(a, place, body_for_list=True),
                    lambda el: "cells" not in el and _para_has_bold_and_italic(el, b_tok, i_tok),
                    needle,
                    action,
                )

            return Call(
                args=args,
                allowed=_allowed_for(
                    square,
                    body_replaced=1 if action == "replace" else 0,
                    body_added=0 if action == "replace" else 1,
                ),
                landed=landed_fmt,
            )

        if content == "two_paragraphs":
            p1, p2 = f"FirstPara{tag}", f"SecondPara{tag}"
            old = target_text if action == "replace" else needle
            args = {"target": "search", "old_content": old, "content": f"<p>{p1}</p><p>{p2}</p>", "position": action}

            def landed_two(_b: WriterSnap, a: WriterSnap) -> bool:
                return _two_blocks_landed(_place_elements(a, place, body_for_list=True), p1, p2, needle, action)

            return Call(
                args=args,
                allowed=_allowed_for(
                    square,
                    body_replaced=1 if action == "replace" else 0,
                    body_added=1 if action == "replace" else 2,
                ),
                landed=landed_two,
            )

        if content in ("bullet_list", "numbered_list", "nested_list"):
            i1, i2 = f"ItemOne{tag}", f"ItemTwo{tag}"
            if content == "bullet_list":
                html = f"<ul><li>{i1}</li><li>{i2}</li></ul>"
            elif content == "numbered_list":
                html = f"<ol><li>{i1}</li><li>{i2}</li></ol>"
            else:
                html = f"<ol><li>{i1}<ol><li>{i2}</li></ol></li></ol>"
            old = target_text if action == "replace" else needle
            args = {"target": "search", "old_content": old, "content": html, "position": action}

            def landed_list(_b: WriterSnap, a: WriterSnap) -> bool:
                els = _place_elements(a, place, body_for_list=True)
                paras = [el for el in els if "cells" not in el]
                hit1 = [p for p in paras if i1 in p["text"] and (p.get("NumberingStyleName") or p.get("ListLabelString"))]
                hit2 = [p for p in paras if i2 in p["text"] and (p.get("NumberingStyleName") or p.get("ListLabelString"))]
                if not (hit1 and hit2):
                    return False
                # A numbered item's label holds a digit or letter; a bullet label holds neither
                # (LibreOffice reports an empty one for these bullets).
                numbered = content != "bullet_list"
                for hit in (hit1[0], hit2[0]):
                    if any(ch.isalnum() for ch in hit.get("ListLabelString", "")) != numbered:
                        return False
                lvl1 = hit1[0].get("NumberingLevel")
                lvl2 = hit2[0].get("NumberingLevel")
                if content == "nested_list":
                    if not (isinstance(lvl1, int) and isinstance(lvl2, int) and lvl2 > lvl1):
                        return False
                elif lvl1 != lvl2:
                    return False
                return _two_blocks_landed(els, i1, i2, needle, action)

            return Call(
                args=args,
                allowed=_allowed_for(
                    square,
                    body_replaced=1 if action == "replace" else 0,
                    body_added=1 if action == "replace" else 2,
                ),
                landed=landed_list,
            )

        if content == "table":
            c1, c2, c3, c4 = f"CellA{tag}", f"CellB{tag}", f"CellC{tag}", f"CellD{tag}"
            html = f"<table><tr><td>{c1}</td><td>{c2}</td></tr><tr><td>{c3}</td><td>{c4}</td></tr></table>"
            old = target_text if action == "replace" else needle
            args = {"target": "search", "old_content": old, "content": html, "position": action}

            def _matches_table(el: dict[str, Any]) -> bool:
                return "cells" in el and table_all_texts(el) == [c1, c2, c3, c4]

            def gets_tail(b: WriterSnap) -> bool:
                """A table added as the last block, or before a page break, gets an empty paragraph behind it."""
                host = next((i for i, el in enumerate(b["body"]) if "cells" not in el and needle in el["text"]), None)
                return host is not None and (
                    host + 1 == len(b["body"]) or b["body"][host + 1].get("BreakType") == "PAGE_BEFORE"
                )

            # TablesKeptApart (plugin/writer/table_nesting.py:46) inserts an empty separator
            # paragraph when a new table would touch an adjacent table; body and section are the
            # two places where table_next puts a table beside the target and the body count is checked.
            separated = square.surroundings == "table_next" and place in ("body", "section")

            def landed_table(b: WriterSnap, a: WriterSnap) -> bool:
                if action == "after" and not separated and len(a["body"]) == len(b["body"]) + 2:
                    tail = next((a["body"][i + 1 : i + 2] for i, el in enumerate(a["body"]) if _matches_table(el)), [])
                    if not gets_tail(b) or not tail or "cells" in tail[0] or tail[0]["text"] != "":
                        return False
                els = _place_elements(a, place, body_for_list=True)
                if action == "replace":
                    return any(_matches_table(el) for el in els)
                return _blocks_on_side(els, _matches_table, needle, action)

            return Call(
                args=args,
                allowed=_allowed_for(
                    square,
                    body_replaced=1 if action == "replace" else 0,
                    # An upper bound: ``landed_table`` checks when the second paragraph may be there.
                    body_added=2 if separated or action == "after" else 1,
                ),
                landed=landed_table,
            )

        if content == "heading":
            h_tok = f"MapHeading{tag}"
            old = target_text if action == "replace" else needle
            args = {"target": "search", "old_content": old, "content": f"<h2>{h_tok}</h2>", "position": action}

            def _matches_heading(el: dict[str, Any]) -> bool:
                return "cells" not in el and h_tok in el["text"] and el.get("ParaStyleName") == "Heading 2"

            def landed_heading(_b: WriterSnap, a: WriterSnap) -> bool:
                els = _place_elements(a, place, body_for_list=True)
                if action == "replace":
                    return any(_matches_heading(el) for el in els)
                return _blocks_on_side(els, _matches_heading, needle, action)

            return Call(
                args=args,
                allowed=_allowed_for(
                    square,
                    body_replaced=1 if action == "replace" else 0,
                    body_added=0 if action == "replace" else 1,
                ),
                landed=landed_heading,
            )

        if content == "picture":
            logo_uri = Path(logo_32_path()).resolve().as_uri()
            args = {
                "target": "search",
                "old_content": needle,
                "content": f'<img src="{logo_uri}" width="32" height="32">',
                "position": action,
            }

            def landed_pic(b: WriterSnap, a: WriterSnap) -> bool:
                if _place_picture_count(a, place) != _place_picture_count(b, place) + 1:
                    return False
                if action == "replace":
                    return True
                return _run_on_side(_place_paras(a, place), _is_graphic_run, needle, action)

            extra = (
                frozenset()
                if place in ("header", "first_page_header", "footer")
                else frozenset({"graphics", "shapes"})
            )
            return Call(args=args, allowed=_allowed_for(square, body_replaced=1, extra_parts=extra), landed=landed_pic)

        if content == "link":
            lbl = f"MapLink{tag}"
            url = f"https://example.invalid/map/{tag}"
            want_url = url.rstrip("/")
            args = {
                "target": "search",
                "old_content": needle,
                "content": f'<a href="{url}">{lbl}</a>',
                "position": action,
            }

            def landed_link(_b: WriterSnap, a: WriterSnap) -> bool:
                if not _place_has_link(a, place, lbl, url):
                    return False
                if action == "replace":
                    return True
                return _run_on_side(
                    _place_paras(a, place),
                    lambda run: (
                        run[0] == "text"
                        and lbl in run[2]
                        and str(dict(run[1]).get("HyperLinkURL", "")).rstrip("/") == want_url
                    ),
                    needle,
                    action,
                )

            return Call(args=args, allowed=_allowed_for(square, body_replaced=1), landed=landed_link)

        raise ValueError(f"unsupported content {content!r}")

    return _make_action("apply_content", make_apply_content)


# --- JSONL records, multi-night merging, and --map-report formatting --------


@dataclass(frozen=True)
class SquareRecord:
    """Result of running one combination-map square."""

    square: str
    verdict: ReportVerdict
    failures: list[dict[str, Any]]
    seconds: float
    seed: int = 0
    lo_version: tuple[int, ...] = ()
    not_run: bool = False
    fresh_rerun: str = ""
    bug_id: str = ""
    reason: str = ""
    timestamp: float | None = None

    def to_json_line(self) -> str:
        payload: dict[str, Any] = {
            "square": self.square,
            "verdict": self.verdict,
            "failures": list(self.failures),
            "seconds": round(self.seconds, 3),
            "seed": self.seed,
        }
        if self.lo_version:
            payload["lo_version"] = list(self.lo_version)
        if self.not_run:
            payload["not_run"] = True
        if self.fresh_rerun:
            payload["fresh_rerun"] = self.fresh_rerun
        if self.bug_id:
            payload["bug_id"] = self.bug_id
        if self.reason:
            payload["reason"] = self.reason
        if self.timestamp is not None:
            payload["timestamp"] = self.timestamp
        return json.dumps(payload, ensure_ascii=False)

    @classmethod
    def from_json_line(cls, line: str) -> SquareRecord:
        raw = json.loads(line)
        verdict = str(raw["verdict"])
        if verdict not in _VERDICT_SEVERITY:
            raise ValueError(f"unknown square verdict {verdict!r}")
        raw_ts = raw.get("timestamp")
        return cls(
            square=str(raw["square"]),
            verdict=cast("ReportVerdict", verdict),
            failures=[
                {
                    "check": str(f["check"]),
                    "action": str(f["action"]),
                    "details": str(f["details"]),
                    **({"chain": True} if f.get("chain") else {}),
                }
                for f in raw.get("failures", [])
            ],
            seconds=float(raw.get("seconds", 0.0)),
            seed=int(raw.get("seed", 0)),
            lo_version=tuple(int(x) for x in raw.get("lo_version", ())),
            not_run=bool(raw.get("not_run", False)),
            fresh_rerun=str(raw.get("fresh_rerun", "")),
            bug_id=str(raw.get("bug_id", "")),
            reason=str(raw.get("reason", "")),
            timestamp=float(raw_ts) if raw_ts is not None else None,
        )


def replay_square_command(square_id: str, seed: int = 0) -> str:
    """Format the CLI command that replays one square."""
    cmd = f"python tests/edit_checks/run.py --square {shlex.quote(square_id)}"
    if seed != 0:
        cmd += f" --seed {seed}"
    return cmd


def format_square_record_line(record: SquareRecord) -> str:
    """Format one human-readable status line (plus failure details and replay line when failed)."""
    if record.not_run:
        return f"NOT_RUN  {record.square}"
    if record.verdict == "passed":
        return f"PASS  {record.square} ({record.seconds:.2f}s)"
    if record.verdict == "refused_by_design":
        return f"REFUSED  {record.square} ({record.seconds:.2f}s)"
    if record.verdict == "known_bug":
        tag = f" [{record.bug_id}]" if record.bug_id else ""
        return f"KNOWN_BUG{tag}  {record.square} ({record.seconds:.2f}s)"
    if record.verdict == "not_possible":
        return f"NOT_POSSIBLE  {record.square} ({record.reason})"
    rerun_note = ""
    if record.fresh_rerun == "passed_fresh":
        rerun_note = "; passed on fresh doc (residue from earlier undone edit)"
    elif record.fresh_rerun == "failed_fresh":
        rerun_note = "; still failed on fresh doc"
    lines = [f"FAIL  {record.square} ({record.seconds:.2f}s{rerun_note})"]
    for fail in record.failures:
        details = str(fail["details"])
        head = details.splitlines()[0] if details else ""
        lines.append(f"  [{fail['check']}] {head}")
    lines.append(f"  replay: {replay_square_command(record.square, record.seed)}")
    return "\n".join(lines)


def merge_square_records(batches: Sequence[Sequence[SquareRecord]]) -> dict[str, SquareRecord]:
    """Merge square records across one or more runs so the newest completed result per square wins."""
    merged: dict[str, SquareRecord] = {}
    for batch in batches:
        for rec in batch:
            if rec.not_run:
                continue
            prev = merged.get(rec.square)
            if prev is None:
                merged[rec.square] = rec
            elif prev.timestamp is not None and rec.timestamp is not None:
                if rec.timestamp >= prev.timestamp:
                    merged[rec.square] = rec
            else:
                merged[rec.square] = rec
    return merged


def format_map_report(records: Mapping[str, SquareRecord]) -> str:
    """Format ``--map-report``: verdict counts, a place x content worst-verdict grid, and failures with replay lines."""
    universe = all_squares()
    counts: dict[ReportVerdict, int] = {v: 0 for v in REPORT_VERDICTS}
    grid_cols: tuple[str, ...] = (*CONTENTS, NO_CONTENT)
    cell_worst: dict[tuple[str, str], ReportVerdict] = {}
    failures: list[SquareRecord] = []

    for sq in universe:
        rec = records.get(sq.id)
        if rec is not None and not rec.not_run:
            verdict: ReportVerdict = rec.verdict
            if verdict == "failed":
                failures.append(rec)
        elif is_not_possible(sq):
            verdict = "not_possible"
        else:
            verdict = "not_tried"

        counts[verdict] += 1
        cell_key = (sq.place, sq.content)
        prev = cell_worst.get(cell_key)
        if prev is None or _VERDICT_SEVERITY[verdict] > _VERDICT_SEVERITY[prev]:
            cell_worst[cell_key] = verdict

    lines: list[str] = ["Verdict counts:"]
    for v in REPORT_VERDICTS:
        lines.append(f"  {_VERDICT_LABELS[v]:<18s} {counts[v]}")
    lines.append(f"  {'total':<18s} {len(universe)}")
    lines.append("")

    # Compact place x content grid with short column headers and legend.
    col_headers = {
        "paragraph": "para",
        "formatted_paragraph": "fmt",
        "two_paragraphs": "2para",
        "bullet_list": "bull",
        "numbered_list": "num",
        "nested_list": "nest",
        "table": "tbl",
        "heading": "head",
        "picture": "pic",
        "link": "link",
        "page_number": "pgno",
        "footnote": "fnote",
        "page_break": "pbrk",
        NO_CONTENT: "del/st",
    }
    place_w = max(len(p) for p in PLACES)
    col_w = 6
    lines.append("Grid (place x content; worst verdict per cell: FAIL > BUG > REF > . > OK > --):")
    header_row = f"{'place':<{place_w}}  " + " ".join(f"{col_headers[c]:<{col_w}}" for c in grid_cols)
    lines.append(header_row)
    lines.append("-" * len(header_row))
    for place in PLACES:
        cells = [_VERDICT_CELL_TAG[cell_worst.get((place, col), "not_possible")] for col in grid_cols]
        lines.append(f"{place:<{place_w}}  " + " ".join(f"{cell:<{col_w}}" for cell in cells))

    lines.append("")
    if not failures:
        lines.append("Failures: none")
    else:
        lines.append(f"Failures ({len(failures)}):")
        for rec in failures:
            head = ""
            if rec.failures:
                first = rec.failures[0]
                detail_head = str(first["details"]).splitlines()[0] if first["details"] else ""
                head = f"[{first['check']}] {detail_head}"
            rerun = ""
            if rec.fresh_rerun == "passed_fresh":
                rerun = " (passed on fresh doc: residue from earlier undone edit)"
            elif rec.fresh_rerun == "failed_fresh":
                rerun = " (still failed on fresh doc)"
            lines.append(f"  {rec.square} | {head}{rerun} | {replay_square_command(rec.square, rec.seed)}")

    return "\n".join(lines)
