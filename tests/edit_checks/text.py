# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Remaining Writer ``apply_content`` edit actions (pure Python, no UNO imports)."""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from typing import Any

from tests.edit_checks.core import Action, Call
from tests.edit_checks.writer_types import Allowed, WriterSnap
from tests.writer.html_blocks import replace_in_html_text

LEFT_OUT: dict[str, str] = {
    "full_document starting with a table": "basic_document starts with a paragraph, so this body shape is not present",
    "full_document starting with a section": "basic_document starts with a paragraph and has no section",
    "search in a drawing shape": "a draw shape on basic_document adds a Sort shapes undo step and breaks the first job's actions",
}

_SIZE_WORDS = {
    "small": "Hi",
    "normal": "Inserted sentence for the edit check.",
    "extreme": "Extreme insert " + ("word " * 40).strip(),
}


def _size_text(rng: random.Random) -> str:
    return _SIZE_WORDS[rng.choice(("small", "normal", "extreme"))] + f" {rng.randrange(100, 999)}"


def _token(rng: random.Random, stem: str = "Tok") -> str:
    return f"{stem}{rng.randrange(1000, 9999)}"


def _view_call(view: WriterSnap, name: str) -> Callable[..., Any] | None:
    helper = view.get(name)
    return helper if callable(helper) else None


def _html(view: WriterSnap) -> str | None:
    get_content = _view_call(view, "get_content")
    if get_content is None:
        return None
    res = get_content()
    if not isinstance(res, dict) or res.get("status") != "ok":
        raise RuntimeError(f"get_content failed: {res!r}")
    content = res.get("content")
    if not isinstance(content, str) or not content:
        raise RuntimeError(f"get_content returned empty HTML: {res!r}")
    return content


def _all_texts(view: WriterSnap) -> str:
    chunks: list[str] = []

    def walk(blocks: Sequence[dict[str, Any]]) -> None:
        for block in blocks:
            if "cells" in block:
                for _n, _p, els in block["cells"]:
                    walk(els)
            else:
                chunks.append(block["text"])

    walk(view["body"])
    for _kind, _lbl, els in view["parts"]["notes"]:
        walk(els)
    for region in ("header", "footer"):
        for els in view["parts"][region]["regions"].values():
            walk(els)
    for frame in view["parts"]["frames"]:
        walk(_frame_els(frame))
    return "\n".join(chunks)


def _frame_els(frame: Any) -> list[dict[str, Any]]:
    # Body frames in the Writer snapshot are ``(anchor, elements)`` after partitioning.
    if isinstance(frame, tuple) and len(frame) == 2 and isinstance(frame[1], list):
        return frame[1]
    return []


def _has(view: WriterSnap, needle: str) -> bool:
    return needle in _all_texts(view)


def _select(view: WriterSnap, phrase: str, *, caret: bool = False, after: bool = False) -> bool:
    helper = _view_call(view, "select_phrase")
    return bool(helper and helper(phrase, caret=caret, after=after))


def _landed_has(token: str) -> Callable[[WriterSnap, WriterSnap], bool]:
    def landed(_before: WriterSnap, after: WriterSnap) -> bool:
        return _has(after, token)

    return landed


def _insert_action(
    name: str,
    *,
    target: str,
    content_fn: Callable[[random.Random], tuple[Any, str]],
    allowed: Allowed,
    prepare: Callable[[WriterSnap], bool] | None = None,
) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        if not view["body"]:
            return None
        if prepare is not None and not prepare(view):
            return None
        content, token = content_fn(rng)
        return Call(
            args={"target": target, "content": content},
            allowed=allowed,
            landed=_landed_has(token),
        )

    return Action(name, "apply_content", "text", make)


def _search_replace(
    name: str,
    needle_fn: Callable[[WriterSnap], str | None],
    content_fn: Callable[[str, random.Random], tuple[Any, str]],
    allowed: Allowed,
    extra_args: dict[str, Any] | None = None,
) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        needle = needle_fn(view)
        if not needle:
            return None
        content, token = content_fn(needle, rng)
        args: dict[str, Any] = {"target": "search", "old_content": needle, "content": content}
        if extra_args:
            args.update(extra_args)
        return Call(args=args, allowed=allowed, landed=_landed_has(token) if token else lambda _b, a: not _has(a, needle))

    return Action(name, "apply_content", "text", make)


def _unique_body_word(view: WriterSnap) -> str | None:
    # Named cycle: writer_actions appends TEXT_ACTIONS after this module loads.
    from tests.edit_checks.writer_actions import unique_word_candidates

    cands = unique_word_candidates(view)
    return cands[0][1] if cands else None


def _find_in_tables(view: WriterSnap, pred: Callable[[str], bool]) -> str | None:
    def walk(blocks: Sequence[dict[str, Any]]) -> str | None:
        for block in blocks:
            if "cells" not in block:
                continue
            for _n, _p, els in block["cells"]:
                for el in els:
                    if "cells" in el:
                        found = walk([el])
                        if found:
                            return found
                    elif pred(el["text"]):
                        return el["text"]
        return None

    return walk(view["body"])


def _region_phrase(view: WriterSnap, region: str, phrase: str) -> str | None:
    for els in view["parts"][region]["regions"].values():
        for block in els:
            if "cells" not in block and phrase in block["text"]:
                return phrase
    return None


def _note_phrase(view: WriterSnap, phrase: str) -> str | None:
    for _kind, _lbl, els in view["parts"]["notes"]:
        for block in els:
            if "cells" not in block and phrase in block["text"]:
                return phrase
    return None


def _frame_phrase(view: WriterSnap, phrase: str) -> str | None:
    for frame in view["parts"]["frames"]:
        for block in _frame_els(frame):
            if "cells" not in block and phrase in block["text"]:
                return phrase
    return None


def _para_with(view: WriterSnap, phrase: str) -> tuple[int, dict[str, Any]] | None:
    for idx, block in enumerate(view["body"]):
        if "cells" not in block and phrase in block["text"]:
            return idx, block
    return None


def _make_full_document(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    if not view["body"] or "cells" in view["body"][0]:
        return None
    html = _html(view)
    if html is None:
        return None
    # Named cycle: writer_actions appends TEXT_ACTIONS after this module loads.
    from tests.edit_checks.writer_actions import unique_word_candidates

    word = next((w for _idx, w in unique_word_candidates(view) if html.count(w) == 1), None)
    if word is None:
        return None
    replacement = f"{word}Full{rng.randrange(100, 999)}"
    new_html = replace_in_html_text(html, word, replacement)
    if new_html is None:
        new_html = html.replace(word, replacement, 1)
    return Call(
        args={"target": "full_document", "content": new_html},
        allowed=Allowed(replaced=len(view["body"])),
        landed=_landed_has(replacement),
    )


def _make_anchor_span(blocks: bool) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        start = _para_with(view, "crimson hardware")
        end = _para_with(view, "portal guide")
        if start is None or end is None:
            return None
        token = _token(rng, "Span")
        content: Any = f"<p>{token} block span.</p>" if blocks else token
        allowed = Allowed(replaced=2, added=1, removed=1) if blocks else Allowed(replaced=2, removed=1)
        return Call(
            args={
                "target": "search",
                "start_anchor": "crimson",
                "end_anchor": "portal",
                "content": content,
            },
            allowed=allowed,
            landed=_landed_has(token),
        )

    return make


def _make_hyperlink_url(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    if _para_with(view, "milestones heading") is None:
        return None
    url = "#Quarterly Project Charter|outline"
    return Call(
        args={
            "target": "search",
            "old_content": "milestones heading",
            "content": "milestones heading",
            "hyperlink_url": url,
        },
        allowed=Allowed(replaced=1),
        landed=lambda _before, after: any(
            "Quarterly Project Charter" in str(dict(run[1]).get("HyperLinkURL", ""))
            for block in after["body"]
            if "cells" not in block and "milestones heading" in block["text"]
            for run in block["runs"]
            if run[0] == "text"
        ),
    )


def _content_insert(name: str, html_fn: Callable[[random.Random, WriterSnap], tuple[str, str]], allowed: Allowed) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        if not view["body"]:
            return None
        html, token = html_fn(rng, view)
        if not html:
            return None

        def landed(_before: WriterSnap, after: WriterSnap) -> bool:
            if token == "__picture__":
                return len(after["parts"]["graphics"]) > len(_before["parts"]["graphics"])
            if token == "__formula__":
                return len(after["parts"]["embedded"]) > len(_before["parts"]["embedded"])
            if token == "__bookmark__":
                return any(name.startswith("AgentMark") for name in after["parts"]["bookmarks"])
            if token == "__field__":
                return any("\x00" in (b.get("text") or "") for b in after["body"] if "cells" not in b) or _has(
                    after, "See milestones"
                )
            return _has(after, token)

        return Call(args={"target": "end", "content": html}, allowed=allowed, landed=landed)

    return Action(name, "apply_content", "text", make)


def _tok_content(stem: str, *, html: str | None = None) -> Callable[[str, random.Random], tuple[str, str]]:
    def content_fn(_needle: str, rng: random.Random) -> tuple[str, str]:
        tok = _token(rng, stem)
        if html == "b":
            return f"<b>{tok}</b>", tok
        if html == "p":
            return f"<p>{tok} rewritten by blocks.</p>", tok
        return tok, tok

    return content_fn


def _plain_insert(rng: random.Random) -> tuple[str, str]:
    text = _size_text(rng)
    return text, text.split()[-1]


def _block_insert(rng: random.Random) -> tuple[str, str]:
    token = _token(rng, "Blk")
    return f"<p>{token} block insert.</p>", token


def _table_insert_html(rng: random.Random) -> tuple[str, str]:
    token = _token(rng, "Tbl")
    return f"<table><tr><td>{token}</td><td>B</td></tr></table>", token


TEXT_ACTIONS: list[Action[WriterSnap, Allowed]] = [
    _insert_action("insert text at the beginning", target="beginning", content_fn=_plain_insert, allowed=Allowed(replaced=1, added=1)),
    _insert_action("insert blocks at the beginning", target="beginning", content_fn=_block_insert, allowed=Allowed(added=1)),
    _insert_action("insert a table at the beginning", target="beginning", content_fn=_table_insert_html, allowed=Allowed(added=1)),
    _insert_action("insert text at the end", target="end", content_fn=_plain_insert, allowed=Allowed(replaced=1, added=1)),
    _insert_action("insert blocks at the end", target="end", content_fn=_block_insert, allowed=Allowed(added=1)),
    _insert_action("insert a table at the end", target="end", content_fn=_table_insert_html, allowed=Allowed(added=2)),
    _insert_action(
        "insert into an empty paragraph",
        target="selection",
        content_fn=_plain_insert,
        allowed=Allowed(replaced=1, added=1),
        prepare=lambda view: bool(_view_call(view, "select_empty") and view["select_empty"]()),
    ),
    _insert_action(
        "insert inline at the caret",
        target="selection",
        content_fn=_plain_insert,
        allowed=Allowed(replaced=1),
        prepare=lambda view: _select(view, "crimson", caret=True),
    ),
    _insert_action(
        "insert blocks in the middle of a paragraph",
        target="selection",
        content_fn=_block_insert,
        allowed=Allowed(replaced=1, added=2),
        prepare=lambda view: _select(view, "crimson", caret=True, after=True),
    ),
    _insert_action(
        "insert after a selected inline picture",
        target="selection",
        content_fn=_plain_insert,
        allowed=Allowed(replaced=1, added=1),
        prepare=lambda view: bool(_view_call(view, "select_graphic") and view["select_graphic"]("InlineLogo", after=True)),
    ),
    _insert_action(
        "replace a selection inline",
        target="selection",
        content_fn=_plain_insert,
        allowed=Allowed(replaced=1),
        prepare=lambda view: _select(view, "crimson"),
    ),
    _insert_action(
        "replace whole selected paragraphs",
        target="selection",
        content_fn=_block_insert,
        allowed=Allowed(replaced=1, added=1, removed=0),
        prepare=lambda view: _select(view, "Standard widget billing applies each quarter."),
    ),
    _insert_action(
        "replace from the middle of one paragraph to the middle of another",
        target="selection",
        content_fn=_block_insert,
        allowed=Allowed(replaced=2, added=1, removed=1),
        prepare=lambda view: bool(
            _view_call(view, "select_span") and view["select_span"]("crimson hardware", "portal guide")
        ),
    ),
    _insert_action(
        "replace a selection across a table",
        target="selection",
        content_fn=_block_insert,
        allowed=Allowed(replaced=8, added=1, removed=4),
        prepare=lambda view: bool(
            _view_call(view, "select_span")
            and view["select_span"]("Transition paragraph between both tables.", "Closing summary for final approval.")
        ),
    ),
    Action("replace the full document starting with a paragraph", "apply_content", "text", _make_full_document),
    _search_replace(
        "search across paragraphs",
        lambda view: "hardware on schedule.\nReview the portal" if _para_with(view, "hardware on schedule.") else None,
        _tok_content("Cross"),
        Allowed(replaced=2, removed=1),
    ),
    _search_replace(
        "search inline HTML",
        _unique_body_word,
        _tok_content("Html", html="b"),
        Allowed(replaced=1),
    ),
    _search_replace(
        "search whole paragraph by blocks",
        lambda view: (
            "<p>Payment terms follow standard invoicing.</p>"
            if _para_with(view, "Payment terms follow standard invoicing.")
            else None
        ),
        _tok_content("Whole", html="p"),
        Allowed(replaced=1),
    ),
    _search_replace(
        "search part of a paragraph by blocks",
        lambda view: "standard invoicing" if _para_with(view, "standard invoicing") else None,
        _tok_content("Part", html="p"),
        Allowed(replaced=1, added=1),
    ),
    _search_replace(
        "search by occurrence",
        lambda view: "widget" if _has(view, "widget") else None,
        _tok_content("Occ"),
        Allowed(replaced=1),
        extra_args={"occurrence": 1},
    ),
    _search_replace(
        "search by regex",
        lambda view: r"crimson" if _has(view, "crimson") else None,
        _tok_content("Rex"),
        Allowed(replaced=1),
        extra_args={"regex": True},
    ),
    _search_replace(
        "insert inline before a match",
        _unique_body_word,
        _tok_content("Bef"),
        Allowed(replaced=1),
        extra_args={"position": "before"},
    ),
    _search_replace(
        "insert inline after a match",
        _unique_body_word,
        _tok_content("Aft"),
        Allowed(replaced=1),
        extra_args={"position": "after"},
    ),
    _search_replace(
        "search in a table cell",
        lambda view: _find_in_tables(view, lambda t: t == "Design"),
        _tok_content("Cell"),
        Allowed(replaced=1),
    ),
    _search_replace(
        "search in a number cell",
        lambda view: _find_in_tables(view, lambda t: t == "4242"),
        _tok_content("Num"),
        Allowed(replaced=1),
    ),
    _search_replace(
        "search in the header",
        lambda view: _region_phrase(view, "header", "Header Banner"),
        _tok_content("Hdr"),
        Allowed(parts=frozenset({"header"})),
    ),
    _search_replace(
        "search in the footer",
        lambda view: _region_phrase(view, "footer", "Footer Notice"),
        _tok_content("Ftr"),
        Allowed(parts=frozenset({"footer"})),
    ),
    _search_replace(
        "search in a footnote",
        lambda view: _note_phrase(view, "thirty days"),
        _tok_content("Note"),
        Allowed(replaced=1, parts=frozenset({"notes"})),
    ),
    _search_replace(
        "search in a frame",
        lambda view: _frame_phrase(view, "Frame caption"),
        _tok_content("Frm"),
        Allowed(replaced=1, parts=frozenset({"frames"})),
    ),
    Action("replace an anchor span inline", "apply_content", "text", _make_anchor_span(False)),
    Action("replace an anchor span with blocks", "apply_content", "text", _make_anchor_span(True)),
    Action("change a heading link target", "apply_content", "text", _make_hyperlink_url),
    _content_insert(
        "insert a picture",
        lambda rng, view: (
            f'<p><img src="{view.get("logo_url", "")}" width="32" height="32"/></p>' if view.get("logo_url") else "",
            "__picture__",
        ),
        Allowed(added=1, parts=frozenset({"graphics", "shapes"})),
    ),
    _content_insert(
        "insert a TeX formula",
        lambda rng, view: ("<p>$E=mc^2$</p>", "__formula__"),
        Allowed(added=1, parts=frozenset({"embedded", "shapes"})),
    ),
    _content_insert(
        "insert a MathML formula",
        lambda rng, view: (
            '<p><math xmlns="http://www.w3.org/1998/Math/MathML"><mi>x</mi><mo>+</mo><mn>1</mn></math></p>',
            "__formula__",
        ),
        Allowed(added=1, parts=frozenset({"embedded", "shapes"})),
    ),
    _content_insert(
        "insert a field",
        lambda rng, view: ('<p>Page <span title="page-number"/></p>', "__field__"),
        Allowed(added=1),
    ),
    _content_insert(
        "insert a bookmark",
        lambda rng, view: (f'<p><a id="AgentMark{rng.randrange(100, 999)}">marked</a> bookmark text.</p>', "__bookmark__"),
        Allowed(added=1, parts=frozenset({"bookmarks"})),
    ),
    _content_insert(
        "insert a heading link",
        lambda rng, view: (
            f'<p><a href="#Milestones and Schedules|outline">{_token(rng, "Link")}</a></p>',
            "Link",
        ),
        Allowed(added=1),
    ),
    _content_insert(
        "insert with data-lo-style",
        lambda rng, view: (f'<p data-lo-style="Heading1">{_token(rng, "Sty")}</p>', "Sty"),
        Allowed(added=1),
    ),
    _content_insert(
        "insert with data-lo-para",
        lambda rng, view: (f'<p data-lo-para="text-align:center">{_token(rng, "Par")}</p>', "Par"),
        Allowed(added=1),
    ),
    _content_insert(
        "insert a line break",
        lambda rng, view: (f"<p>{_token(rng, 'Brk')}<br/>next</p>", "Brk"),
        Allowed(added=1),
    ),
    _content_insert(
        "insert a tab",
        lambda rng, view: (f"<p>{_token(rng, 'Tab')}\tcol</p>", "Tab"),
        Allowed(added=1),
    ),
    _content_insert(
        "insert a nbsp",
        lambda rng, view: (f"<p>{_token(rng, 'Nbsp')}&nbsp;x</p>", "Nbsp"),
        Allowed(added=1),
    ),
]
