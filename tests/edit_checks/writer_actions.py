# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""First 26 Writer edit actions for :mod:`tests.edit_checks` (pure Python, no UNO imports)."""

from __future__ import annotations

import random
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from tests.edit_checks.core import Action, Call, CheckName
from tests.writer.html_blocks import block_span_for, replace_in_html_text

WriterSnap = dict[str, Any]
_GridCell = tuple[dict[str, Any], list[dict[str, Any]]]
# How a header replace treats one header table; ``writer._header_table_kind`` decides it from the raw snapshot.
HeaderTableKind = Literal["plain", "formatted", "unpreservable"]

_BAND_BASE_IGNORE = frozenset({"table_name", "cells", "cell_names", "rows", "cols", "HeaderRowCount"})
_ROW_BAND_IGNORE = _BAND_BASE_IGNORE | frozenset({"row_props"})
_COL_BAND_IGNORE = _BAND_BASE_IGNORE | frozenset({"TableColumnSeparators"})

_WORD_RE = re.compile(r"[A-Za-z]{4,}")
_CELL_NAME_RE = re.compile(r"^([A-Za-z]+)([0-9]+)$")
_MARKER_RE = re.compile(r"\x00[^\x00]*\x00")


@dataclass(frozen=True)
class Allowed:
    """How many Writer body blocks may change, and which non-body parts may change."""

    replaced: int = 0
    added: int = 0
    removed: int = 0
    parts: frozenset[str] = frozenset()
    # The snapshot before the edit without what it deletes; non-body parts are compared against it.
    lost_before: WriterSnap | None = field(default=None, compare=False)


NO_CHANGE = Allowed()

# Single known-failures table shared by Writer edit-check UNO suites.
# Any listed entry that starts passing fails classification until removed.
KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("rewrite one paragraph", "landed"): (
        "HTML carries only the RGB value, so rewriting a paragraph from its exported HTML turns a theme color into a fixed one"
    ),
}


def comparable_block(block: dict[str, Any], *, for_save: bool = False) -> dict[str, Any]:
    """Strip transient names (table names, and .docx numbering style names during save checks)."""
    if "cells" not in block:
        if not for_save:
            return block
        # LibreOffice assigns synthetic WWNumN numbering style names on .docx reload, which can shift if lists change.
        out = {k: v for k, v in block.items() if k != "NumberingStyleName"}
        # A .docx save can drop the tab behind a note's number, which starts the note's text.
        if any(run[0] == "Footnote" for run in out.get("runs", ())):
            out["runs"] = [("Footnote", run[1].lstrip("\t")) if run[0] == "Footnote" else run for run in out["runs"]]
        return out
    out = {k: v for k, v in block.items() if k != "table_name"}
    out["cells"] = [
        (cname, cprops, [comparable_block(e, for_save=for_save) for e in els])
        for cname, cprops, els in block["cells"]
    ]
    return out


def _paragraphs_in_blocks(blocks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten *blocks* to their paragraphs, descending into table cells."""
    out: list[dict[str, Any]] = []
    for block in blocks:
        if "cells" in block:
            for _cname, _cprops, els in block["cells"]:
                out.extend(_paragraphs_in_blocks(els))
        else:
            out.append(block)
    return out


def _story_paragraphs(view: WriterSnap, body_blocks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Paragraphs of *body_blocks*, then of every note, header, footer, and text frame."""
    out = _paragraphs_in_blocks(body_blocks)
    for _kind, _lbl, els in view["parts"]["notes"]:
        out.extend(_paragraphs_in_blocks(els))
    frames = list(view["parts"]["frames"])
    for region_part in ("header", "footer"):
        for els in view["parts"][region_part]["regions"].values():
            out.extend(_paragraphs_in_blocks(els))
        # A frame anchored in a header or footer is stored with that region's objects.
        for objs in view["parts"][region_part]["objects"].values():
            frames.extend(obj for kind, obj in objs if kind == "frame")
    for _anchor, _props, els in frames:
        out.extend(_paragraphs_in_blocks(els))
    return out


def _paragraphs_outside_body_text(view: WriterSnap) -> list[dict[str, Any]]:
    """Paragraphs in body table cells, notes, headers, footers, and frames (all but top-level body paragraphs)."""
    return _story_paragraphs(view, [block for block in view["body"] if "cells" in block])


def all_searchable_texts(view: WriterSnap) -> list[str]:
    """Collect every searchable paragraph text across body, nested tables, notes, headers, footers, and frames."""
    return [para["text"] for para in _story_paragraphs(view, view["body"])]


def field_spans(
    runs: Sequence[tuple[Any, ...]],
    *,
    include_form_fields: bool = False,
    initial_form_depth: int = 0,
) -> tuple[list[tuple[int, int]], int]:
    """Character ``(start, end)`` spans of ``TextField`` runs (and optionally form fields) within a paragraph's text."""
    spans: list[tuple[int, int]] = []
    pos = 0
    form_depth = initial_form_depth
    form_start = 0
    for run in runs:
        kind = run[0]
        if kind == "TextFieldStart":
            if form_depth == 0:
                form_start = pos
            form_depth += 1
            if len(run) > 1 and isinstance(run[1], str):
                pos += len(run[1])
        elif kind == "TextFieldEnd":
            if len(run) > 1 and isinstance(run[1], str):
                pos += len(run[1])
            if form_depth > 0:
                form_depth -= 1
                if form_depth == 0 and include_form_fields and pos > form_start:
                    spans.append((form_start, pos))
        elif kind == "TextFieldStartEnd":
            shown = run[1] if len(run) > 1 and isinstance(run[1], str) else ""
            if include_form_fields and shown:
                spans.append((pos, pos + len(shown)))
            pos += len(shown)
        elif kind == "text":
            pos += len(run[2])
        elif kind == "TextField":
            shown = run[2]
            if isinstance(shown, str) and shown:
                spans.append((pos, pos + len(shown)))
                pos += len(shown)
        elif kind not in ("Ruby", "object") and len(run) > 1 and isinstance(run[1], str):
            pos += len(run[1])
    if include_form_fields and form_depth > 0 and pos > form_start:
        spans.append((form_start, pos))
    return spans, form_depth


def _marker_spans(text: str) -> list[tuple[int, int]]:
    """Character ``(start, end)`` spans of ``\\x00...\\x00`` dynamic-field/footnote markers."""
    return [(m.start(), m.end()) for m in _MARKER_RE.finditer(text)]


def _comment_anchors(view: WriterSnap) -> list[str]:
    return [anc for _auth, _cnt, _par, _res, anc, _rng in view["parts"]["comments"] if anc]


def _bookmark_texts(view: WriterSnap) -> list[str]:
    return [txt for _is_range, txt in view["parts"]["bookmarks"].values() if txt]


def _protected_char_spans(para_text: str, anchors: Sequence[str]) -> list[tuple[int, int]]:
    """Character ``(start, end)`` spans where any anchor line fragment occurs in *para_text*.

    Splitting on ``\\n`` protects comments and range bookmarks that span multiple paragraphs;
    a one-letter anchor fragment only trims candidate targets conservatively.
    """
    spans: list[tuple[int, int]] = []
    for anchor in anchors:
        for part in anchor.split("\n"):
            if not part:
                continue
            start = 0
            while True:
                pos = para_text.find(part, start)
                if pos < 0:
                    break
                spans.append((pos, pos + len(part)))
                start = pos + 1
    return spans


def _ranges_overlap(start: int, end: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(start < s_end and s_start < end for s_start, s_end in spans)


def _is_index_block(view: WriterSnap, idx: int) -> bool:
    """True when body block *idx* sits inside a Writer document index (e.g. Table of Contents)."""
    return view["body_sections"][idx] == "<index>"


def unique_word_candidates(view: WriterSnap, *, skip_form_fields: bool = False) -> list[tuple[int, str]]:
    """Return ``(body_idx, word)`` pairs for unique 4+ letter words in plain body paragraphs."""
    all_texts = all_searchable_texts(view)
    protected = [*_comment_anchors(view), *_bookmark_texts(view)]
    candidates: list[tuple[int, str]] = []
    form_depth = 0
    for idx, block in enumerate(view["body"]):
        if "cells" in block:
            form_depth = 0
            continue
        f_spans, form_depth = field_spans(
            block["runs"],
            include_form_fields=skip_form_fields,
            initial_form_depth=form_depth,
        )
        # Skip index blocks (TOC) and paragraphs with footnotes/dynamic fields (\x00 markers).
        if _is_index_block(view, idx) or "\x00" in block["text"]:
            continue
        blocked = [*f_spans, *_protected_char_spans(block["text"], protected)]
        for match in _WORD_RE.finditer(block["text"]):
            word = match.group(0)
            if sum(text.count(word) for text in all_texts) != 1:
                continue
            # Avoid TextField runs, form fields (when requested), comment anchors, and range bookmarks by character span.
            if _ranges_overlap(match.start(), match.end(), blocked):
                continue
            candidates.append((idx, word))
    return candidates


def _plain_unique_paragraphs(
    view: WriterSnap,
    *,
    skip_lists: bool = True,
    skip_anchored: bool = False,
    skip_comments: bool = False,
    skip_bookmarks: bool = False,
    skip_non_text_runs: bool = False,
) -> list[tuple[int, dict[str, Any]]]:
    all_texts = all_searchable_texts(view)
    anchors: list[str] = []
    if skip_comments:
        anchors.extend(_comment_anchors(view))
    if skip_bookmarks:
        anchors.extend(_bookmark_texts(view))
    out: list[tuple[int, dict[str, Any]]] = []
    for idx, block in enumerate(view["body"]):
        if "cells" in block or _is_index_block(view, idx) or not block["text"] or "\x00" in block["text"]:
            continue
        if skip_lists and (block["ListLabelString"] or block["NumberingStyleName"]):
            continue
        if skip_anchored and block["anchored"]:
            continue
        if skip_non_text_runs and any(run[0] != "text" for run in block["runs"]):
            continue
        if anchors and _protected_char_spans(block["text"], anchors):
            continue
        if sum(text.count(block["text"]) for text in all_texts) != 1:
            continue
        out.append((idx, block))
    return out


# --- Shared landed helpers (paragraphs and table grids) ---------------------


def _para_unchanged_except(
    before_para: dict[str, Any],
    after_para: dict[str, Any],
    ignore_keys: frozenset[str],
) -> bool:
    return {k: v for k, v in before_para.items() if k not in ignore_keys} == {
        k: v for k, v in after_para.items() if k not in ignore_keys
    }


def _merge_text_runs(runs: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    out: list[tuple[Any, ...]] = []
    for run in runs:
        if run[0] == "text":
            if not run[2]:
                continue
            if out and out[-1][:2] == ("text", run[1]):
                out[-1] = ("text", run[1], out[-1][2] + run[2])
            else:
                out.append(run)
        else:
            out.append(run)
    return out


def _expected_replaced_runs(
    runs: Sequence[tuple[Any, ...]], word: str, replacement: str, *, replace_all: bool = False
) -> list[tuple[Any, ...]] | None:
    replaced = False
    out: list[tuple[Any, ...]] = []
    for run in runs:
        if run[0] == "text" and word in run[2] and (replace_all or not replaced):
            new_seg = run[2].replace(word, replacement) if replace_all else run[2].replace(word, replacement, 1)
            out.append(("text", run[1], new_seg))
            replaced = True
        else:
            out.append(run)
    return out if replaced else None


def _expected_formatted_runs(
    runs: Sequence[tuple[Any, ...]],
    word: str,
    updates: Mapping[str, Any],
) -> list[tuple[Any, ...]] | None:
    """Return *runs* with *updates* applied only to the first occurrence of *word*."""
    replaced = False
    raw_out: list[tuple[Any, ...]] = []
    for run in runs:
        if not replaced and run[0] == "text" and word in run[2]:
            pre, post = run[2].split(word, 1)
            if pre:
                raw_out.append(("text", run[1], pre))
            new_look = dict(run[1])
            new_look.update(updates)
            if "CharColor" in updates:
                new_look.pop("CharColorTheme", None)
            raw_out.append(("text", tuple(sorted(new_look.items())), word))
            if post:
                raw_out.append(("text", run[1], post))
            replaced = True
        else:
            raw_out.append(run)
    return _merge_text_runs(raw_out) if replaced else None


def _expected_footnote_runs(
    runs: Sequence[tuple[Any, ...]],
    word: str,
    note_text: str,
) -> list[tuple[Any, ...]] | None:
    """Return *runs* with ``('Footnote', note_text)`` inserted immediately after *word*."""
    inserted = False
    raw_out: list[tuple[Any, ...]] = []
    for run in runs:
        if not inserted and run[0] == "text" and word in run[2]:
            pre, post = run[2].split(word, 1)
            raw_out.append(("text", run[1], pre + word))
            raw_out.append(("Footnote", note_text))
            if post:
                raw_out.append(("text", run[1], post))
            inserted = True
        else:
            raw_out.append(run)
    return _merge_text_runs(raw_out) if inserted else None


def _para_matches_word_replace(
    before_para: dict[str, Any],
    after_para: dict[str, Any],
    word: str,
    replacement: str,
    *,
    replace_all: bool = False,
) -> bool:
    expected_text = (
        before_para["text"].replace(word, replacement)
        if replace_all
        else before_para["text"].replace(word, replacement, 1)
    )
    if after_para["text"] != expected_text:
        return False
    if not _para_unchanged_except(before_para, after_para, frozenset({"text", "runs"})):
        return False
    expected_runs = _expected_replaced_runs(before_para["runs"], word, replacement, replace_all=replace_all)
    if expected_runs is not None:
        return after_para["runs"] == expected_runs
    before_non_text = [r for r in before_para["runs"] if r[0] != "text"]
    after_non_text = [r for r in after_para["runs"] if r[0] != "text"]
    before_looks = {r[1] for r in before_para["runs"] if r[0] == "text"}
    after_looks = {r[1] for r in after_para["runs"] if r[0] == "text"}
    return before_non_text == after_non_text and after_looks <= before_looks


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


def _table_cell_grid(table_block: dict[str, Any]) -> list[list[_GridCell]] | None:
    """Project a rectangular table's cells into a ``rows x cols`` grid of ``(look, comparable elements)``."""
    rows, cols = table_block["rows"], table_block["cols"]
    grid: list[list[_GridCell | None]] = [[None] * cols for _r in range(rows)]
    for cname, cprops, els in table_block["cells"]:
        coords = _cell_row_col(cname)
        if coords is None:
            return None
        r, c = coords
        if not (0 <= r < rows and 0 <= c < cols) or grid[r][c] is not None:
            return None
        # Leave cell borders out: LibreOffice moves the outer border onto the new edge cells on a
        # correct edit (inserting or deleting row 0 changes TopBorder on the neighbouring row;
        # inserting after or deleting the last column changes RightBorder on the column beside it).
        # BackColor and VertOrient stay the same.
        look = {k: v for k, v in cprops.items() if not k.endswith("Border")}
        grid[r][c] = (look, [comparable_block(e) for e in els])
    if any(cell is None for row in grid for cell in row):
        return None
    return [[cell for cell in row if cell is not None] for row in grid]


def _table_pair(
    before: WriterSnap,
    after: WriterSnap,
    table_idx: int,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    if (
        table_idx >= len(before["body"])
        or table_idx >= len(after["body"])
        or "cells" not in before["body"][table_idx]
        or "cells" not in after["body"][table_idx]
    ):
        return None
    return before["body"][table_idx], after["body"][table_idx]


def _band_grids(
    before: WriterSnap,
    after: WriterSnap,
    table_idx: int,
    *,
    axis: Literal["row", "column"],
) -> tuple[list[list[_GridCell]], list[list[_GridCell]]] | None:
    """Return ``(before_grid, after_grid)`` when the table at *table_idx* kept its settings and rectangular grid."""
    pair = _table_pair(before, after, table_idx)
    if pair is None:
        return None
    before_tbl, after_tbl = pair
    ignore = _COL_BAND_IGNORE if axis == "column" else _ROW_BAND_IGNORE
    if not _para_unchanged_except(before_tbl, after_tbl, ignore):
        return None
    b_hdr = before_tbl.get("HeaderRowCount")
    a_hdr = after_tbl.get("HeaderRowCount")
    if b_hdr != a_hdr:
        if not (isinstance(b_hdr, int) and isinstance(a_hdr, int)):
            return None
        # SwTable::GetRowsToRepeat (sw/inc/swtable.hxx:200) clamps reported header rows to the
        # table's row count, so deleting or re-inserting a row when every row is a header changes
        # HeaderRowCount on its own; a tool dropping header rows with rows to spare still fails.
        if min(b_hdr, after_tbl["rows"]) != min(a_hdr, before_tbl["rows"]):
            return None
    b_grid = _table_cell_grid(before_tbl)
    a_grid = _table_cell_grid(after_tbl)
    if b_grid is None or a_grid is None:
        return None
    return b_grid, a_grid


def _edited_cell_els(
    before: WriterSnap,
    after: WriterSnap,
    table_idx: int,
    cell_pos: int,
) -> list[dict[str, Any]] | None:
    """Return the edited cell's comparable elements after an edit, or ``None`` if anything else in the table changed."""
    pair = _table_pair(before, after, table_idx)
    if pair is None:
        return None
    before_tbl = comparable_block(pair[0])
    after_tbl = comparable_block(pair[1])
    if not _para_unchanged_except(before_tbl, after_tbl, frozenset({"cells"})):
        return None
    b_cells = before_tbl["cells"]
    a_cells = after_tbl["cells"]
    if len(b_cells) != len(a_cells) or cell_pos >= len(a_cells):
        return None
    for idx, (b_cell, a_cell) in enumerate(zip(b_cells, a_cells)):
        if idx == cell_pos:
            if b_cell[:2] != a_cell[:2]:
                return None
        elif b_cell != a_cell and not (b_cell[0] == a_cell[0] and _is_recalculated_cell(b_cell[1:], a_cell[1:])):
            return None
    return a_cells[cell_pos][2]


def _is_formula_cell(props: Mapping[str, Any]) -> bool:
    return props.get("ctype") == "FORMULA"


def _is_recalculated_cell(before: tuple[Any, ...], after: tuple[Any, ...]) -> bool:
    """True when only the shown value of a formula cell changed: a total follows the cells an edit writes.

    *before* and *after* are ``(properties, elements)`` of one cell.
    """
    before_props, before_els = before
    after_props, after_els = after
    if not _is_formula_cell(before_props) or before_props != after_props or len(before_els) != len(after_els):
        return False
    return all(
        _para_unchanged_except(b, a, frozenset({"text", "runs"}))
        and [run[:-1] for run in b["runs"]] == [run[:-1] for run in a["runs"]]
        for b, a in zip(before_els, after_els, strict=True)
    )


def _same_kept_cells(expected: Sequence[Sequence[_GridCell]], grid: Sequence[Sequence[_GridCell]]) -> bool:
    """True when *grid* holds the *expected* cells; a total may follow the row or column that was deleted."""
    return [len(row) for row in grid] == [len(row) for row in expected] and all(
        a == b or _is_recalculated_cell(b, a)
        for expected_row, row in zip(expected, grid, strict=True)
        for b, a in zip(expected_row, row, strict=True)
    )


def _is_empty_cell(els: Sequence[dict[str, Any]]) -> bool:
    return len(els) == 1 and "cells" not in els[0] and els[0]["text"] == ""


def _body_tables(view: WriterSnap) -> list[tuple[int, dict[str, Any]]]:
    return [
        (idx, block)
        for idx, block in enumerate(view["body"])
        if "cells" in block and block["cells"] and block.get("table_name")
    ]


def _grid_body_tables(view: WriterSnap) -> list[tuple[int, dict[str, Any]]]:
    """Body tables whose cells form a rectangular grid; merged/split tables are skipped because row/col landed compares grids."""
    return [(idx, block) for idx, block in _body_tables(view) if _table_cell_grid(block) is not None]


def _plain_cell_texts(table_block: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for _cname, _cprops, els in table_block["cells"]:
        out.append("\n".join(e["text"] for e in els if "cells" not in e))
    return out


# --- Text actions (apply_content) -------------------------------------------


def make_replace_word(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    """Build a single-word search-and-replace call on a unique plain body word."""
    candidates = unique_word_candidates(view)
    if not candidates:
        return None
    target_idx, word = rng.choice(candidates)
    replacement = f"{word}Edited{rng.randrange(100, 999)}"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if target_idx >= len(after["body"]) or "cells" in after["body"][target_idx]:
            return False
        return _para_matches_word_replace(before["body"][target_idx], after["body"][target_idx], word, replacement)

    return Call(
        args={"target": "search", "old_content": word, "content": replacement},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_rewrite_paragraph(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    bookmarks = _bookmark_texts(view)
    candidates: list[tuple[int, dict[str, Any], str]] = []
    # Skip paragraphs holding comments: apply_content refuses replacing across annotations by design (OBJECT_IN_REPLACE_RANGE).
    for idx, block in _plain_unique_paragraphs(
        view, skip_lists=True, skip_anchored=False, skip_comments=True, skip_bookmarks=False, skip_non_text_runs=True
    ):
        bm_spans = _protected_char_spans(block["text"], bookmarks)
        for match in _WORD_RE.finditer(block["text"]):
            word = match.group(0)
            if block["text"].count(word) != 1:
                continue
            # Keep range bookmark text unchanged so Allowed(replaced=1) stays accurate.
            if _ranges_overlap(match.start(), match.end(), bm_spans):
                continue
            candidates.append((idx, block, word))
            break

    if not candidates:
        return None

    get_content = view.get("get_content")
    if not callable(get_content):
        raise RuntimeError("rewrite one paragraph requires view['get_content']")
    res = get_content()
    if not isinstance(res, dict) or res.get("status") != "ok":
        raise RuntimeError(f"get_content failed: {res!r}")
    doc_html = res.get("content")
    if not isinstance(doc_html, str) or not doc_html:
        raise RuntimeError(f"get_content returned empty HTML: {res!r}")

    target_idx, block, word = rng.choice(candidates)
    span = block_span_for(doc_html, block["text"])
    if span is None:
        raise RuntimeError(f"get_content HTML did not contain paragraph {block['text']!r}")
    _start, _end, block_html = span
    replacement = f"{word}Rewritten{rng.randrange(100, 999)}"
    new_html = replace_in_html_text(block_html, word, replacement)
    if new_html is None:
        raise RuntimeError(f"word {word!r} not found in exported paragraph HTML {block_html!r}")

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if len(after["body"]) != len(before["body"]) or "cells" in after["body"][target_idx]:
            return False
        return _para_matches_word_replace(before["body"][target_idx], after["body"][target_idx], word, replacement)

    return Call(
        args={"target": "search", "old_content": block["text"], "content": new_html},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_replace_all_matches(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    protected = [*_comment_anchors(view), *_bookmark_texts(view)]
    non_body_texts = [para["text"] for para in _paragraphs_outside_body_text(view)]

    # Map each 4+ letter word to the body paragraphs containing it; reject words appearing in index/TOC blocks, non-plain blocks, or tables/notes/headers/frames.
    word_blocks: dict[str, set[int]] = {}
    disqualified: set[str] = set()
    for idx, block in enumerate(view["body"]):
        if "cells" in block:
            continue
        text = block["text"]
        if _is_index_block(view, idx):
            for match in _WORD_RE.finditer(text):
                disqualified.add(match.group(0))
            continue
        has_special = "\x00" in text
        blocked = [*field_spans(block["runs"])[0], *_protected_char_spans(text, protected)]
        for match in _WORD_RE.finditer(text):
            word = match.group(0)
            if has_special or _ranges_overlap(match.start(), match.end(), blocked):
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

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if len(after["body"]) != len(before["body"]):
            return False
        for idx in target_idxs:
            if "cells" in after["body"][idx]:
                return False
            if not _para_matches_word_replace(
                before["body"][idx], after["body"][idx], word, replacement, replace_all=True
            ):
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
    prev_by_idx = {
        idx: block
        for idx, block in _plain_unique_paragraphs(view, skip_lists=True, skip_non_text_runs=True)
    }
    deletable_by_idx = {
        idx: block
        for idx, block in _plain_unique_paragraphs(
            view,
            skip_lists=True,
            skip_anchored=True,
            skip_comments=True,
            skip_bookmarks=True,
            skip_non_text_runs=True,
        )
    }
    candidates: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for idx, block in deletable_by_idx.items():
        prev_idx = idx - 1
        prev_block = prev_by_idx.get(prev_idx)
        if prev_block is None:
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
            and comparable_block(after["body"][prev_idx]) == comparable_block(before["body"][prev_idx])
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


def _is_empty_para(block: dict[str, Any]) -> bool:
    return "cells" not in block and block["text"] == "" and not block["runs"]


def _make_add_paragraph_start(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    if not view["body"]:
        return None
    added_text = f"Start paragraph {rng.randrange(1000, 9999)}."
    args = {"target": "beginning", "content": f"<p>{added_text}</p>"}
    # A body starting with a document index (TOC) is inside a protected index section and refuses by design.
    if _is_index_block(view, 0):
        return Call(
            args=args,
            allowed=NO_CHANGE,
            landed=lambda _b, _a: False,
            expect_refused=True,
            expect_code="PROTECTED_SECTION",
        )
    # apply_content target="beginning" writes into an empty first paragraph rather than inserting a second one.
    reuses_empty = view["body_starts_empty"]
    expected_delta = 0 if reuses_empty else 1

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return (
            len(after["body"]) == len(before["body"]) + expected_delta
            and "cells" not in after["body"][0]
            and after["body"][0]["text"] == added_text
        )

    return Call(
        args=args,
        allowed=Allowed(replaced=1) if reuses_empty else Allowed(added=1),
        landed=landed,
    )


def _make_add_paragraph_end(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    if not view["body"]:
        return None
    added_text = f"End paragraph {rng.randrange(1000, 9999)}."
    # apply_content target="end" writes into an empty last paragraph rather than inserting a second one.
    reuses_empty = view["body_ends_empty"]
    expected_delta = 0 if reuses_empty else 1

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return (
            len(after["body"]) == len(before["body"]) + expected_delta
            and "cells" not in after["body"][-1]
            and after["body"][-1]["text"] == added_text
        )

    return Call(
        args={"target": "end", "content": f"<p>{added_text}</p>"},
        allowed=Allowed(replaced=1) if reuses_empty else Allowed(added=1),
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
        # Skip paragraphs directly before a table: inserting a table right before another table adds an extra paragraph block in Writer.
        if not (idx + 1 < len(body) and "cells" in body[idx + 1])
    ]
    if not candidates:
        return None
    target_idx, block = rng.choice(candidates)
    # Writer cannot end a text body with a table (plugin/writer/html_replace.py), so inserting after the last block adds a trailing empty paragraph.
    is_last = target_idx == len(body) - 1
    # Writer may also put an empty paragraph between a new table and a page break.
    before_break = not is_last and body[target_idx + 1].get("BreakType") == "PAGE_BEFORE"
    tag = rng.randrange(100, 999)
    cells = (f"ColA {tag}", f"ColB {tag}", f"ValA {tag}", f"ValB {tag}")

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        t_idx = target_idx + 1
        added = len(after["body"]) - len(before["body"])
        if added not in ((2,) if is_last else (1, 2) if before_break else (1,)) or t_idx >= len(after["body"]):
            return False
        tbl = after["body"][t_idx]
        if "cells" not in tbl or tbl["rows"] != 2 or tbl["cols"] != 2:
            return False
        if _plain_cell_texts(tbl) != list(cells):
            return False
        if added == 2:
            tail = after["body"][t_idx + 1]
            if "cells" in tail or tail["text"] != "":
                return False
        return True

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
        allowed=Allowed(added=2 if is_last or before_break else 1),
        landed=landed,
    )


# --- Table actions ----------------------------------------------------------


def _has_field(block: dict[str, Any]) -> bool:
    return any(run[0] in ("TextField", "TextFieldStart", "TextFieldStartEnd") for run in block.get("runs", ()))


def make_set_table_cell(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    """Build a ``table_set_cell`` call targeting a plain cell (no nested table) of a body table."""
    choices: list[tuple[int, dict[str, Any], int, str]] = []
    for table_idx, table_block in _body_tables(view):
        for cell_pos, (cname, _cprops, els) in enumerate(table_block["cells"]):
            # table_set_cell refuses to overwrite a field such as a mail merge field.
            if any("cells" in el or _has_field(el) for el in els):
                continue
            choices.append((table_idx, table_block, cell_pos, cname))
    if not choices:
        return None
    table_idx, table_block, cell_pos, cell_name = rng.choice(choices)
    new_text = f"CellVal {rng.randrange(100, 999)}"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        els = _edited_cell_els(before, after, table_idx, cell_pos)
        if els is None:
            return False
        return len(els) == 1 and "cells" not in els[0] and els[0]["text"] == new_text

    return Call(
        args={"name": table_block["table_name"], "cell": cell_name, "text": new_text},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_insert_row(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    tables = _grid_body_tables(view)
    if not tables:
        return None
    table_idx, table_block = rng.choice(tables)
    row_idx = rng.randrange(table_block["rows"] + 1)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        grids = _band_grids(before, after, table_idx, axis="row")
        if grids is None:
            return False
        b_grid, a_grid = grids
        if len(a_grid) != len(b_grid) + 1:
            return False
        b_props = before["body"][table_idx]["row_props"]
        a_props = after["body"][table_idx]["row_props"]
        return (
            all(_is_empty_cell(cell[1]) for cell in a_grid[row_idx])
            and a_grid[:row_idx] + a_grid[row_idx + 1 :] == b_grid
            and len(a_props) == len(b_props) + 1
            and a_props[:row_idx] + a_props[row_idx + 1 :] == b_props
        )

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


def _before_without_band(view: WriterSnap, table_block: dict[str, Any], axis: int, index: int) -> WriterSnap:
    """The snapshot without what sits in row (*axis* 0) or column (*axis* 1) *index* of *table_block*."""
    names = [
        cname
        for cname, _cprops, _els in table_block["cells"]
        if (coords := _cell_row_col(cname)) is not None and coords[axis] == index
    ]
    return view["before_without_cells"](table_block["table_name"], names)


def _make_delete_row(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    choices: list[tuple[int, dict[str, Any], int]] = []
    for table_idx, table_block in _grid_body_tables(view):
        for row_idx in _deletable_bands(table_block, "row"):
            choices.append((table_idx, table_block, row_idx))
    if not choices:
        return None
    table_idx, table_block, row_idx = rng.choice(choices)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        grids = _band_grids(before, after, table_idx, axis="row")
        if grids is None:
            return False
        b_grid, a_grid = grids
        b_props = before["body"][table_idx]["row_props"]
        a_props = after["body"][table_idx]["row_props"]
        return (
            _same_kept_cells(b_grid[:row_idx] + b_grid[row_idx + 1 :], a_grid)
            and a_props == b_props[:row_idx] + b_props[row_idx + 1 :]
        )

    return Call(
        args={"action": "delete", "axis": "row", "name": table_block["table_name"], "index": row_idx},
        allowed=Allowed(replaced=1, lost_before=_before_without_band(view, table_block, 0, row_idx)),
        landed=landed,
    )


def _make_insert_column(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    tables = _grid_body_tables(view)
    if not tables:
        return None
    table_idx, table_block = rng.choice(tables)
    col_idx = rng.randrange(table_block["cols"] + 1)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        grids = _band_grids(before, after, table_idx, axis="column")
        if grids is None:
            return False
        b_grid, a_grid = grids
        if len(a_grid) != len(b_grid):
            return False
        for b_row, a_row in zip(b_grid, a_grid):
            if len(a_row) != len(b_row) + 1:
                return False
            if not _is_empty_cell(a_row[col_idx][1]) or a_row[:col_idx] + a_row[col_idx + 1 :] != b_row:
                return False
        return True

    return Call(
        args={"action": "insert", "axis": "column", "name": table_block["table_name"], "index": col_idx},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_delete_column(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    choices: list[tuple[int, dict[str, Any], int]] = []
    for table_idx, table_block in _grid_body_tables(view):
        for col_idx in _deletable_bands(table_block, "column"):
            choices.append((table_idx, table_block, col_idx))
    if not choices:
        return None
    table_idx, table_block, col_idx = rng.choice(choices)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        grids = _band_grids(before, after, table_idx, axis="column")
        if grids is None:
            return False
        b_grid, a_grid = grids
        if len(a_grid) != len(b_grid):
            return False
        return _same_kept_cells([row[:col_idx] + row[col_idx + 1 :] for row in b_grid], a_grid)

    return Call(
        args={"action": "delete", "axis": "column", "name": table_block["table_name"], "index": col_idx},
        allowed=Allowed(replaced=1, lost_before=_before_without_band(view, table_block, 1, col_idx)),
        landed=landed,
    )


def _make_insert_table_in_cell(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    choices: list[tuple[int, dict[str, Any], int, str]] = []
    for table_idx, table_block in _body_tables(view):
        for cell_pos, cell in enumerate(table_block["cells"]):
            # A nested table takes the place of the formula that works out the cell's value.
            if any("cells" in el for el in cell[2]) or _is_formula_cell(cell[1]):
                continue
            choices.append((table_idx, table_block, cell_pos, cell[0]))
    if not choices:
        return None
    table_idx, table_block, cell_pos, cell_name = rng.choice(choices)
    tag = rng.randrange(100, 999)
    data = [[f"SubA {tag}", f"SubB {tag}"], [f"SubC {tag}", f"SubD {tag}"]]
    flat = [data[0][0], data[0][1], data[1][0], data[1][1]]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        after_els = _edited_cell_els(before, after, table_idx, cell_pos)
        if after_els is None:
            return False
        before_host = [comparable_block(e) for e in before["body"][table_idx]["cells"][cell_pos][2]]
        n_host = len(before_host)
        # When the cell ends with an empty paragraph, Writer places the nested table in its slot
        # (with a trailing empty paragraph after it) rather than appending past it.
        candidate_positions = [n_host]
        if before_host and _is_empty_para(before_host[-1]):
            candidate_positions.insert(0, n_host - 1)
        table_pos = next(
            (
                pos
                for pos in candidate_positions
                if len(after_els) > pos and after_els[:pos] == before_host[:pos] and "cells" in after_els[pos]
            ),
            None,
        )
        if table_pos is None:
            return False
        nested = after_els[table_pos]
        if not (
            nested["rows"] == 2
            and nested["cols"] == 2
            and _plain_cell_texts(nested) == flat
        ):
            return False
        # Writer appends an empty trailing paragraph when a nested table is inserted at cell end.
        tail = after_els[table_pos + 1 :]
        return not tail or _is_empty_cell(tail)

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
    lost_before = view["before_without_cells"](table_name, [cname for cname, _cprops, _els in table_block["cells"]])

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        return len(after["body"]) == len(before["body"]) - 1 and all(
            b.get("table_name") != table_name for b in after["body"]
        )

    return Call(
        args={"name": table_name},
        allowed=Allowed(removed=1, lost_before=lost_before),
        landed=landed,
    )


# --- Look actions -----------------------------------------------------------


def _visible_style_color(val: Any) -> int | None:
    """Normalise a style's ``CharColor`` to the visible-run representation (``None`` for automatic/black)."""
    return val if isinstance(val, int) and not isinstance(val, bool) and val not in (-1, 0) else None


def _nonspace_char_prop(runs: Sequence[tuple[Any, ...]], prop: str) -> list[Any]:
    """Per-non-whitespace-character *prop* value across text runs (``None`` when unset).

    Blanks are left out because a trailing blank appears in the snapshot only while underlined,
    struck out, or shaded (``tests/writer/roundtrip.py``), so a style change can add or remove it.
    """
    values: list[Any] = []
    for run in runs:
        if run[0] != "text":
            continue
        val = dict(run[1]).get(prop)
        for ch in run[2]:
            if not ch.isspace():
                values.append(val)
    return values


def _make_apply_paragraph_style(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    candidates: list[tuple[int, dict[str, Any], str]] = []
    for idx, block in _plain_unique_paragraphs(
        view, skip_lists=True, skip_anchored=True, skip_comments=True, skip_bookmarks=True, skip_non_text_runs=True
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
        before_para = before["body"][target_idx]
        after_para = after["body"][target_idx]
        if after_para["text"] != para_text or after_para["ParaStyleName"] != target_style:
            return False
        if after_para["anchored"] != before_para["anchored"]:
            return False
        before_non_text = [r for r in before_para["runs"] if r[0] != "text"]
        after_non_text = [r for r in after_para["runs"] if r[0] != "text"]
        if before_non_text != after_non_text:
            return False
        after_text_from_runs = "".join(r[2] for r in after_para["runs"] if r[0] == "text")
        if after_text_from_runs != para_text:
            return False
        # Default clear_direct="style_props" clears only font name and size, so links and direct colour
        # must survive. Adjacent runs may merge when cleared fonts or the new style's bold/italic align.
        if _nonspace_char_prop(before_para["runs"], "HyperLinkURL") != _nonspace_char_prop(
            after_para["runs"], "HyperLinkURL"
        ):
            return False
        para_styles = before["parts"].get("styles", {}).get("ParagraphStyles", {})
        old_style_color = _visible_style_color(para_styles.get(before_para["ParaStyleName"], {}).get("CharColor"))
        new_style_color = _visible_style_color(para_styles.get(target_style, {}).get("CharColor"))
        before_colors = _nonspace_char_prop(before_para["runs"], "CharColor")
        after_colors = _nonspace_char_prop(after_para["runs"], "CharColor")
        if len(before_colors) != len(after_colors):
            return False
        # _visible_look (tests/writer/roundtrip.py) drops black and automatic colour alike, so direct black
        # looks inherited; accept either the unchanged colour or the new style's colour where before matches
        # the old style's colour, and keep every other character strict.
        for b_col, a_col in zip(before_colors, after_colors):
            if b_col == old_style_color:
                if a_col not in (b_col, new_style_color):
                    return False
            elif a_col != b_col:
                return False
        return True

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
    plain_candidates: list[tuple[int, str]] = []
    themed_candidates: list[tuple[int, str]] = []
    for idx, word in unique_word_candidates(view):
        runs = view["body"][idx]["runs"]
        already = any(
            run[0] == "text"
            and word in run[2]
            and dict(run[1]).get("CharWeight", 100.0) >= 150.0
            and dict(run[1]).get("CharColor") == _FORMAT_COLOR_INT
            for run in runs
        )
        if already:
            continue
        is_themed = any(run[0] == "text" and word in run[2] and "CharColorTheme" in dict(run[1]) for run in runs)
        if is_themed:
            themed_candidates.append((idx, word))
        else:
            plain_candidates.append((idx, word))
    candidates = plain_candidates or themed_candidates
    if not candidates:
        return None
    target_idx, word = rng.choice(candidates)
    updates = {"CharWeight": 150.0, "CharColor": _FORMAT_COLOR_INT}

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if len(after["body"]) != len(before["body"]) or "cells" in after["body"][target_idx]:
            return False
        before_para = before["body"][target_idx]
        after_para = after["body"][target_idx]
        if not _para_unchanged_except(before_para, after_para, frozenset({"runs"})):
            return False
        expected_runs = _expected_formatted_runs(before_para["runs"], word, updates)
        return expected_runs is not None and after_para["runs"] == expected_runs

    return Call(
        args={
            "target": "search",
            "old_content": word,
            "properties": {"CharWeight": 150, "CharColor": _FORMAT_COLOR_HEX},
        },
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_format_themed_word_directly(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    body_candidates: list[tuple[int, str]] = []
    heading_candidates: list[tuple[int, str]] = []
    for idx, word in unique_word_candidates(view):
        block = view["body"][idx]
        runs = block["runs"]
        has_theme = any(
            run[0] == "text"
            and word in run[2]
            and "CharColorTheme" in dict(run[1])
            and dict(run[1]).get("CharColor") != _FORMAT_COLOR_INT
            for run in runs
        )
        if not has_theme:
            continue
        if str(block.get("ParaStyleName", "")).startswith("Heading"):
            heading_candidates.append((idx, word))
        else:
            body_candidates.append((idx, word))
    candidates = body_candidates or heading_candidates
    if not candidates:
        return None
    target_idx, word = rng.choice(candidates)
    updates = {"CharColor": _FORMAT_COLOR_INT}

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        if len(after["body"]) != len(before["body"]) or "cells" in after["body"][target_idx]:
            return False
        before_para = before["body"][target_idx]
        after_para = after["body"][target_idx]
        if not _para_unchanged_except(before_para, after_para, frozenset({"runs"})):
            return False
        expected_runs = _expected_formatted_runs(before_para["runs"], word, updates)
        return expected_runs is not None and after_para["runs"] == expected_runs

    return Call(
        args={
            "target": "search",
            "old_content": word,
            "properties": {"CharColor": _FORMAT_COLOR_HEX},
        },
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _without_color(props: Any) -> dict[str, Any]:
    return {k: v for k, v in dict(props).items() if k not in ("CharColor", "CharColorTheme")}


def _styles_without_paragraph_color(snap: WriterSnap) -> dict[str, Any]:
    """Style part without paragraph-style colors, which child styles inherit from the edited style."""
    styles = snap["parts"]["styles"]
    return {**styles, "ParagraphStyles": {name: _without_color(props) for name, props in styles["ParagraphStyles"].items()}}


def _keeps_or_recolours(
    before_runs: Sequence[tuple[Any, ...]],
    after_runs: Sequence[tuple[Any, ...]],
    recoloured: Callable[[Sequence[tuple[Any, ...]]], list[tuple[Any, ...]]],
    own_color: frozenset[int],
) -> bool:
    """True when *after_runs* look as *recoloured* paints them, or as before at the *own_color* text offsets."""

    def characters(runs: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
        return [(run[0], run[1], char) if run[0] == "text" else run for run in runs for char in (run[2] if run[0] == "text" else " ")]

    before, after = characters(before_runs), characters(after_runs)
    new = characters(recoloured(before_runs))
    if len(after) != len(before):
        return False
    offset = 0
    for a, b, n in zip(after, before, new, strict=True):
        is_text = b[0] == "text"
        if a != n and not (a == b and is_text and offset in own_color):
            return False
        offset += is_text
    return True


def _make_update_themed_style_color(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    para_styles = view["parts"]["styles"]["ParagraphStyles"]
    # Only top-level body paragraphs are checked and allowed to change, so skip styles used anywhere else.
    used_outside = {para["ParaStyleName"] for para in _paragraphs_outside_body_text(view)}
    candidates = [
        name
        for name, props in sorted(para_styles.items())
        if props.get("CharColorTheme", -1) not in (None, -1)
        and props.get("CharColor") != _FORMAT_COLOR_INT
        and name not in used_outside
    ]
    if not candidates:
        return None
    style_name = rng.choice(candidates)
    affected_idxs = [
        idx
        for idx, block in enumerate(view["body"])
        if "cells" not in block and block.get("ParaStyleName") == style_name
    ]

    old_style = para_styles[style_name]
    # Runs omit black and automatic colour, as _visible_style_color does.
    old_pair = (_visible_style_color(old_style.get("CharColor")), old_style["CharColorTheme"])

    def recoloured(runs: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
        """*runs* as they should look after the update: runs showing the old style colour take the new one."""
        out: list[tuple[Any, ...]] = []
        for run in runs:
            if run[0] == "text":
                look = dict(run[1])
                if (look.get("CharColor"), look.get("CharColorTheme", -1)) == old_pair:
                    look["CharColor"] = _FORMAT_COLOR_INT
                    look.pop("CharColorTheme", None)
                    run = ("text", tuple(sorted(look.items())), run[2])
            out.append(run)
        return _merge_text_runs(out)

    # Text with a colour of its own keeps it, even when it equals the style's old one.
    own_color = view["own_color_chars"]()

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        after_style = after["parts"]["styles"]["ParagraphStyles"].get(style_name)
        if after_style is None:
            return False
        if after_style.get("CharColor") != _FORMAT_COLOR_INT or after_style.get("CharColorTheme", -1) != -1:
            return False
        if _styles_without_paragraph_color(after) != _styles_without_paragraph_color(before):
            return False
        for idx in affected_idxs:
            if idx >= len(after["body"]) or "cells" in after["body"][idx]:
                return False
            before_para = before["body"][idx]
            after_para = after["body"][idx]
            if not _para_unchanged_except(before_para, after_para, frozenset({"runs"})):
                return False
            if after_para["runs"] != recoloured(before_para["runs"]) and not _keeps_or_recolours(
                before_para["runs"], after_para["runs"], recoloured, own_color.get(idx, frozenset())
            ):
                return False
        return True

    return Call(
        args={
            "style": style_name,
            "family": "ParagraphStyles",
            "property_updates": {"CharColor": _FORMAT_COLOR_HEX},
        },
        allowed=Allowed(replaced=len(affected_idxs), parts=frozenset({"styles"})),
        landed=landed,
    )


# --- Header and footer actions ----------------------------------------------


def _header_table_blocks_replace(
    view: WriterSnap,
    region_key: str,
    *,
    new_rows: int = 0,
    new_cols: int = 0,
) -> bool:
    """True when ``page_set_header_footer_text`` refuses to put a ``new_rows x new_cols`` table (or no table) in *region_key*."""
    kinds = view["header_table_kinds"].get(region_key, ())
    if "unpreservable" in kinds:
        return True
    if "formatted" not in kinds:
        return False
    tables = [el for el in view["parts"]["header"]["regions"][region_key] if "cells" in el]
    return len(tables) != 1 or (tables[0]["rows"], tables[0]["cols"]) != (new_rows, new_cols)


def make_set_header_text(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    """Build a ``page_set_header_footer_text`` call replacing the first page style's header text."""
    style = view["first_page_style"] or "Standard"
    new_text = f"Updated header {rng.randrange(1000, 9999)}"
    region_key = f"{style}/HeaderText"
    args = {"style": style, "region": "header", "content": f"<p>{new_text}</p>"}
    if _header_table_blocks_replace(view, region_key):
        return Call(
            args=args,
            allowed=NO_CHANGE,
            landed=lambda _b, _a: False,
            expect_refused=True,
            expect_code="OBJECT_IN_REPLACE_RANGE",
        )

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
        if {k: v for k, v in before_hdr["regions"].items() if not k.startswith(prefix)} != {
            k: v for k, v in after_hdr["regions"].items() if not k.startswith(prefix)
        }:
            return False
        return {k: v for k, v in before_hdr["objects"].items() if not k.startswith(prefix)} == {
            k: v for k, v in after_hdr["objects"].items() if not k.startswith(prefix)
        }

    return Call(
        args=args,
        allowed=Allowed(parts=frozenset({"header"})),
        landed=landed,
    )


def _make_put_table_in_header(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    style = view["first_page_style"] or "Standard"
    tag = rng.randrange(100, 999)
    left, right = f"HdrLeft {tag}", f"HdrRight {tag}"
    region_key = f"{style}/HeaderText"
    args = {
        "style": style,
        "region": "header",
        "content": f"<table><tr><td>{left}</td><td>{right}</td></tr></table>",
    }
    if _header_table_blocks_replace(view, region_key, new_rows=1, new_cols=2):
        return Call(
            args=args,
            allowed=NO_CHANGE,
            landed=lambda _b, _a: False,
            expect_refused=True,
            expect_code="OBJECT_IN_REPLACE_RANGE",
        )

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
        if {k: v for k, v in before_hdr["regions"].items() if not k.startswith(prefix)} != {
            k: v for k, v in after_hdr["regions"].items() if not k.startswith(prefix)
        }:
            return False
        return {k: v for k, v in before_hdr["objects"].items() if not k.startswith(prefix)} == {
            k: v for k, v in after_hdr["objects"].items() if not k.startswith(prefix)
        }

    return Call(
        args=args,
        allowed=Allowed(parts=frozenset({"header"}), lost_before=view["before_without_header_bookmarks"](style)),
        landed=landed,
    )


def _make_change_word_in_footer(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    style = view["first_page_style"] or "Standard"
    footer = view["parts"]["footer"]
    if not footer["on"].get(style):
        return None
    region_key = f"{style}/FooterText"
    els = footer["regions"].get(region_key, [])
    region_plain_texts = [_MARKER_RE.sub("", e["text"]) for e in els if "cells" not in e]
    candidates: list[tuple[int, str]] = []
    for p_idx, block in enumerate(els):
        if "cells" in block:
            continue
        # Skip both fixed TextField spans and dynamic \x00field:...\x00 / \x00fn\x00 marker spans.
        blocked = [*field_spans(block["runs"])[0], *_marker_spans(block["text"])]
        for match in _WORD_RE.finditer(block["text"]):
            word = match.group(0)
            if _ranges_overlap(match.start(), match.end(), blocked):
                continue
            if sum(t.count(word) for t in region_plain_texts) != 1:
                continue
            candidates.append((p_idx, word))
    if not candidates:
        return None
    p_idx, word = rng.choice(candidates)
    replacement = f"{word}Ftr{rng.randrange(100, 999)}"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        b_els = before["parts"]["footer"]["regions"].get(region_key, [])
        a_els = after["parts"]["footer"]["regions"].get(region_key, [])
        if len(a_els) != len(b_els) or "cells" in a_els[p_idx]:
            return False
        if not _para_matches_word_replace(b_els[p_idx], a_els[p_idx], word, replacement):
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
        before_para = before["body"][target_idx]
        after_para = after["body"][target_idx]
        expected_text = before_para["text"].replace(word, f"{word}\x00fn\x00", 1)
        if after_para["text"] != expected_text:
            return False
        if not _para_unchanged_except(before_para, after_para, frozenset({"text", "runs"})):
            return False
        expected_runs = _expected_footnote_runs(before_para["runs"], word, note_text)
        return expected_runs is not None and after_para["runs"] == expected_runs

    return Call(
        args={"note": "footnote", "text": note_text, "insert_after": word},
        allowed=Allowed(replaced=1, parts=frozenset({"notes"})),
        landed=landed,
    )


def make_add_comment(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    """Build a ``comment_add`` call anchoring a comment to a unique plain body word."""
    candidates = unique_word_candidates(view, skip_form_fields=True)
    if not candidates:
        return None
    _idx, word = rng.choice(candidates)
    note = f"Comment note {rng.randrange(1000, 9999)}"
    author = "Reviewer"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        before_comments = before["parts"]["comments"]
        after_comments = after["parts"]["comments"]
        return len(after_comments) == len(before_comments) + 1 and (author, note, None, False, word, True) in after_comments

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
        before_para = before["body"][target_idx]
        after_para = after["body"][target_idx]
        return after_para.get("BreakType") == "PAGE_BEFORE" and _para_unchanged_except(
            before_para, after_para, frozenset({"BreakType"})
        )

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
    Action("format a themed word directly", "style_format_text", "look", _make_format_themed_word_directly),
    Action("update a themed style color", "style_update", "look", _make_update_themed_style_color),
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
