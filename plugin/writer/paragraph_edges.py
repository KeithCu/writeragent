# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Paragraph-edge geometry for apply_content: the paragraph-boundary insert cursor for block content beside a match, and growing a match over edge line breaks so a block write does not split or double them."""

from __future__ import annotations

from typing import Any

from plugin.doc.text_helpers import TrackedDeletions, iter_elements
from plugin.framework.errors import uno_read
from plugin.writer import search_normalize


def paragraph_boundary_cursor(text_obj: Any, found: Any, position: str) -> tuple[Any, bool]:
    """Collapsed cursor at the paragraph boundary nearest the match, for block content.

    ``before`` -> start of the paragraph holding the match start; ``after`` -> end of the
    paragraph holding the match end. The flag says whether the match edge was not already
    on that boundary (the insert moved away from the exact edge).
    """
    if position == "before":
        cursor = text_obj.createTextCursorByRange(found.getStart())
        moved = not cursor.isStartOfParagraph()
        cursor.gotoStartOfParagraph(False)
        return cursor, moved
    cursor = text_obj.createTextCursorByRange(found.getEnd())
    moved = not cursor.isEndOfParagraph()
    cursor.gotoEndOfParagraph(False)
    return cursor, moved


def fills_paragraphs(found: Any, deletions: TrackedDeletions) -> bool:
    """True when the paragraphs *found* starts and ends in show no other text than *found*, white space aside."""
    span = found.getText().createTextCursorByRange(found.getStart())
    span.gotoStartOfParagraph(False)
    span.gotoRange(found.getEnd(), True)
    span.gotoEndOfParagraph(True)
    return deletions.text_of(span).strip() == deletions.text_of(found).strip()


def _starts_paragraph(rng: Any) -> bool:
    return rng.getText().createTextCursorByRange(rng.getStart()).isStartOfParagraph()


def _is_plain_edge_range(rng: Any, *, spaces: bool) -> bool:
    """True when *rng* holds only manual line breaks, plus horizontal whitespace when *spaces*, and no non-text objects or redlines.

    A bookmark is fine only at the paragraph start: it marks the paragraph, which the read shows.
    One further in would be deleted with the white space around it.
    """
    edge = rng.getString()
    rest = edge.replace("\n", "")
    if not edge or (rest and not (spaces and search_normalize.is_horizontal_space(rest))):
        return False
    for para in iter_elements(rng.createEnumeration()):
        for portion in iter_elements(para.createEnumeration()):
            kind = uno_read(lambda: portion.getPropertyValue("TextPortionType"), None)
            if kind == "Bookmark" and _starts_paragraph(portion):
                continue
            if kind not in ("Text", "SoftPageBreak"):
                return False
    return True


def grow_to_paragraph_over_edge_space(found: Any, *, spaces: bool) -> Any:
    """Expand *found* to the paragraph edges when only manual line breaks, plus horizontal whitespace when *spaces*, lie outside it.

    Block HTML written over a range that stops short of the paragraph edge counts as a partial
    match and splits the paragraph, and search needles never reach a paragraph's edge line breaks
    (``normalize_search_string_for_find`` strips them), so a block that writes its own ``<br>``
    would double them. Anchor spans pass ``spaces=False``: their ends are the caller's anchors,
    and only the edge line breaks every needle drops are added.
    """
    text = found.getText()
    start = text.createTextCursorByRange(found.getStart())
    end = text.createTextCursorByRange(found.getEnd())
    if start.isStartOfParagraph() and end.isEndOfParagraph():
        return found
    start_pos = found.getStart()
    end_pos = found.getEnd()
    if not start.isStartOfParagraph():
        left = text.createTextCursorByRange(start_pos)
        left.gotoStartOfParagraph(True)
        if not _is_plain_edge_range(left, spaces=spaces):
            return found
        start_pos = left.getStart()
    if not end.isEndOfParagraph():
        right = text.createTextCursorByRange(end_pos)
        right.gotoEndOfParagraph(True)
        if not _is_plain_edge_range(right, spaces=spaces):
            return found
        end_pos = right.getEnd()
    grown = text.createTextCursorByRange(start_pos)
    grown.gotoRange(end_pos, True)
    return grown
