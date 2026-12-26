# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared pure-Python helpers for Writer edit-check actions and snapshots."""

from __future__ import annotations

import html
import random
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from tests.edit_checks.writer_types import WriterSnap

_GridCell = tuple[dict[str, Any], list[dict[str, Any]]]

_ROW_BAND_IGNORE = frozenset({"table_name", "cells", "cell_names", "rows", "cols", "HeaderRowCount", "row_props"})
_COL_BAND_IGNORE = frozenset({"table_name", "cells", "cell_names", "rows", "cols", "HeaderRowCount", "TableColumnSeparators"})

WORD_RE = re.compile(r"[A-Za-z]{4,}")
_CELL_NAME_RE = re.compile(r"^([A-Za-z]+)([0-9]+)$")
MARKER_RE = re.compile(r"\x00[^\x00]*\x00")


def _without_default_tab_stops(block: dict[str, Any]) -> dict[str, Any]:
    """Drop filler DEFAULT tab stops. LibreOffice's .docx export rewrites 20003 to 1251 on numbered paragraphs."""
    stops = block.get("ParaTabStops")
    if not stops:
        return block
    kept = tuple(
        stop
        for stop in stops
        if not (isinstance(stop, tuple) and len(stop) >= 2 and stop[1] == "DEFAULT")
    )
    out = dict(block)
    if kept:
        out["ParaTabStops"] = kept
    else:
        out.pop("ParaTabStops", None)
    return out


_TOC_URL_RE = re.compile(r"^#_toc\d+$")


def _fold_save_runs(block: dict[str, Any]) -> dict[str, Any]:
    """Fold ``#_toc<N>`` hyperlink targets. ``N`` is a node index and shifts when the body changes."""
    runs = block.get("runs")
    if not runs:
        return block
    folded = []
    for run in runs:
        if run[0] != "text":
            folded.append(run)
            continue
        look = dict(run[1])
        url = look.get("HyperLinkURL")
        if isinstance(url, str) and _TOC_URL_RE.match(url):
            look["HyperLinkURL"] = "#_toc"
            folded.append((run[0], tuple(sorted(look.items())), run[2]))
        else:
            folded.append(run)
    out = dict(block)
    out["runs"] = folded
    return out


def comparable_block(block: dict[str, Any], *, for_save: bool = False) -> dict[str, Any]:
    """Strip transient names (table names, and .docx numbering style names during save checks)."""
    if "cells" not in block:
        # LibreOffice assigns synthetic WWNumN numbering style names on .docx reload, which can shift if lists change.
        if for_save:
            stripped = {k: v for k, v in block.items() if k != "NumberingStyleName"}
            # A .docx save can drop the tab behind a note's number, which starts the note's text.
            if any(run[0] == "Footnote" for run in stripped.get("runs", ())):
                stripped["runs"] = [("Footnote", run[1].lstrip("\t")) if run[0] == "Footnote" else run for run in stripped["runs"]]
            return _fold_save_runs(_without_default_tab_stops(stripped))
        return block
    out = {k: v for k, v in block.items() if k != "table_name"}
    cells = []
    for cname, cprops, els in block["cells"]:
        cell_els = [comparable_block(e, for_save=for_save) for e in els]
        if for_save and cprops.get("formula"):
            # A formula cell's shown value can stay stale in the open document and refresh on reload.
            cell_els = without_shown_value(cell_els)
        cells.append((cname, cprops, cell_els))
    out["cells"] = cells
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


def paragraphs_outside_body_text(view: WriterSnap) -> list[dict[str, Any]]:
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


def marker_spans(text: str) -> list[tuple[int, int]]:
    """Character ``(start, end)`` spans of ``\\x00...\\x00`` dynamic-field/footnote markers."""
    return [(m.start(), m.end()) for m in MARKER_RE.finditer(text)]


def comment_anchors(view: WriterSnap) -> list[str]:
    return [marked for _auth, _cnt, _parent, _resolved, marked, _rng in view["parts"]["comments"] if marked]


def bookmark_texts(view: WriterSnap) -> list[str]:
    return [txt for _is_range, txt in view["parts"]["bookmarks"].values() if txt]


def protected_char_spans(para_text: str, anchors: Sequence[str]) -> list[tuple[int, int]]:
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


def ranges_overlap(start: int, end: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(start < s_end and s_start < end for s_start, s_end in spans)


def is_index_block(view: WriterSnap, idx: int) -> bool:
    """True when body block *idx* sits inside a Writer document index (e.g. Table of Contents)."""
    return view["body_sections"][idx] == "<index>"


def in_locked_section(view: WriterSnap, idx: int) -> bool:
    """True when body block *idx* sits in a protected or hidden section, where the tools do not edit text."""
    name = view["body_sections"][idx]
    if not name or name == "<index>":
        return False
    state = view["parts"]["section_names"][name]
    return state["protected"] or not state["visible"]


def _outline_link_targets(view: WriterSnap) -> set[str]:
    """Heading texts that a body hyperlink points at as ``#<text>|outline``."""
    targets: set[str] = set()
    for block in view["body"]:
        blocks = [block] if "cells" not in block else [el for _n, _p, els in block["cells"] for el in els]
        for item in blocks:
            if "cells" in item:
                continue
            for run in item.get("runs", []):
                if run[0] != "text":
                    continue
                url = dict(run[1]).get("HyperLinkURL")
                if isinstance(url, str) and url.startswith("#") and url.endswith("|outline"):
                    targets.add(url[1 : -len("|outline")])
    return targets


def unique_word_candidates(view: WriterSnap, *, skip_form_fields: bool = False) -> list[tuple[int, str]]:
    """Return ``(body_idx, word)`` pairs for unique 4+ letter words in plain body paragraphs."""
    all_texts = all_searchable_texts(view)
    protected = [*comment_anchors(view), *bookmark_texts(view)]
    linked_headings = _outline_link_targets(view)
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
        # Skip index blocks (TOC), locked sections, and paragraphs with footnotes/dynamic fields (\x00 markers).
        if is_index_block(view, idx) or in_locked_section(view, idx) or "\x00" in block["text"]:
            continue
        # LibreOffice rewrites a heading's outline link when that heading's text changes.
        if block["text"] in linked_headings:
            continue
        blocked = [*f_spans, *protected_char_spans(block["text"], protected)]
        for match in WORD_RE.finditer(block["text"]):
            word = match.group(0)
            if sum(text.count(word) for text in all_texts) != 1:
                continue
            # Avoid TextField runs, form fields (when requested), comment anchors, and range bookmarks by character span.
            if ranges_overlap(match.start(), match.end(), blocked):
                continue
            candidates.append((idx, word))
    return candidates


def plain_unique_paragraphs(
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
        anchors.extend(comment_anchors(view))
    if skip_bookmarks:
        anchors.extend(bookmark_texts(view))
    out: list[tuple[int, dict[str, Any]]] = []
    for idx, block in enumerate(view["body"]):
        if "cells" in block or is_index_block(view, idx) or not block["text"] or "\x00" in block["text"]:
            continue
        if in_locked_section(view, idx):
            continue
        if skip_lists and (block["ListLabelString"] or block["NumberingStyleName"]):
            continue
        if skip_anchored and block["anchored"]:
            continue
        if skip_non_text_runs and any(run[0] != "text" for run in block["runs"]):
            continue
        if anchors and protected_char_spans(block["text"], anchors):
            continue
        if sum(text.count(block["text"]) for text in all_texts) != 1:
            continue
        out.append((idx, block))
    return out


# --- Shared landed helpers (paragraphs and table grids) ---------------------


def para_unchanged_except(
    before_para: dict[str, Any],
    after_para: dict[str, Any],
    ignore_keys: frozenset[str],
) -> bool:
    return {k: v for k, v in before_para.items() if k not in ignore_keys} == {
        k: v for k, v in after_para.items() if k not in ignore_keys
    }


def runs_same_except(before_para: dict[str, Any], after_para: dict[str, Any], props: set[str] | frozenset[str]) -> bool:
    """True when *after_para* matches *before_para* aside from the named run properties.

    Dropping a property can make two touching runs equal, so both sides are merged before
    the comparison. Other paragraph fields still have to match.
    """

    def stripped(runs: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
        out: list[tuple[Any, ...]] = []
        for run in runs:
            if run[0] == "text":
                look = tuple(sorted((k, v) for k, v in dict(run[1]).items() if k not in props))
                out.append(("text", look, run[2]))
            else:
                out.append(run)
        return merge_text_runs(out)

    if stripped(before_para.get("runs", [])) != stripped(after_para.get("runs", [])):
        return False
    return para_unchanged_except(before_para, after_para, frozenset({"runs"}))


def visible_style_color(val: Any) -> int | None:
    """Normalise a style's ``CharColor`` to the visible-run representation (``None`` for automatic/black)."""
    return val if isinstance(val, int) and not isinstance(val, bool) and val not in (-1, 0) else None


def without_shown_value(els: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop a formula cell's shown text while keeping each non-blank run's look.

    Applying this twice yields the same result: ``isspace()`` is false for a run whose text
    was already cleared, so the look entries survive a second pass.
    """
    out: list[dict[str, Any]] = []
    for el in els:
        if "cells" in el:
            out.append(el)
            continue
        looks: set[tuple[Any, ...]] = set()
        non_text: list[Any] = []
        for run in el.get("runs", []):
            if run[0] == "text":
                if not str(run[2]).isspace():
                    looks.add(("text", run[1], ""))
            else:
                non_text.append(run)
        out.append({**el, "text": "", "runs": [*sorted(looks), *non_text]})
    return out


def merge_text_runs(runs: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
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


def expected_replaced_runs(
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


def expected_formatted_runs(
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
    return merge_text_runs(raw_out) if replaced else None


def expected_footnote_runs(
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
    return merge_text_runs(raw_out) if inserted else None


def para_matches_word_replace(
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
    if not para_unchanged_except(before_para, after_para, frozenset({"text", "runs"})):
        return False
    expected_runs = expected_replaced_runs(before_para["runs"], word, replacement, replace_all=replace_all)
    if expected_runs is not None:
        return after_para["runs"] == expected_runs
    before_non_text = [r for r in before_para["runs"] if r[0] != "text"]
    after_non_text = [r for r in after_para["runs"] if r[0] != "text"]
    before_looks = {r[1] for r in before_para["runs"] if r[0] == "text"}
    after_looks = {r[1] for r in after_para["runs"] if r[0] == "text"}
    return before_non_text == after_non_text and after_looks <= before_looks


def cell_row_col(cell_name: str) -> tuple[int, int] | None:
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


def table_cell_grid(table_block: dict[str, Any]) -> list[list[_GridCell]] | None:
    """Project a rectangular table's cells into a ``rows x cols`` grid of ``(look, comparable elements)``."""
    rows, cols = table_block["rows"], table_block["cols"]
    grid: list[list[_GridCell | None]] = [[None] * cols for _r in range(rows)]
    for cname, cprops, els in table_block["cells"]:
        coords = cell_row_col(cname)
        if coords is None:
            return None
        r, c = coords
        if not (0 <= r < rows and 0 <= c < cols) or grid[r][c] is not None:
            return None
        # Leave cell borders out: LibreOffice moves the outer border onto the new edge cells on a
        # correct edit (inserting or deleting row 0 changes TopBorder on the neighbouring row;
        # inserting after or deleting the last column changes RightBorder on the column beside it).
        # BackColor and VertOrient stay the same.
        # Formula is snapshotted for the follow check; band equality ignores it because a correct
        # insert or delete rewrites cell references on the remaining formula cells.
        look = {k: v for k, v in cprops.items() if not k.endswith("Border") and k != "formula"}
        grid[r][c] = (look, [comparable_block(e) for e in els])
    if any(cell is None for row in grid for cell in row):
        return None
    return [[cell for cell in row if cell is not None] for row in grid]


def table_pair(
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


def band_grids(
    before: WriterSnap,
    after: WriterSnap,
    table_idx: int,
    *,
    axis: Literal["row", "column"],
) -> tuple[list[list[_GridCell]], list[list[_GridCell]]] | None:
    """Return ``(before_grid, after_grid)`` when the table at *table_idx* kept its settings and rectangular grid."""
    pair = table_pair(before, after, table_idx)
    if pair is None:
        return None
    before_tbl, after_tbl = pair
    ignore = _COL_BAND_IGNORE if axis == "column" else _ROW_BAND_IGNORE
    if not para_unchanged_except(before_tbl, after_tbl, ignore):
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
    b_grid = table_cell_grid(before_tbl)
    a_grid = table_cell_grid(after_tbl)
    if b_grid is None or a_grid is None:
        return None
    return _blank_formula_shown(before_tbl, b_grid), _blank_formula_shown(after_tbl, a_grid)


def _blank_formula_shown(table: dict[str, Any], grid: list[list[_GridCell]]) -> list[list[_GridCell]]:
    """Drop shown text on formula cells. Insert and delete rewrite those results."""
    formula_at: set[tuple[int, int]] = set()
    for cname, props, _els in table["cells"]:
        if not props.get("formula"):
            continue
        coords = cell_row_col(cname)
        if coords is not None:
            formula_at.add(coords)
    if not formula_at:
        return grid
    out: list[list[_GridCell]] = []
    for r, row in enumerate(grid):
        new_row: list[_GridCell] = []
        for c, (look, els) in enumerate(row):
            if (r, c) in formula_at:
                new_row.append((look, without_shown_value(els)))
            else:
                new_row.append((look, els))
        out.append(new_row)
    return out


def edited_cell_els(
    before: WriterSnap,
    after: WriterSnap,
    table_idx: int,
    cell_pos: int,
) -> list[dict[str, Any]] | None:
    """Return the edited cell's comparable elements after an edit, or ``None`` if anything else in the table changed."""
    pair = table_pair(before, after, table_idx)
    if pair is None:
        return None
    before_tbl = comparable_block(pair[0])
    after_tbl = comparable_block(pair[1])
    if not para_unchanged_except(before_tbl, after_tbl, frozenset({"cells"})):
        return None
    b_cells = before_tbl["cells"]
    a_cells = after_tbl["cells"]
    if len(b_cells) != len(a_cells) or cell_pos >= len(a_cells):
        return None
    for idx, (b_cell, a_cell) in enumerate(zip(b_cells, a_cells)):
        if idx == cell_pos:
            # Overwriting a formula cell must clear ``formula``; ignore it only on the before side.
            if a_cell[1].get("formula"):
                return None
            b_props = {k: v for k, v in b_cell[1].items() if k != "formula"}
            a_props = {k: v for k, v in a_cell[1].items() if k != "formula"}
            if b_cell[0] != a_cell[0] or b_props != a_props:
                return None
        elif b_cell != a_cell and not (b_cell[0] == a_cell[0] and _is_recalculated_cell(b_cell[1:], a_cell[1:])):
            return None
    return a_cells[cell_pos][2]


def is_formula_cell(props: Mapping[str, Any]) -> bool:
    return props.get("ctype") == "FORMULA"


def _is_recalculated_cell(before: tuple[Any, ...], after: tuple[Any, ...]) -> bool:
    """True when only the shown value of a formula cell changed: a total follows the cells an edit writes.

    *before* and *after* are ``(properties, elements)`` of one cell.
    """
    before_props, before_els = before
    after_props, after_els = after
    if not is_formula_cell(before_props) or before_props != after_props or len(before_els) != len(after_els):
        return False
    return all(
        para_unchanged_except(b, a, frozenset({"text", "runs"}))
        and [run[:-1] for run in b["runs"]] == [run[:-1] for run in a["runs"]]
        for b, a in zip(before_els, after_els, strict=True)
    )


def same_kept_cells(expected: Sequence[Sequence[_GridCell]], grid: Sequence[Sequence[_GridCell]]) -> bool:
    """True when *grid* holds the *expected* cells; a total may follow the row or column that was deleted."""
    return [len(row) for row in grid] == [len(row) for row in expected] and all(
        a == b or _is_recalculated_cell(b, a)
        for expected_row, row in zip(expected, grid, strict=True)
        for b, a in zip(expected_row, row, strict=True)
    )


def is_empty_cell(els: Sequence[dict[str, Any]]) -> bool:
    return len(els) == 1 and "cells" not in els[0] and els[0]["text"] == ""


def body_tables(view: WriterSnap) -> list[tuple[int, dict[str, Any]]]:
    return [
        (idx, block)
        for idx, block in enumerate(view["body"])
        if "cells" in block and block["cells"] and block.get("table_name")
    ]


def grid_body_tables(view: WriterSnap) -> list[tuple[int, dict[str, Any]]]:
    """Body tables whose cells form a rectangular grid; merged/split tables are skipped because row/col landed compares grids."""
    return [(idx, block) for idx, block in body_tables(view) if table_cell_grid(block) is not None]


def token(rng: random.Random, stem: str = "Tok") -> str:
    """Return a seed-drawn token that is unique enough to find after an insert."""
    return f"{stem}{rng.randrange(1000, 9999)}"


def view_call(view: WriterSnap, name: str) -> Callable[..., Any] | None:
    helper = view.get(name)
    return helper if callable(helper) else None


def select_phrase(view: WriterSnap, phrase: str, *, caret: bool = False, after: bool = False) -> bool:
    helper = view_call(view, "select_phrase")
    return bool(helper and helper(phrase, caret=caret, after=after))


def para_index_containing(view: WriterSnap, phrase: str) -> int | None:
    for idx, block in enumerate(view["body"]):
        if "cells" not in block and phrase in block["text"]:
            return idx
    return None


def comparable_body(view: WriterSnap) -> list[dict[str, Any]]:
    return [comparable_block(block) for block in view["body"]]


def body_unchanged_except(before: WriterSnap, after: WriterSnap, changed: set[int]) -> bool:
    """True when every body block whose index is not in *changed* is comparable-equal."""
    if len(before["body"]) != len(after["body"]):
        return False
    for idx, (b_block, a_block) in enumerate(zip(before["body"], after["body"])):
        if idx in changed:
            continue
        if comparable_block(b_block) != comparable_block(a_block):
            return False
    return True


def inserted_blocks_at(before: WriterSnap, after: WriterSnap, idx: int, texts: Sequence[str]) -> bool:
    """True when *after* inserted paragraphs with *texts* at *idx* and left the other blocks unchanged."""
    if len(after["body"]) != len(before["body"]) + len(texts):
        return False
    if idx < 0 or idx + len(texts) > len(after["body"]):
        return False
    for offset, expected in enumerate(texts):
        block = after["body"][idx + offset]
        if "cells" in block or block["text"] != expected:
            return False
    return comparable_body(before) == comparable_body(after)[:idx] + comparable_body(after)[idx + len(texts) :]


def para_text_is(view: WriterSnap, idx: int, text: str) -> bool:
    if idx >= len(view["body"]) or "cells" in view["body"][idx]:
        return False
    return view["body"][idx]["text"] == text


def find_table_cell(view: WriterSnap, text: str) -> tuple[int, int, str] | None:
    """Return ``(table_idx, cell_pos, cell_name)`` for the unique body-table cell whose text is *text*."""
    found: list[tuple[int, int, str]] = []
    for table_idx, table in body_tables(view):
        for cell_pos, (cname, _props, els) in enumerate(table["cells"]):
            joined = "\n".join(el["text"] for el in els if "cells" not in el)
            if joined == text:
                found.append((table_idx, cell_pos, cname))
    return found[0] if len(found) == 1 else None


def cell_plain_text(els: Sequence[dict[str, Any]]) -> str:
    return "\n".join(el["text"] for el in els if "cells" not in el)


def all_table_cell_texts(table: dict[str, Any]) -> list[str]:
    return [cell_plain_text(els) for _n, _p, els in table["cells"]]


def style_users(view: WriterSnap, style: str, *, family: str = "ParagraphStyles") -> list[int]:
    """Body block indexes whose paragraph style is *style* or a child of *style*."""
    catalog = view.get("parts", {}).get("styles", {}).get(family, {})
    children = {style}
    changed = True
    while changed:
        changed = False
        for name, entry in catalog.items():
            parent = entry.get("parent")
            if parent in children and name not in children:
                children.add(name)
                changed = True
    out: list[int] = []
    for idx, block in enumerate(view["body"]):
        if "cells" in block:
            continue
        if family == "ParagraphStyles" and block.get("ParaStyleName") in children:
            out.append(idx)
    return out


# --- Shared checks for document parts (pages, notes, sections, comments) ----


def same_except(before: Mapping[Any, Any], after: Mapping[Any, Any], keys: frozenset[Any] | set[Any]) -> bool:
    """True when the two mappings are equal once *keys* are dropped from both."""
    return {k: v for k, v in before.items() if k not in keys} == {k: v for k, v in after.items() if k not in keys}


def list_delta(before: Sequence[Any], after: Sequence[Any]) -> tuple[list[Any], list[Any]]:
    """Return ``(removed, added)`` entries, comparing by ``repr`` so unhashable records work."""
    left = list(after)
    removed: list[Any] = []
    for item in before:
        keys = [repr(entry) for entry in left]
        if repr(item) in keys:
            left.pop(keys.index(repr(item)))
        else:
            removed.append(item)
    return removed, left


def lines_html(content: str) -> str:
    """One ``<p>`` per line of *content*."""
    return "".join(f"<p>{html.escape(line, quote=False)}</p>" for line in content.split("\n"))


def para_items(runs: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """*runs* with text split into ``("char", character, look)``, so run boundaries do not matter."""
    items: list[tuple[Any, ...]] = []
    for run in runs:
        if run[0] == "text":
            items.extend(("char", char, run[1]) for char in run[2])
        else:
            items.append(run)
    return items


def same_paragraph(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """True when two body blocks match, however the text of a paragraph is split into runs."""
    if "cells" in before or "cells" in after:
        return comparable_block(before) == comparable_block(after)
    return para_unchanged_except(before, after, frozenset({"runs"})) and para_items(before["runs"]) == para_items(
        after["runs"]
    )


def paragraph_gained_field(
    before: dict[str, Any], after: dict[str, Any], service: str, *, at: int, replaced: int = 0
) -> bool:
    """True when *after* is *before* with one *service* field in place of *replaced* characters at text offset *at*.

    *at* counts the characters of the text runs, and ``len(before["text"])`` means the end.
    """
    if "cells" in before or "cells" in after:
        return False
    old, new = para_items(before["runs"]), para_items(after["runs"])
    chars = [i for i, item in enumerate(old) if item[0] == "char"]
    if at >= len(before["text"]):
        start = end = len(old)
    else:
        start = chars[at] if at else 0
        end = start + replaced
    if start >= len(new) or new[start][0] != "TextField" or service not in new[start][1]:
        return False
    field = new[start]
    shown = f"\x00field:{','.join(field[1])}\x00" if field[2] is None else field[2]
    return (
        new == [*old[:start], field, *old[end:]]
        and after["text"] == before["text"][:at] + shown + before["text"][at + replaced :]
        and para_unchanged_except(before, after, frozenset({"text", "runs"}))
    )


def columns_match(columns: dict[str, Any], count: int, spacing_mm: float) -> bool:
    """True when a ``TextColumns`` entry has *count* columns with *spacing_mm* between each pair."""
    cells = columns.get("columns", ())
    gap = round(spacing_mm * 100)
    return (
        columns.get("count") == count
        and len(cells) == count
        # Each cell is (width, left margin, right margin), and the gap is split between neighbours.
        and all(abs(left[2] + right[1] - gap) <= 2 for left, right in zip(cells, cells[1:]))
    )
