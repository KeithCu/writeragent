# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Paragraph-edge geometry for apply_content: the paragraph-boundary insert cursor for block content beside a match, growing a match over edge line breaks so a block write does not split or double them, and dropping edge blanks a form-field search match already left in the document."""

from __future__ import annotations

import re
from typing import Any

from plugin.doc.text_helpers import TrackedDeletions, iter_elements
from plugin.framework.errors import uno_read
from plugin.writer import html_import_styles, record_changes, search_normalize
from plugin.writer.edit_locks import FORM_FIELD_PORTIONS

# Tags, line breaks, and horizontal spaces at an HTML edge. A blank inside a tag
# is skipped when counting, so ``<p class="a b">`` does not look like a leading space.
_HTML_EDGE_ATOM = rf"(?:<[^>]+>|\n|{search_normalize.HORIZONTAL_SPACE_CLASS})"
_LEADING_HTML_EDGE_RE = re.compile(_HTML_EDGE_ATOM + "*")
_TRAILING_HTML_EDGE_RE = re.compile(_HTML_EDGE_ATOM + r"*\Z")
_HTML_BLANK_RE = re.compile(search_normalize.HORIZONTAL_SPACE_CLASS + r"(?![^<>]*>)")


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


def _html_edge_run(html: str, *, leading: bool) -> re.Match[str]:
    """The run of tags, line breaks, and horizontal spaces at one end of *html*.

    The pattern can match empty, so the search always succeeds.
    """
    matched = _LEADING_HTML_EDGE_RE.match(html) if leading else _TRAILING_HTML_EDGE_RE.search(html)
    assert matched is not None
    return matched


def _match_left_form_field_edge_blank(found: Any, *, leading: bool) -> bool:
    """True when *found* left an edge blank in the document beside a form field.

    A match that itself starts or ends with a horizontal space already covers that
    blank, so writing the same blank from *content* is not a double. The gap from
    the match to the paragraph edge must be empty or only horizontal space, and it
    must hold a checkbox, drop-down, or text form field.
    """
    matched = found.getString() or ""
    edge = matched[:1] if leading else matched[-1:]
    if search_normalize.is_horizontal_space(edge):
        return False
    text = found.getText()
    gap = text.createTextCursorByRange(found.getStart() if leading else found.getEnd())
    if leading:
        gap.gotoStartOfParagraph(True)
    else:
        gap.gotoEndOfParagraph(True)
    gap_text = gap.getString() or ""
    return (not gap_text or search_normalize.is_horizontal_space(gap_text)) and bool(
        record_changes.range_portions(gap, FORM_FIELD_PORTIONS)
    )


def trim_form_field_search_edge_blanks(found: Any, old_html: str, content: str) -> str:
    """Drop edge blanks that a form-field search match already left in the document.

    Block HTML needles lose those blanks in ``html_to_plain_text``, so the match
    starts after them. Writing the same blanks from *content* would double them.
    Only as many blanks as *old_html* has on that edge are removed, and only when
    the match left the blank in the document beside a checkbox, drop-down, or
    text form field.
    """
    for leading in (True, False):
        if not _match_left_form_field_edge_blank(found, leading=leading):
            continue
        old_edge = _html_edge_run(
            html_import_styles.normalize_character_references(old_html), leading=leading
        )
        n = len(_HTML_BLANK_RE.findall(old_edge.group()))
        if not n:
            continue
        content = html_import_styles.normalize_character_references(content)
        new_edge = _html_edge_run(content, leading=leading)
        trimmed = _HTML_BLANK_RE.sub("", new_edge.group(), count=n)
        content = content[: new_edge.start()] + trimmed + content[new_edge.end() :]
    return content
