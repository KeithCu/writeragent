# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer style and look edit actions that the first job did not cover."""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

from tests.edit_checks.core import Action, Call
from tests.edit_checks.writer_types import Allowed, WriterSnap

LEFT_OUT: dict[str, str] = {}

_STYLE_PARTS = frozenset({"styles"})
_LOOK_COLORS = ("#1F4E79", "#C00000", "#006600")


def _helper(view: WriterSnap, name: str) -> Callable[..., Any] | None:
    helper = view.get(name)
    return helper if callable(helper) else None


def _select(view: WriterSnap, phrase: str) -> bool:
    helper = _helper(view, "select_phrase")
    return bool(helper and helper(phrase))


def _unique_para(view: WriterSnap) -> tuple[int, dict[str, Any]] | None:
    # Named cycle: writer_actions appends STYLE_ACTIONS after this module loads.
    from tests.edit_checks.writer_actions import _plain_unique_paragraphs

    paras = _plain_unique_paragraphs(
        view, skip_lists=True, skip_anchored=True, skip_comments=True, skip_bookmarks=True, skip_non_text_runs=True
    )
    return paras[0] if paras else None


def _para_index(view: WriterSnap, text: str) -> int | None:
    for idx, block in enumerate(view["body"]):
        if "cells" not in block and block["text"] == text:
            return idx
    return None


def _style_of(view: WriterSnap, idx: int) -> str | None:
    if idx >= len(view["body"]) or "cells" in view["body"][idx]:
        return None
    return view["body"][idx].get("ParaStyleName")


def _run_look(block: dict[str, Any], word: str) -> dict[str, Any]:
    for run in block["runs"]:
        if run[0] == "text" and word in run[2]:
            return dict(run[1])
    return {}


def _apply_para(
    name: str,
    target: str,
    *,
    style: str = "Heading 3",
    clear_direct: str | None = None,
    prepare: Callable[[WriterSnap], tuple[int, str] | None],
) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        picked = prepare(view)
        if picked is None:
            return None
        idx, phrase = picked
        args: dict[str, Any] = {"style": style, "family": "ParagraphStyles", "target": target}
        if target == "search":
            args["old_content"] = phrase
        if clear_direct is not None:
            args["clear_direct"] = clear_direct
        replaced = len(view["body"]) if target == "full_document" else 1

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if target == "full_document":
                return any(
                    "cells" not in block and block.get("ParaStyleName") == style for block in after["body"]
                )
            return _style_of(after, idx) == style and after["body"][idx]["text"] == before["body"][idx]["text"]

        return Call(args=args, allowed=Allowed(replaced=replaced), landed=landed)

    return Action(name, "apply_style", "styles", make)


def _prep_search(view: WriterSnap) -> tuple[int, str] | None:
    para = _unique_para(view)
    return None if para is None else (para[0], para[1]["text"])


def _prep_phrase(phrase: str) -> Callable[[WriterSnap], tuple[int, str] | None]:
    def prepare(view: WriterSnap) -> tuple[int, str] | None:
        found = next(
            (
                (idx, block["text"])
                for idx, block in enumerate(view["body"])
                if "cells" not in block and phrase in block["text"]
            ),
            None,
        )
        if found is None or not _select(view, phrase):
            return None
        return found

    return prepare


def _make_character_style(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    # Named cycle: writer_actions appends STYLE_ACTIONS after this module loads.
    from tests.edit_checks.writer_actions import unique_word_candidates

    cands = [(idx, word) for idx, word in unique_word_candidates(view) if view["body"][idx].get("ParaStyleName") == "Text body"]
    if not cands:
        return None
    idx, word = cands[0]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if idx >= len(after["body"]) or "cells" in after["body"][idx]:
            return False
        para_text = after["body"][idx]["text"]
        return any(
            item[0] == para_text and word in item[1] and item[2] == "Strong Emphasis"
            for item in after["parts"]["char_styles"]
        )

    return Call(
        args={
            "style": "Strong Emphasis",
            "family": "CharacterStyles",
            "target": "search",
            "old_content": word,
        },
        allowed=Allowed(replaced=1, parts=frozenset({"char_styles"})),
        landed=landed,
    )


def _format_action(
    name: str,
    target: str,
    properties: dict[str, Any] | None,
    reset: list[str] | None,
    prepare: Callable[[WriterSnap], tuple[int, str] | None],
    check: Callable[[dict[str, Any], dict[str, Any]], bool],
) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        picked = prepare(view)
        if picked is None:
            return None
        idx, phrase = picked
        args: dict[str, Any] = {"target": target}
        if properties:
            args["properties"] = properties
        if reset:
            args["reset"] = reset
        if target == "search":
            args["old_content"] = phrase
        replaced = len(view["body"]) if target == "full_document" else 1

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if target == "full_document":
                return any("cells" not in b and check(b, b) for b in after["body"])
            if idx >= len(after["body"]) or "cells" in after["body"][idx]:
                return False
            return check(before["body"][idx], after["body"][idx])

        return Call(args=args, allowed=Allowed(replaced=max(replaced, 1)), landed=landed)

    return Action(name, "style_format_text", "styles", make)


def _make_style_update(kind: str) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        styles = view.get("parts", {}).get("styles")
        if not isinstance(styles, dict):
            return None
        color = rng.choice(_LOOK_COLORS)
        color_int = int(color[1:], 16)
        if kind == "character":
            family, style = "CharacterStyles", "Emphasis"
            updates = {"CharColor": color}
        elif kind == "parent":
            family, style = "ParagraphStyles", "Heading 3"
            updates = {}
        else:
            family, style = "ParagraphStyles", "Heading 1"
            updates = {"CharColor": color}
        if style not in styles.get(family, {}):
            return None
        args: dict[str, Any] = {"style": style, "family": family}
        if kind == "parent":
            args["parent_style"] = "Heading 2"
        else:
            args["property_updates"] = updates
        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            after_styles = after["parts"]["styles"][family][style]
            if kind == "parent":
                return after_styles.get("ParentStyle") == "Heading 2"
            return after_styles.get("CharColor") == color_int

        allowed = Allowed(replaced=len(view["body"]), parts=_STYLE_PARTS)
        return Call(args=args, allowed=allowed, landed=landed)

    return make


def _make_create(kind: str) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        styles = view.get("parts", {}).get("styles")
        if not isinstance(styles, dict):
            return None
        token = f"Agent{kind.title()}{rng.randrange(100, 999)}"
        family = "CharacterStyles" if kind == "character" else "ParagraphStyles"
        if token in styles.get(family, {}):
            return None
        args: dict[str, Any] = {
            "style": token,
            "family": family,
            "property_updates": {"CharWeight": 150},
        }
        if kind == "conditional":
            args["conditional_rules"] = [{"context": "Table", "target_style": "Text body"}]
            args["parent_style"] = "Standard"

        def landed(_before: WriterSnap, after: WriterSnap) -> bool:
            return token in after["parts"]["styles"][family]

        return Call(args=args, allowed=Allowed(parts=_STYLE_PARTS), landed=landed)

    return make


def _make_clone(kind: str) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        styles = view.get("parts", {}).get("styles")
        if not isinstance(styles, dict):
            return None
        family = "PageStyles" if kind == "page" else "ParagraphStyles"
        source = "Standard" if kind == "page" else "Heading 1"
        new_name = f"AgentClone{kind.title()}{rng.randrange(100, 999)}"
        if source not in styles.get(family, {}) or new_name in styles.get(family, {}):
            return None

        def landed(_before: WriterSnap, after: WriterSnap) -> bool:
            return new_name in after["parts"]["styles"][family]

        parts = _STYLE_PARTS | (frozenset({"page", "header", "footer"}) if kind == "page" else frozenset())
        return Call(
            args={"style": source, "new_style": new_name, "family": family},
            allowed=Allowed(parts=parts),
            landed=landed,
        )

    return make


def _make_import(kind: str) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        path_fn = _helper(view, "style_import_path")
        styles = view.get("parts", {}).get("styles")
        if path_fn is None or not isinstance(styles, dict):
            return None
        path = path_fn()
        args: dict[str, Any] = {
            "path": path,
            "overwrite": kind == "overwrite",
            "load_paragraph_styles": kind in ("overwrite", "missing"),
            "load_page_styles": kind == "page",
            "load_frame_styles": kind == "frame",
            "load_numbering_styles": kind == "list",
        }
        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            after_styles = after["parts"]["styles"]
            if kind == "overwrite":
                return after_styles["ParagraphStyles"]["Heading 1"].get("CharColor") == 0x00AA00
            if kind == "missing":
                return "AgentImported" in after_styles["ParagraphStyles"]
            if kind == "page":
                return "AgentPageImported" in after_styles["PageStyles"]
            if kind == "frame":
                return "AgentFrameImported" in after_styles["FrameStyles"]
            return "AgentListImported" in after_styles["NumberingStyles"]

        parts = set(_STYLE_PARTS)
        if kind == "page":
            parts.update({"page", "header", "footer"})
        replaced = len(view["body"]) if kind == "overwrite" else 0
        return Call(args=args, allowed=Allowed(replaced=replaced, parts=frozenset(parts)), landed=landed)

    return make


STYLE_ACTIONS: list[Action[WriterSnap, Allowed]] = [
    _apply_para(
        "apply a paragraph style by selection",
        "selection",
        prepare=_prep_phrase("Standard widget billing applies each quarter."),
    ),
    _apply_para(
        "apply a paragraph style at the beginning",
        "beginning",
        prepare=lambda view: (0, view["body"][0]["text"]) if view["body"] and "cells" not in view["body"][0] else None,
    ),
    _apply_para(
        "apply a paragraph style at the end",
        "end",
        prepare=lambda view: (
            (len(view["body"]) - 1, view["body"][-1]["text"])
            if view["body"] and "cells" not in view["body"][-1]
            else None
        ),
    ),
    _apply_para(
        "apply a paragraph style to the whole document",
        "full_document",
        prepare=lambda view: (0, "") if view["body"] else None,
    ),
    _apply_para(
        "apply a paragraph style and clear direct formatting",
        "search",
        clear_direct="all",
        prepare=_prep_search,
    ),
    Action("apply a character style", "apply_style", "styles", _make_character_style),
    _format_action(
        "format character properties by selection",
        "selection",
        {"CharColor": "#1F4E79"},
        None,
        _prep_phrase("billing"),
        lambda _b, after: _run_look(after, "billing").get("CharColor") == 0x1F4E79,
    ),
    _format_action(
        "format character properties on the whole document",
        "full_document",
        {"CharColor": "#1F4E79"},
        None,
        lambda view: (0, "") if view["body"] else None,
        lambda _b, after: any(
            run[0] == "text" and dict(run[1]).get("CharColor") == 0x1F4E79 for run in after.get("runs", [])
        ),
    ),
    _format_action(
        "format paragraph properties by search",
        "search",
        {"ParaAdjust": "center"},
        None,
        _prep_search,
        lambda _b, after: after.get("ParaAdjust") in (3, "center", "CENTER") or after.get("ParaAdjust") == 3,
    ),
    _format_action(
        "format paragraph properties by selection",
        "selection",
        {"ParaAdjust": "right"},
        None,
        _prep_phrase("Standard widget billing applies each quarter."),
        lambda _b, after: after.get("ParaAdjust") in (1, "right", "RIGHT") or after.get("ParaAdjust") == 1,
    ),
    _format_action(
        "format paragraph properties on the whole document",
        "full_document",
        {"ParaAdjust": "center"},
        None,
        lambda view: (0, "") if view["body"] else None,
        lambda _b, after: after.get("ParaAdjust") in (3, "center", "CENTER") or after.get("ParaAdjust") == 3,
    ),
    _format_action(
        "format numbering",
        "search",
        {"NumberingStyleName": "List 1"},
        None,
        _prep_search,
        lambda _b, after: bool(after.get("NumberingStyleName") or after.get("ListLabelString")),
    ),
    _format_action(
        "format a paragraph break",
        "search",
        {"BreakType": 4},
        None,
        _prep_search,
        lambda _b, after: after.get("BreakType") == "PAGE_BEFORE",
    ),
    _format_action(
        "format a page style",
        "search",
        {"PageDescName": "Standard"},
        None,
        _prep_phrase("Standard widget billing applies each quarter."),
        lambda _before, after: after.get("PageDescName") == "Standard",
    ),
    _format_action(
        "reset direct formatting",
        "search",
        None,
        ["CharWeight"],
        lambda view: (
            (idx, "crimson")
            if (idx := next((i for i, b in enumerate(view["body"]) if "cells" not in b and "crimson" in b["text"]), None))
            is not None
            else None
        ),
        lambda before, after: _run_look(after, "crimson").get("CharWeight", 100) < 150
        or _run_look(before, "crimson").get("CharWeight", 100) >= 150,
    ),
    Action("update a paragraph style", "style_update", "styles", _make_style_update("paragraph")),
    Action("update a character style", "style_update", "styles", _make_style_update("character")),
    Action("update a parent style", "style_update", "styles", _make_style_update("parent")),
    Action("create a paragraph style", "style_create", "styles", _make_create("paragraph")),
    Action("create a character style", "style_create", "styles", _make_create("character")),
    Action("create a conditional paragraph style", "style_create", "styles", _make_create("conditional")),
    Action("clone a paragraph style", "style_clone", "styles", _make_clone("paragraph")),
    Action("clone a page style with its headers", "style_clone", "styles", _make_clone("page")),
    Action("import styles and overwrite", "style_import", "styles", _make_import("overwrite")),
    Action("import only missing styles", "style_import", "styles", _make_import("missing")),
    Action("import page styles", "style_import", "styles", _make_import("page")),
    Action("import frame styles", "style_import", "styles", _make_import("frame")),
    Action("import list styles", "style_import", "styles", _make_import("list")),
]
