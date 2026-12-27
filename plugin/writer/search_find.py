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
"""LibreOffice descriptor search with tracked deletions filtered out, literal/folded/paragraph-chain matching, occurrence and anchor-span lookup."""

from __future__ import annotations

import logging
import re as re_mod
import unicodedata
from collections import deque
from dataclasses import replace
from itertools import islice
from typing import Any, Callable, Iterable, Iterator

from plugin.doc.text_helpers import (
    TrackedDeletions,
    get_string_without_tracked_deletions,
    is_text_table,
    iter_elements,
    normalize_linebreaks,
    read_visible_body,
    visible_point_in_paragraph,
)
from plugin.framework.errors import ToolExecutionError, make_tool_error, uno_read
from plugin.framework.uno_context import uno_same
from plugin.writer import edit_locks, html_import_styles, match_location
from plugin.writer.math.html_math_segment import html_fragment_contains_mixed_math, segment_html_with_mixed_math
from plugin.writer.search_miss import AnchorMissKind, build_search_not_found_response
from plugin.writer.search_normalize import (
    SOFT_HYPHEN,
    MatchMode,
    escape_for_lo_regex,
    fold_with_spans,
    match_modes,
    normalize_search_string_for_find,
)
from plugin.writer.search_options import (
    MAX_SEARCH_REPLACEMENTS,
    SEARCH_CASE_SENSITIVE_DEFAULT,
    parse_non_negative_int,
    resolve_case_sensitive,
)

log = logging.getLogger("writeragent.writer")


class OccurrenceOutOfRange(IndexError):
    """Raised by find_occurrence_range when matches exist in *mode* but occurrence is past the end."""

    mode: MatchMode

    def __init__(self, message: str, mode: MatchMode) -> None:
        super().__init__(message)
        self.mode = mode


class MatchOnlyInIndex(ValueError):
    """Raised when every match of a search needle sits inside a document index (such as a TOC)."""

    mode: MatchMode

    def __init__(self, message: str, mode: MatchMode) -> None:
        super().__init__(message)
        self.mode = mode


def find_next_after_match(doc: Any, found: Any, sd: Any) -> Any:
    """Resume LO search after *found* — use getEnd() so the next hit starts after the match.

    A zero-length hit does not advance getEnd(), so returning None is what stops
    the edit-path loops at one empty range.
    """
    # A getString failure means the range is dead; it is not caught here because
    # findNext would raise the same error.
    if found.getString() == "":
        return None
    return doc.findNext(found.getEnd(), sd)


def find_text_ranges(
    model: Any,
    search: str,
    limit: int | None = None,
    case_sensitive: bool = SEARCH_CASE_SENSITIVE_DEFAULT,
) -> list[dict[str, Any]]:
    """Find body occurrences of *search*, returning ``{"start": int, "end": int, "text": str}``
    dicts in ``get_content``'s ``document_length`` space.

    A failure (closed document or UNO error) propagates; it is not an empty hit list.
    ``limit is None`` means no cap.
    """
    sd = search_descriptor(model, search, False, case_sensitive)
    body = model.getText()
    hits = (h for h in _iter_descriptor_hits(model, sd, TrackedDeletions(model)) if uno_same(h.getText(), body))
    matches: list[dict[str, Any]] = []
    taken = 0
    while limit is None or len(matches) < limit:
        # Each batch at least doubles what was read, so many unmeasurable hits cost few body walks.
        batch = list(islice(hits, None if limit is None else max(limit - len(matches), taken)))
        if not batch:
            break
        taken += len(batch)
        positions = [p for h in batch for p in (h.getStart(), h.getEnd())]
        text, offsets, _unused = read_visible_body(model, positions)
        for start, end in zip(offsets[::2], offsets[1::2], strict=True):
            if start is None or end is None:
                raise ToolExecutionError("Could not measure the offsets of a match.")
            # Skip zero-length visible spans (e.g. collapsed fields or anchors).
            if start < end:
                matches.append({"start": start, "end": end, "text": text[start:end]})
    return matches[:limit]


def _compare_normalize_with_spans(s: str, mode: MatchMode) -> tuple[str, list[tuple[int, int]]]:
    """Normalize *s* for paragraph-chain matching using the shared search-folding rules."""
    return fold_with_spans(normalize_linebreaks(s), case_sensitive=mode.case_sensitive, folded=mode.folded)


def _line_count(text: str) -> int:
    """Lines in a paragraph's visible text: its manual line breaks plus one."""
    return normalize_linebreaks(text).count("\n") + 1


def _drop_break_spaces(
    norm: str,
    spans: list[tuple[int, int]],
    *,
    consumed: int | None = None,
    from_end: bool = False,
) -> tuple[str, list[tuple[int, int]]]:
    """Drop folded spaces next to a ``\\n`` (and their spans).

    When *consumed* is set, consider only the first *consumed* breaks, or the
    last *consumed* breaks when *from_end* is true.
    """
    # A read keeps the spaces beside <br/> but html_to_search_text drops them, so spaces next to
    # a manual line break are optional, as in escape_for_lo_regex. On a head/tail match, spaces
    # beside unconsumed breaks stay literal so a needle edge space still matches text there.
    breaks = [i for i, ch in enumerate(norm) if ch == "\n"]
    if consumed is not None:
        breaks = breaks[max(len(breaks) - consumed, 0) :] if from_end else breaks[:consumed]
    near = {j for b in breaks for j in (b - 1, b + 1)}
    keep = [i for i, ch in enumerate(norm) if not (ch == " " and i in near)]
    return "".join(norm[i] for i in keep), [spans[i] for i in keep]


def _paragraph_matches_part(
    para_text: str,
    part: str,
    mode: MatchMode,
    *,
    head: bool = False,
    tail: bool = False,
) -> tuple[bool, int | None]:
    """Compare a paragraph to a search part; return (ok, offset_len).

    *head*: part must match the start of the paragraph; offset_len is the visible end offset.
    *tail*: part must match the end; offset_len is the visible start offset.
    Neither flag: full paragraph must equal part (after normalize).
    A part that spans lines treats spaces beside the breaks it covers as optional; a space never stands in for a break.
    """
    para_text = normalize_linebreaks(para_text)
    part = normalize_linebreaks(part)
    expected_norm, _expected_spans = _compare_normalize_with_spans(part, mode)
    actual_norm, spans = _compare_normalize_with_spans(para_text, mode)
    if "\n" in part:
        expected_norm, _expected_spans = _drop_break_spaces(expected_norm, _expected_spans)
        actual_norm, spans = _drop_break_spaces(
            actual_norm,
            spans,
            consumed=expected_norm.count("\n") if head or tail else None,
            from_end=tail,
        )
    if head:
        start_idx = 1 if (not expected_norm.startswith(" ") and actual_norm.startswith(" ")) else 0
        if not actual_norm[start_idx:].startswith(expected_norm):
            return False, None
        if not expected_norm:
            return True, spans[start_idx - 1][1] if start_idx else 0
        return True, spans[start_idx + len(expected_norm) - 1][1]
    if tail:
        end_idx = len(actual_norm) - 1 if (not expected_norm.endswith(" ") and actual_norm.endswith(" ")) else len(actual_norm)
        if not actual_norm[:end_idx].endswith(expected_norm):
            return False, None
        if not expected_norm:
            return True, spans[end_idx][0] if end_idx < len(spans) else len(para_text)
        return True, spans[end_idx - len(expected_norm)][0]
    return actual_norm.strip(" ") == expected_norm.strip(" "), None


def _in_body(body: Any, rng: Any) -> bool:
    """True when *rng* lies in *body* or one of its tables (node order between its ends).

    Guards against LO 25.2.0-25.2.6 (tdf#168008) where ``compareRegionStarts`` does
    not throw for a range in another text (header, footer, or frame).
    """
    return uno_read(
        lambda: body.compareRegionStarts(body.getStart(), rng) >= 0
        and body.compareRegionStarts(rng, body.getEnd()) >= 0,
        False,
    )


def _starts_before(body: Any, left: Any, right: Any) -> bool:
    """True when *left* comes before *right* in LibreOffice's search order (body and its tables,
    then other texts). Two different texts outside the body have no order and return False."""
    in_l, in_r = _in_body(body, left), _in_body(body, right)
    if in_l != in_r:
        return in_l
    order = uno_read(lambda: body.compareRegionStarts(left, right), None) if in_l else None
    if order is None:
        order = uno_read(lambda: left.getText().compareRegionStarts(left, right), None)
    if order is not None:
        return order == 1
    return False


_NO_HIT = object()


def _merge_in_search_order(body: Any, first: Iterator[Any], second: Iterator[Any]) -> Iterator[Any]:
    """Merge two hit streams, each already in LibreOffice search order, into one stream in that order.

    LibreOffice searches the body and its tables first, then other texts
    (SwXTextDocument::FindAny, sw/source/uibase/uno/unotxdoc.cxx); _starts_before applies that
    order. On a tie, or for two hits in different texts outside the body, the hit from *first*
    comes out ahead. The head of *first* is read before the head of *second*.
    """
    a = next(first, _NO_HIT)
    b = next(second, _NO_HIT)
    while a is not _NO_HIT and b is not _NO_HIT:
        if _starts_before(body, b, a):
            yield b
            b = next(second, _NO_HIT)
        else:
            yield a
            a = next(first, _NO_HIT)
    if a is not _NO_HIT:
        yield a
        yield from first
    if b is not _NO_HIT:
        yield b
        yield from second


def _crossing_hits(doc: Any, sd: Any, deletions: TrackedDeletions, after: Any) -> deque[Any]:
    """Literal matches of *sd* that run across a pending deletion, body first."""
    pattern = re_mod.compile(
        sd.SearchString if sd.SearchRegularExpression else re_mod.escape(sd.SearchString),
        0 if sd.SearchCaseSensitive else re_mod.IGNORECASE,
    )
    body = doc.getText()
    hits = [h for h in deletions.crossing_matches(pattern) if after is None or not _starts_before(body, h, after)]
    # Redlines list headers and frames before the body (node order); the search lists the body first.
    hits.sort(key=lambda h: not _in_body(body, h))
    return deque(hits)


def iter_descriptor_hits_with_text(
    doc: Any,
    sd: Any,
    deletions: TrackedDeletions,
    after: Any = None,
    *,
    literal: bool = True,
    with_text: bool = False,
) -> Iterator[tuple[Any, str | None]]:
    """Yield ``(hit, visible_or_none)`` for non-struck LO hits and literal crossing hits.

    Drops native hits when pending deletions (one or several together) leave no visible text.
    ``visible_or_none`` is None when no deletion overlaps *hit* or *with_text* is False for a
    crossing hit, avoiding discarded ``visible_text`` reads. *literal* is False for a caller's own
    regex: it is ICU syntax, which Python re cannot run.
    """
    crossing = _crossing_hits(doc, sd, deletions, after) if literal and deletions else deque()
    body = doc.getText() if crossing else None
    found = doc.findFirst(sd) if after is None else doc.findNext(after, sd)
    while found is not None:
        while crossing and _starts_before(body, crossing[0], found):
            h = crossing.popleft()
            yield h, (deletions.visible_text(h, merge_deleted_breaks=True) if with_text else None)
        if not deletions.overlaps(found):
            yield found, None
        else:
            shown = deletions.visible_text(found, merge_deleted_breaks=True)
            if shown:
                yield found, shown
        found = find_next_after_match(doc, found, sd)
    for h in crossing:
        yield h, (deletions.visible_text(h, merge_deleted_breaks=True) if with_text else None)


def _iter_descriptor_hits(
    doc: Any,
    sd: Any,
    deletions: TrackedDeletions,
    after: Any = None,
    *,
    literal: bool = True,
) -> Iterator[Any]:
    """LibreOffice hits not wholly struck, plus literal matches that run across a deletion."""
    for hit, _shown in iter_descriptor_hits_with_text(doc, sd, deletions, after=after, literal=literal):
        yield hit


def _lo_regex_descriptor(doc: Any, text: str, *, fold: bool, allow_nfd: bool = False) -> Any:
    sd = doc.createSearchDescriptor()
    sd.SearchRegularExpression = True
    sd.SearchString = escape_for_lo_regex(text, fold=fold, allow_nfd=allow_nfd)
    return sd


def _iter_lo_matches(
    doc: Any,
    candidate: str,
    mode: MatchMode,
    deletions: TrackedDeletions,
    after: Any = None,
    *,
    allow_nfd: bool = False,
) -> Iterator[Any]:
    sd = _lo_regex_descriptor(doc, candidate, fold=mode.folded, allow_nfd=allow_nfd)
    sd.SearchCaseSensitive = mode.case_sensitive
    yield from _iter_descriptor_hits(doc, sd, deletions, after=after)


def _anchor_line(found: Any, text: Any, para_text: str, deletions: TrackedDeletions) -> int:
    """Index of the line holding *found* in its paragraph (visible line breaks before it)."""
    if "\n" not in para_text:
        return 0
    lead = text.createTextCursorByRange(found.getStart())
    lead.gotoStartOfParagraph(True)
    return deletions.text_of(lead).count("\n")


def _chain_hit_range(
    found: Any,
    parts: list[str],
    anchor_idx: int,
    mode: MatchMode,
    deletions: TrackedDeletions,
) -> Any | None:
    """Match *parts* (the needle split at ``\\n``) across paragraphs around the anchor hit *found*.

    A manual line break reads as ``\\n`` like a paragraph break, so each paragraph takes one part
    per line; the anchor's line in its paragraph places that paragraph's lines on the parts.
    """
    text = found.getText()

    anchor_cursor = text.createTextCursorByRange(found)
    anchor_cursor.gotoStartOfParagraph(False)
    anchor_cursor.gotoEndOfParagraph(True)
    anchor_para_text = get_string_without_tracked_deletions(anchor_cursor, deletions.state_at(anchor_cursor))

    first = anchor_idx - _anchor_line(found, text, anchor_para_text, deletions)
    end = first + _line_count(anchor_para_text)
    is_anchor_first = first <= 0
    is_anchor_last = end >= len(parts)
    if is_anchor_first and is_anchor_last:
        # The whole needle lies inside this paragraph's lines, and the typed literal finds that.
        return None

    ok, anchor_offset_len = _paragraph_matches_part(
        anchor_para_text,
        "\n".join(parts[max(first, 0):end]),
        mode,
        head=is_anchor_last,
        tail=is_anchor_first,
    )
    if not ok:
        return None

    first_start_cursor = None
    last_end_cursor = None

    def _edge(whole: Any, off: int | None, *, at_end: bool) -> Any:
        """Position of visible offset *off* in the paragraph that cursor *whole* spans."""
        para = next(iter_elements(whole.createEnumeration()), None)
        if para is None or off is None:
            # An empty paragraph after a table is not enumerated
            # (SwXParagraphEnumerationImpl::IgnoreLastElement, sw/source/core/unocore/unoobj2.cxx).
            return whole
        return visible_point_in_paragraph(
            para, off, opened=deletions.state_at(whole).in_delete, at_end=at_end
        )[0]

    if is_anchor_first:
        first_start_cursor = _edge(anchor_cursor, anchor_offset_len, at_end=False)
    if is_anchor_last:
        last_end_cursor = _edge(anchor_cursor, anchor_offset_len, at_end=True)

    forward_cursor = text.createTextCursorByRange(found)
    forward_cursor.gotoRange(found.getEnd(), False)

    i = end
    while i < len(parts):
        if not forward_cursor.gotoNextParagraph(False):
            return None

        check_cursor = text.createTextCursorByRange(forward_cursor)
        check_cursor.gotoEndOfParagraph(True)
        para_text = get_string_without_tracked_deletions(check_cursor, deletions.state_at(check_cursor))

        stop = i + _line_count(para_text)
        is_last = stop >= len(parts)
        ok, offset_len = _paragraph_matches_part(
            para_text, "\n".join(parts[i:stop]), mode, head=is_last
        )
        if not ok:
            return None
        if is_last:
            last_end_cursor = _edge(check_cursor, offset_len, at_end=True)
        i = stop

    backward_cursor = text.createTextCursorByRange(found)
    backward_cursor.gotoRange(found.getStart(), False)

    i = first
    while i > 0:
        if not backward_cursor.gotoPreviousParagraph(False):
            return None

        check_cursor = text.createTextCursorByRange(backward_cursor)
        check_cursor.gotoEndOfParagraph(True)
        para_text = get_string_without_tracked_deletions(check_cursor, deletions.state_at(check_cursor))

        start = i - _line_count(para_text)
        is_first = start <= 0
        ok, offset_len = _paragraph_matches_part(
            para_text, "\n".join(parts[max(start, 0):i]), mode, tail=is_first
        )
        if not ok:
            return None
        if is_first:
            first_start_cursor = _edge(check_cursor, offset_len, at_end=False)
        i = start

    start_range = first_start_cursor.getStart() if first_start_cursor else found.getStart()
    # Both edges are collapsed positions; an empty paragraph's cursor is too.
    end_range = last_end_cursor.getEnd() if last_end_cursor else found.getEnd()

    # Same-text combine failures propagate as UNO errors. Ranges in different
    # XText objects are skipped without counting as a dropped hit.
    if uno_same(start_range.getText(), end_range.getText()):
        result_range = text.createTextCursorByRange(start_range)
        result_range.gotoRange(end_range, True)
        # gotoNextParagraph steps over a table, and the visible text of the range has the table's
        # cells between the parts; a replace would delete the table.
        if any(is_text_table(el) for el in iter_elements(result_range.createEnumeration())):
            return None
        return result_range

    log.debug("_chain_hit_range: chain crosses XText; no single range")
    return None


def _iter_chain_matches(
    doc: Any,
    parts: list[str],
    anchor_idx: int,
    mode: MatchMode,
    deletions: TrackedDeletions,
    after: Any = None,
    *,
    allow_nfd: bool = False,
) -> Iterator[Any]:
    """Iterate matches across paragraph breaks via anchor search and chaining."""
    sd = _lo_regex_descriptor(doc, parts[anchor_idx], fold=mode.folded, allow_nfd=allow_nfd)
    sd.SearchCaseSensitive = mode.case_sensitive
    for found in _iter_descriptor_hits(doc, sd, deletions, after=after):
        match_range = _chain_hit_range(found, parts, anchor_idx, mode, deletions)
        if match_range is not None:
            yield match_range


def _anchor_index(parts: list[str]) -> int:
    for idx, part in enumerate(parts):
        if part.strip():
            return idx
    return -1


def _literal_sources(
    doc: Any,
    search_string: str,
    mode: MatchMode,
    deletions: TrackedDeletions,
    after: Any,
    *,
    allow_nfd: bool = False,
) -> Iterator[Iterator[Any]]:
    """Yield lazy match iterators in priority order: the typed literal and the paragraph chain merged in document order, then the newline-collapsed needle.

    The typed literal matches line breaks inside one paragraph and the chain matches across paragraph
    breaks; both read as the same old_content, so one occurrence count covers both. The merged stream
    can repeat or overlap ranges, and ``find_literal_ranges`` keeps the leftmost.
    """
    typed = _iter_lo_matches(doc, search_string, mode, deletions, after=after, allow_nfd=allow_nfd)
    parts = search_string.split("\n")
    anchor_idx = _anchor_index(parts)
    if len(parts) == 1 or anchor_idx == -1:
        yield typed
        return

    yield _merge_in_search_order(
        doc.getText(),
        typed,
        _iter_chain_matches(doc, parts, anchor_idx, mode, deletions, after=after, allow_nfd=allow_nfd),
    )

    collapsed = re_mod.sub(r" +", " ", search_string.replace("\n", " "))
    if collapsed.strip() and collapsed != search_string:
        yield _iter_lo_matches(doc, collapsed, mode, deletions, after=after, allow_nfd=allow_nfd)


def iter_literal_ranges(
    doc: Any,
    search_string: str,
    mode: MatchMode,
    deletions: TrackedDeletions,
    after: Any = None,
    all_candidates: bool = False,
    *,
    allow_nfd: bool = False,
) -> Iterator[Any]:
    """Iterate matches in document order for one MatchMode pass.

    Sources run in order: the typed needle merged in document order with the
    cross-paragraph chain (for multi-line needles), then the newline-collapsed
    needle (HTML wrap artifact). The collapsed form goes last because otherwise
    a heading-plus-paragraph needle lands on a one-paragraph phrase earlier in
    the document. When all_candidates is False, stops after the first source
    that yields a match. When True (e.g. for anchor end searches), yields every
    source's hits so downstream filtering can find matches in the target text
    container or boundary.

    Not for whole-document replace: use apply_content(target='full_document') instead
    of passing the entire body as old_content.
    """
    if not search_string:
        return
    # Windows UNO getString() emits CRLF paragraph separators; normalize so
    # candidate generation and "\n" paragraph splitting never leave trailing "\r".
    search_string = normalize_linebreaks(search_string)

    for source in _literal_sources(doc, search_string, mode, deletions, after, allow_nfd=allow_nfd):
        matched = False
        for hit in source:
            matched = True
            yield hit
        if matched and not all_candidates:
            return


def _literal_needle_variants(search_string: str) -> list[tuple[str, bool, bool]]:
    """Return ordered ``(needle, allow_nfd, decoded_entities)`` fallbacks: literal, entity-decoded, then NFD-tolerant."""
    candidates: list[tuple[str, bool]] = [(search_string, False)]
    if "&" in search_string:
        decoded = html_import_styles.decode_complete_character_references(search_string)
        if decoded != search_string:
            decoded_norm = normalize_search_string_for_find(decoded)
            if decoded_norm and decoded_norm != search_string:
                candidates.append((decoded_norm, True))
    variants: list[tuple[str, bool, bool]] = [(cand, False, is_dec) for cand, is_dec in candidates]
    for cand, is_dec in candidates:
        if unicodedata.normalize("NFD", cand) != cand:
            variants.append((cand, True, is_dec))
    return variants


def _skip_overlapping(hits: Iterable[Any]) -> Iterator[Any]:
    """Drop hits that start before the end of the previous kept hit in the same text.

    LibreOffice's search resumes after a match's end, so its hits never overlap. The
    paragraph chain yields one range per anchor hit (repeating a range when the anchor
    occurs twice in its paragraph), and chain ranges can share text with each other or
    with a soft-break hit; keeping the leftmost hit matches LibreOffice's Find All.
    """
    last = None
    for hit in hits:
        if last is not None:
            text = last.getText()
            if uno_same(text, hit.getText()) and text.compareRegionStarts(hit, last.getEnd()) == 1:
                continue
        last = hit
        yield hit


def _whole_paragraph_ranges(
    doc: Any,
    search_string: str,
    case_sensitive: bool | None,
    deletions: TrackedDeletions,
    *,
    limit: int,
    keep: Callable[[Any], bool] | None = None,
    after: Any = None,
) -> tuple[list[Any], MatchMode | None]:
    """Body paragraphs whose whole visible text equals *search_string*, for needles LibreOffice search misses.

    ``sw/source/core/crsr/findtxt.cxx:lcl_CleanStr`` replaces fields, cross-references, and
    as-character frames or formulas with ``\\x7f`` while footnotes and content-control edges
    keep dummy characters, so LibreOffice search misses needles copied from visible text or
    an export read. Only whole body paragraphs match here because a partial hit edge inside
    a field, cross-reference, or content control would widen or corrupt the edit. Formulas
    leave the comparison (they have no visible text, while the earlier LibreOffice pass still
    sees literal TeX). Table cells, frames, and headers/footers are not walked.
    """
    if not search_string or limit <= 0:
        return [], None
    body = doc.getText()
    if after is not None and not uno_same(after.getText(), body):
        return [], None
    needle_source = (
        "".join(seg.text for seg in segment_html_with_mixed_math(search_string) if seg.kind == "html")
        if html_fragment_contains_mixed_math(search_string)
        else search_string
    )
    if not needle_source:
        return [], None
    paras: list[tuple[Any, bool, str]] = []
    for el in iter_elements(body.createEnumeration()):
        if is_text_table(el):
            continue
        state = deletions.state_at(el)
        opened = state.in_delete
        text = get_string_without_tracked_deletions(el, state)
        if text:
            paras.append((el, opened, text))
    if not paras:
        return [], None
    for mode in match_modes(needle_source, case_sensitive):
        folded_needle = _drop_break_spaces(*_compare_normalize_with_spans(needle_source, mode))[0].strip(" ")
        if not folded_needle:
            continue
        hits: list[Any] = []
        for para, opened, text in paras:
            if _drop_break_spaces(*_compare_normalize_with_spans(text, mode))[0].strip(" ") != folded_needle:
                continue
            start = visible_point_in_paragraph(para, 0, opened=opened, at_end=False)[0]
            end = visible_point_in_paragraph(para, len(normalize_linebreaks(text)), opened=opened, at_end=True)[0]
            hit = body.createTextCursorByRange(start)
            hit.gotoRange(end, True)
            if (after is None or body.compareRegionStarts(after, hit) >= 0) and (keep is None or keep(hit)):
                hits.append(hit)
                if len(hits) >= limit:
                    break
        if hits:
            return hits, mode
    return [], None


def _tighter_whole_paragraph_ranges(
    doc: Any,
    candidate: str,
    case_sensitive: bool | None,
    modes: list[MatchMode],
    winning_mode: MatchMode,
    deletions: TrackedDeletions,
    *,
    limit: int,
    keep: Callable[[Any], bool] | None = None,
    after: Any = None,
) -> tuple[list[Any], MatchMode | None]:
    """Whole-paragraph hits matching *candidate* in a mode tighter than *winning_mode*.

    LibreOffice search cannot see across a field or footnote (see ``_whole_paragraph_ranges``),
    so a tighter whole-paragraph match beats a looser literal hit elsewhere. Needles with an edge
    space mark a piece of a longer sentence, not a whole paragraph, and needles with a formula
    drop the formula before comparing, so neither counts as tighter here.
    """
    if winning_mode is modes[0]:
        return [], None
    if candidate != candidate.strip(" ") or html_fragment_contains_mixed_math(candidate):
        return [], None
    whole_hits, whole_mode = _whole_paragraph_ranges(
        doc, candidate, case_sensitive, deletions, limit=limit, keep=keep, after=after
    )
    if whole_mode is not None and whole_mode in modes[: modes.index(winning_mode)]:
        return whole_hits, whole_mode
    return [], None


def find_literal_ranges(
    doc: Any,
    search_string: str,
    *,
    case_sensitive: bool | None = None,
    limit: int = MAX_SEARCH_REPLACEMENTS,
    keep: Callable[[Any], bool] | None = None,
) -> tuple[list[Any], MatchMode]:
    """Run the MatchMode ladder for *search_string* and return (hits, winning_mode).

    Tries each mode in match_modes(search_string, case_sensitive) until one yields
    at least one hit (after optional *keep* filtering), capped at *limit*. When the
    literal needle misses, retries with HTML character references decoded (for excerpts
    copied from get_content such as ``R&amp;D`` or ``&lt;u&gt;``) and with NFC/NFD
    decomposition alternations. Overlapping or repeated hits keep only the leftmost.
    When every literal pass misses, a needle equal to a whole body paragraph's visible
    text matches that paragraph; when a looser pass hits, a tighter whole body paragraph
    still wins unless the needle has an edge space or a formula. On a total miss, returns
    ([], modes[-1]).
    """
    deletions = TrackedDeletions(doc)
    last_mode = match_modes(search_string, case_sensitive)[-1]
    for candidate, allow_nfd, is_decoded in _literal_needle_variants(search_string):
        modes = match_modes(candidate, case_sensitive)
        last_mode = modes[-1]
        for mode in modes:
            hits_iter = iter_literal_ranges(doc, candidate, mode, deletions, allow_nfd=allow_nfd)
            if keep is not None:
                hits_iter = filter(keep, hits_iter)
            hits = list(islice(_skip_overlapping(hits_iter), limit))
            if hits:
                exact, exact_mode = _tighter_whole_paragraph_ranges(
                    doc, candidate, case_sensitive, modes, mode, deletions, limit=limit, keep=keep
                )
                if exact_mode is not None:
                    return exact, MatchMode(
                        exact_mode.case_sensitive, exact_mode.folded, decoded_entities=is_decoded
                    )
                return hits, MatchMode(mode.case_sensitive, mode.folded, decoded_entities=is_decoded)
    hits, whole_mode = _whole_paragraph_ranges(
        doc, search_string, case_sensitive, deletions, limit=limit, keep=keep
    )
    if whole_mode is not None:
        return hits, whole_mode
    return [], last_mode


def same_range(left: Any, right: Any) -> bool:
    """True when *left* and *right* span the same start and end in the same XText."""
    left_text = uno_read(lambda: left.getText(), None)
    right_text = uno_read(lambda: right.getText(), None)
    if left_text is None or right_text is None:
        return False
    if not uno_read(lambda: uno_same(left_text, right_text), False):
        return False
    return uno_read(
        lambda: left_text.compareRegionStarts(left.getStart(), right.getStart()) == 0
        and left_text.compareRegionStarts(left.getEnd(), right.getEnd()) == 0,
        False,
    )


def _only_in_index_message(subject: str) -> str:
    return (
        f"Exact text for {subject} was found only inside a table of contents / index; "
        "nothing was changed. The heading in the body may differ in case or hold a manual "
        "line break; copy the text from the body or use a shorter piece outside the index."
    )


def _first_pass_count(body: Any, hits: list[Any]) -> int:
    """Number of distinct ranges in *hits* that the first search pass found.

    Each pass lists its hits in document order, and a later pass begins at or before the
    first hit. A hit that repeats the only range counted, or starts before the previous one,
    belongs to a later, looser pass over the same text.
    """
    count = 0
    prev = None
    for hit in hits:
        if prev is not None:
            if same_range(hit, prev):
                if count == 1:
                    break
                continue
            if _starts_before(body, hit, prev):
                break
        count += 1
        prev = hit
    return count


def _find_literal_outside_indexes(
    doc: Any,
    search_string: str,
    *,
    case_sensitive: bool | None = None,
    limit: int = MAX_SEARCH_REPLACEMENTS,
) -> tuple[list[Any], MatchMode]:
    """Literal search leaving out hits inside a document index, with skipped count on MatchMode.

    Uses the same index rule as ``find_replaceable_ranges``: when a tighter pass matches only
    inside an index, returns no hits with that tighter mode so a looser pass cannot jump to
    merely similar body text. ``mode.skipped_index_matches`` records how many distinct index
    ranges were passed over by the first pass that met any (on both hit and index-only returns).
    """
    if not match_location.document_has_indexes(doc):
        return find_literal_ranges(doc, search_string, case_sensitive=case_sensitive, limit=limit)

    skipped_ranges: list[Any] = []

    def keep(found: Any) -> bool:
        if _outside_indexes(found):
            return True
        skipped_ranges.append(found)
        return False

    hits, mode = find_literal_ranges(
        doc, search_string, case_sensitive=case_sensitive, limit=limit, keep=keep
    )
    skipped = _first_pass_count(doc.getText(), skipped_ranges)
    first_mode = match_modes(search_string, case_sensitive)[0]
    if hits:
        if mode != first_mode or mode.decoded_entities:
            closest_hits, closest = find_literal_ranges(
                doc, search_string, case_sensitive=case_sensitive, limit=1
            )
            if closest_hits and closest != mode:
                return [], replace(closest, skipped_index_matches=skipped)
        return hits, replace(mode, skipped_index_matches=skipped)
    if skipped:
        closest_hits, closest = find_literal_ranges(
            doc, search_string, case_sensitive=case_sensitive, limit=1
        )
        if closest_hits:
            return [], replace(closest, skipped_index_matches=skipped)
        return [], replace(mode, skipped_index_matches=skipped)
    return [], mode


def find_first_range(
    doc: Any,
    search_string: str,
    *,
    case_sensitive: bool | None = None,
) -> Any:
    """First match outside document indexes; raises MatchOnlyInIndex when every match is in an index."""
    hits, mode = _find_literal_outside_indexes(
        doc, search_string, case_sensitive=case_sensitive, limit=1
    )
    if hits:
        return hits[0]
    if mode.skipped_index_matches:
        raise MatchOnlyInIndex(_only_in_index_message("old_content"), mode)
    return None


def find_all_ranges(
    doc: Any,
    search_string: str,
    *,
    case_sensitive: bool | None = None,
) -> list[Any]:
    """All occurrences, capped at MAX_SEARCH_REPLACEMENTS."""
    return find_literal_ranges(doc, search_string, case_sensitive=case_sensitive)[0]


def find_occurrence_range(
    doc: Any,
    text: str,
    *,
    occurrence: int = 0,
    case_sensitive: bool | None = None,
    skip_indexes: bool = True,
) -> tuple[Any | None, MatchMode]:
    """Find the occurrence-th match using the literal MatchMode ladder.

    When *skip_indexes* is True (the default), matches inside a document index such as a TOC
    are passed over so occurrence counts align with ``search`` and ``apply_content``; raises
    ``MatchOnlyInIndex`` when every match sits inside an index.
    Raises OccurrenceOutOfRange if matches exist in the winning pass but occurrence is out of range.
    Returns (None, last_mode) if no matches are found.
    """
    search_string = normalize_search_string_for_find(text)
    if not search_string:
        return None, match_modes("", case_sensitive)[-1]

    if skip_indexes:
        hits, mode = _find_literal_outside_indexes(
            doc,
            search_string,
            case_sensitive=case_sensitive,
            limit=occurrence + 1,
        )
        if not hits and mode.skipped_index_matches:
            raise MatchOnlyInIndex(_only_in_index_message("search"), mode)
    else:
        hits, mode = find_literal_ranges(
            doc,
            search_string,
            case_sensitive=case_sensitive,
            limit=occurrence + 1,
        )
    if not hits:
        return None, mode
    if occurrence >= len(hits):
        extra = ""
        skipped = mode.skipped_index_matches
        if skipped:
            noun = "match" if skipped == 1 else "matches"
            extra = f"; skipped {skipped} {noun} in a table of contents / index"
        raise OccurrenceOutOfRange(
            f"occurrence {occurrence} out of range (found {len(hits)} match(es), use 0..{len(hits) - 1}{extra}).",
            mode,
        )
    return hits[occurrence], mode


def occurrence_range_or_error(
    doc: Any,
    text: str,
    raw_occurrence: Any,
    *,
    case_sensitive: bool | None = None,
    subject: str,
    allow_index_fallback: bool = False,
) -> tuple[Any | None, dict[str, Any] | None, MatchMode]:
    """Resolve the occurrence-th body match of *text* for a tool.

    Returns (range, None, mode) on a hit, else (None, payload, mode): INVALID_PARAM for
    a bad occurrence, OCCURRENCE_OUT_OF_RANGE when there are fewer matches, DOCUMENT_INDEX
    when every match sits inside a document index (unless *allow_index_fallback* is True,
    which falls back to matching inside the index), or the search-miss payload from
    build_search_not_found_response (subject names the tool parameter in the sentence).
    Callers add their own top-level fields.
    """
    last_mode = match_modes(text, case_sensitive)[-1]
    occurrence, occ_err = parse_non_negative_int(raw_occurrence)
    if occ_err:
        return None, make_tool_error(occ_err, code="INVALID_PARAM"), last_mode
    occurrence = 0 if occurrence is None else occurrence
    try:
        found, mode = find_occurrence_range(doc, text, occurrence=occurrence, case_sensitive=case_sensitive)
    except OccurrenceOutOfRange as exc:
        return None, make_tool_error(str(exc), code="OCCURRENCE_OUT_OF_RANGE"), exc.mode
    except MatchOnlyInIndex as exc:
        if not allow_index_fallback:
            return None, make_tool_error(_only_in_index_message(subject), code="DOCUMENT_INDEX"), exc.mode
        try:
            found, mode = find_occurrence_range(
                doc, text, occurrence=occurrence, case_sensitive=case_sensitive, skip_indexes=False
            )
        except OccurrenceOutOfRange as oor:
            return None, make_tool_error(str(oor), code="OCCURRENCE_OUT_OF_RANGE"), oor.mode
    if found is None:
        return None, build_search_not_found_response(doc, text, case_sensitive=case_sensitive, subject=subject), mode
    return found, None, mode


def _miss_kind(saw_different_text: bool) -> AnchorMissKind:
    return "different_text" if saw_different_text else "end"


def pick_end_after_start(
    start: Any, ends: Iterator[Any] | Iterable[Any]
) -> tuple[Any | None, AnchorMissKind | None]:
    """Select the first valid end match for *start* and combine them into a single cursor.

    Walks candidate end matches in the same XText as *start*. A candidate starting at or after
    ``start.getEnd()`` wins directly. A candidate starting inside *start* (``S0 <= E0 < S1``)
    is handled without jumping to a later occurrence:
    - exact same span as *start* (``E0 == S0 and E1 == S1``): skipped so identical anchors
      reach the next occurrence;
    - overlapping and extending to or past ``start.getEnd()`` (``E1 >= S1``): accepted as
      ``[S0, E1]``;
    - ending strictly before ``start.getEnd()`` (``E1 < S1``): refused with ``'overlap'``.
    Candidates starting before ``start.getStart()`` (e.g. backward chaining) are skipped.
    Candidates in a different XText are skipped, returning ``'different_text'`` if none match.
    """
    boundary_start = start.getStart()
    boundary_end = start.getEnd()
    bound_text = uno_read(lambda: boundary_end.getText(), None)
    saw_different_text = False
    for end in ends:
        cand_text = uno_read(lambda: end.getText(), None)
        if cand_text is None or bound_text is None or not uno_read(lambda: uno_same(cand_text, bound_text), False):
            saw_different_text = True
            continue
        end_start = end.getStart()
        e0_vs_s1 = uno_read(lambda: cand_text.compareRegionStarts(end_start, boundary_end), None)
        if e0_vs_s1 is None:
            continue
        if e0_vs_s1 == 1:
            e0_vs_s0 = uno_read(lambda: cand_text.compareRegionStarts(end_start, boundary_start), None)
            if e0_vs_s0 is None or e0_vs_s0 == 1:
                continue
            e1_vs_s1 = uno_read(lambda: cand_text.compareRegionStarts(end.getEnd(), boundary_end), None)
            if e1_vs_s1 is None:
                continue
            if e0_vs_s0 == 0 and e1_vs_s1 == 0:
                continue
            if e1_vs_s1 == 1:
                return None, "overlap"
        text = start.getText()
        cursor = text.createTextCursorByRange(boundary_start)
        cursor.gotoRange(end.getEnd(), True)
        return cursor, None
    return None, _miss_kind(saw_different_text)


def find_anchor_span(
    doc: Any,
    start_string: str,
    end_string: str,
    *,
    occurrence: int = 0,
    case_sensitive: bool | None = None,
) -> tuple[Any | None, AnchorMissKind | None, MatchMode]:
    """Find a range spanning from start_anchor through end_anchor.

    The end search starts at ``start.getStart()`` so an end anchor that overlaps *start* and
    ends at or after ``start.getEnd()`` closes the span on that same passage rather than jumping
    to a later occurrence; when both anchors match the exact same span, the search advances to
    the next occurrence after ``start.getEnd()``. An end anchor ending strictly inside *start*
    returns ``'overlap'``. When every literal pass misses *end_string*, an end anchor equal to
    a whole body paragraph's visible text matches that paragraph; when a looser pass hits, a
    tighter whole body paragraph still wins unless the needle has an edge space or a formula.
    An end anchor whose only whole-paragraph match is the start's own span moves on to the next
    match mode. If *occurrence* is out of range, ``OccurrenceOutOfRange`` propagates.
    Returns ``(cursor, None, mode)`` or ``(None, 'start' | 'end' | 'different_text' | 'overlap', mode)``.
    """
    # Start/end anchor ranges keep index hits so an anchor inside a TOC reaches
    # edit_lock and reports PROTECTED_SECTION instead of jumping past the index.
    start, start_mode = find_occurrence_range(
        doc,
        start_string,
        occurrence=occurrence,
        case_sensitive=case_sensitive,
        skip_indexes=False,
    )
    if start is None:
        return None, "start", start_mode

    deletions = TrackedDeletions(doc)
    body = doc.getText()

    def _not_start(hit: Any) -> bool:
        return not (body.compareRegionStarts(hit, start) == 0 and body.compareRegionEnds(hit, start) == 0)

    saw_different_text = False
    last_end = match_modes(end_string, case_sensitive)[-1]
    last_decoded = False
    for candidate, allow_nfd, is_decoded in _literal_needle_variants(end_string):
        end_modes = match_modes(candidate, case_sensitive)
        last_end = end_modes[-1]
        last_decoded = is_decoded
        for mode in end_modes:
            ends = iter_literal_ranges(
                doc, candidate, mode, deletions, after=start.getStart(), all_candidates=True, allow_nfd=allow_nfd
            )
            cursor, kind = pick_end_after_start(start, ends)
            if cursor is not None or kind == "overlap":
                exact_ends, exact_mode = _tighter_whole_paragraph_ranges(
                    doc,
                    candidate,
                    case_sensitive,
                    end_modes,
                    mode,
                    deletions,
                    limit=MAX_SEARCH_REPLACEMENTS,
                    after=start.getStart(),
                    keep=_not_start,
                )
                if exact_mode is not None:
                    exact_cursor, exact_kind = pick_end_after_start(start, exact_ends)
                    if exact_cursor is not None or exact_kind == "overlap":
                        cursor, kind, mode = exact_cursor, exact_kind, exact_mode
                combined = MatchMode(
                    start_mode.case_sensitive and mode.case_sensitive,
                    start_mode.folded or mode.folded,
                    decoded_entities=start_mode.decoded_entities or is_decoded,
                )
                return cursor, kind, combined
            if kind == "different_text":
                saw_different_text = True

    whole_ends, end_mode = _whole_paragraph_ranges(
        doc,
        end_string,
        case_sensitive,
        deletions,
        limit=MAX_SEARCH_REPLACEMENTS,
        after=start.getStart(),
        keep=_not_start,
    )
    if end_mode is not None:
        cursor, kind = pick_end_after_start(start, whole_ends)
        if cursor is not None or kind == "overlap":
            combined = MatchMode(
                start_mode.case_sensitive and end_mode.case_sensitive,
                start_mode.folded or end_mode.folded,
                decoded_entities=start_mode.decoded_entities,
            )
            return cursor, kind, combined

    combined_miss = MatchMode(
        start_mode.case_sensitive and last_end.case_sensitive,
        start_mode.folded or last_end.folded,
        decoded_entities=start_mode.decoded_entities or last_decoded,
    )
    return None, _miss_kind(saw_different_text), combined_miss


def search_descriptor(doc: Any, pattern: str, use_regex: bool, case_sensitive: bool) -> Any:
    sd = doc.createSearchDescriptor()
    sd.SearchString = pattern
    sd.SearchRegularExpression = use_regex
    sd.SearchCaseSensitive = case_sensitive
    return sd


def find_ranges_regex_case(
    doc: Any, pattern: str, use_regex: bool, case_sensitive: bool, all_matches: bool,
    keep: Callable[[Any], bool] | None = None,
) -> list[Any]:
    # Callers validate the pattern with validate_icu_regex before searching.
    sd = search_descriptor(doc, pattern, use_regex, case_sensitive)
    deletions = TrackedDeletions(doc)
    hits = _iter_descriptor_hits(doc, sd, deletions, literal=False)
    if keep is not None:
        hits = filter(keep, hits)
    if not all_matches:
        hit = next(hits, None)
        return [] if hit is None else [hit]
    return list(islice(hits, MAX_SEARCH_REPLACEMENTS))


def _outside_indexes(found: Any) -> bool:
    return edit_locks.enclosing_index(found) is None


def find_replaceable_ranges(
    doc: Any,
    pattern: str,
    regex: bool,
    cs: bool | None,
    *,
    limit: int = MAX_SEARCH_REPLACEMENTS,
) -> tuple[list[Any], MatchMode]:
    """Matches for target='search', leaving out hits inside a document index.

    An index entry such as a TOC row repeats its heading, and the next index update
    rebuilds it, so an edit there is lost and renaming a heading would land in the TOC.
    Text that exists only in an index is a miss: a looser pass would take body text that
    merely resembles it.
    """
    if regex:
        keep = _outside_indexes if match_location.document_has_indexes(doc) else None
        resolved_cs = resolve_case_sensitive(cs)
        hits = find_ranges_regex_case(doc, pattern, True, resolved_cs, all_matches=limit > 1, keep=keep)
        return hits, MatchMode(resolved_cs, False)
    return _find_literal_outside_indexes(doc, pattern, case_sensitive=cs, limit=limit)


def _grow_over_soft_hyphens(found: Any, deletions: TrackedDeletions, lead: int, trail: int) -> Any:
    """*found* widened over up to *lead* soft hyphens before it and *trail* after it.

    A hyphen that a pending deletion strikes stays outside: taking it in would make the edit
    cross that deletion.
    """
    text = found.getText()

    def edge(point: Any, count: int, *, forward: bool) -> Any:
        cursor = text.createTextCursorByRange(point)
        for _idx in range(count):
            probe = text.createTextCursorByRange(cursor)
            step = probe.goRight if forward else probe.goLeft
            if not step(1, True) or probe.getString() != SOFT_HYPHEN or deletions.overlaps(probe):
                break
            (cursor.goRight if forward else cursor.goLeft)(1, False)
        return cursor

    grown = text.createTextCursorByRange(edge(found.getStart(), lead, forward=False))
    grown.gotoRange(edge(found.getEnd(), trail, forward=True), True)
    return grown


def find_edit_ranges(
    doc: Any,
    pattern: str,
    regex: bool,
    cs: bool | None,
    *,
    limit: int,
    lead: int,
    trail: int,
    all_matches: bool,
) -> tuple[list[Any], MatchMode]:
    """The ranges an ``apply_content`` search edit changes, and its ``dry_run`` previews.

    Search ignores U+00AD, so a match stops short of the soft hyphens at its edges, and a
    replacement that brings its own would double them. Each match takes in as many as
    ``old_content`` has at that edge (*lead*, *trail*). With *all_matches*, neighbours that
    would then overlap stay as found, because replacing one would take text from the other.
    """
    hits, mode = find_replaceable_ranges(doc, pattern, regex, cs, limit=limit)
    if not (lead or trail):
        return hits, mode
    deletions = TrackedDeletions(doc)
    ranges: list[Any] = []
    for idx, hit in enumerate(hits):
        grown = _grow_over_soft_hyphens(hit, deletions, lead, trail)
        if all_matches and ranges:
            text = ranges[-1].getText()
            if uno_same(text, grown.getText()) and text.compareRegionStarts(grown, ranges[-1].getEnd()) > 0:
                ranges[-1], grown = hits[idx - 1], hit
        ranges.append(grown)
    return ranges, mode
