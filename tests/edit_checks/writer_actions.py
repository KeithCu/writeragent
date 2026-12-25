# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""First 26 Writer edit actions for :mod:`tests.edit_checks` (pure Python, no UNO imports)."""

from __future__ import annotations

import html as html_mod
import random
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tests.edit_checks.core import Action, Call

WriterSnap = dict[str, Any]

_WORD_RE = re.compile(r"[A-Za-z]{4,}")
_CELL_NAME_RE = re.compile(r"^([A-Za-z]+)([0-9]+)$")
_TAG_OR_TEXT_RE = re.compile(r"(<[^>]+>|[^<]+)")
_BLOCK_HTML_RE = re.compile(r"<(p|h[1-6])\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class Allowed:
    """How many Writer body blocks may change, and which non-body parts may change."""

    replaced: int = 0
    added: int = 0
    removed: int = 0
    parts: frozenset[str] = frozenset()


NO_CHANGE = Allowed()


def comparable_block(block: dict[str, Any], *, for_save: bool = False) -> dict[str, Any]:
    """Strip transient names (table names, and .docx numbering style names during save checks)."""
    if "cells" not in block:
        # LibreOffice assigns synthetic WWNumN numbering style names on .docx reload, which can shift if lists change.
        if for_save and "NumberingStyleName" in block:
            return {k: v for k, v in block.items() if k != "NumberingStyleName"}
        return block
    out = {k: v for k, v in block.items() if k != "table_name"}
    out["cells"] = [
        (cname, cprops, [comparable_block(e, for_save=for_save) for e in els])
        for cname, cprops, els in block["cells"]
    ]
    return out


def _collect_block_texts(blocks: Sequence[dict[str, Any]], out: list[str]) -> None:
    for block in blocks:
        if "cells" in block:
            for _cname, _cprops, els in block["cells"]:
                _collect_block_texts(els, out)
        else:
            out.append(block["text"])


def all_searchable_texts(view: WriterSnap) -> list[str]:
    """Collect every searchable paragraph text across body, nested tables, notes, headers, and footers."""
    texts: list[str] = []
    _collect_block_texts(view["body"], texts)
    for _kind, _lbl, els in view["parts"]["notes"]:
        _collect_block_texts(els, texts)
    for region_part in ("header", "footer"):
        for els in view["parts"][region_part]["regions"].values():
            _collect_block_texts(els, texts)
    return texts


def field_spans(runs: Sequence[tuple[Any, ...]]) -> list[tuple[int, int]]:
    """Character ``(start, end)`` spans of ``TextField`` runs within a paragraph's text."""
    spans: list[tuple[int, int]] = []
    pos = 0
    for run in runs:
        kind = run[0]
        if kind == "text":
            pos += len(run[2])
        elif kind == "TextField":
            shown = run[2]
            if isinstance(shown, str) and shown:
                spans.append((pos, pos + len(shown)))
                pos += len(shown)
        elif kind not in ("Ruby", "object") and len(run) > 1 and isinstance(run[1], str):
            pos += len(run[1])
    return spans


def _protected_spans(view: WriterSnap) -> list[str]:
    comment_anchors = [anc for _auth, _cnt, _rep, anc, _rng in view["parts"]["comments"] if anc]
    bookmark_texts = [txt for _is_range, txt in view["parts"]["bookmarks"].values() if txt]
    return [*comment_anchors, *bookmark_texts]


def _overlaps_protected(text: str, protected: Sequence[str]) -> bool:
    return any(text in span or span in text for span in protected)


def unique_word_candidates(view: WriterSnap) -> list[tuple[int, str]]:
    """Return ``(body_idx, word)`` pairs for unique 4+ letter words in plain body paragraphs."""
    all_texts = all_searchable_texts(view)
    protected = _protected_spans(view)
    candidates: list[tuple[int, str]] = []
    for idx, block in enumerate(view["body"]):
        # Skip tables and paragraphs with footnotes/dynamic fields (\x00 markers) so search targets plain body text.
        if "cells" in block or "\x00" in block["text"]:
            continue
        spans = field_spans(block["runs"])
        for match in _WORD_RE.finditer(block["text"]):
            word = match.group(0)
            if sum(text.count(word) for text in all_texts) != 1:
                continue
            # LibreOffice search cannot match text inside or across a TextField run.
            if any(match.start() < end and start < match.end() for start, end in spans):
                continue
            # Avoid comment anchors and range bookmarks so replacing a word does not alter those parts.
            if _overlaps_protected(word, protected):
                continue
            candidates.append((idx, word))
    return candidates


def _plain_unique_paragraphs(
    view: WriterSnap,
    *,
    skip_lists: bool = True,
    skip_anchored: bool = False,
    skip_protected: bool = False,
    skip_non_text_runs: bool = False,
) -> list[tuple[int, dict[str, Any]]]:
    all_texts = all_searchable_texts(view)
    protected = _protected_spans(view) if skip_protected else ()
    out: list[tuple[int, dict[str, Any]]] = []
    for idx, block in enumerate(view["body"]):
        if "cells" in block or not block["text"] or "\x00" in block["text"]:
            continue
        if skip_lists and (block["ListLabelString"] or block["NumberingStyleName"]):
            continue
        if skip_anchored and block["anchored"]:
            continue
        if skip_non_text_runs and any(run[0] != "text" for run in block["runs"]):
            continue
        if skip_protected and _overlaps_protected(block["text"], protected):
            continue
        if sum(text.count(block["text"]) for text in all_texts) != 1:
            continue
        out.append((idx, block))
    return out


def _expected_replaced_runs(
    runs: Sequence[tuple[Any, ...]], word: str, replacement: str
) -> list[tuple[Any, ...]] | None:
    replaced = False
    out: list[tuple[Any, ...]] = []
    for run in runs:
        if not replaced and run[0] == "text" and word in run[2]:
            out.append(("text", run[1], run[2].replace(word, replacement, 1)))
            replaced = True
        else:
            out.append(run)
    return out if replaced else None


def _cell_row_col(cell_name: str) -> tuple[int, int] | None:
    match = _CELL_NAME_RE.match(cell_name)
    if match is None:
        return None
    letters, digits = match.group(1), match.group(2)
    # Writer names columns A..Z (0..25), a..z (26..51) in single-letter cells.
    col = 0
    for ch in letters:
        val = (ord(ch) - ord("A") + 1) if "A" <= ch <= "Z" else (ord(ch) - ord("a") + 27)
        col = col * 52 + val
    return int(digits) - 1, col - 1


def _body_tables(view: WriterSnap) -> list[tuple[int, dict[str, Any]]]:
    return [
        (idx, block)
        for idx, block in enumerate(view["body"])
        if "cells" in block and block["cells"] and block.get("table_name")
    ]


def _plain_cell_texts(table_block: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for _cname, _cprops, els in table_block["cells"]:
        out.append("\n".join(e["text"] for e in els if "cells" not in e))
    return out


def _strip_html_text(fragment: str) -> str:
    plain = "".join(part for part in _TAG_OR_TEXT_RE.findall(fragment) if not part.startswith("<"))
    return _WS_RE.sub(" ", html_mod.unescape(plain).replace("\xa0", " ")).strip()


def _replace_word_in_html_text(fragment: str, word: str, replacement: str) -> str | None:
    """Replace one occurrence of *word* in text nodes of *fragment*, never inside tags."""
    replaced = False
    pieces: list[str] = []
    for part in _TAG_OR_TEXT_RE.findall(fragment):
        if not replaced and not part.startswith("<") and word in part:
            pieces.append(part.replace(word, replacement, 1))
            replaced = True
        else:
            pieces.append(part)
    return "".join(pieces) if replaced else None


# --- Text actions (apply_content) -------------------------------------------


def make_replace_word(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    """Build a single-word search-and-replace call on a unique plain body word."""
    candidates = unique_word_candidates(view)
    if not candidates:
        return None
    target_idx, word = rng.choice(candidates)
    replacement = f"{word}Edited{rng.randrange(100, 999)}"
    expected_text = view["body"][target_idx]["text"].replace(word, replacement, 1)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if target_idx >= len(after["body"]) or "cells" in after["body"][target_idx]:
            return False
        before_para = before["body"][target_idx]
        after_para = after["body"][target_idx]
        if after_para["text"] != expected_text:
            return False
        if {k: v for k, v in before_para.items() if k not in ("text", "runs")} != {
            k: v for k, v in after_para.items() if k not in ("text", "runs")
        }:
            return False
        expected_runs = _expected_replaced_runs(before_para["runs"], word, replacement)
        if expected_runs is not None:
            return after_para["runs"] == expected_runs
        before_non_text = [r for r in before_para["runs"] if r[0] != "text"]
        after_non_text = [r for r in after_para["runs"] if r[0] != "text"]
        before_looks = {r[1] for r in before_para["runs"] if r[0] == "text"}
        after_looks = {r[1] for r in after_para["runs"] if r[0] == "text"}
        return before_non_text == after_non_text and after_looks <= before_looks

    return Call(
        args={"target": "search", "old_content": word, "content": replacement},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_rewrite_paragraph(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    get_content = view.get("get_content")
    if not callable(get_content):
        return None
    res = get_content()
    if not isinstance(res, dict) or res.get("status") != "ok":
        return None
    doc_html = res.get("content")
    if not isinstance(doc_html, str) or not doc_html:
        return None

    blocks_by_text: dict[str, str] = {}
    for match in _BLOCK_HTML_RE.finditer(doc_html):
        block_html = match.group(0)
        key = _strip_html_text(block_html)
        if key and key not in blocks_by_text:
            blocks_by_text[key] = block_html

    candidates: list[tuple[int, dict[str, Any], str, str]] = []
    for idx, block in _plain_unique_paragraphs(
        view, skip_lists=True, skip_anchored=True, skip_protected=True, skip_non_text_runs=True
    ):
        norm_text = _WS_RE.sub(" ", block["text"]).strip()
        block_html = blocks_by_text.get(norm_text)
        if block_html is None:
            continue
        words = _WORD_RE.findall(block["text"])
        for word in words:
            if block["text"].count(word) == 1:
                candidates.append((idx, block, block_html, word))
                break

    if not candidates:
        return None
    target_idx, block, block_html, word = rng.choice(candidates)
    replacement = f"{word}Rewritten{rng.randrange(100, 999)}"
    new_html = _replace_word_in_html_text(block_html, word, replacement)
    if new_html is None:
        return None
    expected_text = block["text"].replace(word, replacement, 1)
    expected_style = block["ParaStyleName"]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if len(after["body"]) != len(before["body"]) or "cells" in after["body"][target_idx]:
            return False
        after_para = after["body"][target_idx]
        return after_para["text"] == expected_text and after_para["ParaStyleName"] == expected_style

    return Call(
        args={"target": "search", "old_content": block["text"], "content": new_html},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_replace_all_matches(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    protected = _protected_spans(view)
    non_body_texts: list[str] = []
    for block in view["body"]:
        if "cells" in block:
            _collect_block_texts([block], non_body_texts)
    for _kind, _lbl, els in view["parts"]["notes"]:
        _collect_block_texts(els, non_body_texts)
    for region_part in ("header", "footer"):
        for els in view["parts"][region_part]["regions"].values():
            _collect_block_texts(els, non_body_texts)

    # Map each 4+ letter word to the body paragraphs containing it; reject words appearing in non-plain blocks or tables/notes/headers.
    word_blocks: dict[str, set[int]] = {}
    disqualified: set[str] = set()
    for idx, block in enumerate(view["body"]):
        if "cells" in block:
            continue
        text = block["text"]
        has_special = "\x00" in text
        spans = field_spans(block["runs"])
        for match in _WORD_RE.finditer(text):
            word = match.group(0)
            if (
                has_special
                or any(match.start() < end and start < match.end() for start, end in spans)
                or _overlaps_protected(word, protected)
            ):
                disqualified.add(word)
            else:
                word_blocks.setdefault(word, set()).add(idx)

    candidates: list[tuple[str, list[int]]] = []
    for word, idxs in sorted(word_blocks.items()):
        if word in disqualified or len(idxs) < 2:
            continue
        if any(word in t for t in non_body_texts):
            continue
        # Ensure word does not appear as a substring inside a longer word in another body paragraph.
        all_hits = {i for i, b in enumerate(view["body"]) if "cells" not in b and word in b["text"]}
        if all_hits != idxs:
            continue
        candidates.append((word, sorted(idxs)))

    if not candidates:
        return None
    word, target_idxs = rng.choice(candidates)
    replacement = f"{word}All{rng.randrange(100, 999)}"
    expected = {idx: view["body"][idx]["text"].replace(word, replacement) for idx in target_idxs}

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if len(after["body"]) != len(before["body"]):
            return False
        for idx, exp_text in expected.items():
            if "cells" in after["body"][idx] or after["body"][idx]["text"] != exp_text:
                return False
        return True

    return Call(
        args={
            "target": "search",
            "old_content": word,
            "content": replacement,
            "all_matches": True,
            "case_sensitive": True,
        },
        allowed=Allowed(replaced=len(target_idxs)),
        landed=landed,
    )


def _make_delete_paragraph(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    body = view["body"]
    if len(body) < 2:
        return None
    plain_by_idx = {
        idx: block
        for idx, block in _plain_unique_paragraphs(
            view, skip_lists=True, skip_anchored=True, skip_protected=True, skip_non_text_runs=True
        )
    }
    candidates: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for idx, block in plain_by_idx.items():
        prev_idx = idx - 1
        prev_block = plain_by_idx.get(prev_idx)
        if prev_block is None:
            continue
        # Require uniform character formatting on the preceding paragraph so cross-paragraph replacement keeps it intact.
        word_looks = {r[1] for r in prev_block["runs"] if r[0] == "text" and r[2].strip()}
        if len(word_looks) != 1:
            continue
        if idx + 1 < len(body) and "cells" in body[idx + 1] and prev_idx > 0 and "cells" in body[prev_idx - 1]:
            continue
        candidates.append((prev_idx, prev_block, block))
    if not candidates:
        return None
    prev_idx, prev_block, target_block = rng.choice(candidates)
    prev_text = prev_block["text"]
    target_text = target_block["text"]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return (
            len(after["body"]) == len(before["body"]) - 1
            and prev_idx < len(after["body"])
            and "cells" not in after["body"][prev_idx]
            and after["body"][prev_idx]["text"] == prev_text
            and all("cells" in b or b["text"] != target_text for b in after["body"])
        )

    return Call(
        args={"target": "search", "old_content": f"{prev_text}\n{target_text}", "content": prev_text},
        allowed=Allowed(removed=1),
        landed=landed,
    )


def _make_add_paragraph_before(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = _plain_unique_paragraphs(view, skip_lists=True)
    if not candidates:
        return None
    target_idx, block = rng.choice(candidates)
    anchor_text = block["text"]
    added_text = f"Before paragraph {rng.randrange(1000, 9999)}."

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return (
            len(after["body"]) == len(before["body"]) + 1
            and target_idx + 1 < len(after["body"])
            and "cells" not in after["body"][target_idx]
            and after["body"][target_idx]["text"] == added_text
            and "cells" not in after["body"][target_idx + 1]
            and after["body"][target_idx + 1]["text"] == anchor_text
        )

    return Call(
        args={
            "target": "search",
            "position": "before",
            "old_content": anchor_text,
            "content": f"<p>{added_text}</p>",
        },
        allowed=Allowed(added=1),
        landed=landed,
    )


def make_add_paragraph_after(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    """Build an ``apply_content`` call inserting one paragraph after a unique plain body paragraph."""
    candidates = _plain_unique_paragraphs(view, skip_lists=True)
    if not candidates:
        return None
    target_idx, block = rng.choice(candidates)
    anchor_text = block["text"]
    added_text = f"Inserted paragraph {rng.randrange(1000, 9999)}."

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        insert_idx = target_idx + 1
        return (
            len(after["body"]) == len(before["body"]) + 1
            and insert_idx < len(after["body"])
            and "cells" not in after["body"][insert_idx]
            and after["body"][insert_idx]["text"] == added_text
        )

    return Call(
        args={
            "target": "search",
            "position": "after",
            "old_content": anchor_text,
            "content": f"<p>{added_text}</p>",
        },
        allowed=Allowed(added=1),
        landed=landed,
    )


def _make_add_paragraph_start(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    if not view["body"]:
        return None
    added_text = f"Start paragraph {rng.randrange(1000, 9999)}."

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return (
            len(after["body"]) == len(before["body"]) + 1
            and "cells" not in after["body"][0]
            and after["body"][0]["text"] == added_text
        )

    return Call(
        args={"target": "beginning", "content": f"<p>{added_text}</p>"},
        allowed=Allowed(added=1),
        landed=landed,
    )


def _make_add_paragraph_end(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    if not view["body"]:
        return None
    added_text = f"End paragraph {rng.randrange(1000, 9999)}."

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return (
            len(after["body"]) == len(before["body"]) + 1
            and "cells" not in after["body"][-1]
            and after["body"][-1]["text"] == added_text
        )

    return Call(
        args={"target": "end", "content": f"<p>{added_text}</p>"},
        allowed=Allowed(added=1),
        landed=landed,
    )


def _make_add_heading_with_text(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = _plain_unique_paragraphs(view, skip_lists=True)
    if not candidates:
        return None
    target_idx, block = rng.choice(candidates)
    heading_text = f"Added Section {rng.randrange(100, 999)}"
    body_text = f"Section body text {rng.randrange(1000, 9999)}."

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        h_idx = target_idx + 1
        p_idx = target_idx + 2
        return (
            len(after["body"]) == len(before["body"]) + 2
            and p_idx < len(after["body"])
            and "cells" not in after["body"][h_idx]
            and "cells" not in after["body"][p_idx]
            and after["body"][h_idx]["text"] == heading_text
            and after["body"][h_idx]["ParaStyleName"] == "Heading 2"
            and after["body"][p_idx]["text"] == body_text
        )

    return Call(
        args={
            "target": "search",
            "position": "after",
            "old_content": block["text"],
            "content": [f"<h2>{heading_text}</h2>", f"<p>{body_text}</p>"],
        },
        allowed=Allowed(added=2),
        landed=landed,
    )


def _make_add_list(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = _plain_unique_paragraphs(view, skip_lists=True)
    if not candidates:
        return None
    target_idx, block = rng.choice(candidates)
    tag = rng.randrange(100, 999)
    item1 = f"Bullet entry one {tag}"
    item2 = f"Bullet entry two {tag}"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        i1, i2 = target_idx + 1, target_idx + 2
        return (
            len(after["body"]) == len(before["body"]) + 2
            and i2 < len(after["body"])
            and "cells" not in after["body"][i1]
            and "cells" not in after["body"][i2]
            and after["body"][i1]["text"] == item1
            and after["body"][i2]["text"] == item2
            and bool(after["body"][i1]["NumberingStyleName"] or after["body"][i1]["ListLabelString"])
            and bool(after["body"][i2]["NumberingStyleName"] or after["body"][i2]["ListLabelString"])
        )

    return Call(
        args={
            "target": "search",
            "position": "after",
            "old_content": block["text"],
            "content": f"<ul><li>{item1}</li><li>{item2}</li></ul>",
        },
        allowed=Allowed(added=2),
        landed=landed,
    )


def _make_add_table(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    body = view["body"]
    candidates = [
        (idx, block)
        for idx, block in _plain_unique_paragraphs(view, skip_lists=True)
        # Avoid inserting a table directly adjacent to an existing table so .docx export keeps them separate.
        if not (idx + 1 < len(body) and "cells" in body[idx + 1])
    ]
    if not candidates:
        candidates = _plain_unique_paragraphs(view, skip_lists=True)
    if not candidates:
        return None
    target_idx, block = rng.choice(candidates)
    tag = rng.randrange(100, 999)
    cells = (f"ColA {tag}", f"ColB {tag}", f"ValA {tag}", f"ValB {tag}")

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        t_idx = target_idx + 1
        if len(after["body"]) != len(before["body"]) + 1 or t_idx >= len(after["body"]):
            return False
        tbl = after["body"][t_idx]
        if "cells" not in tbl or tbl["rows"] != 2 or tbl["cols"] != 2:
            return False
        return _plain_cell_texts(tbl) == list(cells)

    return Call(
        args={
            "target": "search",
            "position": "after",
            "old_content": block["text"],
            "content": (
                f"<table><tr><td>{cells[0]}</td><td>{cells[1]}</td></tr>"
                f"<tr><td>{cells[2]}</td><td>{cells[3]}</td></tr></table>"
            ),
        },
        allowed=Allowed(added=1),
        landed=landed,
    )


# --- Table actions ----------------------------------------------------------


def make_set_table_cell(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    """Build a ``table_set_cell`` call targeting a plain cell (no nested table) of a body table."""
    choices: list[tuple[int, dict[str, Any], int, str]] = []
    for table_idx, table_block in _body_tables(view):
        for cell_pos, (cname, _cprops, els) in enumerate(table_block["cells"]):
            if any("cells" in el for el in els):
                continue
            choices.append((table_idx, table_block, cell_pos, cname))
    if not choices:
        return None
    table_idx, table_block, cell_pos, cell_name = rng.choice(choices)
    new_text = f"CellVal {rng.randrange(100, 999)}"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if table_idx >= len(after["body"]) or "cells" not in after["body"][table_idx]:
            return False
        before_tbl = comparable_block(before["body"][table_idx])
        after_tbl = comparable_block(after["body"][table_idx])
        b_cells = before_tbl["cells"]
        a_cells = after_tbl["cells"]
        if len(b_cells) != len(a_cells) or cell_pos >= len(a_cells) or a_cells[cell_pos][0] != cell_name:
            return False
        if {k: v for k, v in before_tbl.items() if k != "cells"} != {
            k: v for k, v in after_tbl.items() if k != "cells"
        }:
            return False
        els = a_cells[cell_pos][2]
        if not (len(els) == 1 and "cells" not in els[0] and els[0]["text"] == new_text):
            return False
        for idx, (b_cell, a_cell) in enumerate(zip(b_cells, a_cells)):
            if idx == cell_pos:
                if b_cell[:2] != a_cell[:2]:
                    return False
            elif b_cell != a_cell:
                return False
        return True

    return Call(
        args={"name": table_block["table_name"], "cell": cell_name, "text": new_text},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_insert_row(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    tables = _body_tables(view)
    if not tables:
        return None
    table_idx, table_block = rng.choice(tables)
    row_idx = rng.randrange(table_block["rows"] + 1)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if table_idx >= len(after["body"]) or "cells" not in after["body"][table_idx]:
            return False
        b_tbl = before["body"][table_idx]
        a_tbl = after["body"][table_idx]
        return a_tbl["rows"] == b_tbl["rows"] + 1 and a_tbl["cols"] == b_tbl["cols"]

    return Call(
        args={"action": "insert", "axis": "row", "name": table_block["table_name"], "index": row_idx},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _deletable_bands(table_block: dict[str, Any], axis: str) -> list[int]:
    count = table_block["rows"] if axis == "row" else table_block["cols"]
    if count < 2:
        return []
    blocked: set[int] = set()
    for cname, _cprops, els in table_block["cells"]:
        if any("cells" in el for el in els):
            coords = _cell_row_col(cname)
            if coords is None:
                return []
            blocked.add(coords[0] if axis == "row" else coords[1])
    return [i for i in range(count) if i not in blocked]


def _make_delete_row(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    choices: list[tuple[int, dict[str, Any], int]] = []
    for table_idx, table_block in _body_tables(view):
        for row_idx in _deletable_bands(table_block, "row"):
            choices.append((table_idx, table_block, row_idx))
    if not choices:
        return None
    table_idx, table_block, row_idx = rng.choice(choices)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if table_idx >= len(after["body"]) or "cells" not in after["body"][table_idx]:
            return False
        b_tbl = before["body"][table_idx]
        a_tbl = after["body"][table_idx]
        return a_tbl["rows"] == b_tbl["rows"] - 1 and a_tbl["cols"] == b_tbl["cols"]

    return Call(
        args={"action": "delete", "axis": "row", "name": table_block["table_name"], "index": row_idx},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_insert_column(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    tables = _body_tables(view)
    if not tables:
        return None
    table_idx, table_block = rng.choice(tables)
    col_idx = rng.randrange(table_block["cols"] + 1)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if table_idx >= len(after["body"]) or "cells" not in after["body"][table_idx]:
            return False
        b_tbl = before["body"][table_idx]
        a_tbl = after["body"][table_idx]
        return a_tbl["cols"] == b_tbl["cols"] + 1 and a_tbl["rows"] == b_tbl["rows"]

    return Call(
        args={"action": "insert", "axis": "column", "name": table_block["table_name"], "index": col_idx},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_delete_column(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    choices: list[tuple[int, dict[str, Any], int]] = []
    for table_idx, table_block in _body_tables(view):
        for col_idx in _deletable_bands(table_block, "column"):
            choices.append((table_idx, table_block, col_idx))
    if not choices:
        return None
    table_idx, table_block, col_idx = rng.choice(choices)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if table_idx >= len(after["body"]) or "cells" not in after["body"][table_idx]:
            return False
        b_tbl = before["body"][table_idx]
        a_tbl = after["body"][table_idx]
        return a_tbl["cols"] == b_tbl["cols"] - 1 and a_tbl["rows"] == b_tbl["rows"]

    return Call(
        args={"action": "delete", "axis": "column", "name": table_block["table_name"], "index": col_idx},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_insert_table_in_cell(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    choices: list[tuple[int, dict[str, Any], int, str]] = []
    for table_idx, table_block in _body_tables(view):
        for cell_pos, (cname, _cprops, els) in enumerate(table_block["cells"]):
            if any("cells" in el for el in els):
                continue
            choices.append((table_idx, table_block, cell_pos, cname))
    if not choices:
        return None
    table_idx, table_block, cell_pos, cell_name = rng.choice(choices)
    tag = rng.randrange(100, 999)
    data = [[f"SubA {tag}", f"SubB {tag}"], [f"SubC {tag}", f"SubD {tag}"]]
    flat = [data[0][0], data[0][1], data[1][0], data[1][1]]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if table_idx >= len(after["body"]) or "cells" not in after["body"][table_idx]:
            return False
        b_tbl = comparable_block(before["body"][table_idx])
        a_tbl = comparable_block(after["body"][table_idx])
        if len(b_tbl["cells"]) != len(a_tbl["cells"]) or a_tbl["cells"][cell_pos][0] != cell_name:
            return False
        for idx, (b_cell, a_cell) in enumerate(zip(b_tbl["cells"], a_tbl["cells"])):
            if idx != cell_pos and b_cell != a_cell:
                return False
        nested = [el for el in a_tbl["cells"][cell_pos][2] if "cells" in el]
        return (
            len(nested) == 1
            and nested[0]["rows"] == 2
            and nested[0]["cols"] == 2
            and _plain_cell_texts(nested[0]) == flat
        )

    return Call(
        args={
            "rows": 2,
            "columns": 2,
            "parent": table_block["table_name"],
            "cell": cell_name,
            "data": data,
        },
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_delete_table(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    tables = _body_tables(view)
    if not tables:
        return None
    table_idx, table_block = rng.choice(tables)
    table_name = table_block["table_name"]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return (
            len(after["body"]) == len(before["body"]) - 1
            and all(b.get("table_name") != table_name for b in after["body"])
        )

    return Call(
        args={"name": table_name},
        allowed=Allowed(removed=1),
        landed=landed,
    )


# --- Look actions -----------------------------------------------------------


def _make_apply_paragraph_style(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates: list[tuple[int, dict[str, Any], str]] = []
    for idx, block in _plain_unique_paragraphs(
        view, skip_lists=True, skip_anchored=True, skip_protected=True, skip_non_text_runs=True
    ):
        for style in ("Heading 2", "Heading 3", "Text body"):
            if block["ParaStyleName"] != style:
                candidates.append((idx, block, style))
                break
    if not candidates:
        return None
    target_idx, block, target_style = rng.choice(candidates)
    para_text = block["text"]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if len(after["body"]) != len(before["body"]) or "cells" in after["body"][target_idx]:
            return False
        after_para = after["body"][target_idx]
        return after_para["text"] == para_text and after_para["ParaStyleName"] == target_style

    return Call(
        args={
            "style": target_style,
            "family": "ParagraphStyles",
            "target": "search",
            "old_content": para_text,
        },
        allowed=Allowed(replaced=1),
        landed=landed,
    )


_FORMAT_COLOR_HEX = "#C00000"
_FORMAT_COLOR_INT = 0xC00000


def _make_format_word_directly(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates: list[tuple[int, str]] = []
    for idx, word in unique_word_candidates(view):
        runs = view["body"][idx]["runs"]
        already = any(
            run[0] == "text"
            and word in run[2]
            and dict(run[1]).get("CharWeight", 100.0) >= 150.0
            and dict(run[1]).get("CharColor") == _FORMAT_COLOR_INT
            for run in runs
        )
        if not already:
            candidates.append((idx, word))
    if not candidates:
        return None
    target_idx, word = rng.choice(candidates)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if len(after["body"]) != len(before["body"]) or "cells" in after["body"][target_idx]:
            return False
        after_para = after["body"][target_idx]
        if after_para["text"] != before["body"][target_idx]["text"]:
            return False
        for run in after_para["runs"]:
            if run[0] == "text" and word in run[2]:
                look = dict(run[1])
                if look.get("CharWeight", 100.0) >= 150.0 and look.get("CharColor") == _FORMAT_COLOR_INT:
                    return True
        return False

    return Call(
        args={
            "target": "search",
            "old_content": word,
            "properties": {"CharWeight": 150, "CharColor": _FORMAT_COLOR_HEX},
        },
        allowed=Allowed(replaced=1),
        landed=landed,
    )


# --- Header and footer actions ----------------------------------------------


def make_set_header_text(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    """Build a ``page_set_header_footer_text`` call replacing the first page style's header text."""
    style = view["first_page_style"] or "Standard"
    new_text = f"Updated header {rng.randrange(1000, 9999)}"
    region_key = f"{style}/HeaderText"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        before_hdr = before["parts"]["header"]
        after_hdr = after["parts"]["header"]
        els = after_hdr["regions"].get(region_key)
        if not (bool(els) and len(els) == 1 and "cells" not in els[0] and els[0]["text"] == new_text):
            return False
        if {k: v for k, v in before_hdr["on"].items() if k != style} != {
            k: v for k, v in after_hdr["on"].items() if k != style
        }:
            return False
        prefix = f"{style}/"
        return {k: v for k, v in before_hdr["regions"].items() if not k.startswith(prefix)} == {
            k: v for k, v in after_hdr["regions"].items() if not k.startswith(prefix)
        }

    return Call(
        args={"style": style, "region": "header", "content": f"<p>{new_text}</p>"},
        allowed=Allowed(parts=frozenset({"header"})),
        landed=landed,
    )


def _make_put_table_in_header(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    style = view["first_page_style"] or "Standard"
    tag = rng.randrange(100, 999)
    left, right = f"HdrLeft {tag}", f"HdrRight {tag}"
    region_key = f"{style}/HeaderText"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        before_hdr = before["parts"]["header"]
        after_hdr = after["parts"]["header"]
        els = after_hdr["regions"].get(region_key, [])
        tables = [el for el in els if "cells" in el]
        if len(tables) != 1 or tables[0]["rows"] != 1 or tables[0]["cols"] != 2:
            return False
        if _plain_cell_texts(tables[0]) != [left, right]:
            return False
        if {k: v for k, v in before_hdr["on"].items() if k != style} != {
            k: v for k, v in after_hdr["on"].items() if k != style
        }:
            return False
        prefix = f"{style}/"
        return {k: v for k, v in before_hdr["regions"].items() if not k.startswith(prefix)} == {
            k: v for k, v in after_hdr["regions"].items() if not k.startswith(prefix)
        }

    return Call(
        args={
            "style": style,
            "region": "header",
            "content": f"<table><tr><td>{left}</td><td>{right}</td></tr></table>",
        },
        allowed=Allowed(parts=frozenset({"header"})),
        landed=landed,
    )


def _make_change_word_in_footer(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    style = view["first_page_style"] or "Standard"
    footer = view["parts"]["footer"]
    if not footer["on"].get(style):
        return None
    region_key = f"{style}/FooterText"
    els = footer["regions"].get(region_key, [])
    region_texts = [e["text"] for e in els if "cells" not in e]
    candidates: list[tuple[int, str]] = []
    for p_idx, block in enumerate(els):
        if "cells" in block:
            continue
        spans = field_spans(block["runs"])
        for match in _WORD_RE.finditer(block["text"]):
            word = match.group(0)
            if sum(t.count(word) for t in region_texts) != 1:
                continue
            if any(match.start() < end and start < match.end() for start, end in spans):
                continue
            candidates.append((p_idx, word))
    if not candidates:
        return None
    p_idx, word = rng.choice(candidates)
    replacement = f"{word}Ftr{rng.randrange(100, 999)}"
    expected_text = els[p_idx]["text"].replace(word, replacement, 1)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        b_els = before["parts"]["footer"]["regions"].get(region_key, [])
        a_els = after["parts"]["footer"]["regions"].get(region_key, [])
        if len(a_els) != len(b_els) or "cells" in a_els[p_idx]:
            return False
        if a_els[p_idx]["text"] != expected_text:
            return False
        for i, (b_el, a_el) in enumerate(zip(b_els, a_els)):
            if i != p_idx and comparable_block(b_el) != comparable_block(a_el):
                return False
        return True

    return Call(
        args={"style": style, "region": "footer", "old_content": word, "content": replacement},
        allowed=Allowed(parts=frozenset({"footer"})),
        landed=landed,
    )


# --- Notes and more actions -------------------------------------------------


def _make_add_footnote(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = unique_word_candidates(view)
    if not candidates:
        return None
    target_idx, word = rng.choice(candidates)
    note_text = f"Added footnote text {rng.randrange(1000, 9999)}."

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        b_notes = before["parts"]["notes"]
        a_notes = after["parts"]["notes"]
        if len(a_notes) != len(b_notes) + 1:
            return False
        has_note = any(
            kind == "Footnotes" and len(els) == 1 and "cells" not in els[0] and els[0]["text"] == note_text
            for kind, _lbl, els in a_notes
        )
        if not has_note or target_idx >= len(after["body"]) or "cells" in after["body"][target_idx]:
            return False
        b_fn_count = sum(1 for r in before["body"][target_idx]["runs"] if r[0] == "Footnote")
        a_fn_count = sum(1 for r in after["body"][target_idx]["runs"] if r[0] == "Footnote")
        return a_fn_count == b_fn_count + 1

    return Call(
        args={"note": "footnote", "text": note_text, "insert_after": word},
        allowed=Allowed(replaced=1, parts=frozenset({"notes"})),
        landed=landed,
    )


def make_add_comment(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    """Build a ``comment_add`` call anchoring a comment to a unique plain body word."""
    candidates = unique_word_candidates(view)
    if not candidates:
        return None
    _idx, word = rng.choice(candidates)
    note = f"Comment note {rng.randrange(1000, 9999)}"
    author = "Reviewer"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        before_comments = before["parts"]["comments"]
        after_comments = after["parts"]["comments"]
        return len(after_comments) == len(before_comments) + 1 and (author, note, False, word, True) in after_comments

    return Call(
        args={"search": word, "content": note, "author": author},
        allowed=Allowed(parts=frozenset({"comments"})),
        landed=landed,
    )


def _make_insert_page_break(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates = [
        (idx, block)
        for idx, block in _plain_unique_paragraphs(view, skip_lists=True)
        if idx > 0 and block.get("BreakType") != "PAGE_BEFORE"
    ]
    if not candidates:
        return None
    target_idx, block = rng.choice(candidates)
    para_text = block["text"]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if len(after["body"]) != len(before["body"]) or "cells" in after["body"][target_idx]:
            return False
        after_para = after["body"][target_idx]
        return after_para["text"] == para_text and after_para.get("BreakType") == "PAGE_BEFORE"

    return Call(
        args={"before_text": para_text},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


# --- Plain list of the first 26 Writer edit actions -------------------------

ACTIONS: list[Action[WriterSnap, Allowed]] = [
    # Text (apply_content)
    Action("replace a word", "apply_content", "text", make_replace_word),
    Action("rewrite one paragraph", "apply_content", "text", _make_rewrite_paragraph),
    Action("replace all matches", "apply_content", "text", _make_replace_all_matches),
    Action("delete a paragraph", "apply_content", "text", _make_delete_paragraph),
    Action("add a paragraph before", "apply_content", "text", _make_add_paragraph_before),
    Action("add a paragraph after", "apply_content", "text", make_add_paragraph_after),
    Action("add a paragraph at the start", "apply_content", "text", _make_add_paragraph_start),
    Action("add a paragraph at the end", "apply_content", "text", _make_add_paragraph_end),
    Action("add a heading with text", "apply_content", "text", _make_add_heading_with_text),
    Action("add a list", "apply_content", "text", _make_add_list),
    Action("add a table", "apply_content", "text", _make_add_table),
    # Tables
    Action("set a cell", "table_set_cell", "tables", make_set_table_cell),
    Action("insert a row", "table_manage_structure", "tables", _make_insert_row),
    Action("delete a row", "table_manage_structure", "tables", _make_delete_row),
    Action("insert a column", "table_manage_structure", "tables", _make_insert_column),
    Action("delete a column", "table_manage_structure", "tables", _make_delete_column),
    Action("insert a table in a cell", "table_insert", "tables", _make_insert_table_in_cell),
    Action("delete the table", "table_delete", "tables", _make_delete_table),
    # Look
    Action("apply a paragraph style", "apply_style", "look", _make_apply_paragraph_style),
    Action("format a word directly", "style_format_text", "look", _make_format_word_directly),
    # Header and footer
    Action("set the header text", "page_set_header_footer_text", "header_footer", make_set_header_text),
    Action("put a table in the header", "page_set_header_footer_text", "header_footer", _make_put_table_in_header),
    Action("change one word in the footer", "page_replace_header_footer_text", "header_footer", _make_change_word_in_footer),
    # Notes and more
    Action("add a footnote", "footnote_insert", "notes", _make_add_footnote),
    Action("add a comment", "comment_add", "notes", make_add_comment),
    Action("insert a page break", "page_insert_break", "notes", _make_insert_page_break),
]

ACTIONS_BY_NAME: dict[str, Action[WriterSnap, Allowed]] = {action.name: action for action in ACTIONS}
AREAS: tuple[str, ...] = tuple(dict.fromkeys(action.area for action in ACTIONS))
