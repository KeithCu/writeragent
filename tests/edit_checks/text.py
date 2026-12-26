# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Remaining Writer ``apply_content`` edit actions (pure Python, no UNO imports)."""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

from tests.edit_checks.core import Action, Call
from tests.edit_checks.writer_helpers import (
    body_unchanged_except,
    comparable_block,
    edited_cell_els,
    expected_formatted_runs,
    expected_replaced_runs,
    find_table_cell,
    frame_elements,
    inserted_blocks_at,
    para_index_containing,
    MARKER_RE,
    para_matches_word_replace,
    para_text_is,
    select_phrase,
    token,
    unique_word_candidates,
    view_call,
)
from tests.edit_checks.writer_types import Allowed, WriterSnap

LEFT_OUT: dict[str, str] = {
    "search in a drawing shape": "a draw shape on basic_document adds a Sort shapes undo step and breaks the first job's actions",
}

_SIZE_WORDS = {
    "small": "Hi",
    "normal": "Inserted sentence for the edit check.",
    "extreme": "Extreme insert " + ("word " * 40).strip(),
}


def _size_text(rng: random.Random, stem: str) -> tuple[str, str]:
    tok = token(rng, stem)
    text = f"{_SIZE_WORDS[rng.choice(('small', 'normal', 'extreme'))]} {tok}"
    return text, tok


def _region_index(view: WriterSnap, region: str, phrase: str) -> tuple[str, int] | None:
    for key, els in view["parts"][region]["regions"].items():
        for idx, block in enumerate(els):
            if "cells" not in block and phrase in block["text"]:
                return key, idx
    return None


def _note_index(view: WriterSnap, phrase: str) -> tuple[int, int] | None:
    for n_idx, (_kind, _lbl, els) in enumerate(view["parts"]["notes"]):
        for p_idx, block in enumerate(els):
            if "cells" not in block and phrase in block["text"]:
                return n_idx, p_idx
    return None


def _frame_index(view: WriterSnap, phrase: str) -> tuple[int, int] | None:
    for f_idx, frame in enumerate(view["parts"]["frames"]):
        for p_idx, block in enumerate(frame_elements(frame)):
            if "cells" not in block and phrase in block["text"]:
                return f_idx, p_idx
    return None


def _choose_word(view: WriterSnap, rng: random.Random) -> tuple[int, str] | None:
    cands = unique_word_candidates(view)
    return rng.choice(cands) if cands else None


def _body_texts(view: WriterSnap) -> list[str]:
    return [block["text"] for block in view["body"] if "cells" not in block]


def _body_is_empty_para(block: dict[str, Any]) -> bool:
    return "cells" not in block and block["text"] == ""


def _insert_plain(
    name: str,
    target: str,
    *,
    allowed: Allowed,
    prepare: Callable[[WriterSnap, random.Random], bool] | None = None,
    fills_empty: bool = False,
) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        if not view["body"]:
            return None
        if fills_empty and target == "beginning" and not _body_is_empty_para(view["body"][0]):
            return None
        if fills_empty and target == "end" and not _body_is_empty_para(view["body"][-1]):
            return None
        if prepare is not None and not prepare(view, rng):
            return None
        text, _tok = _size_text(rng, "Ins")

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if fills_empty:
                empties = [
                    idx
                    for idx, block in enumerate(before["body"])
                    if "cells" not in block and block["text"] == ""
                ]
                if target == "end":
                    idx = len(before["body"]) - 1
                    return para_text_is(after, idx, text) and body_unchanged_except(before, after, {idx})
                if target == "beginning":
                    return inserted_blocks_at(before, after, 0, [text]) or (
                        para_text_is(after, 0, text) and body_unchanged_except(before, after, {0})
                    )
                idx = empties[-1] if empties else -1
                if para_text_is(after, idx, text) and body_unchanged_except(before, after, {idx}):
                    return True
                # Filling the last empty paragraph can leave a new empty paragraph after it.
                return (
                    para_text_is(after, idx, text)
                    and idx + 1 < len(after["body"])
                    and "cells" not in after["body"][idx + 1]
                    and after["body"][idx + 1]["text"] == ""
                    and [comparable_block(b) for b in before["body"][:idx]]
                    == [comparable_block(b) for b in after["body"][:idx]]
                    and [comparable_block(b) for b in before["body"][idx + 1 :]]
                    == [comparable_block(b) for b in after["body"][idx + 2 :]]
                )
            if target == "beginning":
                return inserted_blocks_at(before, after, 0, [text]) or (
                    para_text_is(after, 0, text) and body_unchanged_except(before, after, {0})
                )
            if target == "end":
                if inserted_blocks_at(before, after, len(before["body"]), [text]):
                    return True
                last = len(before["body"]) - 1
                return para_text_is(after, last, text) and body_unchanged_except(before, after, {last})
            return False

        return Call(args={"target": target, "content": text}, allowed=allowed, landed=landed)

    return Action(name, "apply_content", "text", make)


def _insert_blocks(name: str, target: str, allowed: Allowed) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        if not view["body"]:
            return None
        tok = token(rng, "Blk")
        text = f"{tok} block insert."

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            idx = 0 if target == "beginning" else len(before["body"])
            return inserted_blocks_at(before, after, idx, [text])

        return Call(args={"target": target, "content": f"<p>{text}</p>"}, allowed=allowed, landed=landed)

    return Action(name, "apply_content", "text", make)


def _insert_table(name: str, target: str, allowed: Allowed) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        if not view["body"]:
            return None
        tok = token(rng, "Tbl")

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if target == "beginning":
                idx = 0
            else:
                idx = next((i for i, b in enumerate(after["body"]) if "cells" in b and tok in str(b)), -1)
            if idx < 0 or idx >= len(after["body"]) or "cells" not in after["body"][idx]:
                return False
            texts = [el["text"] for _n, _p, els in after["body"][idx]["cells"] for el in els if "cells" not in el]
            if tok not in texts:
                return False
            before_cmp = [comparable_block(b) for b in before["body"]]
            after_cmp = [comparable_block(b) for b in after["body"]]
            if target == "beginning":
                return after_cmp[1 : 1 + len(before_cmp)] == before_cmp
            # End insert leaves a trailing empty paragraph after the new table.
            return before_cmp == after_cmp[: len(before_cmp)] and idx == len(before["body"])

        html = f"<table><tr><td>{tok}</td><td>B</td></tr></table>"
        return Call(args={"target": target, "content": html}, allowed=allowed, landed=landed)

    return Action(name, "apply_content", "text", make)


def _search_replace_word(
    name: str,
    *,
    extra_args: dict[str, Any] | None = None,
    pick: Callable[[WriterSnap, random.Random], tuple[int, str] | None] | None = None,
    html: str | None = None,
    position: str | None = None,
) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        picked = pick(view, rng) if pick is not None else _choose_word(view, rng)
        if picked is None:
            return None
        idx, word = picked
        tok = token(rng, "Rep")
        if html == "b":
            content: Any = f"<b>{tok}</b>"
        elif html == "p":
            content = f"<p>{tok} rewritten by blocks.</p>"
        else:
            content = tok
        args: dict[str, Any] = {"target": "search", "old_content": word, "content": content}
        if extra_args:
            args.update(extra_args)
        if position:
            args["position"] = position

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if html == "p" and "part of" in name:
                if idx >= len(after["body"]) or "cells" in after["body"][idx]:
                    return False
                expected = before["body"][idx]["text"].replace(word, f"{tok} rewritten by blocks.", 1)
                return after["body"][idx]["text"] == expected and body_unchanged_except(before, after, {idx})
            if html == "p":
                if idx >= len(after["body"]) or "cells" in after["body"][idx]:
                    return False
                rewritten = f"{tok} rewritten by blocks."
                after_text = after["body"][idx]["text"]
                leftover = after_text[len(rewritten) :] if after_text.startswith(rewritten) else None
                # A footnote marker on the original paragraph stays after the rewritten text.
                return leftover is not None and MARKER_RE.sub("", leftover) == "" and body_unchanged_except(
                    before, after, {idx}
                )
            if idx >= len(after["body"]) or "cells" in after["body"][idx]:
                return False
            if position == "before":
                expected = before["body"][idx]["text"].replace(word, tok + word, 1)
            elif position == "after":
                expected = before["body"][idx]["text"].replace(word, word + tok, 1)
            else:
                expected = before["body"][idx]["text"].replace(word, tok, 1)
            if after["body"][idx]["text"] != expected:
                return False
            if html == "b":
                replaced_runs = expected_replaced_runs(before["body"][idx]["runs"], word, tok)
                expected_runs = (
                    expected_formatted_runs(replaced_runs, tok, {"CharWeight": 150.0})
                    if replaced_runs is not None
                    else None
                )
                return (
                    expected_runs is not None
                    and after["body"][idx]["runs"] == expected_runs
                    and body_unchanged_except(before, after, {idx})
                )
            if position:
                return body_unchanged_except(before, after, {idx})
            return para_matches_word_replace(before["body"][idx], after["body"][idx], word, tok) and body_unchanged_except(
                before, after, {idx}
            )

        allowed = Allowed(replaced=1, added=1) if html == "p" and "part of" in name else Allowed(replaced=1)
        return Call(args=args, allowed=allowed, landed=landed)

    return Action(name, "apply_content", "text", make)


def _document_is_protected(view: WriterSnap) -> bool:
    parts = view.get("parts", {})
    return bool(
        parts.get("comments")
        or parts.get("bookmarks")
        or parts.get("notes")
        or parts.get("frames")
        or parts.get("graphics")
        or parts.get("embedded")
    )


def _make_full_document(kind: str) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        body = view["body"]
        if not body or _document_is_protected(view):
            return None
        if kind == "paragraph" and "cells" in body[0]:
            return None
        if kind == "table" and "cells" not in body[0]:
            return None
        if kind == "section" and not view.get("parts", {}).get("sections"):
            return None
        tok = token(rng, "Full")
        new_text = f"{tok} rewritten full document."

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            body_after = after["body"]
            return (
                len(body_after) == 1
                and "cells" not in body_after[0]
                and body_after[0]["text"] == new_text
                and not after["parts"]["sections"]
            )

        return Call(
            args={"target": "full_document", "content": f"<p>{new_text}</p>"},
            allowed=Allowed(
                replaced=len(view["body"]),
                added=len(view["body"]),
                removed=len(view["body"]),
                parts=frozenset({"sections"}),
            ),
            landed=landed,
        )

    return make


def _make_anchor_span(blocks: bool) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        start = para_index_containing(view, "crimson hardware")
        end = para_index_containing(view, "portal guide")
        if start is None or end is None:
            return None
        tok = token(rng, "Span")
        content: Any = f"<p>{tok} block span.</p>" if blocks else tok
        allowed = Allowed(replaced=2, added=1, removed=1) if blocks else Allowed(replaced=2, removed=1)

        inserted = f"{tok} block span." if blocks else tok

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if start >= len(after["body"]) or "cells" in after["body"][start]:
                return False
            start_text = before["body"][start]["text"]
            end_text = before["body"][end]["text"]
            expected = start_text[: start_text.find("crimson")] + inserted + end_text[end_text.find("portal") + len("portal") :]
            if after["body"][start]["text"] != expected:
                return False
            if len(after["body"]) != len(before["body"]) - 1:
                return False
            return [comparable_block(b) for b in before["body"][:start]] == [
                comparable_block(b) for b in after["body"][:start]
            ] and [comparable_block(b) for b in before["body"][end + 1 :]] == [
                comparable_block(b) for b in after["body"][start + 1 :]
            ]

        return Call(
            args={"target": "search", "start_anchor": "crimson", "end_anchor": "portal", "content": content},
            allowed=allowed,
            landed=landed,
        )

    return make


def _make_hyperlink_url(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    idx = para_index_containing(view, "milestones heading")
    if idx is None:
        return None
    current = ""
    for run in view["body"][idx]["runs"]:
        if run[0] == "text":
            current = str(dict(run[1]).get("HyperLinkURL") or current)
    targets = [
        url
        for url in ("#Quarterly Project Charter|outline", "#Milestones and Schedules|outline")
        if url != current
    ]
    if not targets:
        return None
    url = rng.choice(targets)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if idx >= len(after["body"]) or "cells" in after["body"][idx]:
            return False
        if after["body"][idx]["text"] != before["body"][idx]["text"]:
            return False
        # The heading phrase can sit in several runs; every run covering it must carry the new URL.
        return _phrase_has_url(after["body"][idx], "milestones heading", url) and body_unchanged_except(
            before, after, {idx}
        )

    return Call(
        args={
            "target": "search",
            "old_content": "milestones heading",
            "content": "milestones heading",
            "hyperlink_url": url,
        },
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _content_insert(
    name: str,
    html_fn: Callable[[random.Random, WriterSnap], tuple[str, str]],
    allowed: Allowed,
    landed_fn: Callable[[str, WriterSnap, WriterSnap], bool],
) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        if not view["body"]:
            return None
        html, tok = html_fn(rng, view)
        if not html:
            return None

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            return landed_fn(tok, before, after)

        return Call(args={"target": "end", "content": html}, allowed=allowed, landed=landed)

    return Action(name, "apply_content", "text", make)


def _added_para(after: WriterSnap, pred: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
    for block in reversed(after["body"]):
        if "cells" not in block and pred(block):
            return block
    return None


def _make_search_delete(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    picked = _choose_word(view, rng)
    if picked is None:
        return None
    idx, word = picked
    if view["body"][idx]["text"].strip() == word:
        return None

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if idx >= len(after["body"]) or "cells" in after["body"][idx]:
            return False
        expected = before["body"][idx]["text"].replace(word, "", 1)
        return after["body"][idx]["text"] == expected and body_unchanged_except(before, after, {idx})

    return Call(
        args={"target": "search", "old_content": word, "content": ""},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_search_across(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    start = para_index_containing(view, "hardware on schedule.")
    end = para_index_containing(view, "Review the portal")
    if start is None or end is None:
        return None
    tok = token(rng, "Cross")

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if start >= len(after["body"]) or "cells" in after["body"][start]:
            return False
        start_text = before["body"][start]["text"]
        end_text = before["body"][end]["text"]
        expected = (
            start_text[: start_text.find("hardware on schedule.")]
            + tok
            + end_text[end_text.find("Review the portal") + len("Review the portal") :]
        )
        if after["body"][start]["text"] != expected or len(after["body"]) != len(before["body"]) - 1:
            return False
        return [comparable_block(b) for b in before["body"][:start]] == [
            comparable_block(b) for b in after["body"][:start]
        ] and [comparable_block(b) for b in before["body"][end + 1 :]] == [
            comparable_block(b) for b in after["body"][start + 1 :]
        ]

    return Call(
        args={"target": "search", "old_content": "hardware on schedule.\nReview the portal", "content": tok},
        allowed=Allowed(replaced=2, removed=1),
        landed=landed,
    )


def _make_occurrence(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    hits = [idx for idx, block in enumerate(view["body"]) if "cells" not in block and "widget" in block["text"]]
    if len(hits) < 2:
        return None
    occurrence = rng.choice((0, 1))
    idx = hits[occurrence]
    tok = token(rng, "Occ")

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if idx >= len(after["body"]) or "cells" in after["body"][idx]:
            return False
        expected = before["body"][idx]["text"].replace("widget", tok, 1)
        if after["body"][idx]["text"] != expected:
            return False
        other = hits[1 - occurrence]
        if other < len(after["body"]) and after["body"][other]["text"] != before["body"][other]["text"]:
            return False
        return body_unchanged_except(before, after, {idx})

    return Call(
        args={"target": "search", "old_content": "widget", "content": tok, "occurrence": occurrence},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_regex(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    idx = para_index_containing(view, "crimson")
    if idx is None:
        return None
    tok = token(rng, "Rex")

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if idx >= len(after["body"]) or "cells" in after["body"][idx]:
            return False
        expected = before["body"][idx]["text"].replace("crimson", tok, 1)
        return (
            after["body"][idx]["text"] == expected
            and "crimson" not in after["body"][idx]["text"]
            and body_unchanged_except(before, after, {idx})
        )

    return Call(
        args={"target": "search", "old_content": r"crim\w+", "content": tok, "regex": True},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_table_cell_search(number: bool) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    needle = "4242" if number else "Design"

    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        found = find_table_cell(view, needle)
        if found is None:
            return None
        table_idx, cell_pos, _cname = found
        tok = token(rng, "Num" if number else "Cell")

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            els = edited_cell_els(before, after, table_idx, cell_pos)
            if els is None:
                return False
            return len(els) == 1 and "cells" not in els[0] and els[0]["text"] == tok

        return Call(
            args={"target": "search", "old_content": needle, "content": tok},
            allowed=Allowed(replaced=1),
            landed=landed,
        )

    return make


def _make_region_search(region: str, phrase: str, stem: str) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        found = _region_index(view, region, phrase)
        if found is None:
            return None
        key, p_idx = found
        tok = token(rng, stem)

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            els = after["parts"][region]["regions"].get(key, [])
            b_els = before["parts"][region]["regions"].get(key, [])
            if p_idx >= len(els) or "cells" in els[p_idx]:
                return False
            expected = b_els[p_idx]["text"].replace(phrase, tok, 1)
            if els[p_idx]["text"] != expected:
                return False
            return all(
                comparable_block(b) == comparable_block(a)
                for i, (b, a) in enumerate(zip(b_els, els))
                if i != p_idx
            )

        return Call(
            args={"target": "search", "old_content": phrase, "content": tok},
            allowed=Allowed(parts=frozenset({region})),
            landed=landed,
        )

    return make


def _make_note_search(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    found = _note_index(view, "thirty days")
    if found is None:
        return None
    n_idx, p_idx = found
    tok = token(rng, "Note")

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if n_idx >= len(after["parts"]["notes"]):
            return False
        els = after["parts"]["notes"][n_idx][2]
        b_els = before["parts"]["notes"][n_idx][2]
        expected = b_els[p_idx]["text"].replace("thirty days", tok, 1)
        if els[p_idx]["text"] != expected:
            return False
        return all(
            comparable_block(b) == comparable_block(a)
            for i, (b, a) in enumerate(zip(b_els, els))
            if i != p_idx
        )

    return Call(
        args={"target": "search", "old_content": "thirty days", "content": tok},
        allowed=Allowed(replaced=1, parts=frozenset({"notes"})),
        landed=landed,
    )


def _make_frame_search(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    found = _frame_index(view, "Frame caption")
    if found is None:
        return None
    f_idx, p_idx = found
    tok = token(rng, "Frm")

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        b_els = frame_elements(before["parts"]["frames"][f_idx])
        expected = b_els[p_idx]["text"].replace("Frame caption", tok, 1)
        if f_idx >= len(after["parts"]["frames"]):
            return False
        els = frame_elements(after["parts"]["frames"][f_idx])
        return p_idx < len(els) and els[p_idx]["text"] == expected

    return Call(
        args={"target": "search", "old_content": "Frame caption", "content": tok},
        allowed=Allowed(replaced=1, parts=frozenset({"frames", "shapes"})),
        landed=landed,
    )


def _make_across_table(plain: bool) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        helper = view_call(view, "select_span")
        start, end = (
            ("Plain table lead.", "Plain table tail.")
            if plain
            else ("Transition paragraph between both tables.", "Closing summary for final approval.")
        )
        if helper is None or not helper(start, end):
            return None
        tok = token(rng, "TblSpan")
        new_text = f"{tok} across table."

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            if not plain:
                return False
            return _span_became(before, after, start, end, new_text)

        return Call(
            args={"target": "selection", "content": f"<p>{tok} across table.</p>"},
            allowed=Allowed(replaced=8, added=1, removed=4) if not plain else Allowed(replaced=5, added=1, removed=4),
            landed=landed,
            expect_refused=not plain,
        )

    return make


def _para_became(
    before: WriterSnap,
    after: WriterSnap,
    phrase: str,
    rewrite: Callable[[str], str],
) -> bool:
    idx = para_index_containing(before, phrase)
    if idx is None or idx >= len(after["body"]) or "cells" in after["body"][idx]:
        return False
    return after["body"][idx]["text"] == rewrite(before["body"][idx]["text"]) and body_unchanged_except(
        before, after, {idx}
    )


def _block_inserted_after(before: WriterSnap, after: WriterSnap, phrase: str, text: str) -> bool:
    idx = para_index_containing(before, phrase)
    if idx is None:
        return False
    return inserted_blocks_at(before, after, idx + 1, [text])


def _phrase_has_url(block: dict[str, Any], phrase: str, url: str) -> bool:
    """True when every text run covering *phrase* carries *url*."""
    start = block["text"].find(phrase)
    if start < 0:
        return False
    end = start + len(phrase)
    pos = 0
    for run in block.get("runs", []):
        if run[0] != "text":
            continue
        run_end = pos + len(run[2])
        if run_end > start and pos < end and dict(run[1]).get("HyperLinkURL") != url:
            return False
        pos = run_end
    return True


def _span_became(before: WriterSnap, after: WriterSnap, start_phrase: str, end_phrase: str, text: str) -> bool:
    start = para_index_containing(before, start_phrase)
    end = para_index_containing(before, end_phrase)
    if start is None or end is None or start >= len(after["body"]) or "cells" in after["body"][start]:
        return False
    start_text = before["body"][start]["text"]
    end_text = before["body"][end]["text"]
    # _select_span selects from the middle of each phrase through the middle of the other.
    start_cut = start_text.find(start_phrase) + max(1, len(start_phrase) // 2)
    end_cut = end_text.find(end_phrase) + max(1, len(end_phrase) // 2)
    expected = start_text[:start_cut] + text + end_text[end_cut:]
    if after["body"][start]["text"] != expected or len(after["body"]) != len(before["body"]) - (end - start):
        return False
    return [comparable_block(b) for b in before["body"][:start]] == [
        comparable_block(b) for b in after["body"][:start]
    ] and [comparable_block(b) for b in before["body"][end + 1 :]] == [
        comparable_block(b) for b in after["body"][start + 1 :]
    ]


def _selection_replace(
    name: str,
    *,
    allowed: Allowed,
    prepare: Callable[[WriterSnap, random.Random], str],
    select: Callable[[WriterSnap, str], bool],
    content_for: Callable[[str], Any],
    expect_text: Callable[[str, str, str, WriterSnap, WriterSnap], bool],
) -> Action[WriterSnap, Allowed]:
    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        if not view["body"]:
            return None
        phrase = prepare(view, rng)
        if not phrase or not select(view, phrase):
            return None
        text, tok = _size_text(rng, "Sel" if "Sel" in name or "replace" in name or "blocks" in name else "Ins")

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            return expect_text(text, tok, phrase, before, after)

        return Call(args={"target": "selection", "content": content_for(text)}, allowed=allowed, landed=landed)

    return Action(name, "apply_content", "text", make)


TEXT_ACTIONS: list[Action[WriterSnap, Allowed]] = [
    _insert_plain("insert text at the beginning", "beginning", allowed=Allowed(replaced=1, added=1)),
    _insert_blocks("insert blocks at the beginning", "beginning", Allowed(added=1)),
    _insert_table("insert a table at the beginning", "beginning", Allowed(added=1)),
    _insert_plain("insert text at the end", "end", allowed=Allowed(replaced=1, added=1)),
    _insert_blocks("insert blocks at the end", "end", Allowed(added=1)),
    _insert_table("insert a table at the end", "end", Allowed(added=2)),
    _insert_plain(
        "insert into an empty paragraph",
        "selection",
        allowed=Allowed(replaced=1, added=1),
        prepare=lambda view, _rng: bool(view_call(view, "select_empty") and view["select_empty"]()),
        fills_empty=True,
    ),
    _insert_plain(
        "insert text at the beginning into an empty paragraph",
        "beginning",
        allowed=Allowed(replaced=1, added=1),
        fills_empty=True,
    ),
    _insert_plain(
        "insert text at the end into an empty paragraph",
        "end",
        allowed=Allowed(replaced=1, added=1),
        fills_empty=True,
    ),
    _selection_replace(
        "insert inline at the caret",
        allowed=Allowed(replaced=1),
        prepare=lambda view, rng: rng.choice(("crimson", "portal", "billing")),
        select=lambda view, phrase: select_phrase(view, phrase, caret=True),
        content_for=lambda text: text,
        expect_text=lambda text, tok, phrase, before, after: _para_became(
            before, after, phrase, lambda old: old.replace(phrase, text + phrase, 1)
        ),
    ),
    _selection_replace(
        "insert blocks in the middle of a paragraph",
        allowed=Allowed(replaced=1, added=2),
        prepare=lambda view, rng: rng.choice(("crimson", "portal")),
        select=lambda view, phrase: select_phrase(view, phrase, caret=True, after=True),
        content_for=lambda text: f"<p>{text}</p>",
        expect_text=lambda text, tok, phrase, before, after: _block_inserted_after(before, after, phrase, text),
    ),
    _selection_replace(
        "insert after a selected inline picture",
        allowed=Allowed(replaced=1, added=1),
        prepare=lambda view, _rng: "Inline logo sits here.",
        select=lambda view, _phrase: bool(view_call(view, "select_graphic") and view["select_graphic"]("InlineLogo")),
        content_for=lambda text: text,
        expect_text=lambda text, tok, phrase, before, after: _para_became(
            before, after, phrase, lambda old: old + text
        ),
    ),
    _selection_replace(
        "replace a selection inline",
        allowed=Allowed(replaced=1),
        prepare=lambda view, rng: rng.choice(("crimson", "portal")),
        select=lambda view, phrase: select_phrase(view, phrase),
        content_for=lambda text: text,
        expect_text=lambda text, tok, phrase, before, after: _para_became(
            before, after, phrase, lambda old: old.replace(phrase, text, 1)
        ),
    ),
    _selection_replace(
        "replace whole selected paragraphs",
        allowed=Allowed(replaced=1, added=1),
        prepare=lambda view, _rng: "Standard widget billing applies each quarter.",
        select=lambda view, phrase: select_phrase(view, phrase),
        content_for=lambda text: f"<p>{text}</p>",
        expect_text=lambda text, tok, phrase, before, after: _para_became(before, after, phrase, lambda _old: text),
    ),
    _selection_replace(
        "replace from the middle of one paragraph to the middle of another",
        allowed=Allowed(replaced=2, added=1, removed=1),
        prepare=lambda view, _rng: "crimson hardware",
        select=lambda view, _phrase: bool(
            view_call(view, "select_span") and view["select_span"]("crimson hardware", "portal guide")
        ),
        content_for=lambda text: f"<p>{text}</p>",
        expect_text=lambda text, tok, phrase, before, after: _span_became(
            before, after, "crimson hardware", "portal guide", text
        ),
    ),
    Action("replace a selection across a table", "apply_content", "text", _make_across_table(False)),
    Action("replace a selection across a plain table", "apply_content", "text", _make_across_table(True)),
    Action("replace the full document starting with a paragraph", "apply_content", "text", _make_full_document("paragraph")),
    Action("replace the full document starting with a table", "apply_content", "text", _make_full_document("table")),
    Action("replace the full document starting with a section", "apply_content", "text", _make_full_document("section")),
    Action("search across paragraphs", "apply_content", "text", _make_search_across),
    Action("search delete", "apply_content", "text", _make_search_delete),
    _search_replace_word("search inline HTML", html="b"),
    _search_replace_word(
        "search whole paragraph by blocks",
        html="p",
        pick=lambda view, rng: (
            (idx, "Payment terms follow standard invoicing.")
            if (idx := para_index_containing(view, "Payment terms follow standard invoicing.")) is not None
            else None
        ),
    ),
    _search_replace_word(
        "search part of a paragraph by blocks",
        html="p",
        pick=lambda view, rng: (
            (idx, "standard invoicing")
            if (idx := para_index_containing(view, "standard invoicing")) is not None
            else None
        ),
    ),
    Action("search by occurrence", "apply_content", "text", _make_occurrence),
    Action("search by regex", "apply_content", "text", _make_regex),
    _search_replace_word("insert inline before a match", position="before"),
    _search_replace_word("insert inline after a match", position="after"),
    Action("search in a table cell", "apply_content", "text", _make_table_cell_search(False)),
    Action("search in a number cell", "apply_content", "text", _make_table_cell_search(True)),
    Action("search in the header", "apply_content", "text", _make_region_search("header", "Header Banner", "Hdr")),
    Action("search in the footer", "apply_content", "text", _make_region_search("footer", "Footer Notice", "Ftr")),
    Action("search in a footnote", "apply_content", "text", _make_note_search),
    Action("search in a frame", "apply_content", "text", _make_frame_search),
    Action("replace an anchor span inline", "apply_content", "text", _make_anchor_span(False)),
    Action("replace an anchor span with blocks", "apply_content", "text", _make_anchor_span(True)),
    Action("change a heading link target", "apply_content", "text", _make_hyperlink_url),
    _content_insert(
        "insert a picture",
        lambda rng, view: (
            f'<p><img src="{view.get("logo_url", "")}" width="32" height="32"/></p>' if view.get("logo_url") else "",
            token(rng, "Pic"),
        ),
        Allowed(added=1, parts=frozenset({"graphics", "shapes"})),
        lambda _tok, before, after: len(after["parts"]["graphics"]) == len(before["parts"]["graphics"]) + 1
        and [comparable_block(b) for b in before["body"]]
        == [comparable_block(b) for b in after["body"][: len(before["body"])]],
    ),
    _content_insert(
        "insert a TeX formula",
        lambda rng, view: ("<p>$E=mc^2$</p>", token(rng, "Tex")),
        Allowed(added=1, parts=frozenset({"embedded", "shapes"})),
        lambda _tok, before, after: len(after["parts"]["embedded"]) == len(before["parts"]["embedded"]) + 1,
    ),
    _content_insert(
        "insert a MathML formula",
        lambda rng, view: (
            '<p><math xmlns="http://www.w3.org/1998/Math/MathML"><mi>x</mi><mo>+</mo><mn>1</mn></math></p>',
            token(rng, "Mml"),
        ),
        Allowed(added=1, parts=frozenset({"embedded", "shapes"})),
        lambda _tok, before, after: len(after["parts"]["embedded"]) == len(before["parts"]["embedded"]) + 1,
    ),
    _content_insert(
        "insert a field",
        lambda rng, view: ((lambda tok: (f'<p>{tok} <span title="page-number"/></p>', tok))(token(rng, "Fld"))),
        Allowed(added=1),
        lambda tok, before, after: len(after["body"]) == len(before["body"]) + 1
        and "cells" not in after["body"][-1]
        and after["body"][-1]["text"].startswith(tok)
        and "\x00" in after["body"][-1]["text"]
        and [comparable_block(b) for b in before["body"]] == [comparable_block(b) for b in after["body"][:-1]],
    ),
    _content_insert(
        "insert a bookmark",
        lambda rng, view: (
            (lambda name: (f'<p><a id="{name}">marked</a> bookmark text.</p>', name))(f"AgentMark{rng.randrange(1000, 9999)}")
        ),
        Allowed(added=1, parts=frozenset({"bookmarks"})),
        lambda tok, before, after: tok in after["parts"]["bookmarks"]
        and tok not in before["parts"]["bookmarks"]
        and inserted_blocks_at(before, after, len(before["body"]), ["marked bookmark text."]),
    ),
    _content_insert(
        "insert a heading link",
        lambda rng, view: (
            (lambda tok: (f'<p><a href="#Milestones and Schedules|outline">{tok}</a></p>', tok))(token(rng, "Link"))
        ),
        Allowed(added=1),
        lambda tok, before, after: inserted_blocks_at(before, after, len(before["body"]), [tok])
        and any(
            dict(run[1]).get("HyperLinkURL") == "#Milestones and Schedules|outline"
            for run in after["body"][-1]["runs"]
            if run[0] == "text"
        ),
    ),
    _content_insert(
        "insert with data-lo-style",
        lambda rng, view: ((lambda tok: (f'<p data-lo-style="Heading1">{tok}</p>', tok))(token(rng, "Sty"))),
        Allowed(added=1),
        lambda tok, before, after: any(
            "cells" not in b and b["text"] == tok and b.get("ParaStyleName") == "Heading 1" for b in after["body"]
        )
        and len(after["body"]) == len(before["body"]) + 1,
    ),
    _content_insert(
        "insert with data-lo-para",
        lambda rng, view: ((lambda tok: (f'<p data-lo-para="text-align:center">{tok}</p>', tok))(token(rng, "Par"))),
        Allowed(added=1),
        lambda tok, before, after: any(
            "cells" not in b and b["text"] == tok and b.get("ParaAdjust") in (3, "center", "CENTER")
            for b in after["body"]
        )
        and len(after["body"]) == len(before["body"]) + 1,
    ),
    _content_insert(
        "insert a line break",
        lambda rng, view: ((lambda tok: (f"<p>{tok}<br/>next</p>", tok))(token(rng, "Brk"))),
        Allowed(added=1),
        lambda tok, before, after: inserted_blocks_at(before, after, len(before["body"]), [f"{tok}\nnext"]),
    ),
    _content_insert(
        "insert a tab",
        lambda rng, view: ((lambda tok: (f"<p>{tok}\tcol</p>", tok))(token(rng, "Tab"))),
        Allowed(added=1),
        lambda tok, before, after: inserted_blocks_at(before, after, len(before["body"]), [f"{tok}\tcol"]),
    ),
    _content_insert(
        "insert a nbsp",
        lambda rng, view: ((lambda tok: (f"<p>{tok}&nbsp;x</p>", tok))(token(rng, "Nbsp"))),
        Allowed(added=1),
        lambda tok, before, after: inserted_blocks_at(before, after, len(before["body"]), [f"{tok}\xa0x"]),
    ),
]
