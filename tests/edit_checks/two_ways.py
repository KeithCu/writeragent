# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer rules that make the same change in two ways and compare the results (``run.py --two-ways``).

No expected output is written by hand. Each :class:`Case` builds two or more documents from the same
start (or, for rule 2, one), runs ``apply_content`` calls on each, and judges the Writer snapshots:

- ``rule1``: two calls that name the same place give the same document.
- ``rule2``: what the HTML asks for is on the words that asked for it, whatever the neighbor looks like.
- ``rule3``: the new blocks in a cell, header, footer, frame, footnote or section match those in the body.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import functools
from typing import Any

from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import CheckName, Failure
from tests.edit_checks.recipes import Part, Recipe, build as build_recipe, partition_snapshot
from tests.edit_checks.writer import writer_differences, writer_snapshot
from tests.edit_checks.writer_actions import WriterSnap
from tests.writer.doc_builders import body_paragraphs, seed_styled_body
from tests.writer.roundtrip import differences as roundtrip_differences

# com.sun.star.style.ParagraphAdjust.CENTER
_CENTER = 3
_BOLD = 150.0

# The three paragraphs that rules 1 and 2 start from.
_NAMES = ("Alpha", "Bravo", "Charlie")

LOOKS: tuple[str, ...] = ("plain", "bold", "Heading 1", "Title", "list item", "centered", "Quotations")

# The places that rule 3 compares with the body, as ``recipes.PLACES`` names them.
RULE3_PLACES: tuple[str, ...] = ("table_cell", "header", "footer", "text_frame", "footnote", "section")


@dataclass(frozen=True)
class Content:
    """HTML blocks to insert, and what they ask for as ``(word, property, value)``."""

    blocks: tuple[str, ...]
    asks: tuple[tuple[str, str, Any], ...]


def _words(*words: str) -> tuple[tuple[str, str, Any], ...]:
    """Asks that only require each word to be there once."""
    return tuple((word, "present", True) for word in words)


CONTENTS: dict[str, Content] = {
    "paragraph": Content(("<p>Delta words</p>",), _words("Delta")),
    "two paragraphs": Content(("<p>Echo words</p>", "<p>Foxtrot words</p>"), _words("Echo", "Foxtrot")),
    "heading with text": Content(
        ("<h2>Golf title</h2>", "<p>Hotel words</p>"),
        (("Golf", "style", "Heading 2"), *_words("Hotel")),
    ),
    "bullet list": Content(
        ("<ul><li>India item</li><li>Juliet item</li></ul>",),
        (("India", "list", "bullet"), ("Juliet", "list", "bullet")),
    ),
    "numbered list": Content(
        ("<ol><li>Kilo item</li><li>Lima item</li></ol>",),
        (("Kilo", "list", "number"), ("Lima", "list", "number")),
    ),
    "table": Content(("<table><tr><td>Mike</td><td>November</td></tr></table>",), _words("Mike", "November")),
    "centered": Content(
        ('<p style="text-align:center">Oscar <b>Papa</b> <i>Quebec</i></p>',),
        (("Oscar", "align", _CENTER), ("Papa", "bold", True), ("Quebec", "italic", True)),
    ),
    "colored": Content(
        ('<p>Romeo <span style="color:#c00000">Sierra</span> <span style="font-size:18pt">Tango</span></p>',),
        (("Romeo", "present", True), ("Sierra", "color", 0xC00000), ("Tango", "size", 18.0)),
    ),
}


@dataclass(frozen=True)
class Variant:
    """One document and the ``apply_content`` calls made on it.

    With *place* the document holds ``Lead``, ``Target`` and ``Tail`` paragraphs there. Without it
    the body is ``Alpha``, ``Bravo`` and ``Charlie``, each with its entry of *looks*.
    """

    calls: tuple[dict[str, Any], ...]
    looks: tuple[str, str, str] = ("plain", "plain", "plain")
    place: str = ""


@dataclass(frozen=True)
class Outcome:
    """The snapshot after a variant's calls, or the error code and message of a refused call."""

    snap: WriterSnap | None = None
    code: str = ""
    message: str = ""


RunVariant = Callable[[Variant], Outcome]


@dataclass(frozen=True)
class Case:
    """One comparison. ``judge`` gets one snapshot-bearing outcome per variant, in order."""

    id: str
    variants: tuple[Variant, ...]
    judge: Callable[[Sequence[Outcome]], list[str]]
    # Error codes with which the last variant may be refused.
    planned_refusals: frozenset[str] = frozenset()


def _search(old: str, position: str, blocks: Sequence[str]) -> dict[str, Any]:
    return {"target": "search", "old_content": old, "position": position, "content": list(blocks)}


def _insert(target: str, blocks: Sequence[str]) -> dict[str, Any]:
    return {"target": target, "content": list(blocks)}


def _judge_same_document(outcomes: Sequence[Outcome]) -> list[str]:
    first, second = (outcome.snap for outcome in outcomes)
    assert first is not None and second is not None
    return writer_differences(first, second)


def _rule1_cases() -> list[Case]:
    out: list[Case] = []
    for look in LOOKS:
        looks = (look, look, look)
        for name, content in CONTENTS.items():
            blocks = content.blocks
            # "Two blocks" needs a second block when the content has only one. The plain one goes
            # first: a block added after the content may copy its look, which one call does not.
            first, second = blocks if len(blocks) == 2 else ("<p>Uniform words</p>", blocks[0])
            pairs = {
                "after-bravo": ((_search("Bravo", "after", blocks),), (_search("Charlie", "before", blocks),)),
                "after-last": ((_search("Charlie", "after", blocks),), (_insert("end", blocks),)),
                "before-first": ((_search("Alpha", "before", blocks),), (_insert("beginning", blocks),)),
                "two-blocks": (
                    (_insert("end", (first, second)),),
                    (_insert("end", (first,)), _insert("end", (second,))),
                ),
            }
            for pair, (calls_a, calls_b) in pairs.items():
                out.append(
                    Case(
                        f"rule1/{pair}/{look}/{name}",
                        (Variant(calls_a, looks), Variant(calls_b, looks)),
                        _judge_same_document,
                    )
                )
    return out


def _body_paragraphs_of(snap: WriterSnap) -> list[dict[str, Any]]:
    """Body paragraphs, then the paragraphs in body table cells."""
    by_place = partition_snapshot(snap)[0]
    return [block for block in by_place["body"] if "cells" not in block] + [
        block for block in by_place["table_cell"] if "cells" not in block
    ]


def _ask_is_met(para: Mapping[str, Any], word: str, prop: str, value: Any) -> bool:
    if prop == "present":
        return True
    if prop == "style":
        return bool(para["ParaStyleName"] == value)
    if prop == "align":
        return bool(para.get("ParaAdjust") == value)
    if prop == "list":
        # A bullet has an empty label. The snapshot turns every number in a label into "1".
        return bool(para["NumberingStyleName"]) and ("1" in para["ListLabelString"]) == (value == "number")
    look = next((dict(run[1]) for run in para["runs"] if run[0] == "text" and word in run[2]), None)
    if look is None:
        return False
    if prop == "bold":
        return bool(look.get("CharWeight", 100.0) >= _BOLD)
    if prop == "italic":
        return look.get("CharPosture") == "ITALIC"
    if prop == "color":
        return bool(look.get("CharColor") == value)
    assert prop == "size", prop
    return bool(look.get("CharHeight") == value)


def _judge_asked(asks: Sequence[tuple[str, str, Any]], outcomes: Sequence[Outcome]) -> list[str]:
    snap = outcomes[0].snap
    assert snap is not None
    paragraphs = _body_paragraphs_of(snap)
    problems: list[str] = []
    for word, prop, value in asks:
        hits = [para for para in paragraphs if word in para["text"]]
        if len(hits) != 1:
            problems.append(f"{word!r} is in {len(hits)} paragraphs, expected 1")
        elif not _ask_is_met(hits[0], word, prop, value):
            problems.append(f"{word!r} lacks {prop}={value!r}: {hits[0]!r}")
    return problems


def _rule2_cases() -> list[Case]:
    out: list[Case] = []
    for look in LOOKS:
        for name, content in CONTENTS.items():
            judge = functools.partial(_judge_asked, content.asks)
            for position in ("before", "after"):
                variant = Variant((_search("Bravo", position, content.blocks),), ("plain", look, "plain"))
                out.append(Case(f"rule2/{position}/{look}/{name}", (variant,), judge))
    return out


_COMPARED_PARA_KEYS = (
    "text",
    "ParaStyleName",
    "ListLabelString",
    "NumberingLevel",
    "ParaAdjust",
    "ParaLeftMargin",
    "ParaRightMargin",
    "ParaFirstLineIndent",
    "ParaTopMargin",
    "ParaBottomMargin",
    "runs",
)


def _compared_block(block: Mapping[str, Any]) -> Any:
    """What rule 3 compares of one new block; a table is its size and the paragraphs of its cells."""
    if "cells" in block:
        cells = [(name, [_compared_block(el) for el in els]) for name, _props, els in block["cells"]]
        return ("table", block["rows"], block["cols"], cells)
    # A bullet has an empty label, and the numbering style's name may differ between two places.
    return {"listed": bool(block["NumberingStyleName"]), **{key: block.get(key) for key in _COMPARED_PARA_KEYS}}


def _new_blocks(snap: WriterSnap, place: str, *, after: bool) -> tuple[list[Any], str]:
    """The new blocks of *place* between ``Lead`` and ``Tail``, or why they cannot be told apart.

    With *after* the content was added after ``Target``, which must still follow ``Lead``. Without it
    the content replaced ``Target``.
    """
    blocks = partition_snapshot(snap)[0][place]
    texts = [block.get("text") for block in blocks]
    if "Lead" not in texts or "Tail" not in texts:
        return [], f"Lead or Tail paragraph is gone: {texts!r}"
    between = blocks[texts.index("Lead") + 1 : texts.index("Tail")]
    if after:
        if not between or between[0].get("text") != "Target":
            return [], f"Target is not directly after Lead: {texts!r}"
        between = between[1:]
    elif "Target" in texts:
        return [], f"Target is still there after replace: {texts!r}"
    return [_compared_block(block) for block in between], ""


def _judge_same_blocks(
    place: str, after: bool, asks: Sequence[tuple[str, str, Any]], outcomes: Sequence[Outcome]
) -> list[str]:
    body, other = (outcome.snap for outcome in outcomes)
    assert body is not None and other is not None
    expected, body_problem = _new_blocks(body, "body", after=after)
    found, place_problem = _new_blocks(other, place, after=after)
    problems = [f"{where}: {why}" for where, why in (("body", body_problem), (place, place_problem)) if why]
    if problems:
        return problems
    # Two equal results can both be wrong, so the body's must also hold what the HTML asks for.
    label = f"new blocks (body -> {place})"
    return _judge_asked(asks, outcomes[:1]) + roundtrip_differences({label: expected}, {label: found})


def _rule3_cases() -> list[Case]:
    out: list[Case] = []
    for place in RULE3_PLACES:
        for position in ("replace", "after"):
            for name, content in CONTENTS.items():
                calls = (_search("Target", position, content.blocks),)
                refusals: set[str] = set()
                if place == "table_cell" and position == "after":
                    refusals.add("INVALID_PARAM")
                if place in ("table_cell", "footnote") and name == "table":
                    refusals.add("TABLE_INSERT_FAILED")
                out.append(
                    Case(
                        f"rule3/{place}/{position}/{name}",
                        (Variant(calls, place="body"), Variant(calls, place=place)),
                        functools.partial(_judge_same_blocks, place, position == "after", content.asks),
                        frozenset(refusals),
                    )
                )
    return out


CASES: dict[str, Case] = {case.id: case for case in (*_rule1_cases(), *_rule2_cases(), *_rule3_cases())}

_BOLD_BEFORE_HEADING = "bold and font size are lost in content added before a heading or title"

# Cases that fail because of a bug that is still open. ``run.py --two-ways`` names the ones that pass.
# The native test runs only some of them, and fails when one of those passes.
KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    (case_id, "neighbours"): _BOLD_BEFORE_HEADING
    for case_id in (
        "rule1/after-bravo/Heading 1/centered",
        "rule1/after-bravo/Heading 1/colored",
        "rule1/after-bravo/Title/centered",
        "rule2/before/Heading 1/centered",
        "rule2/before/Heading 1/colored",
        "rule2/before/Title/centered",
    )
}


def check_case(case: Case, run_variant: RunVariant) -> list[Failure]:
    """Run *case*; an empty list means it passed."""
    problems = _problems(case, run_variant)
    return [Failure("neighbours", case.id, "\n".join(problems[:20]))] if problems else []


def _problems(case: Case, run_variant: RunVariant) -> list[str]:
    outcomes: list[Outcome] = []
    for number, variant in enumerate(case.variants, start=1):
        outcome = run_variant(variant)
        if outcome.snap is None:
            if number == len(case.variants) and outcome.code in case.planned_refusals:
                return []
            return [f"way {number} was refused (code={outcome.code!r}): {outcome.message}"]
        outcomes.append(outcome)
    return case.judge(outcomes)


# --- Running a variant in LibreOffice ---------------------------------------


def _build(doc: Any, variant: Variant) -> None:
    if variant.place:
        parts = tuple(
            Part("paragraph", variant.place, {"text": text, "style": "Standard"}) for text in ("Lead", "Target", "Tail")
        )
        build_recipe(doc, Recipe(f"two_ways_{variant.place}", parts))
        return
    styles = [look if look in ("Heading 1", "Title", "Quotations") else "Standard" for look in variant.looks]
    seed_styled_body(doc, list(zip(styles, _NAMES)))
    text = doc.getText()
    for para, look in zip(body_paragraphs(text), variant.looks):
        cursor = text.createTextCursorByRange(para.getStart())
        cursor.gotoRange(para.getEnd(), True)
        if look == "bold":
            cursor.setPropertyValue("CharWeight", _BOLD)
        elif look == "list item":
            cursor.setPropertyValue("NumberingStyleName", "List 1")
        elif look == "centered":
            cursor.setPropertyValue("ParaAdjust", _CENTER)


def run_in_writer(ctx: Any, variant: Variant, *, styles: bool = True) -> Outcome:
    """Build *variant* in a new Writer document, make its calls, and snapshot the result.

    *styles* is passed to ``writer_snapshot``.
    """
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
        _build(doc, variant)
        for args in variant.calls:
            result = TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")
            if result.get("status") != "ok":
                return Outcome(code=str(result.get("code")), message=str(result.get("message")))
        return Outcome(snap=writer_snapshot(doc, styles=styles))
