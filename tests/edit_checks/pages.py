# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer page, header and footer edit actions (pure Python, no UNO imports)."""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

from tests.edit_checks.core import SAMPLE_TEXTS, Action, Call
from tests.edit_checks.writer_actions import REGION_TEXT_PROPS, make_change_region_word
from tests.edit_checks.writer_helpers import (
    lines_html,
    plain_unique_paragraphs,
    same_except,
    select_phrase,
    token,
)
from tests.edit_checks.writer_types import Allowed, WriterSnap

# Actions that need a fixture other than basic_document; writer.py builds each one.
FIXTURE_KEYS: dict[str, str] = {
    "set a first-page header or footer": "unshared_regions",
    "set a left-page header or footer": "unshared_regions",
    "change one word in a first-page or left-page header or footer": "unshared_regions",
    "set a footer that is off": "footer_off",
    "switch a footer off": "footer_empty",
    "switch a footer on": "footer_off",
    "change the watermark": "watermark",
    "remove the watermark": "watermark",
}
LEFT_OUT: dict[str, str] = {}

_Maker = Callable[[WriterSnap, random.Random], "Call[WriterSnap, Allowed] | None"]

_PAGE_PARTS = frozenset({"page", "header", "footer"})
# Page styles LibreOffice always has; a break may move the text after it onto one of these.
_BREAK_STYLES = ("Landscape", "First Page", "Left Page", "Right Page")


def _hmm(mm: float) -> int:
    return round(mm * 100)


def _page_style(view: WriterSnap) -> str:
    return view["first_page_style"] or "Standard"


# --- page_insert_break --------------------------------------------------------


def _break_candidates(view: WriterSnap) -> list[tuple[int, dict[str, Any]]]:
    return [
        (idx, block)
        for idx, block in plain_unique_paragraphs(view, skip_lists=True)
        # A break inside a section or an index is ignored, and the first paragraph starts a page already.
        if idx > 0 and block.get("BreakType") != "PAGE_BEFORE" and view["body_sections"][idx] is None
    ]


def _break_landed(target: int, expected: dict[str, Any]) -> Callable[[WriterSnap, WriterSnap], bool]:
    """True when only paragraph *target* changed and it now starts a page with the *expected* properties."""

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if len(after["body"]) != len(before["body"]) or "cells" in after["body"][target]:
            return False
        para = after["body"][target]
        if any(para.get(key) != value for key, value in expected.items()):
            return False
        return same_except(before["body"][target], para, frozenset(expected)) and all(
            before["body"][i] == after["body"][i] for i in range(len(before["body"])) if i != target
        )

    return landed


def _make_break_after(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    body = view["body"]
    following = {idx for idx, _block in _break_candidates(view)}
    candidates = [
        (idx, block)
        for idx, block in plain_unique_paragraphs(view, skip_lists=True)
        if idx + 1 in following and view["body_sections"][idx] is None
    ]
    if not candidates:
        return None
    idx, block = rng.choice(candidates)
    target = idx + 1
    assert "cells" not in body[target]
    return Call(
        args={"after_text": block["text"]},
        allowed=Allowed(replaced=1),
        landed=_break_landed(target, {"BreakType": "PAGE_BEFORE"}),
    )


def _make_break_at_caret(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = _break_candidates(view)
    if not candidates:
        return None
    idx, block = rng.choice(candidates)
    if not select_phrase(view, block["text"], caret=True):
        return None
    return Call(args={}, allowed=Allowed(replaced=1), landed=_break_landed(idx, {"BreakType": "PAGE_BEFORE"}))


def _make_break_with_style(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = _break_candidates(view)
    catalog = view["parts"]["styles"]["PageStyles"]
    styles = [name for name in _BREAK_STYLES if name in catalog]
    if not candidates or not styles:
        return None
    idx, block = rng.choice(candidates)
    style = rng.choice(styles)
    restart = rng.choice((1, 7, 32767))
    base = _break_landed(idx, {"BreakType": "PAGE_BEFORE", "PageDescName": style, "PageNumberOffset": restart})

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        used = after["parts"]["page"]["styles"]
        return (
            base(before, after)
            and style in used
            and all(used.get(name) == entry for name, entry in before["parts"]["page"]["styles"].items())
        )

    return Call(
        args={"before_text": block["text"], "page_style": style, "restart_page_number": restart},
        allowed=Allowed(replaced=1, parts=_PAGE_PARTS),
        landed=landed,
    )


# --- page_set_header_footer_text ----------------------------------------------


def _region_lines(view: WriterSnap, kind: str, key: str) -> list[str]:
    return [block["text"] for block in view["parts"][kind]["regions"].get(key, []) if "cells" not in block]


def _set_region(
    view: WriterSnap,
    region: str,
    content: str,
    extra: dict[str, Any] | None = None,
) -> Call[WriterSnap, Allowed]:
    """Replace *region* with *content*. A region that shows the shared text changes along with it."""
    kind = region.split("_")[0]
    style = _page_style(view)
    target = f"{style}/{REGION_TEXT_PROPS[region]}"
    regions = view["parts"][kind]["regions"]
    mirrors = {target}
    if region == kind:
        mirrors |= {
            f"{style}/{prop}"
            for name, prop in REGION_TEXT_PROPS.items()
            if name.startswith(f"{kind}_") and regions.get(f"{style}/{prop}") == regions.get(target)
        }
    expected = content.split("\n")
    extra = extra or {}

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        before_part, after_part = before["parts"][kind], after["parts"][kind]
        if not after_part["on"].get(style) or _region_lines(after, kind, target) != expected:
            return False
        if extra.get("auto_height") is False and after_part["props"][style].get(f"{kind.title()}IsDynamicHeight"):
            return False
        # Switching a region on creates all three of that style's texts.
        changed = mirrors
        if not before_part["on"].get(style):
            changed = {f"{style}/{prop}" for name, prop in REGION_TEXT_PROPS.items() if name.startswith(kind)}
        return (
            same_except(before_part["regions"], after_part["regions"], changed)
            and same_except(before_part["on"], after_part["on"], {style})
            and same_except(before_part["objects"], after_part["objects"], changed)
        )

    html_content = "" if content == "" else lines_html(content)
    return Call(
        args={"style": style, "region": region, "content": html_content, **extra},
        allowed=Allowed(parts=frozenset({kind})),
        landed=landed,
    )


def _draw_content(rng: random.Random) -> str:
    return f"{rng.choice(SAMPLE_TEXTS)} {token(rng, 'Hf')}"


def _make_set_paired_region(suffix: str) -> _Maker:
    """Maker for a ``header_first``/``footer_first`` (or ``_left``) write."""

    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        kind = rng.choice(("header", "footer"))
        style = _page_style(view)
        part = view["parts"][kind]
        region = f"{kind}{suffix}"
        key = f"{style}/{REGION_TEXT_PROPS[region]}"
        shared = f"{style}/{REGION_TEXT_PROPS[kind]}"
        # A write to a region that shows the shared text is skipped by the tool.
        if not part["on"].get(style) or part["regions"].get(key) == part["regions"].get(shared):
            return None
        return _set_region(view, region, _draw_content(rng))

    return make


def _make_set_off_region(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    style = _page_style(view)
    off = [kind for kind in ("header", "footer") if not view["parts"][kind]["on"].get(style)]
    if not off:
        return None
    return _set_region(view, rng.choice(off), _draw_content(rng))


def _region_with_text(view: WriterSnap, rng: random.Random) -> str | None:
    style = _page_style(view)
    found = [
        kind
        for kind in ("header", "footer")
        if view["parts"][kind]["on"].get(style)
        and any(_region_lines(view, kind, f"{style}/{REGION_TEXT_PROPS[kind]}"))
    ]
    return rng.choice(found) if found else None


def _make_empty_region(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    region = _region_with_text(view, rng)
    return None if region is None else _set_region(view, region, "")


def _make_set_region_fixed_height(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    region = _region_with_text(view, rng)
    if region is None:
        return None
    return _set_region(view, region, _draw_content(rng), {"auto_height": False})


def _make_change_word_in_paired_region(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    regions = ["header_first", "footer_first", "header_left", "footer_left"]
    rng.shuffle(regions)
    style = _page_style(view)
    for region in regions:
        kind = region.split("_")[0]
        texts = view["parts"][kind]["regions"]
        # The tool skips a region that shows the shared text.
        if texts.get(f"{style}/{REGION_TEXT_PROPS[region]}") == texts.get(f"{style}/{REGION_TEXT_PROPS[kind]}"):
            continue
        call = make_change_region_word(region)(view, rng)
        if call is not None:
            return call
    return None


# --- page_set_style_properties ------------------------------------------------

# A property change: (tool arguments, expected snapshot values keyed by (part, property)).
_Change = tuple[dict[str, Any], dict[tuple[str, str], Any]]


def _style_change(draw: Callable[[WriterSnap, random.Random], _Change | None]) -> _Maker:
    """Maker that sets the drawn properties of the first page style and requires only those to change.

    A snapshot part of ``page`` holds the layout, ``header`` and ``footer`` hold that region's
    settings, and ``<part>.on`` is the on/off switch.
    """

    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        drawn = draw(view, rng)
        if drawn is None:
            return None
        args, expected = drawn
        style = _page_style(view)

        def values(snap: WriterSnap, part: str) -> dict[str, Any]:
            section = "styles" if part == "page" else "props"
            return snap["parts"][part][section][style]

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            keys: dict[str, set[str]] = {"page": set(), "header": set(), "footer": set()}
            for (part, prop), value in expected.items():
                if prop == "on":
                    if after["parts"][part]["on"][style] != value:
                        return False
                    continue
                keys[part].add(prop)
                got = values(after, part).get(prop)
                # Lengths round to within a few hundredths of a millimetre.
                if isinstance(value, int) and not isinstance(value, bool):
                    if not isinstance(got, int) or abs(got - value) > 3:
                        return False
                elif got != value:
                    return False
            for part in ("page", "header", "footer"):
                # Switching a region on or off brings its other settings with it.
                if (part, "on") in expected:
                    continue
                if not same_except(values(before, part), values(after, part), keys[part]):
                    return False
            return True

        return Call(args={"style": style, **args}, allowed=Allowed(parts=_PAGE_PARTS), landed=landed)

    return make


def _draw_size(view: WriterSnap, rng: random.Random) -> _Change:
    width, height = rng.choice(((100.0, 150.0), (297.0, 210.0), (1000.0, 1200.0)))
    landscape = width > height
    return (
        {"width_mm": width, "height_mm": height, "is_landscape": landscape},
        {("page", "Width"): _hmm(width), ("page", "Height"): _hmm(height), ("page", "IsLandscape"): landscape},
    )


def _draw_margins(view: WriterSnap, rng: random.Random) -> _Change:
    mm = rng.choice((0.0, 12.5, 60.0))
    sides = ("left", "right", "top", "bottom")
    return (
        {f"{side}_margin_mm": mm for side in sides},
        {("page", f"{side.title()}Margin"): _hmm(mm) for side in sides},
    )


def _draw_region_switch(on: bool) -> Callable[[WriterSnap, random.Random], _Change | None]:
    def draw(view: WriterSnap, rng: random.Random) -> _Change | None:
        style = _page_style(view)
        # Switching a header or footer off is refused while it holds content.
        kinds = [
            kind
            for kind in ("header", "footer")
            if view["parts"][kind]["on"].get(style) is not on
            and (on or not any(_region_lines(view, kind, f"{style}/{REGION_TEXT_PROPS[kind]}")))
        ]
        if not kinds:
            return None
        kind = rng.choice(kinds)
        return {f"{kind}_is_on": on}, {(kind, "on"): on}

    return draw


def _draw_sharing(view: WriterSnap, rng: random.Random) -> _Change:
    switch = rng.choice(("header_is_shared", "footer_is_shared", "first_is_shared"))
    if switch == "first_is_shared":
        # One switch, listed under both the header and the footer.
        return {switch: False}, {("header", "FirstIsShared"): False, ("footer", "FirstIsShared"): False}
    kind = switch.split("_")[0]
    return {switch: False}, {(kind, f"{kind.title()}IsShared"): False}


def _draw_region_height(view: WriterSnap, rng: random.Random) -> _Change:
    kind = rng.choice(("header", "footer"))
    mm = rng.choice((8.0, 20.0, 60.0))
    return {f"{kind}_height_mm": mm}, {(kind, f"{kind.title()}Height"): _hmm(mm)}


def _draw_background(view: WriterSnap, rng: random.Random) -> _Change:
    color = rng.choice(("#000000", "#FFEECC", "#1F4E79"))
    return (
        {"back_color": color},
        {("page", "BackColor"): int(color[1:], 16), ("page", "BackTransparent"): False},
    )


def _draw_numbering(view: WriterSnap, rng: random.Random) -> _Change:
    # 0 to 3 are letter and roman numberings; 4 (arabic) is what the fixture has.
    numbering = rng.choice((0, 1, 2, 3))
    return {"numbering_type": numbering}, {("page", "NumberingType"): numbering}


# Properties a fill or a height setting moves along with the one asked for.
_LINKED_PAGE_PROPS = ("FillStyle", "FillColor", "FillTransparence")


def _make_background(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    call = _style_change(_draw_background)(view, rng)
    if call is None:
        return None
    inner = call.landed
    style = _page_style(view)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        linked = {key: before["parts"]["page"]["styles"][style].get(key) for key in _LINKED_PAGE_PROPS}
        aligned = {
            **after,
            "parts": {
                **after["parts"],
                "page": {
                    **after["parts"]["page"],
                    "styles": {
                        **after["parts"]["page"]["styles"],
                        style: {**after["parts"]["page"]["styles"][style], **linked},
                    },
                },
            },
        }
        return inner(before, aligned)

    return Call(args=call.args, allowed=call.allowed, landed=landed)


# --- page_set_columns ---------------------------------------------------------


def _make_page_columns(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    style = _page_style(view)
    count = rng.choice((2, 3, 12))
    spacing = rng.choice((0.0, 5.0, 20.0))

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        b_style = before["parts"]["page"]["styles"][style]
        a_style = after["parts"]["page"]["styles"][style]
        return a_style["TextColumns"]["count"] == count and same_except(b_style, a_style, {"TextColumns"})

    return Call(
        args={"style": style, "column_count": count, "spacing_mm": spacing},
        allowed=Allowed(parts=frozenset({"page"})),
        landed=landed,
    )


# --- page_set_watermark -------------------------------------------------------


def _header_shape_texts(view: WriterSnap) -> list[str]:
    return [
        obj.get("text", "")
        for objs in view["parts"]["header"]["objects"].values()
        for kind, obj in objs
        if kind == "shape"
    ]


def _make_watermark(mode: str) -> _Maker:
    """Maker that adds, changes or removes the text watermark without touching the header text."""

    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        old = [text for text in _header_shape_texts(view) if text]
        if bool(old) == (mode == "add"):
            return None
        text = "" if mode == "remove" else rng.choice(("A", "CONFIDENTIAL", "Entwurf — 草案")) + token(rng, "Wm")
        args: dict[str, Any] = {"text": text}
        if mode != "remove":
            args.update(angle=rng.choice((0, 45, 359)), transparency=rng.choice((0, 50, 100)))

        def region_texts(snap: WriterSnap) -> dict[str, list[str]]:
            return {key: _region_lines(snap, "header", key) for key in snap["parts"]["header"]["regions"]}

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            shown = _header_shape_texts(after)
            # The watermark is an object run in the header paragraph, so only the words are compared.
            if region_texts(before) != region_texts(after):
                return False
            if mode == "remove":
                return not any(word in shown for word in old)
            return text in shown and not any(word in shown for word in old)

        # LibreOffice switches the header of every page style on for a watermark, and lists the copy in
        # each unused style's header as a body shape.
        parts = frozenset({"header", "styles", "page", "shapes"})
        return Call(args=args, allowed=Allowed(parts=parts), landed=landed)

    return make


PAGE_ACTIONS: list[Action[WriterSnap, Allowed]] = [
    Action("insert a page break after a text", "page_insert_break", "pages", _make_break_after),
    Action("insert a page break at the caret", "page_insert_break", "pages", _make_break_at_caret),
    Action("insert a page break with a page style", "page_insert_break", "pages", _make_break_with_style),
    Action("set a first-page header or footer", "page_set_header_footer_text", "pages", _make_set_paired_region("_first")),
    Action("set a left-page header or footer", "page_set_header_footer_text", "pages", _make_set_paired_region("_left")),
    Action("set a footer that is off", "page_set_header_footer_text", "pages", _make_set_off_region),
    Action("empty a header or footer", "page_set_header_footer_text", "pages", _make_empty_region),
    Action("set a header or footer with a fixed height", "page_set_header_footer_text", "pages", _make_set_region_fixed_height),
    Action("change one word in the header", "page_replace_header_footer_text", "pages", make_change_region_word("header")),
    Action(
        "change one word in a first-page or left-page header or footer",
        "page_replace_header_footer_text",
        "pages",
        _make_change_word_in_paired_region,
    ),
    Action("set the page size", "page_set_style_properties", "pages", _style_change(_draw_size)),
    Action("set the page margins", "page_set_style_properties", "pages", _style_change(_draw_margins)),
    Action("switch a footer off", "page_set_style_properties", "pages", _style_change(_draw_region_switch(False))),
    Action("switch a footer on", "page_set_style_properties", "pages", _style_change(_draw_region_switch(True))),
    Action("stop sharing a header or footer", "page_set_style_properties", "pages", _style_change(_draw_sharing)),
    Action("set the header or footer height", "page_set_style_properties", "pages", _style_change(_draw_region_height)),
    Action("set the page background", "page_set_style_properties", "pages", _make_background),
    Action("set the page numbering", "page_set_style_properties", "pages", _style_change(_draw_numbering)),
    Action("set the page columns", "page_set_columns", "pages", _make_page_columns),
    Action("add a watermark", "page_set_watermark", "pages", _make_watermark("add")),
    Action("change the watermark", "page_set_watermark", "pages", _make_watermark("change")),
    Action("remove the watermark", "page_set_watermark", "pages", _make_watermark("remove")),
]
