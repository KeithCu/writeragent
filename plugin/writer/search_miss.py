# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""The not-found response, oversized refusal, anchor-miss messages and near-miss hint."""

from __future__ import annotations

import logging
from itertools import islice
from typing import Any, Iterator, Literal

from plugin.doc.text_helpers import (
    TrackedDeletions,
    get_document_length,
    get_string_without_tracked_deletions,
    iter_elements,
    normalize_linebreaks,
)
from plugin.framework.errors import reraise_if_disposed, uno_read
from plugin.framework.uno_context import supports_service
from plugin.writer.match_location import document_has_indexes, iter_header_footer_texts
from plugin.writer.review_scan import document_has_tracked_deletions
from plugin.writer.search_normalize import fold_with_spans
from plugin.writer.search_options import resolve_case_sensitive
from plugin.writer.shape_text_search import drawing_shape_containing, iter_text_frame_names

log = logging.getLogger("writeragent.writer")


MIN_OVERSIZED_CHARS = 100
OVERSIZED_OLD_CONTENT_MESSAGE = (
    "old_content covers most of the document. Use target='full_document' with "
    "content only — do not pass the whole document as old_content."
)


# LibreOffice search runs on raw node text without a layout, so matches wholly inside pending
# deletions are filtered out and regexes across a deletion are not found.
TRACKED_DELETION_HINT = (
    " This document has pending tracked deletions: matches inside deleted text are left out,"
    " and a regex that runs across a deletion is not found. Use a shorter piece on one side of it."
)


def shape_only_search_response(subject: str, shape_name: str, *, review: bool = False) -> dict[str, Any]:
    """SHAPE_TEXT_NEEDS_DELEGATION payload: status, code, message, replaced_count 0."""
    note = "In review mode it cannot be edited as a tracked change; " if review else ""
    verb = "edit" if review else "Edit"
    message = (
        f"{subject} is only inside a drawing shape / floating text box ('{shape_name}'). "
        f"{note}{verb} it via the shapes toolset (delegate_to_subagent domain='shapes')."
    )
    return {
        "status": "error",
        "code": "SHAPE_TEXT_NEEDS_DELEGATION",
        "message": message,
        "replaced_count": 0,
    }


_MISS_ANCHOR_SCAN_LIMIT = 200


def _iter_miss_anchors(doc: Any) -> Iterator[tuple[str, Any]]:
    """Yield ``(kind, uno_obj)`` for footnotes, endnotes, and non-comment text fields.

    Each kind is capped at ``_MISS_ANCHOR_SCAN_LIMIT``; the field cap counts every
    enumerated field, comments included.
    """
    for kind, getter in (("footnote", doc.getFootnotes), ("endnote", doc.getEndnotes)):
        notes = getter()
        for idx in range(min(notes.getCount(), _MISS_ANCHOR_SCAN_LIMIT)):
            yield kind, notes.getByIndex(idx)
    for fld in islice(iter_elements(doc.getTextFields().createEnumeration()), _MISS_ANCHOR_SCAN_LIMIT):
        # LibreOffice search strips comment anchors (sw/source/core/crsr/findtxt.cxx lcl_CleanStr).
        if not supports_service(fld, "com.sun.star.text.textfield.Annotation"):
            yield "field", fld


def _note_or_field_inside(
    doc: Any, needle: str, *, lenient: bool, subject: str = "old_content"
) -> str | None:
    """Explain a search miss when a footnote, endnote, or field sits inside *needle*.

    ``getString()`` expands a footnote's label and a field's value
    (``sw/source/filter/ascii/ascatr.cxx SwASC_AttrIter::OutAttr``), whereas LibreOffice search
    sees a placeholder character there (``sw/source/core/crsr/findtxt.cxx lcl_CleanStr``
    replaces fields with ``\\x7f``, leaves footnote characters in place, and removes comment
    anchors). Checking paragraph text around each anchor catches both needles that include the
    rendered label/value and needles that omit it.
    """
    folded_needle, _needle_map = _fold_for_miss_compare(normalize_linebreaks(needle), lenient=lenient)
    if not folded_needle:
        return None
    window = len(needle)
    for kind, obj in _iter_miss_anchors(doc):
        anchor = uno_read(lambda: obj.getAnchor(), None)
        if anchor is None:
            continue
        text = anchor.getText()
        shown = anchor.getString()
        left_cur = text.createTextCursorByRange(anchor.getStart())
        left_cur.gotoStartOfParagraph(True)
        left = left_cur.getString()
        if len(left) > window:
            left = left[-window:]
        right_cur = text.createTextCursorByRange(anchor.getEnd())
        right_cur.gotoEndOfParagraph(True)
        right = right_cur.getString()
        if len(right) > window:
            right = right[:window]
        without_anchor = _fold_for_miss_compare(left + right, lenient=lenient)[0]
        with_anchor = _fold_for_miss_compare(left + shown + right, lenient=lenient)[0] if shown else ""
        if folded_needle not in without_anchor and folded_needle not in with_anchor:
            continue
        if (
            folded_needle in _fold_for_miss_compare(left, lenient=lenient)[0]
            or folded_needle in _fold_for_miss_compare(right, lenient=lenient)[0]
        ):
            continue
        return (
            f"A {kind} (shown as '{shown}') sits inside that text, and LibreOffice search "
            f"cannot match across it; use {subject} for the text on one side of the {kind}."
        )
    return None


def build_search_not_found_response(
    doc: Any,
    needle: str,
    *,
    case_sensitive: bool | None = None,
    use_regex: bool = False,
    all_matches: bool = False,
    lenient: bool = True,
    subject: str = "old_content",
    refuse_oversized: bool = False,
    review: bool = False,
) -> dict[str, Any]:
    """Standardized search not-found response dictionary.

    The builder sweeps floating shapes so any search tool whose needle is confined
    to a shape directs the caller to the shapes toolset. The subject parameter names
    the tool parameter visible to the model (such as 'old_content' or 'search_text').
    The document model doc and a non-empty search needle are required.
    When refuse_oversized is True (used by old_content replace tools), a needle covering
    more than 50% of the document body without a close mismatch returns OLD_CONTENT_TOO_LARGE.
    """
    shape_name = drawing_shape_containing(
        doc,
        needle,
        use_regex=use_regex,
        case_sensitive=resolve_case_sensitive(case_sensitive),
    )
    if shape_name:
        return shape_only_search_response(subject, shape_name, review=review)

    # Near-miss mismatch detection: read the visible haystack once and share it between
    # closest_mismatch and the visible-text presence check below. Compute closest first so a
    # typo in a needle covering >50% of the body still gets a near-miss hint.
    hay = get_search_miss_haystack(doc) if not use_regex else ""
    closest = search_closest_mismatch(doc, needle, lenient=lenient, hay=hay) if not use_regex else None

    # The oversized refusal tells the model to use target='full_document', which
    # only the old_content edit tools have; callers opt in via refuse_oversized=True.
    if refuse_oversized and closest is None and not use_regex and old_content_covers_most(doc, len(needle)):
        return {
            "status": "error",
            "code": "OLD_CONTENT_TOO_LARGE",
            "message": OVERSIZED_OLD_CONTENT_MESSAGE,
            "replaced_count": 0,
            "oversized": True,
        }

    note = (
        None
        if use_regex
        else uno_read(
            lambda: _note_or_field_inside(doc, needle, lenient=lenient, subject=subject),
            None,
        )
    )

    has_tracked = document_has_tracked_deletions(doc)
    hint = TRACKED_DELETION_HINT if has_tracked else ""
    if all_matches:
        base_msg = "Replaced 0 occurrence(s). No matches found. Try a shorter substring." + hint
    else:
        base_msg = f"{subject} not found in document. Try a shorter, unique substring." + hint

    if note:
        base_msg = f"{base_msg} {note}"
    elif closest:
        base_msg = f"{base_msg} {closest['message']}"
    elif not use_regex and _visible_text_contains_needle(hay, needle, lenient=lenient):
        if document_has_indexes(doc):
            base_msg = (
                f"{base_msg} The text is present in the document, but may sit inside a table of "
                "contents / index (not editable by search) or span a field, embedded object, or "
                "manual line break; edit a shorter piece outside the index or on one side of the break."
            )
        else:
            base_msg = (
                f"{base_msg} The text is present in the document, but LibreOffice search cannot match "
                "across a field, embedded object, or manual line break inside it; try a shorter piece "
                "on one side of the field, object, or break."
            )

    resp: dict[str, Any] = {
        "status": "error",
        "code": "OLD_CONTENT_NOT_FOUND",
        "message": base_msg,
        "replaced_count": 0,
    }
    if closest:
        resp["closest_match"] = closest["closest_match"]
        resp["diff_at"] = closest["diff_at"]
    return resp


AnchorMissKind = Literal["start", "end", "different_text", "overlap"]


def anchor_miss_message(kind: AnchorMissKind, *, tracked_deletions: bool = False) -> str:
    """Return an error message for a failed start_anchor or end_anchor search."""
    if kind == "start":
        msg = "start_anchor not found in document."
    elif kind == "different_text":
        msg = "end_anchor after start_anchor is not in the same text, so it cannot be one range."
    elif kind == "overlap":
        msg = (
            "end_anchor falls inside start_anchor instead of ending at or after it; "
            "choose an end_anchor that ends at or after start_anchor, or use old_content for a single phrase."
        )
    else:
        msg = "end_anchor not found after start_anchor."
    hint = TRACKED_DELETION_HINT if tracked_deletions else ""
    return msg + hint


def old_content_covers_most(doc: Any, needle_len: int) -> bool:
    """Check whether a search needle spans more than half the document body.

    Compares *needle_len* against the visible body length (``get_document_length``).
    If the needle length exceeds half the body character count, caller directs the user
    to target='full_document'. Short needles (under 100 characters) are never oversized:
    local edits on small documents or headings must not be forced to whole-document
    replacements. An empty body or non-positive needle length returns False.
    """
    if needle_len < MIN_OVERSIZED_CHARS:
        return False
    length = get_document_length(doc)
    return 0 < length < 2 * needle_len


def _fold_for_miss_compare(s: str, *, lenient: bool) -> tuple[str, list[int]]:
    if not lenient:
        return s, list(range(len(s)))
    folded_s, spans = fold_with_spans(s, case_sensitive=False, folded=True)
    return folded_s, [span[0] for span in spans]


def _visible_text_contains_needle(hay: str, needle: str, *, lenient: bool) -> bool:
    """True when *needle* appears in the document's visible haystack even though LO search missed it."""
    if not needle or not hay:
        return False
    folded_needle, _needle_map = _fold_for_miss_compare(normalize_linebreaks(needle), lenient=lenient)
    folded_hay, _hay_map = _fold_for_miss_compare(normalize_linebreaks(hay), lenient=lenient)
    return bool(folded_needle) and folded_needle in folded_hay


def closest_mismatch(
    needle: str,
    hay: str,
    *,
    lenient: bool,
) -> dict[str, Any] | None:
    """Find the best-matching window in *hay* for *needle* and report its first mismatch.

    Windows are scored by folded common-prefix length, with ties broken by earlier
    start. If the folded needle appears as a prefix of any window (an exact match),
    None is returned. Candidate starts are accelerated via str.find on the prefix.
    """
    if not needle or not hay:
        return None

    folded_needle, needle_map = _fold_for_miss_compare(needle, lenient=lenient)
    folded_hay, hay_map = _fold_for_miss_compare(hay, lenient=lenient)

    needle_len = len(folded_needle)
    hay_len = len(folded_hay)
    if needle_len == 0 or hay_len == 0:
        return None

    min_score = max(1, min(8, needle_len // 2))
    candidate = folded_needle[:min_score]

    best_score = -1
    best_i = -1
    best_diff = -1
    comparisons = 0
    max_comparisons = 2_000_000

    start_pos = 0
    while True:
        if comparisons >= max_comparisons:
            break
        i = folded_hay.find(candidate, start_pos)
        if i == -1:
            break
        start_pos = i + 1

        window_len = min(needle_len, hay_len - i)
        mismatch_found = False
        diff_idx = -1
        score = min_score
        comparisons += min_score
        for j in range(min_score, window_len):
            comparisons += 1
            if folded_needle[j] == folded_hay[i + j]:
                score += 1
            else:
                mismatch_found = True
                diff_idx = j
                break
            if comparisons >= max_comparisons:
                break

        if not mismatch_found and score == needle_len:
            return None

        if mismatch_found and score > best_score:
            best_score = score
            best_i = i
            best_diff = diff_idx

    if best_score < min_score:
        return None

    diff_at = needle_map[best_diff]
    raw_needle_char = needle[diff_at]
    raw_hay_pos = hay_map[best_i + best_diff]
    raw_hay_char = hay[raw_hay_pos]

    raw_start = hay_map[best_i]
    raw_end = hay_map[min(best_i + needle_len - 1, hay_len - 1)] + 1
    window = hay[raw_start:raw_end]
    preview = window[:16] + ("\u2026" if len(window) > 16 else "")

    msg = (
        f"closest match starts {preview!r}, differs at character {diff_at}: "
        f"{raw_needle_char} vs {raw_hay_char}"
    )
    return {
        "closest_match": preview,
        "diff_at": diff_at,
        "message": msg,
    }


MAX_MISS_HAYSTACK_CHARS = 2_000_000


def get_search_miss_haystack(doc: Any) -> str:
    """Read document body, text frames (Word text boxes included), and header/footer regions (without tracked deletions) for near-miss search."""
    try:
        deletions = TrackedDeletions(doc)
        body = doc.getText()
        body_text = get_string_without_tracked_deletions(body, deletions.state_at(body))
    except Exception as exc:
        reraise_if_disposed(exc)
        log.warning("Failed to read document body for search miss: %s", exc)
        return ""

    parts = [body_text]
    try:
        frames = doc.getTextFrames()
        for name in iter_text_frame_names(doc):
            try:
                frame = frames.getByName(name)
                text = frame.getText()
                frame_text = get_string_without_tracked_deletions(text, deletions.state_at(text))
                if frame_text:
                    parts.append(frame_text)
            except Exception as exc:
                reraise_if_disposed(exc)
                log.warning("Failed to read text frame %r for search miss: %s", name, exc)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.warning("Failed to enumerate text frames for search miss: %s", exc)

    seen_regions: set[str] = set()
    for _style, _kind, _region, xtext in iter_header_footer_texts(doc):
        try:
            region_text = get_string_without_tracked_deletions(xtext, deletions.state_at(xtext))
        except Exception as exc:
            reraise_if_disposed(exc)
            log.warning("Failed to read header/footer text for search miss: %s", exc)
            continue
        if region_text and region_text not in seen_regions:
            seen_regions.add(region_text)
            parts.append(region_text)

    hay = "\n".join(parts)
    return hay[:MAX_MISS_HAYSTACK_CHARS]


def search_closest_mismatch(
    doc: Any,
    needle: str,
    *,
    lenient: bool = True,
    hay: str | None = None,
) -> dict[str, Any] | None:
    """Find the closest matching passage in the document for a failed search needle."""
    if hay is None:
        hay = get_search_miss_haystack(doc)
    return closest_mismatch(needle, hay, lenient=lenient)
