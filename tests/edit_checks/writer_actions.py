# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer edit actions for :mod:`tests.edit_checks` (pure Python, no UNO imports)."""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from typing import Any

from tests.edit_checks.core import Action, Call, CheckName
from tests.edit_checks.notes import make_insert_note
from tests.edit_checks.writer_types import Allowed, NO_CHANGE, WriterSnap
from tests.writer.html_blocks import block_span_for, replace_in_html_text

from tests.edit_checks.writer_helpers import (
    MARKER_RE,
    WORD_RE,
    all_table_cell_texts,
    band_grids,
    body_tables,
    bookmark_texts,
    cell_row_col,
    comment_anchors,
    comparable_block,
    edited_cell_els,
    expected_formatted_runs,
    field_spans,
    grid_body_tables,
    is_empty_cell,
    in_locked_section,
    is_formula_cell,
    is_index_block,
    marker_spans,
    merge_text_runs,
    para_matches_word_replace,
    para_unchanged_except,
    paragraphs_outside_body_text,
    plain_unique_paragraphs,
    protected_char_spans,
    ranges_overlap,
    same_kept_cells,
    unique_word_candidates,
    visible_style_color,
)

# Single known-failures table shared by Writer edit-check UNO suites.
# Any listed entry that starts passing fails classification until removed.
KNOWN_FAILURES: dict[tuple[str, CheckName], str] = {
    ("set a formula cell", "undo"): "undo of table_set_cell on a formula cell does not restore the formula; LibreOffice sw_setString resets it without undo",
    ("apply a paragraph style to the whole document", "undo"): "undo of full_document apply_style changes NumberingLevel on five list paragraphs (one 1 to 0, four 0 to 2)",
    ("apply Text body to the whole document", "save.docx"): "harmless: the heading is Text body now, so .docx no longer writes its _toc bookmark, and a link to it already leads nowhere in the open document",
    ("apply Text body to the whole document", "undo"): "undo of full_document Text body changes NumberingLevel on a list paragraph (1 to 0)",
    ("create a conditional paragraph style", "undo"): "style_create of a conditional style records three undo steps",
    ("clone a page style with its headers", "undo"): "style_clone of a page style leaves an empty undo list",
    ("import styles and overwrite", "undo"): "undo of overwrite import leaves Heading 1 CharColor changed and drops HyperLinkURL from the milestones heading",
    ("import only missing styles", "undo"): "undo of missing-style import drops HyperLinkURL from the milestones heading and leaves the imported styles in the catalog",
    ("import page styles", "undo"): "style_import of page styles leaves an empty undo list",
    ("import frame styles", "undo"): "undo of frame-style import drops HyperLinkURL from the milestones heading",
    ("import list styles", "undo"): "undo of list-style import drops HyperLinkURL from the milestones heading",
    ("set the page size", "undo"): "a page style write leaves an empty undo list (LibreOffice DelAllUndoObj, i64460)",
    ("set the page margins", "undo"): "a page style write leaves an empty undo list (LibreOffice DelAllUndoObj, i64460)",
    ("switch a footer off", "undo"): "a page style write leaves an empty undo list (LibreOffice DelAllUndoObj, i64460)",
    ("switch a footer on", "undo"): "a page style write leaves an empty undo list (LibreOffice DelAllUndoObj, i64460)",
    ("stop sharing a header or footer", "undo"): "a page style write leaves an empty undo list (LibreOffice DelAllUndoObj, i64460)",
    ("set the header or footer height", "undo"): "a page style write leaves an empty undo list (LibreOffice DelAllUndoObj, i64460)",
    ("set the page background", "undo"): "a page style write leaves an empty undo list (LibreOffice DelAllUndoObj, i64460)",
    ("set the page numbering", "undo"): "a page style write leaves an empty undo list (LibreOffice DelAllUndoObj, i64460)",
    ("set the page columns", "undo"): "a page style write leaves an empty undo list (LibreOffice DelAllUndoObj, i64460)",
    ("add a watermark", "undo"): "page_set_watermark leaves an empty undo list",
    ("change the watermark", "undo"): "page_set_watermark leaves an empty undo list",
    ("remove the watermark", "undo"): "page_set_watermark leaves an empty undo list",
    ("remove the watermark", "save.docx"): "harmless: LibreOffice swaps the stacking order of the logo and the caption frame when it reopens a .docx with a watermark",
    ("clean up heading bookmarks", "undo"): "by design: cleanup_mcp_bookmarks runs inside _untracked, which locks undo",
    ("set the page size", "save.docx"): "a page side over about 1155 mm is cut on .docx export (DocxAttributeOutput::FormatFrameSize, sw/source/filter/ww8/docxattributeoutput.cxx:9456-9460); LibreOffice also moves the tab stops of unused header, footer and index styles in .docx and gives unused page styles the new size",
    ("set the page margins", "save.docx"): "harmless: LibreOffice moves the tab stops of unused header, footer and index styles in .docx",
    ("set the page columns", "save.docx"): ".docx has one set of columns per section: the page's columns come back on text sections, and a section already there keeps only its own",
    ("add a watermark", "save.docx"): "harmless: the watermark is saved right; its text and the unused Endnote page style read back differently from .docx",
    ("insert a page break with a page style", "save.docx"): "LibreOffice reads one section fewer from the .docx after the new page break (cause not traced; depends on the drawn paragraph and style)",
    ("stop sharing a header or footer", "save.docx"): ".docx has one 'different odd and even pages' setting for headers and footers together",
    ("add a footnote with its own label", "save.docx"): "LibreOffice repeats a note's own label in the text on every .docx save (board issue 126)",
    ("add an endnote with its own label", "save.docx"): "LibreOffice repeats a note's own label in the text on every .docx save (board issue 126)",
    ("give a footnote a label", "save.docx"): "LibreOffice repeats a note's own label in the text on every .docx save (board issue 126)",
    ("give an endnote a label", "save.docx"): "LibreOffice repeats a note's own label in the text on every .docx save (board issue 126)",
    ("create a toc index", "save.docx"): "harmless: LibreOffice gives contents rows another link character style in .docx",
    ("create an alphabetical index", "save.docx"): "LibreOffice turns an index without entries into plain text in .docx (board issue 132)",
    ("create an illustration index", "save.docx"): "LibreOffice turns an index without entries into plain text in .docx (board issue 132)",
    ("create a table index", "save.docx"): "LibreOffice turns an index without entries into plain text in .docx (board issue 132)",
    ("create an object index", "save.docx"): "LibreOffice turns an index without entries into plain text in .docx (board issue 132)",
    ("create a user index", "save.docx"): "LibreOffice turns an index without entries into plain text in .docx (board issue 132)",
    ("create a bibliography index", "save.docx"): "LibreOffice turns an index without entries into plain text in .docx (board issue 132)",
    ("create an index in place of text", "save.docx"): "LibreOffice turns an index without entries into plain text in .docx (board issue 132)",
    ("add a bibliography index mark", "save.docx"): "LibreOffice turns a bibliography mark into plain text in .docx (board issue 25)",
    ("change a contents row's link", "save.docx"): "harmless: the link is saved right, and .docx leaves out the _toc bookmark of the heading it pointed to before",
    ("rename a bookmark", "save.docx"): ".docx bookmark names have no spaces and at most 40 characters (only for a drawn name that breaks this)",
    ("create a section over a selection", "save.docx"): ".docx does not hold a section's name (depends on the drawn paragraph)",
    ("create a section over a selection", "undo"): "LibreOffice loses the text a comment marks when the section around it is undone (board issue 82; depends on the drawn paragraph)",
    ("create a section by locator", "undo"): "LibreOffice loses the text a comment marks when the section around it is undone (board issue 82; depends on the drawn paragraph)",
    ("create a section by locator", "save.docx"): ".docx does not hold a section's name (depends on the drawn paragraph)",
    ("set section margins", "save.docx"): "LibreOffice writes a section's margins to .docx but does not read them back",
    ("hide a section", "save.docx"): ".docx does not hold a hidden section",
    ("hide a section on a condition", "save.docx"): ".docx does not hold a section's hide condition",
    ("rename a section", "save.docx"): ".docx does not hold a section's name",
    ("remove a section password", "save.docx"): ".docx does not hold a section password",
    ("set a section password", "save.docx"): "LibreOffice adds an empty paragraph to every note when a .docx with a protected section is saved (board issue 127)",
    ("protect a section", "save.docx"): "LibreOffice adds an empty paragraph to every note when a .docx with a protected section is saved (board issue 127)",
    ("reply to a comment", "save.docx"): "LibreOffice loses which comment a reply answers in .docx (board issue 27)",
    ("resolve a comment with a closing reply", "save.docx"): "LibreOffice loses which comment a reply answers in .docx (board issue 27)",
    ("apply a character style", "save.docx"): "a .docx run holds one character style, and a linked word already has the link's (depends on the drawn word)",
    ("change the watermark", "save.docx"): "harmless: the watermark is saved right; its text and the unused Endnote page style read back differently from .docx",
    ("update the indexes", "save.docx"): "harmless: LibreOffice gives contents rows another link character style in .docx",
    ("bookmark the caret", "save.docx"): ".docx bookmark names have no spaces and at most 40 characters (only for a drawn name that breaks this)",
    ("bookmark a selection", "save.docx"): ".docx bookmark names have no spaces and at most 40 characters (only for a drawn name that breaks this)",
    ("insert a contents row before", "save.docx"): "harmless: LibreOffice gives contents rows another link character style in .docx (depends on the drawn row)",
}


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
        return para_matches_word_replace(before["body"][target_idx], after["body"][target_idx], word, replacement)

    return Call(
        args={"target": "search", "old_content": word, "content": replacement},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_rewrite_paragraph(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    bookmarks = bookmark_texts(view)
    candidates: list[tuple[int, dict[str, Any], str]] = []
    # Skip paragraphs holding comments: apply_content refuses replacing across annotations by design (OBJECT_IN_REPLACE_RANGE).
    for idx, block in plain_unique_paragraphs(
        view, skip_lists=True, skip_anchored=False, skip_comments=True, skip_bookmarks=False, skip_non_text_runs=True
    ):
        bm_spans = protected_char_spans(block["text"], bookmarks)
        for match in WORD_RE.finditer(block["text"]):
            word = match.group(0)
            if block["text"].count(word) != 1:
                continue
            # Keep range bookmark text unchanged so Allowed(replaced=1) stays accurate.
            if ranges_overlap(match.start(), match.end(), bm_spans):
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
        return para_matches_word_replace(before["body"][target_idx], after["body"][target_idx], word, replacement)

    return Call(
        args={"target": "search", "old_content": block["text"], "content": new_html},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_replace_all_matches(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    protected = [*comment_anchors(view), *bookmark_texts(view)]
    non_body_texts = [para["text"] for para in paragraphs_outside_body_text(view)]

    # Map each 4+ letter word to the body paragraphs containing it; reject words appearing in index/TOC blocks, locked sections, non-plain blocks, or tables/notes/headers/frames.
    word_blocks: dict[str, set[int]] = {}
    disqualified: set[str] = set()
    for idx, block in enumerate(view["body"]):
        if "cells" in block:
            continue
        text = block["text"]
        if is_index_block(view, idx) or in_locked_section(view, idx):
            for match in WORD_RE.finditer(text):
                disqualified.add(match.group(0))
            continue
        has_special = "\x00" in text
        blocked = [*field_spans(block["runs"])[0], *protected_char_spans(text, protected)]
        for match in WORD_RE.finditer(text):
            word = match.group(0)
            if has_special or ranges_overlap(match.start(), match.end(), blocked):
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
            if not para_matches_word_replace(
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
        for idx, block in plain_unique_paragraphs(view, skip_lists=True, skip_non_text_runs=True)
    }
    deletable_by_idx = {
        idx: block
        for idx, block in plain_unique_paragraphs(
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
        # Deleting across a section boundary is refused.
        if prev_block is None or view["body_sections"][prev_idx] != view["body_sections"][idx]:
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
    candidates = plain_unique_paragraphs(view, skip_lists=True)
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
    candidates = plain_unique_paragraphs(view, skip_lists=True)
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
    if is_index_block(view, 0):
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
    candidates = plain_unique_paragraphs(view, skip_lists=True)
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
    candidates = plain_unique_paragraphs(view, skip_lists=True)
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
        for idx, block in plain_unique_paragraphs(view, skip_lists=True)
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
        if all_table_cell_texts(tbl) != list(cells):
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
    """Build a ``table_set_cell`` call targeting a plain cell (no nested table, no formula) of a body table."""
    choices: list[tuple[int, dict[str, Any], int, str]] = []
    for table_idx, table_block in body_tables(view):
        for cell_pos, (cname, cprops, els) in enumerate(table_block["cells"]):
            # table_set_cell refuses to overwrite a field such as a mail merge field.
            if any("cells" in el or _has_field(el) for el in els) or cprops.get("formula"):
                continue
            choices.append((table_idx, table_block, cell_pos, cname))
    if not choices:
        return None
    table_idx, table_block, cell_pos, cell_name = rng.choice(choices)
    new_text = f"CellVal {rng.randrange(100, 999)}"

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        els = edited_cell_els(before, after, table_idx, cell_pos)
        if els is None:
            return False
        return len(els) == 1 and "cells" not in els[0] and els[0]["text"] == new_text

    return Call(
        args={"name": table_block["table_name"], "cell": cell_name, "text": new_text},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_insert_row(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    tables = grid_body_tables(view)
    if not tables:
        return None
    table_idx, table_block = rng.choice(tables)
    row_idx = rng.randrange(table_block["rows"] + 1)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        grids = band_grids(before, after, table_idx, axis="row")
        if grids is None:
            return False
        b_grid, a_grid = grids
        if len(a_grid) != len(b_grid) + 1:
            return False
        b_props = before["body"][table_idx]["row_props"]
        a_props = after["body"][table_idx]["row_props"]
        return (
            all(is_empty_cell(cell[1]) for cell in a_grid[row_idx])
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
            coords = cell_row_col(cname)
            if coords is None:
                return []
            blocked.add(coords[0] if axis == "row" else coords[1])
    return [i for i in range(count) if i not in blocked]


def _before_without_band(view: WriterSnap, table_block: dict[str, Any], axis: int, index: int) -> WriterSnap:
    """The snapshot without what sits in row (*axis* 0) or column (*axis* 1) *index* of *table_block*."""
    names = [
        cname
        for cname, _cprops, _els in table_block["cells"]
        if (coords := cell_row_col(cname)) is not None and coords[axis] == index
    ]
    return view["before_without_cells"](table_block["table_name"], names)


def _make_delete_row(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    choices: list[tuple[int, dict[str, Any], int]] = []
    for table_idx, table_block in grid_body_tables(view):
        for row_idx in _deletable_bands(table_block, "row"):
            choices.append((table_idx, table_block, row_idx))
    if not choices:
        return None
    table_idx, table_block, row_idx = rng.choice(choices)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        grids = band_grids(before, after, table_idx, axis="row")
        if grids is None:
            return False
        b_grid, a_grid = grids
        b_props = before["body"][table_idx]["row_props"]
        a_props = after["body"][table_idx]["row_props"]
        return (
            same_kept_cells(b_grid[:row_idx] + b_grid[row_idx + 1 :], a_grid)
            and a_props == b_props[:row_idx] + b_props[row_idx + 1 :]
        )

    return Call(
        args={"action": "delete", "axis": "row", "name": table_block["table_name"], "index": row_idx},
        allowed=Allowed(replaced=1, lost_before=_before_without_band(view, table_block, 0, row_idx)),
        landed=landed,
    )


def _make_insert_column(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    tables = grid_body_tables(view)
    if not tables:
        return None
    table_idx, table_block = rng.choice(tables)
    col_idx = rng.randrange(table_block["cols"] + 1)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        grids = band_grids(before, after, table_idx, axis="column")
        if grids is None:
            return False
        b_grid, a_grid = grids
        if len(a_grid) != len(b_grid):
            return False
        for b_row, a_row in zip(b_grid, a_grid):
            if len(a_row) != len(b_row) + 1:
                return False
            if not is_empty_cell(a_row[col_idx][1]) or a_row[:col_idx] + a_row[col_idx + 1 :] != b_row:
                return False
        return True

    return Call(
        args={"action": "insert", "axis": "column", "name": table_block["table_name"], "index": col_idx},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


def _make_delete_column(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    choices: list[tuple[int, dict[str, Any], int]] = []
    for table_idx, table_block in grid_body_tables(view):
        for col_idx in _deletable_bands(table_block, "column"):
            choices.append((table_idx, table_block, col_idx))
    if not choices:
        return None
    table_idx, table_block, col_idx = rng.choice(choices)

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        grids = band_grids(before, after, table_idx, axis="column")
        if grids is None:
            return False
        b_grid, a_grid = grids
        if len(a_grid) != len(b_grid):
            return False
        return same_kept_cells([row[:col_idx] + row[col_idx + 1 :] for row in b_grid], a_grid)

    return Call(
        args={"action": "delete", "axis": "column", "name": table_block["table_name"], "index": col_idx},
        allowed=Allowed(replaced=1, lost_before=_before_without_band(view, table_block, 1, col_idx)),
        landed=landed,
    )


def _make_insert_table_in_cell(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
    choices: list[tuple[int, dict[str, Any], int, str]] = []
    for table_idx, table_block in body_tables(view):
        for cell_pos, cell in enumerate(table_block["cells"]):
            # A nested table takes the place of the formula that works out the cell's value.
            if any("cells" in el for el in cell[2]) or is_formula_cell(cell[1]):
                continue
            choices.append((table_idx, table_block, cell_pos, cell[0]))
    if not choices:
        return None
    table_idx, table_block, cell_pos, cell_name = rng.choice(choices)
    tag = rng.randrange(100, 999)
    data = [[f"SubA {tag}", f"SubB {tag}"], [f"SubC {tag}", f"SubD {tag}"]]
    flat = [data[0][0], data[0][1], data[1][0], data[1][1]]

    def landed(before: WriterSnap, after: WriterSnap) -> bool:
        after_els = edited_cell_els(before, after, table_idx, cell_pos)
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
            and all_table_cell_texts(nested) == flat
        ):
            return False
        # Writer appends an empty trailing paragraph when a nested table is inserted at cell end.
        tail = after_els[table_pos + 1 :]
        return not tail or is_empty_cell(tail)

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
    tables = body_tables(view)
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
    for idx, block in plain_unique_paragraphs(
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
        old_style_color = visible_style_color(para_styles.get(before_para["ParaStyleName"], {}).get("CharColor"))
        new_style_color = visible_style_color(para_styles.get(target_style, {}).get("CharColor"))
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
        if not para_unchanged_except(before_para, after_para, frozenset({"runs"})):
            return False
        expected_runs = expected_formatted_runs(before_para["runs"], word, updates)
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
        if not para_unchanged_except(before_para, after_para, frozenset({"runs"})):
            return False
        expected_runs = expected_formatted_runs(before_para["runs"], word, updates)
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
    used_outside = {para["ParaStyleName"] for para in paragraphs_outside_body_text(view)}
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
    # Runs omit black and automatic colour, as visible_style_color does.
    old_pair = (visible_style_color(old_style.get("CharColor")), old_style["CharColorTheme"])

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
        return merge_text_runs(out)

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
            if not para_unchanged_except(before_para, after_para, frozenset({"runs"})):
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

# ``page_replace_header_footer_text`` region names and the page style property each one edits.
REGION_TEXT_PROPS: dict[str, str] = {
    "header": "HeaderText",
    "footer": "FooterText",
    "header_first": "HeaderTextFirst",
    "footer_first": "FooterTextFirst",
    "header_left": "HeaderTextLeft",
    "footer_left": "FooterTextLeft",
}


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
        if all_table_cell_texts(tables[0]) != [left, right]:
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


def make_change_region_word(region: str) -> Callable[[WriterSnap, random.Random], Call[WriterSnap, Allowed] | None]:
    """Build the maker for a ``page_replace_header_footer_text`` edit of one word in *region*."""
    kind = region.split("_")[0]
    prop = REGION_TEXT_PROPS[region]

    def make(view: WriterSnap, rng: random.Random) -> Call[WriterSnap, Allowed] | None:
        style = view["first_page_style"] or "Standard"
        part = view["parts"][kind]
        if not part["on"].get(style):
            return None
        region_key = f"{style}/{prop}"
        els = part["regions"].get(region_key, [])
        region_plain_texts = [MARKER_RE.sub("", e["text"]) for e in els if "cells" not in e]
        candidates: list[tuple[int, str]] = []
        for p_idx, block in enumerate(els):
            if "cells" in block:
                continue
            # Skip both fixed TextField spans and dynamic \x00field:...\x00 / \x00fn\x00 marker spans.
            blocked = [*field_spans(block["runs"])[0], *marker_spans(block["text"])]
            for match in WORD_RE.finditer(block["text"]):
                word = match.group(0)
                if ranges_overlap(match.start(), match.end(), blocked):
                    continue
                if sum(t.count(word) for t in region_plain_texts) != 1:
                    continue
                candidates.append((p_idx, word))
        if not candidates:
            return None
        p_idx, word = rng.choice(candidates)
        replacement = f"{word}{kind.title()}{rng.randrange(100, 999)}"

        def landed(before: WriterSnap, after: WriterSnap) -> bool:
            b_els = before["parts"][kind]["regions"].get(region_key, [])
            a_els = after["parts"][kind]["regions"].get(region_key, [])
            if len(a_els) != len(b_els) or "cells" in a_els[p_idx]:
                return False
            if not para_matches_word_replace(b_els[p_idx], a_els[p_idx], word, replacement):
                return False
            for i, (b_el, a_el) in enumerate(zip(b_els, a_els)):
                if i != p_idx and comparable_block(b_el) != comparable_block(a_el):
                    return False
            return True

        return Call(
            args={"style": style, "region": region, "old_content": word, "content": replacement},
            allowed=Allowed(parts=frozenset({kind})),
            landed=landed,
        )

    return make


# --- Notes and more actions -------------------------------------------------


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
        for idx, block in plain_unique_paragraphs(view, skip_lists=True)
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
        return after_para.get("BreakType") == "PAGE_BEFORE" and para_unchanged_except(
            before_para, after_para, frozenset({"BreakType"})
        )

    return Call(
        args={"before_text": para_text},
        allowed=Allowed(replaced=1),
        landed=landed,
    )


# --- Plain list of the first 28 Writer edit actions -------------------------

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
    Action("change one word in the footer", "page_replace_header_footer_text", "header_footer", make_change_region_word("footer")),
    # Notes and more
    Action("add a footnote", "footnote_insert", "notes", make_insert_note("footnote")),
    Action("add a comment", "comment_add", "notes", make_add_comment),
    Action("insert a page break", "page_insert_break", "notes", _make_insert_page_break),
]

# The combined catalog lives in writer_catalog.py so this module stays the first 28 actions.
