# WriterAgent - AI Writing Assistant for LibreOffice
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
"""Helper for managing LibreOffice Writer RecordChanges (track changes), the redline check a write runs before touching a range, the split-author deletion wrapper (``deletion_author_or_noop``), and the recorded deletion that keeps comments (``strike_keeping_comments``)."""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any

from plugin.doc.compound_undo import WriterCompoundUndo
from plugin.doc.text_helpers import (
    FAILED,
    PARAGRAPH_SERVICE,
    bounds_cover,
    held_redlines,
    iter_elements,
    iter_portions,
    open_enumeration,
    redline_bounds,
    same_text,
)
from plugin.framework.errors import is_disposal, reraise_if_disposed, uno_read
from plugin.framework.i18n import _
from plugin.framework.uno_context import get_ctx, supports_service

if TYPE_CHECKING:
    from types import ModuleType

log = logging.getLogger("writeragent.writer")

# (RedlineType, (text, start, end)) of one tracked change.
RedlineSpan = tuple[str, tuple[Any, Any, Any]]

INSERT_DELETE_REDLINES = frozenset({"Insert", "Delete"})
_COMMENT_PORTIONS = frozenset(("Annotation", "AnnotationEnd"))


def is_recording_changes(model: Any) -> bool:
    """True if *model* is currently recording Track Changes (redlines).

    Agent edits made while recording must land as a clean tracked Delete + Insert so the
    user can accept (-> new text) or reject (-> old text) each one. The paragraph-style
    restore on inline HTML replaces would turn that deletion into a FORMAT redline that
    keeps the old text on Accept, so it is skipped while recording; ``replace_preserving_format``
    uses its recorded path instead of untracked run-by-run replacement.
    """
    # A read failure other than disposal means the model has no RecordChanges
    # (not a text document), which counts as not recording.
    try:
        return bool(model.getPropertyValue("RecordChanges"))
    except Exception as exc:
        reraise_if_disposed(exc)
        return False


class record_changes:  # Named like a function: callers write ``with record_changes(doc, on):``.
    """Temporarily set the document's RecordChanges state, restoring it on exit.

    ``__enter__`` returns the prior recording state (was_recording). A class, not a
    generator context manager, so a UNO exception from the block reaches the caller
    unchanged (see ``plugin.doc.compound_undo.UndoStepOrRollback``).
    """

    _doc: Any
    _on: bool
    _was_recording: bool

    def __init__(self, doc: Any, on: bool) -> None:
        self._doc = doc
        self._on = on
        self._was_recording = False

    def __enter__(self) -> bool:
        self._was_recording = is_recording_changes(self._doc)
        if self._was_recording != self._on:
            try:
                self._doc.setPropertyValue("RecordChanges", self._on)
            except Exception as exc:
                reraise_if_disposed(exc)
                log.warning("record_changes: could not set RecordChanges=%s", self._on)
        return self._was_recording

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        try:
            if is_recording_changes(self._doc) != self._was_recording:
                self._doc.setPropertyValue("RecordChanges", self._was_recording)
        except Exception as exc_restore:
            # A closed document has nothing left to restore. While the block's own exception
            # unwinds, the failure is only logged so that exception reaches the caller; after a
            # finished block a disposal is raised so the caller does not report success.
            if exc_type is None:
                reraise_if_disposed(exc_restore)
            log_fn = log.debug if is_disposal(exc_restore) else log.warning
            log_fn(
                "record_changes: failed to restore RecordChanges=%s (%s)",
                self._was_recording,
                type(exc_restore).__name__,
            )


def _review_authors() -> ModuleType | None:
    """``plugin.writer.review_authors``, or None in LibrePy, which omits it.

    Imported at call time because ``review_authors`` imports this module. The ``import ... as``
    form raises ImportError for a ``None`` entry in ``sys.modules``; ``from . import
    review_authors`` would return the package attribute instead.
    """
    try:
        import plugin.writer.review_authors as review_authors
    except ImportError:
        return None
    return review_authors


def deletion_author_or_noop(model: Any, doomed: Any, *, strict: bool) -> Any:
    """WriterAgent split-author coloring for deleting *doomed*; no-op when ``review_authors`` is omitted (LibrePy).

    *strict* is for a deletion followed by new content where *doomed* was; see
    ``review_authors.deletion_author``.
    """
    authors = _review_authors()
    if authors is None:
        return contextlib.nullcontext()
    return authors.deletion_author(model, doomed, strict=strict)


def range_portions(text_range: Any, kinds: frozenset[str]) -> list[Any]:
    """Portions in the paragraphs of *text_range* whose ``TextPortionType`` is in *kinds*, in document order.

    The enumeration is clipped to the range (``SwXTextCursor::createEnumeration``,
    ``sw/source/core/unocore/unoobj.cxx``). Tables in the range are skipped, so portions inside
    a table cell are not listed.
    """
    return [
        portion
        for para in iter_elements(text_range.createEnumeration())
        if supports_service(para, PARAGRAPH_SERVICE)
        for portion, kind in iter_portions(para.createEnumeration())
        if kind in kinds
    ]


def comment_portions(text_range: Any) -> list[Any]:
    """Comment portions in the paragraphs of *text_range*, in document order.

    ``lcl_ExportHints`` (sw/source/core/unocore/unoportenum.cxx) emits a one-character
    ``Annotation`` portion for a point comment's anchor character and a one-character
    ``AnnotationEnd`` portion for the anchor character that ends a range comment;
    ``lcl_ExportAnnotationStarts`` emits a zero-length ``Annotation`` portion where a range
    comment starts. Tables in the range are skipped, so a comment in a table cell is not listed.
    """
    return range_portions(text_range, _COMMENT_PORTIONS)


def strike_keeping_comments(model: Any, doomed: Any) -> bool:
    """Delete the text of *doomed*. While Track Changes records, strike the text on each side of every comment portion.

    A recorded deletion that holds a comment's anchor character removes the comment's range
    (``DocumentContentOperationsManager::DeleteAndJoinWithRedlineImpl``,
    sw/source/core/doc/DocumentContentOperationsManager.cxx, tdf#111524), and Accept All then
    deletes the struck character with the comment. Striking only the text around it keeps the
    comment and its range while the change is pending: Reject All and Undo leave it as it was,
    and Accept All leaves a point comment where the struck text was. A zero-length range-start
    portion only splits the deletion, and LibreOffice joins the two halves. *doomed* is not
    moved, so it still spans the struck text, as after ``setString("")``. Untracked, this is
    ``doomed.setString("")``. Returns True when a comment portion was kept, so a whole-paragraph
    write can open its import paragraph before the struck text.
    """
    portions = comment_portions(doomed) if is_recording_changes(model) else []
    if not portions:
        doomed.setString("")
        return False
    text = doomed.getText()
    pieces = []
    start = doomed.getStart()
    for portion in portions:
        piece = text.createTextCursorByRange(start)
        piece.gotoRange(portion.getStart(), True)
        pieces.append(piece)
        start = portion.getEnd()
    tail = text.createTextCursorByRange(start)
    tail.gotoRange(doomed.getEnd(), True)
    pieces.append(tail)
    for piece in pieces:
        piece.setString("")
    return True


def insert_recorded_content(model: Any, host: Any, cursor: Any, content: Any) -> bool:
    """Insert *content* into *host* at *cursor*; True when tracking is on, so Writer recorded the insertion
    (callers run it inside the review session, which turns tracking on in Record/Wait)."""
    # An embedded object gets no redline of its own, and an Input field gets one that covers
    # only its first character, so Reject would delete the wrong text. Text inside an Insert
    # redline belongs to it, so deleting our own insertion markers removes them outright.
    # Do not position from content.getAnchor(): its end maps before the object, so deleting
    # the tail marker would delete the object.
    if not is_recording_changes(model):
        host.insertTextContent(cursor, content, False)
        return False
    with WriterCompoundUndo(model, _("WriterAgent: Insert object")):
        span = host.createTextCursorByRange(cursor.getStart())
        host.insertString(span, "xx", True)  # two recorded characters, one on each side
        try:
            middle = host.createTextCursorByRange(span.getStart())
            middle.goRight(1, False)
            host.insertTextContent(middle, content, False)
        finally:
            tail = host.createTextCursorByRange(span.getEnd())
            tail.goLeft(1, True)
            tail.setString("")
            head = host.createTextCursorByRange(span.getStart())
            head.goRight(1, True)
            head.setString("")
    return True


def _readable_bounds(rl: Any) -> tuple[Any, Any, Any] | None:
    """``redline_bounds`` of *rl*, or None when they cannot be read.

    A tracked change that ends on a table or section node, such as the insertion of a whole
    table, has an ``SwXTextTable`` or ``SwXTextSection`` as ``RedlineEnd``, which has no
    ``getText`` (``SwXRedline::getPropertyValue``, ``sw/source/core/unocore/unoredline.cxx``).
    """
    try:
        return redline_bounds(rl)
    except Exception as exc:
        reraise_if_disposed(exc)
        return None


def redline_spans(doc: Any) -> list[RedlineSpan]:
    """``(RedlineType, bounds)`` of every tracked change in *doc*; unreadable ones are left out.

    Stale once the document is edited: build a new list after a write.
    """
    spans: list[RedlineSpan] = []
    for rl in held_redlines(doc.getRedlines()):
        try:
            spans.append((str(rl.getPropertyValue("RedlineType")), redline_bounds(rl)))
        except Exception as exc:
            reraise_if_disposed(exc)  # the redline's bounds or type could not be read
    return spans


_HeldRedlines = dict[int, tuple[Any, tuple[Any, Any, Any] | None]]


def _held_bounds(redlines: Any, idx: int, held: _HeldRedlines) -> tuple[Any, Any, Any] | None:
    """Fetch and hold the redline proxy at *idx* for the scan's lifetime (see ``held_redlines``)."""
    if idx not in held:
        rl = redlines.getByIndex(idx)
        held[idx] = (rl, _readable_bounds(rl))
    return held[idx][1]


def _redline_upper_bound(
    redlines: Any,
    count: int,
    text: Any,
    target_end: Any,
    held: _HeldRedlines,
) -> int:
    """First index in *redlines* whose start in *text* is strictly after *target_end*.

    ``SwRedlineTable`` (``sw/source/core/doc/docredln.cxx``) is sorted by ``Start()``, so no
    later entry can start at or before *target_end*. Stops and returns *hi* if an entry's
    bounds cannot be compared with *text*.
    """
    lo, hi = 0, count
    while lo < hi:
        mid = (lo + hi) // 2
        bounds = _held_bounds(redlines, mid, held)
        if bounds is None:
            break
        start = bounds[1]
        # Compare getEnd()/redline ends (SwXTextRange), never a cursor: SwXText::compareRegionStarts
        # orders SwXTextRange pairs by node position across texts (sw/source/core/unocore/unotext.cxx),
        # which this bisection needs; a cursor goes through ComparePositions and throws outside this text.
        cmp = uno_read(lambda: text.compareRegionStarts(start, target_end), None, object_type="TextRange")
        if cmp is None:
            break
        if cmp == -1:
            hi = mid
        else:
            lo = mid + 1
    return hi


def _bounds_overlap(bounds: tuple[Any, Any, Any], r_start: Any, r_end: Any) -> bool:
    """True when *bounds* intersects ``[r_start, r_end]``; failed compares fail closed."""
    text, start, end = bounds
    if not same_text(text, r_start, r_end):
        return False
    try:
        # compareRegionStarts(a, b): 1 when a starts before b.
        return bool(text.compareRegionStarts(start, r_end) > 0 and text.compareRegionStarts(r_start, end) > 0)
    except Exception as exc:
        reraise_if_disposed(exc)
        return True


def has_redline_covering(doc: Any, text_range: Any) -> bool:
    """True when any pending tracked change in *doc* covers all of *text_range*."""
    redlines = doc.getRedlines()
    count = int(redlines.getCount())
    if count == 0:
        return False
    held: _HeldRedlines = {}
    r_end = text_range.getEnd()
    hi = _redline_upper_bound(redlines, count, r_end.getText(), r_end, held)
    for idx in range(hi - 1, -1, -1):
        bounds = _held_bounds(redlines, idx, held)
        if bounds is not None and bounds_cover(bounds, text_range):
            return True
    return False


def has_redline_overlapping(doc: Any, text_range: Any) -> bool:
    """True when any pending tracked change in *doc* intersects *text_range*.

    Redlines in another text are skipped because Writer splits redlines per section
    (``SwRedlineTable::InsertWithValidRanges``, ``sw/source/core/doc/docredln.cxx``), so a
    header, footer, frame, or footnote redline cannot overlap a body range. Redlines whose
    comparison fails count as overlapping so callers fail closed; entries at or after ``hi``
    (whose ``Start()`` in *text_range*'s text follows ``text_range``) are not read.
    """
    redlines = doc.getRedlines()
    count = int(redlines.getCount())
    if count == 0:
        return False
    held: _HeldRedlines = {}
    r_start = text_range.getStart()
    r_end = text_range.getEnd()
    hi = _redline_upper_bound(redlines, count, r_end.getText(), r_end, held)
    for idx in range(hi - 1, -1, -1):
        bounds = _held_bounds(redlines, idx, held)
        if bounds is not None and _bounds_overlap(bounds, r_start, r_end):
            return True
    return False


def redline_kinds_covering(spans: list[RedlineSpan], text_range: Any) -> set[str]:
    """``RedlineType`` of every tracked change in *spans* that covers all of *text_range*."""
    return {kind for kind, bounds in spans if bounds_cover(bounds, text_range)}


def _portion_type(node: Any) -> str | None:
    # .TextPortionType is the same getPropertyValue. A missing property
    # means this node is a container. A closed document is not.
    portion_type = uno_read(lambda: node.getPropertyValue("TextPortionType"), None)
    if portion_type is None:
        return None
    return str(portion_type)


def _is_blocking_redline(node: Any, kinds: frozenset[str] | None = None) -> bool:
    """True for a redline portion matching *kinds* (any redline when *kinds* is None).

    An unreadable ``RedlineType`` on a confirmed redline portion fails closed
    because a write could resolve it.
    """
    if _portion_type(node) != "Redline":
        return False
    if kinds is None:
        return True
    kind = uno_read(lambda: str(node.getPropertyValue("RedlineType")), FAILED)
    if kind is FAILED:
        return True
    return kind in kinds


def range_has_redline(
    doc: Any,
    text_range: Any,
    kinds: frozenset[str] | None = None,
) -> bool:
    """True when *text_range* contains, touches, or (if non-collapsed) lies inside a redline of *kinds*.

    When *kinds* is None, any ``RedlineType`` matches. A failed enumeration
    returns True so callers fail closed rather than touching an unchecked range.
    """
    # A collapsed caret selects nothing, and redline_kinds_covering is edge-inclusive,
    # so checking it on a caret at either edge would refuse before "Select text first".
    cmp_val = uno_read(
        lambda: text_range.getText().compareRegionStarts(text_range.getStart(), text_range.getEnd()),
        None,
    )
    if cmp_val != 0:
        covering = redline_kinds_covering(redline_spans(doc), text_range)
        if covering and (kinds is None or bool(kinds & covering)):
            return True
    top = open_enumeration(text_range)
    if top is None:
        return False
    if top is FAILED:
        log.warning(
            "range_has_redline: could not enumerate the selection; "
            "refusing so an unseen redline cannot be modified")
        return True
    try:
        for node in iter_elements(top):
            if _is_blocking_redline(node, kinds):
                return True
            # A portion (text, redline mark, …) does not contain nested redlines.
            # Only descend into paragraphs / other containers.
            if _portion_type(node) is not None:
                continue
            sub = open_enumeration(node)
            if sub is FAILED:
                log.warning(
                    "range_has_redline: could not enumerate a selection "
                    "child; refusing so an unseen redline cannot be modified")
                return True
            if sub is None:
                continue
            for sub_elem in iter_elements(sub):
                if _is_blocking_redline(sub_elem, kinds):
                    return True
    except Exception as exc:
        reraise_if_disposed(exc)
        log.warning(
            "range_has_redline: portion walk failed; refusing so "
            "a redline the walk did not finish cannot be modified",
            exc_info=True)
        return True
    return False


def insertion_bounds_by(doc: Any, author: str) -> list[tuple[Any, Any, Any]]:
    """Readable bounds of every pending Insert redline by *author*; redlines read once."""
    # Every redline stays referenced until the scan ends (see held_redlines).
    held = held_redlines(doc.getRedlines())
    return [
        bounds
        for rl in held
        if rl.getPropertyValue("RedlineType") == "Insert"
        and rl.getPropertyValue("RedlineAuthor") == author
        and (bounds := _readable_bounds(rl)) is not None
    ]


def inside_insertion_by(doc: Any, ranges: list[Any], author: str, *, strict: bool) -> bool:
    """True when each of *ranges* lies wholly inside one pending Insert redline by *author*.

    A Delete by the same author inside such an insertion removes the text outright instead of
    stacking on it (``PreAppendDeleteRedline``, ``case RedlineType::Insert`` with
    ``IsOwnRedline``, ``sw/source/core/doc/DocumentRedlineManager.cxx``). With *strict* the
    insertion must also extend past both ends of the range, so the point left where the range
    was is still inside it. The redlines are read once for all ranges.
    """
    insertions = insertion_bounds_by(doc, author)
    return bool(ranges) and all(any(bounds_cover(b, r, strict=strict) for b in insertions) for r in ranges)


def agent_insertion_bounds(doc: Any) -> list[tuple[Any, Any, Any]]:
    """Readable bounds of every pending insertion by WriterAgent's insert author; redlines read once.

    Empty in LibrePy, which omits ``review_authors``: there the agent records under the
    office author, so deleting its own insertion removes the text outright.
    """
    authors = _review_authors()
    return [] if authors is None else insertion_bounds_by(doc, authors.INSERT_AUTHOR)


def _own_insertion_bounds(doc: Any, *, uncommented: bool = False) -> list[tuple[Any, Any, Any]]:
    """Bounds of pending Insert redlines that a change recorded now treats as its own; redlines read once.

    Own is ``IsOwnRedline``: the author LibreOffice stamps now. With an unknown profile name, or
    when ``review_authors`` is absent (LibrePy), every author counts. The nameless-profile case
    deliberately over-matches other authors' redlines, because ``office_author`` only knows the
    English unknown-author string.
    """
    authors = _review_authors()
    own = authors.recording_author(get_ctx()) if authors is not None else None
    redlines = doc.getRedlines()
    if int(redlines.getCount()) == 0:
        return []
    kept: list[tuple[Any, Any, Any]] = []
    for rl in held_redlines(redlines):
        if rl.getPropertyValue("RedlineType") != "Insert":
            continue
        if own is not None and rl.getPropertyValue("RedlineAuthor") != own:
            continue
        if uncommented and rl.getPropertyValue("RedlineComment"):
            continue
        bounds = _readable_bounds(rl)
        if bounds is not None:
            kept.append(bounds)
    return kept


def starts_in_own_insertion(doc: Any, ranges: list[Any]) -> bool:
    """True when any of *ranges* starts inside a pending Insert redline that striking it could remove outright.

    Only an insertion by the author LibreOffice stamps now is removed outright by a strike
    (``IsOwnRedline`` in ``PreAppendDeleteRedline``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``). With an unknown name (empty profile) or
    when ``review_authors`` is absent (LibrePy), any author's pending insertion counts.
    """
    if not ranges:
        return False
    starts = [r.getStart() for r in ranges]
    for r_text, r_start, r_end in _own_insertion_bounds(doc):
        for pt in starts:
            if not same_text(r_text, pt):
                continue
            # compareRegionStarts(a, b): 1 when a starts before b, 0 when equal.
            if uno_read(
                lambda: r_text.compareRegionStarts(r_start, pt) >= 0
                and r_text.compareRegionStarts(pt, r_end) > 0,
                False,
                object_type="TextRange",
            ):
                return True
    return False


def follows_own_insertion(doc: Any, para_start: Any) -> bool:
    """True when *para_start* starts a paragraph and a pending insertion LibreOffice would join to one recorded there ends the previous paragraph.

    ``DocumentRedlineManager::PreAppendInsertRedline``
    (``sw/source/core/doc/DocumentRedlineManager.cxx``) merges an own Insert redline with a new
    one when ``IsPrevPos`` holds: the new redline starts at content index 0 and the existing one
    ends at the end of the node just before it. ``SwRedlineData::CanCombine``
    (``sw/source/core/doc/docredln.cxx``) also requires the same author, type and comment. The
    extended redline covers the untracked break, so Reject All deletes it and joins the
    paragraphs. New redlines start uncommented (``SwRangeRedline::SwRangeRedline``), so a
    ``wa-review:``-tagged insertion never joins. The one-minute window ``CanCombine`` requires is
    deliberately not checked, so an older insertion also counts.
    """
    cursor = para_start.getText().createTextCursorByRange(para_start.getStart())
    if not (cursor.isStartOfParagraph() and cursor.goLeft(1, False)):
        return False
    prev_end = cursor.getStart()
    for r_text, _start, r_end in _own_insertion_bounds(doc, uncommented=True):
        if not same_text(r_text, prev_end):
            continue
        if uno_read(
            lambda: r_text.compareRegionEnds(r_end, prev_end) == 0,
            False,
            object_type="TextRange",
        ):
            return True
    return False


def redline_authors_per_range(doc: Any, ranges: list[Any], kind: str) -> list[set[str]]:
    """Per range, the authors of pending *kind* redlines sharing at least one character with it; redlines read once.

    Range and redline ends are ``SwXTextRange`` objects, which compare document positions
    across text objects (``SwXTextRange::compareRegionStarts``, ``sw/source/core/unocore/unoobj2.cxx``),
    so a frame or footnote range never overlaps a body redline. A comparison that fails counts as
    no overlap for that range only; the other ranges are still compared.
    """
    per_range: list[set[str]] = [set() for _unused in ranges]
    if not ranges:
        return per_range
    # Keep held alive for the whole scan so UNO does not dispose redline ranges mid-loop.
    held = held_redlines(doc.getRedlines())
    matching = [
        (rl, bounds_read)
        for rl in held
        if rl.getPropertyValue("RedlineType") == kind
        and (bounds_read := _readable_bounds(rl)) is not None
    ]
    if not matching:
        return per_range
    # Compare the getStart()/getEnd() ranges built here, not the caller's ranges (see docstring).
    bounds = [(r.getStart(), r.getEnd()) for r in ranges]
    for rl, (text, start, end) in matching:
        author: str | None = None
        for idx, (r_start, r_end) in enumerate(bounds):
            # compareRegionStarts(a, b): 1 when a starts before b.
            if uno_read(
                lambda: text.compareRegionStarts(start, r_end) > 0 and text.compareRegionStarts(r_start, end) > 0,
                False,
                object_type="TextRange",
            ):
                if author is None:
                    author = str(rl.getPropertyValue("RedlineAuthor"))
                per_range[idx].add(author)
    return per_range


def overlapping_redline_authors(doc: Any, ranges: list[Any], kind: str) -> set[str]:
    """Authors of the pending *kind* redlines that share at least one character with one of *ranges*."""
    return set().union(*redline_authors_per_range(doc, ranges, kind))


def overlaps_foreign_insertion(doc: Any, ranges: list[Any], author: str) -> bool:
    """True when a tracked insertion by someone other than *author* overlaps one of *ranges*.

    compareRegionStarts compares document positions when both arguments are text ranges
    (``SwXText::compareRegionStarts``, sw/source/core/unocore/unotext.cxx), so insertions in
    cells and frames work too. An insertion whose bounds cannot be read or compared is skipped
    (``overlapping_redline_authors``), so it cannot make every range in the document look overlapped.
    """
    return bool(overlapping_redline_authors(doc, ranges, "Insert") - {author})


def tracked_change_before_point(doc: Any, point: Any) -> bool:
    """True when a pending Insert or Delete redline would be split by inserting at *point*."""
    prev_end = None
    cur = point.getText().createTextCursorByRange(point.getStart())
    if cur.isStartOfParagraph() and cur.goLeft(1, False):
        prev_end = cur.getStart()

    # redline_spans leaves out a redline whose type or bounds cannot be read. A change that
    # ends on a table or section has no getText (_readable_bounds), so a text-point insert
    # cannot split it.
    for kind, (text, start, end) in redline_spans(doc):
        if kind not in INSERT_DELETE_REDLINES:
            continue
        try:
            if not same_text(text, point):
                continue
            if text.compareRegionStarts(start, point) != 1:
                continue
            end_cmp = text.compareRegionEnds(end, point)
            # A Delete ending at a mid-paragraph point does not stretch on insert; at a
            # paragraph start, a redline ending at the previous paragraph's end still does.
            if end_cmp == -1 or (kind == "Insert" and end_cmp == 0):
                return True
            if prev_end is not None and text.compareRegionEnds(end, prev_end) <= 0:
                return True
        except Exception as exc:
            reraise_if_disposed(exc)  # this redline could not be compared with the point
    return False


def tracked_change_spans_past(doc: Any, text_range: Any) -> bool:
    """True when a pending Insert or Delete redline starts before *text_range* and ends after it.

    ``SwDoc::InsertSwSection`` calls ``DocumentRedlineManager::SplitRedline`` over the new
    section. A redline that starts before and ends after the span becomes two pieces, and
    accepting or rejecting it then loses text outside the section; a redline that starts or
    ends at or inside the span resolves to the same text. ``tracked_change_before_point``
    checks a single collapsed insertion point and would refuse safe spans. The scan is
    ``bounds_cover(..., strict=True)`` over Insert and Delete entries from ``redline_spans``:
    a redline whose type or bounds cannot be read is left out, and a compare that fails
    counts as not spanning (disposal still raises).
    """
    return any(
        kind in INSERT_DELETE_REDLINES and bounds_cover(bounds, text_range, strict=True)
        for kind, bounds in redline_spans(doc)
    )
