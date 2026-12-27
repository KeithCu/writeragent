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
from tests.edit_checks.writer_helpers import (
    body_unchanged_except,
    comparable_block,
    expected_formatted_runs,
    para_unchanged_except,
    plain_unique_paragraphs,
    runs_same_except,
    select_phrase,
    style_users,
    unique_word_candidates,
    view_call,
    visible_style_color,
)
from tests.edit_checks.writer_types import Allowed, WriterSnap

LEFT_OUT: dict[str, str] = {}

_STYLE_PARTS = frozenset({"styles"})
_LOOK_COLORS = ("#1F4E79", "#C00000", "#006600")
_LOOK_COLOR_INT = {"#1F4E79": 0x1F4E79, "#C00000": 0xC00000, "#006600": 0x006600}
_PARA_STYLES = ("Heading 2", "Heading 3", "Text body")
_ALIGNS = (("center", 3), ("right", 1), ("left", 0))


def _unique_para(view: WriterSnap, rng: random.Random) -> tuple[int, dict[str, Any]] | None:
    paras = plain_unique_paragraphs(
        view, skip_lists=True, skip_anchored=True, skip_comments=True, skip_bookmarks=True, skip_non_text_runs=True
    )
    return rng.choice(paras) if paras else None


def _block_paras(block: dict[str, Any]) -> list[dict[str, Any]]:
    """Paragraphs in *block*, walking nested tables."""
    if "cells" not in block:
        return [block]
    out: list[dict[str, Any]] = []
    for _cname, _cprops, els in block["cells"]:
        for el in els:
            out.extend(_block_paras(el))
    return out


def _table_shape_same(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """True when table geometry and cell names stay the same, ignoring paragraph look."""
    if ("cells" in before) != ("cells" in after):
        return False
    if "cells" not in before:
        return True
    if {k: v for k, v in before.items() if k != "cells"} != {k: v for k, v in after.items() if k != "cells"}:
        return False
    if len(before["cells"]) != len(after["cells"]):
        return False
    for (b_name, b_props, b_els), (a_name, a_props, a_els) in zip(before["cells"], after["cells"]):
        if b_name != a_name or b_props != a_props or len(b_els) != len(a_els):
            return False
        if any(not _table_shape_same(b_el, a_el) for b_el, a_el in zip(b_els, a_els)):
            return False
    return True


def _text_unchanged(before: WriterSnap, after: WriterSnap) -> bool:
    if len(before["body"]) != len(after["body"]):
        return False
    for b_block, a_block in zip(before["body"], after["body"]):
        if ("cells" in b_block) != ("cells" in a_block):
            return False
        if "cells" in b_block:
            if [p["text"] for p in _block_paras(b_block)] != [p["text"] for p in _block_paras(a_block)]:
                return False
        elif b_block["text"] != a_block["text"]:
            return False
    return True


def _non_text_runs(para: dict[str, Any]) -> list[Any]:
    return [r for r in para["runs"] if r[0] != "text"]


def _char_props(para: dict[str, Any], prop: str) -> list[Any]:
    """Per-character values of *prop* from text runs. Spaces keep a slot so indexes stay aligned."""
    out: list[Any] = []
    for run in para.get("runs", []):
        if run[0] != "text":
            continue
        value = dict(run[1]).get(prop)
        out.extend(value for _c in run[2])
    return out


def _para_text(para: dict[str, Any]) -> str:
    return "".join(run[2] for run in para.get("runs", []) if run[0] == "text")


# apply_style rewrites these from the new paragraph style; every other paragraph key must stay.
_STYLE_APPLY_MAY_CHANGE = frozenset(
    {
        "ParaStyleName",
        "runs",
        "NumberingStyleName",
        "NumberingLevel",
        "ListLabelString",
        "ParaTopMargin",
        "ParaBottomMargin",
        "ParaLineSpacing",
        "ParaAdjust",
    }
)


def _styled_para_landed(
    before_para: dict[str, Any],
    after_para: dict[str, Any],
    style: str,
    catalog: dict[str, Any],
    *,
    clear_direct: bool = False,
) -> bool:
    """True when *after_para* took *style* and kept text, marks, and non-text runs.

    Marks are compared per character against *before_para*. Spaces are skipped because
    their runs do not record colour, italics, or weight. A colour that matches the old
    paragraph style may go away with that style. Direct bold on a style that is not bold
    must stay, unless *clear_direct* asked the tool to drop it.
    """
    if after_para.get("ParaStyleName") != style:
        return False
    # Heading 2 and Heading 3 apply Outline numbering, so list fields can change.
    stay = ("text", "BreakType") if style in ("Heading 2", "Heading 3") else (
        "text",
        "NumberingStyleName",
        "NumberingLevel",
        "ListLabelString",
        "BreakType",
    )
    # Text body drops Outline numbering that Heading styles had put on the paragraph.
    skip_outline = style == "Text body" and before_para.get("NumberingStyleName") == "Outline"
    for key in stay:
        if skip_outline and key in ("NumberingStyleName", "NumberingLevel"):
            continue
        if before_para.get(key) != after_para.get(key):
            return False
    text = _para_text(before_para)
    if text != _para_text(after_para):
        return False
    old_style = catalog.get(before_para.get("ParaStyleName")) or {}
    new_style = catalog.get(style) or {}
    old_color = visible_style_color(old_style.get("CharColor"))
    new_color = visible_style_color(new_style.get("CharColor"))
    stay_props = ("HyperLinkURL",) if clear_direct else ("HyperLinkURL", "CharColor", "CharPosture")
    for prop in stay_props:
        before_vals = _char_props(before_para, prop)
        after_vals = _char_props(after_para, prop)
        if len(before_vals) != len(text) or len(after_vals) != len(text):
            return False
        for char, before_val, after_val in zip(text, before_vals, after_vals):
            if char.isspace():
                continue
            if prop == "CharColor" and before_val == old_color:
                if after_val not in (before_val, new_color):
                    return False
                continue
            if before_val != after_val:
                return False
    if clear_direct:
        # clear_direct="all" drops every direct override, including a theme colour on another word
        # in the same paragraph (basic_document themes "studio" beside bold "crimson").
        after_colors = _char_props(after_para, "CharColor")
        after_theme = _char_props(after_para, "CharColorTheme")
        after_posture = _char_props(after_para, "CharPosture")
        if len(after_colors) != len(text) or len(after_theme) != len(text) or len(after_posture) != len(text):
            return False
        for char, color, theme, posture in zip(text, after_colors, after_theme, after_posture):
            if char.isspace():
                continue
            if theme is not None:
                return False
            if color is not None and color != new_color:
                return False
            if posture not in (None, "NONE"):
                return False
    if not clear_direct and (old_style.get("CharWeight") or 100) < 150:
        before_weight = _char_props(before_para, "CharWeight")
        after_weight = _char_props(after_para, "CharWeight")
        if len(before_weight) != len(text) or len(after_weight) != len(text):
            return False
        for char, before_val, after_val in zip(text, before_weight, after_weight):
            if not char.isspace() and (before_val or 100) >= 150 and (after_val or 100) < 150:
                return False
    if _non_text_runs(before_para) != _non_text_runs(after_para):
        return False
    return para_unchanged_except(before_para, after_para, _STYLE_APPLY_MAY_CHANGE)


def _apply_para(
    name: str,
    target: str,
    *,
    clear_direct: str | None = None,
    prepare: Callable[[WriterSnap, random.Random], tuple[int, str] | None],
    style_choices: tuple[str, ...] | None = None,
    force_style: str | None = None,
) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        picked = prepare(view, rng)
        if picked is None:
            return None
        idx, phrase = picked
        # Text body is not bold, so a leftover direct bold on crimson stays visible.
        if force_style is not None:
            style = force_style
        elif clear_direct is not None:
            style = "Text body"
        else:
            pool = style_choices or _PARA_STYLES
            if target != "full_document":
                current = view["body"][idx].get("ParaStyleName") if idx < len(view["body"]) else None
                different = tuple(name for name in pool if name != current)
                pool = different or pool
            style = rng.choice(pool)
        args: dict[str, Any] = {"style": style, "family": "ParagraphStyles", "target": target}
        if target == "search":
            args["old_content"] = phrase
        if clear_direct is not None:
            args["clear_direct"] = clear_direct
        users = list(range(len(view["body"]))) if target == "full_document" else [idx]
        replaced = len(users)

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if not _text_unchanged(before, after):
                return False
            catalog = before.get("parts", {}).get("styles", {}).get("ParagraphStyles", {})
            skip_bold = clear_direct is not None
            if target == "full_document":
                if len(before["body"]) != len(after["body"]):
                    return False
                for b_block, a_block, section in zip(before["body"], after["body"], before["body_sections"]):
                    if section == "<index>":
                        # A contents row also takes the style, with looks its index owns.
                        if (a_block.get("ParaStyleName"), a_block.get("text")) != (style, b_block.get("text")):
                            return False
                        continue
                    if "cells" in b_block and not _table_shape_same(b_block, a_block):
                        return False
                    b_paras = _block_paras(b_block)
                    a_paras = _block_paras(a_block)
                    if len(b_paras) != len(a_paras):
                        return False
                    for b_para, a_para in zip(b_paras, a_paras):
                        if not _styled_para_landed(b_para, a_para, style, catalog, clear_direct=skip_bold):
                            return False
                text_paras = [
                    para
                    for block in after["body"]
                    for para in _block_paras(block)
                    if para.get("text")
                ]
                if len({para.get("ParaAdjust") for para in text_paras}) != 1:
                    return False
                return True
            if idx >= len(after["body"]) or "cells" in after["body"][idx]:
                return False
            if not _styled_para_landed(
                before["body"][idx], after["body"][idx], style, catalog, clear_direct=skip_bold
            ):
                return False
            if clear_direct == "all":
                looks = [dict(run[1]) for run in after["body"][idx]["runs"] if run[0] == "text"]
                if any(look.get("CharWeight", 100) >= 150 for look in looks):
                    return False
            return body_unchanged_except(before, after, {idx})

        return Call(args=args, allowed=Allowed(replaced=replaced), landed=landed)

    return Action(name, "apply_style", "styles", make)


def _prep_search(view: WriterSnap, rng: random.Random) -> tuple[int, str] | None:
    para = _unique_para(view, rng)
    return None if para is None else (para[0], para[1]["text"])


def _prep_direct(view: WriterSnap, rng: random.Random) -> tuple[int, str] | None:
    idx = next((i for i, b in enumerate(view["body"]) if "cells" not in b and "crimson" in b["text"]), None)
    if idx is None:
        return None
    return idx, "crimson"


def _prep_selection_para(view: WriterSnap, rng: random.Random) -> tuple[int, str] | None:
    para = _unique_para(view, rng)
    if para is None or not select_phrase(view, para[1]["text"]):
        return None
    return para[0], para[1]["text"]


def _prep_selection_word(view: WriterSnap, rng: random.Random) -> tuple[int, str] | None:
    plain: list[tuple[int, str]] = []
    themed: list[tuple[int, str]] = []
    for idx, word in unique_word_candidates(view):
        runs = view["body"][idx]["runs"]
        is_themed = any(run[0] == "text" and word in run[2] and "CharColorTheme" in dict(run[1]) for run in runs)
        (themed if is_themed else plain).append((idx, word))
    cands = plain or themed
    if not cands:
        return None
    idx, word = rng.choice(cands)
    if not select_phrase(view, word):
        return None
    return idx, word


def _make_character_style(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    styled = {(para_text, run_text) for para_text, run_text, _style in view["parts"]["char_styles"]}
    cands = [
        (idx, word)
        for idx, word in unique_word_candidates(view)
        if view["body"][idx].get("ParaStyleName") == "Text body"
        and (view["body"][idx]["text"], word) not in styled
    ]
    if not cands:
        return None
    idx, word = rng.choice(cands)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if idx >= len(after["body"]) or "cells" in after["body"][idx]:
            return False
        if after["body"][idx]["text"] != before["body"][idx]["text"]:
            return False
        para_text = after["body"][idx]["text"]
        expected = sorted([*before["parts"]["char_styles"], (para_text, word, "Strong Emphasis")])
        return sorted(after["parts"]["char_styles"]) == expected and body_unchanged_except(before, after, {idx})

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
    prepare: Callable[[WriterSnap, random.Random], tuple[int, str] | None],
    check: Callable[[dict[str, Any], dict[str, Any], dict[str, Any], str], bool],
) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        picked = prepare(view, rng)
        if picked is None:
            return None
        idx, phrase = picked
        args: dict[str, Any] = {"target": target}
        drawn = dict(properties) if properties else None
        if drawn and "CharColor" in drawn:
            color = rng.choice(_LOOK_COLORS)
            drawn["CharColor"] = color
        if drawn and "ParaAdjust" in drawn:
            drawn["ParaAdjust"] = rng.choice(_ALIGNS)[0]
        if drawn:
            args["properties"] = drawn
        if reset:
            args["reset"] = reset
        if target == "search":
            args["old_content"] = phrase
        replaced = len(view["body"]) if target == "full_document" else 1

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if not _text_unchanged(before, after):
                return False
            if target == "full_document":
                if len(before["body"]) != len(after["body"]):
                    return False
                for b_block, a_block in zip(before["body"], after["body"]):
                    if "cells" in b_block and not _table_shape_same(b_block, a_block):
                        return False
                    b_paras = _block_paras(b_block)
                    a_paras = _block_paras(a_block)
                    if len(b_paras) != len(a_paras):
                        return False
                    for b_para, a_para in zip(b_paras, a_paras):
                        if not a_para.get("text") and ("ParaAdjust" in (drawn or {}) or "CharColor" in (drawn or {})):
                            ignore = frozenset({"ParaAdjust"} if "ParaAdjust" in (drawn or {}) else {"runs"})
                            if not para_unchanged_except(b_para, a_para, ignore):
                                return False
                            continue
                        if not check(b_para, a_para, drawn or {}, phrase):
                            return False
                        if "CharColor" in (drawn or {}):
                            if not _runs_same_except_color(b_para, a_para):
                                return False
                        elif "ParaAdjust" in (drawn or {}):
                            if not para_unchanged_except(b_para, a_para, frozenset({"ParaAdjust"})):
                                return False
                        elif not para_unchanged_except(b_para, a_para, frozenset(drawn or {})):
                            return False
                return True
            if idx >= len(after["body"]) or "cells" in after["body"][idx]:
                return False
            if not check(before["body"][idx], after["body"][idx], drawn or {}, phrase):
                return False
            # CharColor and reset rewrite runs; every other format tool changes one paragraph key.
            keys = frozenset({"runs"}) if reset or "CharColor" in (drawn or {}) else frozenset(drawn or {})
            return para_unchanged_except(before["body"][idx], after["body"][idx], keys) and body_unchanged_except(
                before, after, {idx}
            )

        return Call(args=args, allowed=Allowed(replaced=replaced), landed=landed)

    return Action(name, "style_format_text", "styles", make)


def _runs_same_except_color(before: dict[str, Any], after: dict[str, Any]) -> bool:
    if any(run[0] == "text" and "CharColorTheme" in dict(run[1]) for run in after.get("runs", [])):
        return False
    return runs_same_except(before, after, {"CharColor", "CharColorTheme"})


def _reset_runs_landed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    expected = expected_formatted_runs(before["runs"], "crimson", {"CharWeight": 100.0})
    return expected is not None and after["runs"] == expected


def _para_adjust_is(block: dict[str, Any], name: str) -> bool:
    wanted = {label: value for label, value in _ALIGNS}[name]
    got = block.get("ParaAdjust")
    return got in (wanted, name, name.upper())


def _style_update_size_landed(
    before_para: dict[str, Any],
    after_para: dict[str, Any],
    old_style_size: Any,
    new_size: float,
) -> bool:
    """New style size lands on text that had the old style size (or none); other sizes stay."""
    text = _para_text(before_para)
    if text != _para_text(after_para):
        return False
    before_vals = _char_props(before_para, "CharHeight")
    after_vals = _char_props(after_para, "CharHeight")
    if len(before_vals) != len(text) or len(after_vals) != len(text):
        return False
    for char, before_val, after_val in zip(text, before_vals, after_vals):
        if char.isspace():
            continue
        if before_val is None or before_val == old_style_size:
            if after_val != new_size:
                return False
        elif after_val != before_val:
            return False
    return True


def _make_style_update(kind: str) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        styles = view.get("parts", {}).get("styles")
        if not isinstance(styles, dict):
            return None
        color = rng.choice(_LOOK_COLORS)
        color_int = _LOOK_COLOR_INT[color]
        size = 0.0
        if kind == "character":
            family, style = "CharacterStyles", "Emphasis"
            updates = {"CharColor": color}
        elif kind == "parent":
            family, style = "ParagraphStyles", "Heading 3"
            updates = {}
        else:
            # Heading 1 has a theme colour on basic_document ("update a themed style color" covers that), so change its size.
            family, style = "ParagraphStyles", "Heading 1"
            size = rng.choice((20.0, 22.0, 24.0))
            updates = {"CharHeight": size}
        if style not in styles.get(family, {}):
            return None
        args: dict[str, Any] = {"style": style, "family": family}
        if kind == "parent":
            args["parent_style"] = "Heading 2"
        else:
            args["property_updates"] = updates
        users = style_users(view, style, family=family) if family == "ParagraphStyles" else []

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if not _text_unchanged(before, after):
                return False
            after_styles = after["parts"]["styles"][family][style]
            before_styles = before["parts"]["styles"]
            after_catalog = after["parts"]["styles"]
            for fam, entries in before_styles.items():
                for name, entry in entries.items():
                    if fam == family and name == style:
                        continue
                    if after_catalog.get(fam, {}).get(name) != entry:
                        return False
            old_entry = before["parts"]["styles"][family][style]
            if kind == "parent":
                if after_styles != {**old_entry, "parent": "Heading 2"}:
                    return False
            elif kind == "character":
                if after_styles != {**old_entry, "CharColor": color_int}:
                    return False
            elif after_styles != {**old_entry, "CharHeight": size}:
                return False
            if family == "ParagraphStyles":
                old_size = old_entry.get("CharHeight")
                for idx, block in enumerate(before["body"]):
                    if "cells" in block:
                        continue
                    if idx in users:
                        if kind != "parent" and (
                            not _style_update_size_landed(block, after["body"][idx], old_size, size)
                            or not runs_same_except(block, after["body"][idx], {"CharHeight"})
                        ):
                            return False
                    elif comparable_block(block) != comparable_block(after["body"][idx]):
                        return False
            return True

        allowed = Allowed(replaced=len(users), parts=_STYLE_PARTS)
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

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if not _text_unchanged(before, after):
                return False
            before_styles = before["parts"]["styles"]
            after_styles = after["parts"]["styles"]
            for fam, entries in before_styles.items():
                for name, entry in entries.items():
                    if after_styles.get(fam, {}).get(name) != entry:
                        return False
            created = after_styles.get(family, {}).get(token)
            if not isinstance(created, dict):
                return False
            if created.get("CharWeight") not in (150, 150.0):
                return False
            if kind == "conditional":
                return created.get("parent") == "Standard" and created.get("conditions") == (("Table", "Text body"),)
            return True

        return Call(args=args, allowed=Allowed(parts=_STYLE_PARTS), landed=landed)

    return make


def _clone_source_entry(view: WriterSnap, family: str, source: str) -> dict[str, Any] | None:
    """Return the catalog entry for *source*, rebuilding a used page style from page/header/footer parts."""
    styles = view.get("parts", {}).get("styles")
    if not isinstance(styles, dict):
        return None
    unused = styles.get(family, {}).get(source)
    if isinstance(unused, dict):
        return unused
    if family != "PageStyles":
        return None
    used = view.get("parts", {}).get("page", {}).get("styles", {}).get(source)
    if not isinstance(used, dict):
        return None
    header = view["parts"]["header"]
    footer = view["parts"]["footer"]
    entry = dict(used)
    entry["HeaderIsOn"] = header["on"].get(source)
    entry.update(header.get("props", {}).get(source, {}))
    entry["FooterIsOn"] = footer["on"].get(source)
    entry.update(footer.get("props", {}).get(source, {}))
    return entry


def _make_clone(kind: str) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        styles = view.get("parts", {}).get("styles")
        if not isinstance(styles, dict):
            return None
        family = "PageStyles" if kind == "page" else "ParagraphStyles"
        source = "Standard" if kind == "page" else "Heading 1"
        new_name = f"AgentClone{kind.title()}{rng.randrange(100, 999)}"
        # Used page styles live under parts["page"], not in the unused PageStyles catalog.
        source_entry = _clone_source_entry(view, family, source)
        if source_entry is None or new_name in styles.get(family, {}):
            return None
        if kind == "page" and new_name in view.get("parts", {}).get("page", {}).get("styles", {}):
            return None

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if not _text_unchanged(before, after):
                return False
            before_styles = before["parts"]["styles"]
            after_styles = after["parts"]["styles"]
            for fam, entries in before_styles.items():
                for name, entry in entries.items():
                    if after_styles.get(fam, {}).get(name) != entry:
                        return False
            cloned = after_styles.get(family, {}).get(new_name)
            source_now = _clone_source_entry(before, family, source)
            if not isinstance(cloned, dict) or not isinstance(source_now, dict):
                return False
            # A cloned page style follows itself; every other property matches the source.
            if {k: v for k, v in cloned.items() if k != "FollowStyle"} != {
                k: v for k, v in source_now.items() if k != "FollowStyle"
            }:
                return False
            return cloned.get("FollowStyle") in (source_now.get("FollowStyle"), new_name)

        return Call(
            args={"style": source, "new_style": new_name, "family": family},
            allowed=Allowed(parts=_STYLE_PARTS),
            landed=landed,
        )

    return make


def _make_import(kind: str) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        path_fn = view_call(view, "style_import_path")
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

        users = style_users(view, "Heading 1") if kind == "overwrite" else []

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if not _text_unchanged(before, after):
                return False
            before_styles = before["parts"]["styles"]
            after_styles = after["parts"]["styles"]
            replaced_styles = {("ParagraphStyles", "Heading 1")} if kind == "overwrite" else set()
            for fam, entries in before_styles.items():
                for name, entry in entries.items():
                    if (fam, name) in replaced_styles:
                        continue
                    if after_styles.get(fam, {}).get(name) != entry:
                        return False
            if kind == "overwrite":
                old_heading = before_styles["ParagraphStyles"]["Heading 1"]
                imported = after_styles["ParagraphStyles"].get("AgentImported")
                if after_styles["ParagraphStyles"]["Heading 1"] != {
                    **old_heading,
                    "CharColor": 0x00AA00,
                    "CharColorTheme": -1,
                } or not (isinstance(imported, dict) and imported.get("CharWeight") in (150, 150.0)):
                    return False
                if not body_unchanged_except(before, after, set(users)):
                    return False
                return all(_runs_same_except_color(before["body"][idx], after["body"][idx]) for idx in users)
            if kind == "missing":
                created = after_styles["ParagraphStyles"].get("AgentImported")
                return isinstance(created, dict) and created.get("CharWeight") in (150, 150.0)
            if kind == "page":
                return "AgentPageImported" in after_styles["PageStyles"]
            if kind == "frame":
                return "AgentFrameImported" in after_styles["FrameStyles"]
            return "AgentListImported" in after_styles["NumberingStyles"]

        replaced = len(users) if kind == "overwrite" else 0
        return Call(args=args, allowed=Allowed(replaced=replaced, parts=_STYLE_PARTS), landed=landed)

    return make


STYLE_ACTIONS: list[Action[WriterSnap, Allowed]] = [
    _apply_para(
        "apply a paragraph style by selection",
        "selection",
        prepare=_prep_selection_para,
    ),
    _apply_para(
        "apply a paragraph style at the beginning",
        "beginning",
        prepare=lambda view, _rng: (0, view["body"][0]["text"]) if view["body"] and "cells" not in view["body"][0] else None,
    ),
    _apply_para(
        "apply a paragraph style at the end",
        "end",
        prepare=lambda view, _rng: (
            (len(view["body"]) - 1, view["body"][-1]["text"])
            if view["body"] and "cells" not in view["body"][-1]
            else None
        ),
    ),
    _apply_para(
        "apply a paragraph style to the whole document",
        "full_document",
        prepare=lambda view, _rng: (0, "") if view["body"] else None,
        style_choices=("Heading 2", "Heading 3"),
    ),
    _apply_para(
        "apply Text body to the whole document",
        "full_document",
        prepare=lambda view, _rng: (0, "") if view["body"] else None,
        force_style="Text body",
    ),
    _apply_para(
        "apply a paragraph style and clear direct formatting",
        "search",
        clear_direct="all",
        prepare=_prep_direct,
    ),
    Action("apply a character style", "apply_style", "styles", _make_character_style),
    _format_action(
        "format character properties by selection",
        "selection",
        {"CharColor": "#1F4E79"},
        None,
        _prep_selection_word,
        lambda before, after, drawn, phrase: (
            (expected := expected_formatted_runs(before["runs"], phrase, {"CharColor": _LOOK_COLOR_INT[drawn["CharColor"]]}))
            is not None
            and after["runs"] == expected
        ),
    ),
    _format_action(
        "format character properties on the whole document",
        "full_document",
        {"CharColor": "#1F4E79"},
        None,
        lambda view, _rng: (0, "") if view["body"] else None,
        lambda _b, after, drawn, _phrase: (not after.get("text") and not after.get("runs"))
        or (
            bool(after.get("runs"))
            and all(
                run[0] != "text"
                or not str(run[2]).strip()
                or dict(run[1]).get("HyperLinkURL")
                or (
                    dict(run[1]).get("CharColor") == _LOOK_COLOR_INT[drawn["CharColor"]]
                    and "CharColorTheme" not in dict(run[1])
                )
                for run in after.get("runs", [])
            )
        ),
    ),
    _format_action(
        "format paragraph properties by search",
        "search",
        {"ParaAdjust": "center"},
        None,
        _prep_search,
        lambda _b, after, drawn, _phrase: _para_adjust_is(after, drawn["ParaAdjust"]),
    ),
    _format_action(
        "format paragraph properties by selection",
        "selection",
        {"ParaAdjust": "right"},
        None,
        _prep_selection_para,
        lambda _b, after, drawn, _phrase: _para_adjust_is(after, drawn["ParaAdjust"]),
    ),
    _format_action(
        "format paragraph properties on the whole document",
        "full_document",
        {"ParaAdjust": "center"},
        None,
        lambda view, _rng: (0, "") if view["body"] else None,
        lambda _b, after, drawn, _phrase: _para_adjust_is(after, drawn["ParaAdjust"]),
    ),
    _format_action(
        "format numbering",
        "search",
        {"NumberingStyleName": "List 1"},
        None,
        _prep_search,
        lambda _b, after, _drawn, _phrase: after.get("NumberingStyleName") == "List 1",
    ),
    _format_action(
        "format a paragraph break",
        "search",
        {"BreakType": 4},
        None,
        _prep_search,
        lambda _b, after, _drawn, _phrase: after.get("BreakType") == "PAGE_BEFORE",
    ),
    _format_action(
        "format a page style",
        "search",
        {"PageDescName": "Standard"},
        None,
        _prep_search,
        lambda _before, after, _drawn, _phrase: after.get("PageDescName") == "Standard",
    ),
    _format_action(
        "reset direct formatting",
        "search",
        None,
        ["CharWeight"],
        _prep_direct,
        lambda before, after, _drawn, _phrase: _reset_runs_landed(before, after),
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
