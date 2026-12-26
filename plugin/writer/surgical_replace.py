# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Formatting-preserving replace split into per-word tracked sub-edits, and the
``edited_context`` echo of the edited paragraphs.
"""

from __future__ import annotations

import functools
import logging
from typing import Any, Callable, NamedTuple

from plugin.doc.compound_undo import next_surgical_undo_title
from plugin.doc.text_helpers import TrackedDeletions, enumerable_range, go_right, iter_elements
# Module-qualified on purpose: plugin/testing_runner.py replaces config.get_config while native
# suites run (surgical thresholds read the test config); a from-import would keep the original.
from plugin.framework import config
from plugin.framework.errors import uno_read
from plugin.writer import edit_locks, review_authors, write_report
from plugin.writer.edit_review import EditReviewSession, bounded_preview, string_skipping_redline
from plugin.writer.format_preserving_replace import form_field_gaps, replace_preserving_format
from plugin.writer.nbsp_normalize import char_before_range, normalize_replaced_nbsp
from plugin.writer.range_copy import BookmarkPortionKind, bookmark_portion_kind
from plugin.writer.record_changes import follows_own_insertion, is_recording_changes
from plugin.writer.recorded_edit import run_in_undo_group
from plugin.writer.search_normalize import is_word_char, project_lenient_replacement
from plugin.writer.table_nesting import raise_if_range_hosts_nested_table
from plugin.writer.word_diff_split import SplitResult, SubEdit, split_change

log = logging.getLogger(__name__)


class _BlockChange(NamedTuple):
    start: int  # code-point offsets into found.getString()
    end: int
    kind: str  # RedlineType
    author: str


class _Segment(NamedTuple):
    start: int  # code-point offsets into found.getString()
    end: int
    anchor: Any  # collapsed range at the segment's first character (portion.getStart())


# Portions a recorded surgical edit keeps in place, as fixed points between text segments.
# Notes and fieldmarks are included; content controls and ruby are left out because Reject All
# after an ODT reload or export changes them.
_FIXED_PORTIONS = (
    frozenset(("TextField", "Annotation", "AnnotationEnd", "Frame", "Footnote"))
    | edit_locks.FORM_FIELD_PORTIONS
)


def _segment_holding(se: SubEdit, segments: list[_Segment]) -> _Segment | None:
    """Return the text segment enclosing *se*, or ``None`` when *se* crosses or overwrites a fixed portion.

    A pure insertion at a zero-width fixed portion matches the segment ending there (as untracked
    ``_plan_paragraph_edits`` does for every dummy character except a checkbox or drop-down, which
    it refuses because the text would read as the field's value): new text lands before a
    dummy-character object (point comment, range-comment end, as-character frame, form-field
    character), whereas ``SwTextNode::Update``
    (``sw/source/core/txtnode/ndtxt.cxx:1560-1579``) keeps an at-character frame's anchor at the
    insert position so new text lands after it. Selecting each sub-edit from its segment's own
    anchor avoids cursor-step drift across field, annotation, note, fieldmark, and frame portions
    (``lcl_ExportHints``, ``sw/source/core/unocore/unoportenum.cxx``).
    """
    return next((seg for seg in segments if seg.start <= se.old_start and se.old_end <= seg.end), None)


def _joins_struck_run_at_gap(se: SubEdit, segments: list[_Segment], spans: list[_BlockChange]) -> bool:
    """True when *se* deletes text from or up to a zero-width fixed point whose other side is struck.

    LibreOffice joins two adjacent same-author deletions into one
    (``SwRedlineData::CanCombine``, ``sw/source/core/doc/docredln.cxx:1357``), which puts an
    at-character frame anchored at their meeting point strictly inside the combined deletion so
    Accept All destroys it (``IsDestroyFrameAnchoredAtChar``,
    ``sw/source/core/undo/undobj.cxx:1690-1729``).
    """
    if se.old_end == se.old_start:
        return False
    deletes = _delete_spans(spans)
    gaps = {a.end for a, b in zip(segments, segments[1:]) if a.end == b.start}
    return (se.old_start in gaps and any(end == se.old_start for _start, end in deletes)) or (
        se.old_end in gaps and any(start == se.old_end for start, _end in deletes)
    )


def _trim_to_segment(se: SubEdit, segments: list[_Segment], raw: str) -> SubEdit:
    """Return *se* with its unchanged text across fixed portions cut off, so it fits one text segment.

    Words are whitespace runs (``word_diff_split.tokenize``), so punctuation glued to a field
    ("3.2," where "3.2" is a field) puts the field's text in the sub-edit and it would cross the
    field. The head is cut at the latest segment start whose preceding part of the sub-edit is
    unchanged at the front of ``new_text``. The tail is cut at the earliest segment end whose
    following part is unchanged at the back of the rest. Cuts fall only at segment edges, so the
    edit stays word-level inside the text. *se* is returned unchanged when it already fits a
    segment or neither edge can be cut; the caller's ``_segment_holding`` gate still sends an edit
    that cannot be cut to the whole-block replace. Offsets index *raw* (``found.getString()``).
    """
    if _segment_holding(se, segments) is not None:
        return se
    new = se.new_text
    lo = max(
        (
            seg.start
            for seg in segments
            if se.old_start < seg.start <= se.old_end and new.startswith(raw[se.old_start:seg.start])
        ),
        default=se.old_start,
    )
    head = lo - se.old_start
    hi = min(
        (
            seg.end
            for seg in segments
            if lo <= seg.end < se.old_end and new[head:].endswith(raw[seg.end:se.old_end])
        ),
        default=se.old_end,
    )
    if lo == se.old_start and hi == se.old_end:
        return se
    return SubEdit(lo, hi, raw[lo:hi], new[head : len(new) - (se.old_end - hi)])


def _block_redline_spans(
    found: Any,
    *,
    bookmark_offsets: set[int],
    segments: list[_Segment] | None = None,
    fixed_portion_offsets: set[int] | None = None,
    bookmark_kinds: dict[int, set[BookmarkPortionKind]] | None = None,
) -> list[_BlockChange] | None:
    """Return pending redline spans in *found* as code-point offsets into ``found.getString()``, or None if unsafe.

    Offsets are code points, as ``goRight`` and ``split_change`` count them. When *segments* is a
    list (recorded edits), field, comment, frame, footnote/endnote, and fieldmark portions
    (``_FIXED_PORTIONS``) are kept as fixed points between text segments: their ``getString()`` text
    is counted into offsets (except ``edit_locks.ZERO_RANGE_TEXT_PORTIONS``, which add nothing to
    range text), and because their
    cursor steps differ from their text length (``lcl_ExportHints``, ``unoportenum.cxx``), callers
    select each sub-edit from its segment's anchor. A zero-width fixed portion (a point comment,
    whose portion is a collapsed cursor in ``lcl_ExportAnnotationStarts``, ``unoportenum.cxx``, or a
    field whose ``getString()`` is empty) does not split that segment when it sits at the
    paragraph's start or end, so the paragraph still yields one segment over the whole string.
    When *fixed_portion_offsets* is given, each recorded fixed portion's offset is added there;
    ``record_preserve_replace`` treats a non-empty set as not plain text. When *segments* is ``None``
    (untracked edits), those portions return ``None`` so the caller routes to the whole-block replace.
    Other non-text portions (ruby, content controls, reference/index marks, and line breaks) always
    return ``None``.
    Redline and ``Bookmark`` portions are zero-length marks (no characters, no cursor steps) that do not split segments;
    the text redlines bracket comes as ``Text`` portions. Each bookmark's code-point offset goes
    into *bookmark_offsets*: every bookmark while recording (*segments* given), with each
    offset's portion kinds (``point``, ``start``, ``end``) added to *bookmark_kinds* (so its keys
    equal *bookmark_offsets*) for ``_bookmark_forces_whole``; when untracked, all except those
    ``edit_locks.is_exempt_bookmark_name`` accepts (WriterAgent's ``_mcp_`` locators and Word's
    ``_GoBack``), for ``_trim_bookmark_sub_edit``.
    ``lcl_FillBookmarkArray`` (``unoportenum.cxx``) reports user and cross-reference bookmarks.
    ``SwXTextCursor::createEnumeration`` (``unoobj.cxx``) and ``lcl_ExportRedline``
    (``unoportenum.cxx:1149``) clip redline portions to *found*: a change starting before *found*
    runs from 0 and one ending after *found* runs to the end; a change covering all of *found*
    leaves no portion and is not listed (callers' write guards decide that case beforehand).

    The untracked counterpart is ``format_preserving_replace._parse_paragraph``. The two follow different rules on purpose (how the paragraph is enumerated, which objects they accept, and that ``_replace_untracked`` counts a checkbox or drop-down as zero while ``form_field_gaps`` counts its shown text), so they are not one splitter. While recording, a search hit in a table cell is split into segments like a body hit; with Track Changes off a cell hit returns ``None``.
    """
    try:
        # Recorded hits enumerate through enumerable_range, so a cell hit yields its paragraph;
        # untracked hits enumerate *found* itself, so a cell hit stays a whole-block replace.
        source = found if segments is None else enumerable_range(found)
        paras = source.createEnumeration()
        seen = 0
        offset = 0
        in_segment = False
        spans: list[_BlockChange] = []
        open_redlines: list[tuple[int, str, str]] = []
        recorded_fixed = fixed_portion_offsets if fixed_portion_offsets is not None else set()
        for para in iter_elements(paras):
            seen += 1
            if seen > 1 or not para.supportsService("com.sun.star.text.Paragraph"):
                return None  # multi-paragraph or a table/other node
            portions = para.createEnumeration()
            for portion in iter_elements(portions):
                ptype = str(portion.TextPortionType)
                if ptype in ("Text", "SoftPageBreak"):
                    length = len(portion.getString())
                    if segments is not None:
                        if in_segment:
                            segments[-1] = segments[-1]._replace(end=offset + length)
                        else:
                            segments.append(_Segment(offset, offset + length, portion.getStart()))
                            in_segment = True
                    offset += length
                elif ptype == "Bookmark":
                    bm_name = uno_read(lambda: str(portion.getPropertyValue("Bookmark").getName() or ""), "")
                    if segments is not None or not edit_locks.is_exempt_bookmark_name(bm_name):
                        bookmark_offsets.add(offset)
                    if segments is not None and bookmark_kinds is not None:
                        bookmark_kinds.setdefault(offset, set()).add(bookmark_portion_kind(portion))
                elif ptype == "Redline":
                    kind = str(portion.RedlineType)
                    author = str(portion.RedlineAuthor)
                    if bool(portion.IsStart):
                        open_redlines.append((offset, kind, author))
                    else:
                        start = 0
                        for idx in range(len(open_redlines) - 1, -1, -1):
                            if open_redlines[idx][1] == kind and open_redlines[idx][2] == author:
                                start = open_redlines.pop(idx)[0]
                                break
                        spans.append(_BlockChange(start, offset, kind, author))
                elif segments is not None and ptype in _FIXED_PORTIONS:
                    in_segment = False
                    # A zero-width comment or empty field at either edge does not split the one
                    # text segment (getString() is ""), so the offset is recorded for the
                    # plain-text gate in record_preserve_replace.
                    recorded_fixed.add(offset)
                    if ptype not in edit_locks.ZERO_RANGE_TEXT_PORTIONS:
                        offset += len(portion.getString())
                else:
                    return None  # offsets diverge without segments, or tracked surgical delete/reject is unsafe for this portion
        if seen != 1:
            return None
        for start, kind, author in open_redlines:
            spans.append(_BlockChange(start, offset, kind, author))
        return spans
    except Exception:
        log.debug("surgical_replace: _block_redline_spans check failed; treating as unsafe", exc_info=True)
        return None


def _delete_spans(spans: list[_BlockChange]) -> list[tuple[int, int]]:
    return sorted((s.start, s.end) for s in spans if s.kind == "Delete" and s.end > s.start)


def _strip_delete_spans(raw: str, deletes: list[tuple[int, int]]) -> str:
    if not deletes:
        return raw
    parts: list[str] = []
    pos = 0
    for s, e in deletes:
        if s > pos:
            parts.append(raw[pos:s])
        if e > pos:
            pos = e
    parts.append(raw[pos:])
    return "".join(parts)


def _visible_sub_edits(
    raw: str, new_text: str, spans: list[_BlockChange], threshold: float
) -> SplitResult:
    """Diff *new_text* against the visible text (pending Delete spans removed) and map offsets to *raw*.

    For a non-empty sub-edit, ``old_start`` maps after a struck run at the same visible offset
    and ``old_end`` maps before one, so a sub-edit abutting a pending deletion selects only its
    live text while a sub-edit spanning across a deletion still includes it and is refused. A pure
    insertion at the seam maps before the struck run so the new text goes before the deletion and
    ``SwTextNode::Update`` moves its Start forward, keeping the insertion outside the range.
    """
    deletes = _delete_spans(spans)
    if not deletes:
        return split_change(raw, new_text, threshold)
    visible = _strip_delete_spans(raw, deletes)
    result = split_change(visible, new_text, threshold)

    def to_raw(v: int, *, after: bool) -> int:
        r = v
        for s, e in deletes:
            if (s <= r) if after else (s < r):
                r += e - s
            else:
                break
        return r

    mapped: list[SubEdit] = []
    for se in result.sub_edits:
        if se.old_end > se.old_start:
            raw_start = to_raw(se.old_start, after=True)
            raw_end = to_raw(se.old_end, after=False)
        else:
            raw_start = raw_end = to_raw(se.old_start, after=False)
        mapped.append(SubEdit(raw_start, raw_end, se.old_text, se.new_text))

    return SplitResult(result.mode, result.fraction_changed, mapped)


def _touches_pending_change(se: SubEdit, spans: list[_BlockChange], *, recording: bool) -> bool:
    """True when *se* overlaps a pending change it must not edit surgically.

    Abutting a foreign change is allowed because LibreOffice keeps a different author's adjacent
    redline separate when recording (``IsOwnRedline && CanCombine``). With Track Changes off,
    LibreOffice keeps an untracked adjacent edit out of the redline (``SwTextNode::Update``,
    ``sw/source/core/txtnode/ndtxt.cxx`` ~1478, and ``SplitRedline``,
    ``sw/source/core/doc/DocumentContentOperationsManager.cxx``:1577), so the foreign change
    survives instead of being dissolved by a whole-block rewrite.

    While recording, a sub-edit that overlaps an ``Insert`` span by an author other than the
    agent is allowed, whether it lies inside the insertion, crosses either edge, or covers it.
    For another author's insertion LibreOffice stacks the deletion on the overlapped part and
    splits the insertion at the sub-edit's edges (``PreAppendDeleteRedline`` ->
    ``PreAppendForeignRedline``: ``Equal``, ``Inside``, ``Outside``, ``OverlapBefore``,
    ``OverlapBehind``, ``sw/source/core/doc/DocumentRedlineManager.cxx``), so rejecting the
    agent's changes restores that insertion in one piece. In the recording author's own
    insertion, LibreOffice removes the overlapped text outright (``case RedlineType::Insert``,
    ``IsOwnRedline``, ``DeleteAndJoin``), as when the user types there. With Track Changes off,
    any overlap with such an insertion is refused because the untracked delete removes inserted
    text outright (``SplitRedline``). Struck text inside a sub-edit is refused in every mode
    because the visible diff never saw it, so the raw slice would not equal ``old_text`` and
    Reject could fragment the deletion.
    """
    for span in spans:
        if not (span.start < se.old_end and se.old_start < span.end):
            continue
        if span.kind == "Delete":
            return True
        if span.author in review_authors.AGENT_AUTHORS:
            continue
        if not (recording and span.kind == "Insert"):
            return True
    return False


# --- post-edit echo (edited_context) ---------------------------------------
_EDITED_CONTEXT_MAX_CHARS = 700


def collapsed_anchor(text_range: Any) -> Any | None:
    """A collapsed model cursor at *text_range*'s start."""
    return uno_read(lambda: text_range.getText().createTextCursorByRange(text_range.getStart()), None)


def paragraph_window_text(doc: Any, anchor: Any | None, max_chars: int = _EDITED_CONTEXT_MAX_CHARS) -> str | None:
    """Plain text of the paragraph around *anchor* plus one neighbor each side, read AFTER the edit.

    Pending tracked deletions are left out, so the window reads as it will after Accept
    (``string_skipping_redline``); otherwise struck text is glued to the new text ("Third3rd")
    and the model takes it for live text. A window with no deletion is the raw ``getString()``,
    because the portion walk renders an object portion as ``_OBJECT_MARK`` and reads fields
    portion by portion; without the ``overlaps`` test the echo would change for every document,
    Track Changes off included.
    """
    if anchor is None:
        return None
    deletions = TrackedDeletions(doc)

    def window() -> str:
        text = anchor.getText()
        start = text.createTextCursorByRange(anchor.getStart())
        start.gotoStartOfParagraph(False)
        start.gotoPreviousParagraph(False)   # False at the first paragraph -> stays put
        start.gotoStartOfParagraph(False)
        end = text.createTextCursorByRange(anchor.getEnd())
        end.gotoEndOfParagraph(False)
        end.gotoNextParagraph(False)         # False at the last paragraph -> stays put
        end.gotoEndOfParagraph(False)
        span = text.createTextCursorByRange(start.getStart())
        span.gotoRange(end.getEnd(), True)
        return string_skipping_redline(span, "Delete") if deletions.overlaps(span) else span.getString()

    s = uno_read(window, None)
    if not s or not s.strip():
        return None
    if len(s) > max_chars:
        head = int(max_chars * 0.6)
        tail = max_chars - head - 7
        s = s[:head] + " [...] " + s[-tail:]
    return s


def attach_edited_context(result: Any, doc: Any, anchor: Any | None) -> dict[str, Any]:
    """Add edited_context (the touched paragraph(s) as they now read) to a successful result."""
    snippet = paragraph_window_text(doc, anchor)
    if snippet:
        result["edited_context"] = snippet
    return result


def _cut_bookmark_append(se: SubEdit, bm_offsets: set[int]) -> SubEdit:
    """Cut a replacement that only appends punctuation or whitespace at a bookmark offset to that insertion.

    Whitespace-split tokens absorb trailing punctuation, so appending ", Inc." to a bookmarked
    "Goods" diffs as "Goods" -> "Goods, Inc.". As an insertion at the old word's end it lands after
    a range mark's end, as typed text does (SwTextNode::Update, sw/source/core/txtnode/ndtxt.cxx,
    i#29942), so the bookmark and its cross-references keep their text. A suffix starting with a
    word character (``search_normalize.is_word_char``) continues the word and stays a replacement.
    """
    if se.old_text and se.old_end in bm_offsets and se.new_text.startswith(se.old_text):
        suffix = se.new_text[len(se.old_text) :]
        if suffix and not is_word_char(suffix[0]):
            return SubEdit(se.old_end, se.old_end, "", suffix)
    return se


def _trim_bookmark_sub_edit(se: SubEdit, bm_offsets: set[int], old_len: int) -> tuple[SubEdit, bool]:
    """Return ``(effective_sub_edit, needs_whole)`` for an unrecorded sub-edit near a bookmark.

    Called only for unrecorded edits in ``record_preserve_replace``; recorded edits are routed by
    ``_bookmark_forces_whole`` instead.
    A pure insertion stays surgical at any bookmark offset: the bare ``insertString`` in
    ``_replace_untracked`` leaves a range mark's start and end outside the new text and a point
    mark in front of it, as when a user types there (``SwTextNode::Update``,
    ``sw/source/core/txtnode/ndtxt.cxx``, i#29942). A punctuation or whitespace append is cut to
    that pure insertion by ``_cut_bookmark_append``. A continuation that starts with a letter,
    digit or combining mark at an interior bookmark end routes to ``_whole()``, where the mark
    covers the longer word. Deletions touching a bookmark offset under Writer's half-open rule
    (``old_start <= off < old_end``, plus ``off == old_end == old_len`` for paragraph end) and
    replacements strictly spanning a bookmark offset also route to ``_whole()`` because an
    unrecorded delete over a point mark or whole range mark removes it in ``isDeleteMark``
    (``sw/source/core/doc/docbm.cxx:975-1029``), so ``_replace_untracked`` must inspect and refuse
    when needed.
    """
    if se.old_start == se.old_end:
        return se, False
    if not se.new_text and any(
        se.old_start <= off < se.old_end or off == se.old_end == old_len for off in bm_offsets
    ):
        return se, True
    if any(se.old_start < off < se.old_end for off in bm_offsets):
        return se, True
    cut = _cut_bookmark_append(se, bm_offsets)
    if cut is not se:
        return cut, False
    return se, se.old_end in bm_offsets and se.old_end < old_len and se.new_text.startswith(se.old_text)


def _bookmark_forces_whole(se: SubEdit, bookmark_kinds: dict[int, set[BookmarkPortionKind]]) -> bool:
    """True when a recorded sub-edit must take the whole-block path because of a bookmark.

    * **Pure insertions** (``old_text`` empty) stay word-level at any range start or end:
      ``SwTextNode::Update`` (``sw/source/core/txtnode/ndtxt.cxx``, i#29942) holds a range mark's
      end at the insert position and moves its start past the new text, so the bookmark and its
      cross-references keep their old text and Reject All leaves the mark where it was. A
      cross-reference heading mark (``__RefHeading__`` / ``__RefNumPara__``) is a single position
      fixed at offset 0 (``CrossRefBookmark``, ``sw/source/core/crsr/crossrefbookmark.cxx``) whose
      reference runs to the paragraph end (``SwGetRefFieldType::FindAnchor``,
      ``sw/source/core/fields/reffld.cxx``), so text added at either end of a heading shows in its
      references.
    * **Replacements** (both ``old_text`` and ``new_text`` non-empty) may start or end at a range
      bookmark's edge: ``_apply_sub_edit`` reads runs across edge ``Bookmark`` portions so the
      new text keeps the old run's formatting, and ``extend_bookmarks_over_insert`` stretches a
      mark whose replaced first or last word the insertion abutted.
    * **Pure deletions** (``new_text`` empty) stay word-level unless a mark may be covered
      (``"start"`` at ``old_start`` and ``"end"`` at ``old_end``): ``isDeleteMark``
      (``sw/source/core/doc/docbm.cxx``) deletes a range mark only when both endpoints lie in the
      deleted range, and never deletes ``CROSSREF_HEADING`` / ``CROSSREF_NUMITEM`` marks for an
      in-paragraph range (``bDeleteMark = &rStt != &rEnd``).

    Any point bookmark at or inside *se* (``isDeleteMark`` deletes it on Accept All or Reject All),
    and any bookmark strictly inside *se*, forces the whole block.
    """
    if any(se.old_start < off < se.old_end for off in bookmark_kinds):
        return True
    at_start = bookmark_kinds.get(se.old_start, set())
    at_end = bookmark_kinds.get(se.old_end, set())
    if "point" in at_start or "point" in at_end:
        return True
    return not se.new_text and "start" in at_start and "end" in at_end


def _plan_sub_edits(
    old_vis: str,
    new_text: str,
    spans: list[_BlockChange] | None,
    segments: list[_Segment] | None,
    bm_offsets: set[int],
    bm_kinds: dict[int, set[BookmarkPortionKind]],
) -> list[SubEdit] | None:
    """Plan surgical sub-edits for *old_vis* -> *new_text*.

    Returns ``[]`` when the visible text is unchanged, or ``None`` when the block must be
    replaced whole.
    """
    result = _visible_sub_edits(
        old_vis, new_text, spans or [], config.get_config("doc.agent_edit_diff_threshold")
    )
    if result.is_surgical and not result.sub_edits:
        return []

    if (
        spans is None
        or not result.is_surgical
        or len(result.sub_edits) > config.get_config("doc.agent_edit_max_surgical_runs")
    ):
        return None

    if segments is None:
        # Untracked (segments is None): check pending-change overlap before bookmark trimming,
        # keep insertions at bookmarks surgical, and route word continuations and
        # bookmark-deleting/crossing edits to _whole(); see _trim_bookmark_sub_edit.
        if any(_touches_pending_change(se, spans, recording=False) for se in result.sub_edits):
            return None
        trimmed_edits: list[SubEdit] = []
        for se in result.sub_edits:
            trimmed_se, needs_whole = _trim_bookmark_sub_edit(se, bm_offsets, len(old_vis))
            if needs_whole:
                return None
            trimmed_edits.append(trimmed_se)
        return trimmed_edits

    # Recording (segments is not None): replacements that only append punctuation at a bookmark
    # are cut to insertions; _bookmark_forces_whole lets insertions and replacements touch a range
    # mark's edge, keeps deletions word-level unless they may cover a mark, and forces point and
    # strictly interior bookmarks to take the whole block. A range bookmark enclosing or away from
    # every sub-edit is left alone: SwTextNode::Update (sw/source/core/txtnode/ndtxt.cxx) never
    # grows or shrinks a mark for text inserted strictly inside it.
    #
    # Whitespace tokens glue punctuation to fields, so cut each sub-edit's unchanged text across
    # fixed portions before the segment and pending-change checks; see _trim_to_segment. A sub-edit
    # holding struck text is not cut, because the visible diff never saw that text, so a cut could
    # leave it struck under new text that repeats it; the check below refuses it whole.
    deletes = _delete_spans(spans)
    sub_edits = [
        se
        if any(start < se.old_end and se.old_start < end for start, end in deletes)
        else _cut_bookmark_append(_trim_to_segment(se, segments, old_vis), bm_offsets)
        for se in result.sub_edits
    ]
    if any(
        _touches_pending_change(se, spans, recording=True)
        or _segment_holding(se, segments) is None
        or _joins_struck_run_at_gap(se, segments, spans)
        or _bookmark_forces_whole(se, bm_kinds)
        for se in sub_edits
    ):
        return None
    return sub_edits


def _select_verified(
    text: Any,
    anchor: Any,
    segments: list[_Segment] | None,
    se: SubEdit,
) -> Any | None:
    seg = _segment_holding(se, segments) if segments is not None else None
    if seg is not None:
        sub = text.createTextCursorByRange(seg.anchor)
        skip = se.old_start - seg.start
    else:
        sub = text.createTextCursorByRange(anchor)
        skip = se.old_start
    if skip and not go_right(sub, skip, False):
        return None
    if se.old_end > se.old_start and not go_right(sub, se.old_end - se.old_start, True):
        return None
    if sub.getString() != se.old_text:
        return None
    return sub


def _apply_sub_edit(
    doc: Any,
    text: Any,
    anchor: Any,
    segments: list[_Segment] | None,
    se: SubEdit,
    split_author: bool,
    flattened: list[Any] | None,
    *,
    allow_host_cell: bool = False,
) -> None:
    sub = _select_verified(text, anchor, segments, se)
    if sub is None:
        raise RuntimeError(
            "surgical sub-edit offset drifted at apply time; aborting to avoid corruption"
        )
    replace_preserving_format(
        doc,
        sub,
        se.new_text,
        in_undo_context=True,
        split_author=split_author,
        flattened=flattened,
        across_bookmarks=True,
        allow_host_cell=allow_host_cell,
    )


def _paired_paragraph_words(
    doc: Any, split_author: bool, flattened: list[Any], *, allow_host_cell: bool = False
) -> Callable[[Any, str], bool]:
    """Return a paragraph editor that records each changed paired paragraph word by word.

    Returns False for a whole-paragraph strike whenever ``_plan_sub_edits`` declines, a
    pre-flight cursor cannot be verified, or any sub-edit is a pure insertion at offset 0:
    LibreOffice joins an own insertion at a paragraph's start with one ending the previous
    paragraph (``IsPrevPos`` / ``PreAppendInsertRedline``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``), so Reject All would remove the break.
    """
    def edit(span: Any, new_line: str) -> bool:
        segments: list[_Segment] = []
        bm_offsets: set[int] = set()
        bm_kinds: dict[int, set[BookmarkPortionKind]] = {}
        spans = _block_redline_spans(
            span,
            bookmark_offsets=bm_offsets,
            segments=segments,
            bookmark_kinds=bm_kinds,
        )
        sub_edits = _plan_sub_edits(span.getString(), new_line, spans, segments, bm_offsets, bm_kinds)
        if sub_edits is None or any(se.old_start == se.old_end == 0 for se in sub_edits):
            return False
        if not sub_edits:
            return True
        text = span.getText()
        anchor = span.getStart()
        if any(_select_verified(text, anchor, segments, se) is None for se in sub_edits):
            return False
        # Re-select at apply time: a cursor's end grows over an insert at its position
        # (see format_preserving_replace._ClippedParas).
        for se in sorted(sub_edits, key=lambda e: e.old_start, reverse=True):
            _apply_sub_edit(
                doc, text, anchor, segments, se, split_author, flattened, allow_host_cell=allow_host_cell
            )
        return True

    return edit


def record_preserve_replace(
    session: EditReviewSession,
    doc: Any,
    found: Any,
    new_text: str,
    review: bool,
    *,
    old_text: str | None = None,
    before_write: Callable[[list[Any]], None] | None = None,
    deleted_notes: list[str] | None = None,
    allow_host_cell: bool = False,
) -> write_report.FormattingOutcome:
    """Replace *found* with *new_text* while preserving formatting, splitting into surgical
    per-word sub-edits in every mode (untracked, user recording, Record/Wait).

    When *old_text* is given (literal search replaces), only the model's ``old_text -> new_text``
    diff is projected onto the matched visible document text so lenient matches (curly quotes,
    dashes, case, tabs, NBSP/exotic spaces, space runs, soft hyphens) leave untouched characters
    in their document form.

    The diff runs on the block as the model saw it (pending deletions omitted) and maps
    sub-edit offsets back to the live paragraph. A block with another author's pending change
    stays surgical unless a sub-edit shares a character with that change (except, while recording,
    a sub-edit overlapping another author's pending insertion, where the deletion stacks on the
    overlapped part) or contains struck text; the check runs on each sub-edit after it is cut to its text
    segment. While recording, fields, comments, frames, footnotes, endnotes, fieldmarks, and
    bookmarks stay in place as fixed points between text segments, and a sub-edit whose unchanged
    head or tail runs across a fixed portion is first cut to the text segment it changes; the whole
    block is replaced at once when the cut edit still crosses or overwrites a fixed portion,
    touches a point bookmark, deletes text covering a range bookmark, deletes text next to a zero-width
    fixed point whose other side is already struck, hits other non-text portions, or is a pure
    insertion at the start of a plain-text paragraph (no field, comment, frame, note, fieldmark
    or bookmark, including a zero-width comment or empty field at either edge) whose previous
    paragraph ends in the recording author's own pending insertion.
    Multi-paragraph blocks go to ``_whole()``, where a recorded replace pairs paragraphs and
    records each changed paragraph word by word when it qualifies.
    An untracked edit with a footnote or endnote always takes ``_whole()`` because
    ``_block_redline_spans`` returns ``None`` for ``Footnote`` portions when untracked;
    *deleted_notes* is forwarded to ``replace_preserving_format`` in both modes.
    Returns one of ``write_report.FORMATTING_*``: ``kept``,
    ``flattened`` (a recorded range struck whole over several runs: the whole block, a paired
    paragraph that could not be edited word by word, or a word-level sub-edit whose old text
    spans several runs), ``remapped`` (an untracked whole-block replace that maps differently
    formatted runs by position), or ``unchanged`` (visible text already identical).

    Checkboxes and drop-downs (``TextFieldStartEnd``) that *new_text* shows in place are kept in
    both modes via ``form_field_gaps``: only the changed text gaps around them are written, each
    as its own block. Words moved across a checkbox or drop-down are written around the kept
    field when each field's shown text appears exactly once, in order, in its own paragraph. A
    ballot box written over a checkbox's glyph, or a ballot glyph kept while a field cannot be
    placed that way, refuses with ``OBJECT_IN_REPLACE_RANGE``, and with Track Changes off a write
    around shown fields also refuses ``OBJECT_IN_REPLACE_RANGE`` when its changes cross both ends
    of a range bookmark. New text that leaves the fields out is written as before (untracked
    counts them as zero width and refuses text at a field; recorded writes it beside the field).

    *before_write* is called once before the first write — or once per changed gap when the range
    holds a shown checkbox or drop-down — with the ranges about to be written (the verified
    sub-edit cursors, or ``[found]`` for a whole-block replace), and may raise to refuse the edit.

    Raises ``ToolExecutionError`` with ``UNDO_UNAVAILABLE`` when undo is unavailable instead
    of falling back to an ungrouped whole-block op (callers already hold an outer undo group).
    """
    split_author = review and review_authors.split_author_colors()
    recording = is_recording_changes(doc)
    # Bookmarks are zero-width marks, so both modes record their offsets and stay surgical around
    # them. Untracked: object barriers go to _whole() (_replace_untracked) so Track Changes-off
    # behaviour does not move. Recorded: _FIXED_PORTIONS (fields, comments, frames, notes, and
    # fieldmarks) are fixed points between anchored segments so Accept All preserves them instead of
    # flattening or moving them, and _bookmark_forces_whole routes sub-edits near bookmarks.
    bm_offsets: set[int] = set()
    bm_kinds: dict[int, set[BookmarkPortionKind]] = {}
    fixed_portion_offsets: set[int] = set()
    segments: list[_Segment] | None = [] if recording else None
    spans = _block_redline_spans(
        found,
        bookmark_offsets=bm_offsets,
        segments=segments,
        fixed_portion_offsets=fixed_portion_offsets,
        bookmark_kinds=bm_kinds,
    )
    old_vis = found.getString()
    if "\xa0" in new_text:
        new_text = normalize_replaced_nbsp(old_vis, new_text, prev_char=char_before_range(found))
    if old_text:
        visible_doc = _strip_delete_spans(old_vis, _delete_spans(spans or []))
        new_text = project_lenient_replacement(visible_doc, old_text, new_text)
    # A checkbox or drop-down makes _block_redline_spans return None (untracked, or several
    # paragraphs) or list a fixed portion (recorded), so a plain-text block skips this portion walk.
    if (spans is None or fixed_portion_offsets) and (
        gaps := form_field_gaps(found, new_text, untracked=not recording)
    ) is not None:
        report = write_report.WriteReport(formatting=write_report.FORMATTING_UNCHANGED)
        for gap, gap_text in reversed(gaps):
            report.note_formatting(
                record_preserve_replace(
                    session,
                    doc,
                    gap,
                    gap_text,
                    review,
                    before_write=before_write,
                    deleted_notes=deleted_notes,
                    allow_host_cell=allow_host_cell,
                )
            )
        return report.formatting

    def _whole() -> write_report.FormattingOutcome:
        if recording and before_write is not None:
            before_write([found])
        untracked_before = (
            None
            if recording or before_write is None
            else functools.partial(before_write, [found])
        )
        remapped: list[Any] = []
        flattened: list[Any] = []
        edit_para = _paired_paragraph_words(doc, split_author, flattened, allow_host_cell=allow_host_cell)
        if split_author:
            wrote = run_in_undo_group(
                doc, session,
                lambda: session.record_mutation(
                    lambda: replace_preserving_format(
                        doc, found, new_text,
                        in_undo_context=True, split_author=split_author,
                        deleted_notes=deleted_notes, edit_paragraph=edit_para,
                        flattened=flattened, remapped=remapped,
                        allow_host_cell=allow_host_cell,
                        before_write=untracked_before),
                    original_preview=bounded_preview(old_vis), proposed_preview=bounded_preview(new_text)),
                enter_session=False,
                title=next_surgical_undo_title(),
            )
        else:
            wrote = session.record_mutation(
                lambda: replace_preserving_format(
                    doc, found, new_text,
                    in_undo_context=False, split_author=split_author,
                    deleted_notes=deleted_notes, edit_paragraph=edit_para,
                    flattened=flattened, remapped=remapped,
                    allow_host_cell=allow_host_cell,
                    before_write=untracked_before),
                original_preview=bounded_preview(old_vis), proposed_preview=bounded_preview(new_text))
        if wrote is False:
            return write_report.FORMATTING_UNCHANGED
        if flattened:
            return write_report.FORMATTING_FLATTENED
        return write_report.FORMATTING_REMAPPED if remapped else write_report.FORMATTING_KEPT

    sub_edits = _plan_sub_edits(old_vis, new_text, spans, segments, bm_offsets, bm_kinds)
    if sub_edits is None:
        return _whole()
    if not sub_edits:
        return write_report.FORMATTING_UNCHANGED
    # LibreOffice joins an insertion at a paragraph's start to the recording author's own pending
    # insertion ending the previous paragraph (record_changes.follows_own_insertion), so Reject All
    # would remove the break between them. A plain-text block is therefore struck whole so
    # _replace_recorded places the new text after the old. A block holding a field, comment, frame,
    # note, fieldmark or bookmark stays surgical, because the whole-block path would insert at its
    # start anyway and would drop fields or refuse notes. A zero-width comment or empty field at
    # either edge does not split the one text segment, so fixed_portion_offsets keeps that block
    # off this path.
    if (
        segments is not None
        and len(segments) == 1
        and segments[0].start == 0
        and segments[0].end == len(old_vis)
        and not bm_offsets
        and not fixed_portion_offsets
        and any(se.old_start == se.old_end == 0 for se in sub_edits)
        and follows_own_insertion(doc, found)
    ):
        return _whole()

    text = found.getText()
    anchor = found.getStart()
    subs: list[Any] = []
    for se in sub_edits:
        sub = _select_verified(text, anchor, segments, se)
        if sub is None:
            # split_change offsets count code points, as goRight does (breakiterator_unicode.cxx
            # nextCharacters). A mismatch (field, hidden text) falls back to a whole-block replace.
            log.debug("surgical_replace: surgical pre-flight offset mismatch; falling back to whole-block")
            return _whole()
        subs.append(sub)
    if not allow_host_cell:
        raise_if_range_hosts_nested_table(found)
    if before_write is not None:
        before_write(subs)

    flattened: list[Any] = []

    def do_surgical() -> None:
        for se in sorted(sub_edits, key=lambda e: e.old_start, reverse=True):
            session.record_mutation(
                functools.partial(
                    _apply_sub_edit,
                    doc,
                    text,
                    anchor,
                    segments,
                    se,
                    split_author,
                    flattened,
                    allow_host_cell=allow_host_cell,
                ),
                original_preview=bounded_preview(se.old_text),
                proposed_preview=bounded_preview(se.new_text))

    run_in_undo_group(
        doc, session, do_surgical, enter_session=False, title=next_surgical_undo_title(),
    )
    return write_report.FORMATTING_FLATTENED if flattened else write_report.FORMATTING_KEPT
