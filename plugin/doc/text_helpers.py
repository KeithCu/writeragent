# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer text / path / selection helpers used by LibrePy without ``document_helpers``.

LibrePy Run Python Script, text analytics, Excel auto-open, and Writer visible
body reads need linebreak normalization, tracked-deletion reads, heading trees,
file paths, and selection positions. Those must not load ``document_helpers``
→ chat context / ``DocumentService``.

Offsets: visible-text offsets have one unit, owned by ``_body_blocks`` (exposed via
``read_visible_body``, ``get_document_length``, and ``visible_body_range``).
``go_right`` counts cursor steps; callers stay inside one paragraph because a
cursor move across a table lands after it.
"""

from __future__ import annotations

import contextlib
import functools
import itertools
import logging
import os
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict, TypeVar, cast

if TYPE_CHECKING:
    import re
    from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence

import uno

from plugin.framework import doc_type as _doc_type
from plugin.framework.errors import (
    ToolExecutionError,
    UnoObjectError,
    best_effort,
    is_disposal,
    reraise_if_disposed,
    uno_call,
    uno_read,
)
from plugin.framework.thread_guard import main_thread_only
from plugin.framework.uno_context import enum_has_more, lo_version_below, supports_service, uno_any, uno_same
from plugin.framework import url_utils as _url_utils

log = logging.getLogger(__name__)

_T = TypeVar("_T")

PARAGRAPH_SERVICE = "com.sun.star.text.Paragraph"
_DRAW_SHAPE_SERVICE = "com.sun.star.drawing.Shape"
TEXT_TABLE_SERVICE = "com.sun.star.text.TextTable"
# Check-box and drop-down form fields. Portion text expands them; the ASCII writer drops them.
_FORM_FIELDMARK_SERVICE = "com.sun.star.text.FormFieldmark"
# uno_read default where None is a real UNO result.
FAILED: Any = object()


def is_text_table(obj: Any) -> bool:
    return supports_service(obj, TEXT_TABLE_SERVICE)


def range_contains_table(text_range: Any) -> bool:
    """True when *text_range*'s top-level enumeration holds a ``TextTable`` (or fails).

    An unenumerable range counts as holding a table: writing over a table we
    could not see would delete it, untracked.
    """
    top = open_enumeration(text_range)
    if top is None:
        return False
    if top is FAILED:
        log.warning(
            "range_contains_table: could not enumerate the selection; "
            "refusing because table presence cannot be verified")
        return True
    try:
        return any(is_text_table(node) for node in iter_elements(top))
    except Exception as exc:
        reraise_if_disposed(exc)
        log.warning(
            "range_contains_table: enumeration failed; "
            "refusing because table presence cannot be verified",
            exc_info=True)
        return True


def textfield_service_name(field: Any) -> str:
    """The ``com.sun.star.text.textfield.*`` service of a Writer text field, or ``""``.

    ``SwXTextField::getSupportedServiceNames`` (sw/source/core/unocore/unofield.cxx) lists the
    provider name, its ``textfield.`` spelling when that differs, and ``TextContent``, so exactly
    one name has this prefix. The caller decides how a disposed field is handled.
    """
    for name in field.getSupportedServiceNames():
        if name.startswith("com.sun.star.text.textfield."):
            return name
    return ""


_TEXT_SECTION_SERVICE = "com.sun.star.text.TextSection"


def _redline_comparable(endpoint: Any) -> Any:
    """Return an XTextRange for *endpoint*, resolving tables/sections via ``getAnchor()``.

    SwXTextTable/SwXTextSection are not XTextRanges, and before 26.2 either end can be one
    (unoredline.cxx, Section/Table cases).
    """
    if is_text_table(endpoint) or supports_service(endpoint, _TEXT_SECTION_SERVICE):
        return endpoint.getAnchor()
    return endpoint


def redline_endpoints(redline: Any) -> tuple[Any, Any]:
    """Return ``(start, end)`` of *redline* in document order.

    LibreOffice before 26.2 returned ``SwRangeRedline::GetPoint()/GetMark()`` for
    ``RedlineStart``/``RedlineEnd`` (fixed by core ``0dba73f89935``), so the pair
    can be reversed. Swap when ``start`` sorts after ``end`` on LO < 26.2.
    """
    start = redline.getPropertyValue("RedlineStart")
    end = redline.getPropertyValue("RedlineEnd")
    if start is not None and end is not None and lo_version_below(26, 2):
        def _is_reversed() -> bool:
            a = _redline_comparable(start)
            b = _redline_comparable(end)
            return a.getText().compareRegionStarts(a, b) == -1

        if uno_read(_is_reversed, False):
            return end, start
    return start, end


def redline_bounds(redline: Any) -> tuple[Any, Any, Any]:
    """Return ``(text, start, end)`` of a tracked change; a start at a table is the table's anchor."""
    start, end = redline_endpoints(redline)
    # SwXRedline::getPropertyValue (sw/source/core/unocore/unoredline.cxx, SwNodeType::Table case)
    # returns SwXTextTable for RedlineStart when a deletion starts at a table, which has no getText().
    if is_text_table(start):
        start = start.getAnchor()
    return end.getText(), start, end


def _range_within_text_bounds(text: Any, rng: Any) -> bool:
    """True when *rng* lies within *text*'s own bounds (cells, sections, or table anchors).

    Handles ranges whose ``getText()`` differs from *text* (such as a table cell inside the
    body, which ``SwXText::CheckForOwnMember`` in ``sw/source/core/unocore/unotext.cxx``
    treats as part of the body) or returns None at runtime on tested LibreOffice versions
    (observed for ``SwXTextTable.getAnchor()``). Checks that *rng* sits between *text*'s
    first element (a leading table's anchor, because ``text.getStart()`` skips leading
    tables via ``SwNodes::GoStartOfSection``) and ``text.getEnd()``. ``compareRegionEnds``
    enforces ``CheckForOwnMember`` on LO 25.2.7+, and the two-sided node bound rejects
    headers, footers, frames, and footnotes on 25.2.0-25.2.6.
    """
    def _check() -> bool:
        first = next(iter_elements(text.createEnumeration()), None)
        start = first.getAnchor() if first is not None and is_text_table(first) else text.getStart()
        return (
            text.compareRegionStarts(start, rng) >= 0
            and text.compareRegionEnds(rng, text.getEnd()) >= 0
        )

    return uno_read(_check, False, object_type="TextRange")


def same_text(text: Any, first: Any, *rest: Any) -> bool:
    """True when *first* (and any *rest* ranges) belong to *text* (including its cells/sections).

    ``SwXText::compareRegionStarts`` compares two ``SwXTextRange``s by node order even
    across texts, on every version (fast path, ``sw/source/core/unocore/unotext.cxx:957-960``).
    On 25.2.0-25.2.6 (tdf#168008), ``ComparePositions`` skipped ``CheckForOwnMember`` in
    release builds, so both ``compareRegionStarts`` and ``compareRegionEnds`` compared
    any ranges across texts instead of throwing ``IllegalArgumentException``. From 25.2.7
    on, ``compareRegionEnds`` throws across texts. Callers therefore check ``same_text``
    first instead of relying on the throw.
    Check ``XText`` identity first, falling back to ``_range_within_text_bounds`` on a
    mismatch or None so table cells, sections, and table anchors inside *text* match
    ``SwXText::CheckForOwnMember`` while headers, footers, frames, and footnotes count as
    incomparable. Disposal raises ``DocumentDisposedError``.
    """
    if text is None:
        return False
    for rng in (first, *rest):
        if rng is None:
            return False
        try:
            other = rng.getText()
        except Exception as exc:
            reraise_if_disposed(exc, object_type="TextRange")
            return False
        if other is not None and uno_same(text, other):
            continue
        if not _range_within_text_bounds(text, rng):
            return False
    return True


def bounds_cover(bounds: tuple[Any, Any, Any], text_range: Any, *, strict: bool = False) -> bool:
    """True when the tracked change spans all of *text_range* (strictly past both ends when *strict*).

    False when the two cannot be compared (another text object). Disposal raises
    ``DocumentDisposedError``.
    """
    text, start, end = bounds
    if not same_text(text, text_range):
        return False
    min_cmp = 1 if strict else 0
    # compareRegionStarts(a, b): 1 when a starts before b, 0 when equal
    # (SwXText::ComparePositions, sw/source/core/unocore/unotext.cxx).
    return uno_read(
        lambda: text.compareRegionStarts(start, text_range) >= min_cmp
        and text.compareRegionEnds(text_range, end) >= min_cmp,
        False,
        object_type="TextRange",
    )


def iter_elements(enum: Any) -> Generator[Any, None, None]:
    """Safely iterate a UNO XEnumeration."""
    if enum is None:
        return
    while enum_has_more(enum):
        yield enum.nextElement()


def cell_paragraphs(cell: Any) -> list[Any]:
    """Return top-level Paragraph elements inside *cell* in order, skipping nested tables."""
    return [el for el in iter_elements(cell.createEnumeration()) if supports_service(el, PARAGRAPH_SERVICE)]


def iter_elements_limited(enum: Any, limit: int) -> Generator[Any, None, None]:
    """Yield at most *limit* elements without consuming the next when capped.

    A ``for`` loop over ``iter_elements`` that breaks on a count cap still
    pulls one past the cap before the body runs, so ``hasMoreElements()`` looks
    exhausted when ``record_walk_cap`` checks it. Use this for capped walks.
    """
    if enum is None or limit <= 0:
        return
    seen = 0
    while enum_has_more(enum):
        if seen >= limit:
            break
        seen += 1
        yield enum.nextElement()


def open_enumeration(owner: Any) -> Any:
    """Return *owner*'s enumeration, ``None`` when it has none, or ``FAILED``.

    A text table has none (``SwXTextTable`` is not an ``XEnumerationAccess``,
    ``sw/inc/unotbl.hxx``), so a walk does not descend into its cells. A
    ``createEnumeration`` that exists and throws (``SwXTextRange::createEnumeration``
    on a table range, ``sw/source/core/unocore/unoobj2.cxx``) is a walk the caller
    could not finish. Disposal still raises through ``uno_read``.
    """
    create = getattr(owner, "createEnumeration", None)
    if not callable(create):
        return None
    return uno_read(create, FAILED)


def iter_held_redlines(redlines: Any, count: int | None = None) -> Iterator[Any]:
    """Yield every redline of *redlines* (``doc.getRedlines()``), keeping each yielded proxy
    referenced until the caller's scan ends.

    Over the test pipe each release of a remote ``SwXRedline`` runs on its own bridge thread, and
    its destructor (``SvtListener::~SvtListener`` / ``EndListeningAll``,
    ``svl/source/notify/listener.cxx``) unregisters without the SolarMutex while the next fetch
    broadcasts ``FindRedlineHint`` on the same notifier (``SwXRedlines::GetObject``,
    ``sw/source/core/unocore/unoredlines.cxx``), which can corrupt soffice's heap;
    ``tests/writer/doc_builders.list_redlines`` holds them for the same reason (unlike
    ``list_redlines``, this helper fetches through ``nextElement``, which takes no SolarMutex).
    """
    held: list[Any] = []
    limit = int(redlines.getCount()) if count is None else count
    for rl in iter_elements_limited(redlines.createEnumeration(), limit):
        held.append(rl)
        yield rl


def held_redlines(redlines: Any, count: int | None = None) -> list[Any]:
    """Every redline of *redlines* (``doc.getRedlines()``), fetched once and kept referenced
    until the caller's scan ends (see ``iter_held_redlines``).

    Pass the ``getCount()`` you will compare against in *count*, so a short read is detectable.
    """
    return list(iter_held_redlines(redlines, count))


def walk_cap_warning(kind: str, seen: int, limit: int) -> str:
    """Agent-facing note when a text walk stopped at a hard cap.

    The walk still returns what it collected; anything after the cap was not read, so
    formatting (or a header scan) may be incomplete. DO: treat the result as partial and
    re-read a smaller range rather than assuming the rest is unformatted.
    """
    return (
        "Walk stopped after %d %s (cap %d). Later content was not read, so formatting "
        "may be incomplete. Read a smaller range (or split the target) rather than "
        "treating this result as the whole picture." % (seen, kind, limit)
    )


def record_walk_cap(enum: Any, seen: int, limit: int, kind: str, dest: list[str] | None = None) -> bool:
    """Log (and optionally collect) a walk-cap warning. Returns True when the cap was hit."""
    if seen < limit or enum is None or not enum_has_more(enum):
        return False
    msg = walk_cap_warning(kind, seen, limit)
    log.warning("%s", msg)
    if dest is not None:
        dest.append(msg)
    return True


def normalize_linebreaks(text: str | None) -> str:
    """Ensure all linebreaks use \\n (LF).

    Some UNO APIs (especially on Windows) or clipboard paths can return \\r\\n
    or \\r. This ensures consistent offsets and string length for the LLM.
    """
    if text is None:
        return ""
    # Normalize \r\n -> \n
    text = text.replace("\r\n", "\n")
    # Normalize \n\r (rare but possible) -> \n
    text = text.replace("\n\r", "\n")
    # Normalize remaining \r -> \n
    text = text.replace("\r", "\n")
    return text


# goRight(nCount, bExpand) takes short; max 32767 per call
_GO_RIGHT_CHUNK = 8192


def go_right(cursor: Any, n: int, expand: bool) -> bool:
    """Move (expand=False) or extend (expand=True) the cursor right by *n* chars, in chunks of
    _GO_RIGHT_CHUNK (UNO caps the count at a C++ short). Returns True only if the FULL *n* was
    consumed; False if goRight stopped early (end of text / an unexpected stop), so the caller can
    refuse to edit at a wrong offset instead of silently landing short. Callers must stay inside
    one paragraph, because a move or chunk that ends in a table lands after it
    (``SwUnoCursor::IsSelOvr``, ``sw/source/core/unocore/unocrsr.cxx``)."""
    while n > 0:
        step = min(n, _GO_RIGHT_CHUNK)
        if not cursor.goRight(step, expand):
            return False
        n -= step
    return True


def go_left(cursor: Any, n: int, expand: bool) -> bool:
    """Move (expand=False) or extend (expand=True) *cursor* left by *n* code points in chunks of ``_GO_RIGHT_CHUNK``.

    ``SwXTextCursor::goLeft`` (``sw/source/core/unocore/unoobj.cxx``) calls
    ``SwContentNode::GoPrevious`` (``sw/source/core/docnode/node.cxx``) in
    ``SKIPCONTROLCHARACTER`` mode, which steps by Unicode code points (matching ``len(str)``).
    """
    while n > 0:
        step = min(n, _GO_RIGHT_CHUNK)
        if not cursor.goLeft(step, expand):
            return False
        n -= step
    return True


def enter_paragraph_after_break(cursor: Any) -> None:
    """Move *cursor* into the paragraph created by a preceding ``insertControlCharacter(PARAGRAPH_BREAK)``.

    ``SwXText::insertControlCharacter(PARAGRAPH_BREAK)`` (``sw/source/core/unocore/unotext.cxx``)
    splits the node, which can leave *cursor* either before the break or already at
    the start of the new paragraph. When it is already at the paragraph start, stay
    put so ``goRight(1)`` does not skip into the next paragraph (which would write
    notebook stdout onto a following heading or restyle a markdown-image paragraph as
    output) or past a leading character or as-char graphic; otherwise step right by
    one into the new paragraph.
    """
    try:
        text = cursor.getText()
        start = text.createTextCursorByRange(cursor)
        start.gotoStartOfParagraph(False)
        if int(text.compareRegionStarts(cursor.getStart(), start.getStart())) == 0:
            return
    except Exception:  # noqa: S110 - fall back to goRight when comparison is unavailable
        pass
    cursor.goRight(1, False)


class ElementAnchor:
    """Insert anchor kept as the insert paragraph's position among *text_obj*'s paragraphs and tables.

    It serves an insert point that no cursor one character to the left leads back to, as after a
    table that follows a contents list. An import adds elements at *index* and after, so the
    element at *index* is where the imported content starts.
    """

    def __init__(self, text_obj: Any, index: int) -> None:
        self._text_obj: Any = text_obj
        self.index: int = index

    def getStart(self) -> Any:
        """Start of the first paragraph at or after *index*; a cursor cannot start at a table."""
        return next(
            el
            for el in itertools.islice(iter_elements(self._text_obj.createEnumeration()), self.index, None)
            if supports_service(el, "com.sun.star.text.Paragraph")
        ).getStart()

    def isEndOfParagraph(self) -> bool:
        """False: the anchor adds no old paragraph before the imported content."""
        return False


def insert_start_anchor(text_obj: Any, cursor: Any) -> Any:
    """Anchor for the start of content about to be imported at *cursor*.

    Usually a cursor one character before the insert point; ``None`` when the insert paragraph is
    the text's first element. A cursor one step left and back does not reach the insert point when
    a table lies before the paragraph and the table follows a protected or hidden area (contents
    list, section) or starts the text (``SwUnoCursor::IsSelOvr``,
    ``sw/source/core/unocore/unocrsr.cxx``). Those give an ``ElementAnchor``.
    """
    point = cursor.getStart()
    anchor = text_obj.createTextCursorByRange(point)
    if anchor.goLeft(1, False):
        probe = text_obj.createTextCursorByRange(anchor.getStart())
        probe.goRight(1, False)
        # 1 or -1 means the step right landed before or after the insert point.
        if text_obj.compareRegionStarts(probe.getStart(), point) not in (1, -1):
            return anchor
    index = next(
        i
        for i, el in enumerate(iter_elements(text_obj.createEnumeration()))
        if supports_service(el, "com.sun.star.text.Paragraph") and text_obj.compareRegionStarts(el.getStart(), point) == 0
    )
    return ElementAnchor(text_obj, index) if index else None


def insert_start_from_anchor(text_obj: Any, anchor: Any, cursor: Any) -> Any:
    """Start of the imported content, from the anchor taken before the import."""
    try:
        if anchor is None:
            return text_obj.getStart()
        start = text_obj.createTextCursorByRange(anchor.getStart())
        if not isinstance(anchor, ElementAnchor):
            start.goRight(1, False)
        return start
    except Exception as exc:
        reraise_if_disposed(exc)
        return cursor


def imported_span(text_obj: Any, anchor: Any, end_cursor: Any) -> Any:
    """Return a text cursor covering the content imported between *anchor* and *end_cursor*.

    *anchor* is taken before the import via ``insert_start_anchor``. Enumerating the returned
    cursor yields only the imported slice of the first and last paragraphs, because
    ``SwXTextCursor::createEnumeration`` (``sw/source/core/unocore/unoobj.cxx``) uses
    ``CursorType::Selection`` / ``SelectionInTable`` and ``SwXParagraphEnumerationImpl`` /
    ``SwXParagraph::createEnumeration`` (``unoobj2.cxx``, ``unoparagraph.cxx``) clip boundary
    paragraphs to the cursor's selection.
    """
    span = text_obj.createTextCursorByRange(
        insert_start_from_anchor(text_obj, anchor, end_cursor).getStart()
    )
    span.gotoRange(end_cursor.getEnd(), True)
    return span


def selected_text_range(controller: Any) -> Any:
    """Find the non-empty text selection range from the current view.

    Skips shape selections and collapsed ranges when a non-collapsed range is present,
    falling back to the first text range (caret) or None. Do not read ``getByIndex(0)``
    directly because index 0 may be a Draw shape selection or a collapsed range.
    """
    if controller is None:
        return None
    try:
        sel = controller.getSelection()
    except Exception as exc:
        reraise_if_disposed(exc)
        raise
    if not sel or not hasattr(sel, "getCount"):
        return None
    try:
        count = int(sel.getCount())
    except Exception as exc:
        reraise_if_disposed(exc)
        raise
    if count <= 0:
        return None

    first_text_range = None
    for i in range(count):
        try:
            rng = sel.getByIndex(i)
        except Exception as exc:
            reraise_if_disposed(exc)
            continue
        if rng is None:
            continue
        if _is_draw_shape_text(rng):
            continue

        if first_text_range is None:
            first_text_range = rng

        if not hasattr(rng, "getStart") or not hasattr(rng, "getEnd"):
            continue

        start = uno_read(rng.getStart, None)
        end = uno_read(rng.getEnd, None)
        rng_text = uno_read(rng.getText, None)

        cmp_val = None
        if rng_text is not None and hasattr(rng_text, "compareRegionStarts") and start is not None and end is not None:
            cmp_val = uno_read(lambda: rng_text.compareRegionStarts(start, end), None)

        if type(cmp_val) is int:
            if cmp_val != 0:
                return rng
        else:
            s = uno_read(rng.getString, "")
            if s:
                return rng

    return first_text_range


def live_selection_range(controller: Any) -> Any | None:
    """Text range the view is on: selected_text_range(controller), else the view cursor, else None.

    Errors other than disposal yield None (uno_read); disposal raises DocumentDisposedError.
    """
    if controller is None:
        return None
    rng = uno_read(lambda: selected_text_range(controller), None)
    if rng is None:
        rng = uno_read(lambda: controller.getViewCursor(), None)
    return rng


def _caret_after_selected_object(controller: Any) -> Any | None:
    """Model cursor just after the one selected as-character object, else None.

    Only as-character objects have an unambiguous place in the text. Text inserted at a
    floating object's anchor can land before it, and while recording Reject can delete the object.
    Editing text inside a drawing shape (``ShellMode::DrawText``) also reports a one-element
    ``ShapeCollection`` (``SwXTextView::getSelection``, ``unotxvw.cxx``), so it reaches this
    path and inserts after the shape.
    """
    selection = controller.getSelection()
    if selection is None or selection.supportsService(_TEXT_RANGES_SERVICE):
        return None
    # Writer returns drawing shapes as a collection (SwXTextView::getSelection, unotxvw.cxx).
    if selection.supportsService("com.sun.star.drawing.ShapeCollection"):
        if selection.getCount() != 1:
            return None
        selection = selection.getByIndex(0)
    if selection.getPropertyValue("AnchorType").value != "AS_CHARACTER":
        return None
    # The anchor is collapsed before the object's character (SwXFrame::getSwAnchor,
    # unoframe.cxx; SwXShape::getAnchor, unodraw.cxx).
    anchor = selection.getAnchor()
    cursor = anchor.getText().createTextCursorByRange(anchor.getStart())
    return cursor if cursor.goRight(1, False) else None


def live_insert_range(controller: Any) -> tuple[Any | None, bool]:
    """(range to insert at, True when it is the caret after a selected as-character object)."""
    if controller is not None:
        # A cell-block selection has no AnchorType and Print Preview has no getSelection.
        caret = uno_read(lambda: _caret_after_selected_object(controller), None)
        if caret is not None:
            return caret, True
    return live_selection_range(controller), False


def selection_cursor_snapshot(doc: Any) -> Any | None:
    """Return a model cursor cloned from the live selection/caret, or None.

    Uses a model cursor (``SwXTextCursor``) rather than the live view cursor or a
    mark-backed ``SwXTextRange``: the view cursor moves when the user clicks
    elsewhere, and a mark-backed range is deleted when surrounding text is
    removed (``sw/source/core/doc/docbm.cxx`` ``isDeleteMark``) and stays before
    text inserted at its collapsed position (``sw/source/core/txtnode/ndtxt.cxx``
    ``SwTextNode::Update``). A model cursor keeps its place across caret moves,
    follows text inserted before it, collapses rather than throwing on
    surrounding deletion, and sits after text inserted at it. Frame/object
    selections raise inside ``getText()`` and yield None here.
    """
    if doc is None:
        return None
    controller = uno_read(lambda: doc.getCurrentController(), None)
    rng = live_selection_range(controller)
    return uno_read(lambda: clone_text_range(rng), None) if rng is not None else None


_TEXT_RANGES_SERVICE = "com.sun.star.text.TextRanges"
_TEXT_TABLE_CURSOR_SERVICE = "com.sun.star.text.TextTableCursor"


def _restorable_selection(selection: Any) -> Any:
    """Return what to hand back to controller.select so the selection comes back unchanged.

    Writer's ``SwXTextRanges`` container restores its own ``SwUnoCursor``
    (``sw/source/core/unocore/unocrsrhelper.cxx`` ``GetSelectableFromAny``), which
    stretches over text inserted at its end. Each item inside it is a mark-backed
    ``SwXTextRange``, and bookmarks never grow over text inserted at their end
    (``sw/source/core/txtnode/ndtxt.cxx`` ``SwTextNode::Update``). One non-collapsed
    text range is restored from that range; a caret, several ranges, or an object
    (frame, image, shape) is restored from the selection object itself so a caret
    still moves with text inserted at it.
    """
    if not selection.supportsService(_TEXT_RANGES_SERVICE) or selection.getCount() != 1:
        return selection
    rng = selection.getByIndex(0)
    if rng.getText().compareRegionStarts(rng.getStart(), rng.getEnd()) == 0:
        return selection
    return rng


class KeepViewSelection:
    """Put the view's selection back when the ``with`` body ends, whether or not it raised.

    Implemented as a class rather than ``@contextmanager`` because pyuno turns an
    exception re-raised from a generator context manager into a ``RuntimeException``
    (see ``plugin.doc.compound_undo.UndoStepOrRollback``). A ``None`` controller
    is a no-op.

    A cell selection is an ``SwXTextTableCursor``. ``SwXTextView::select`` reaches
    ``SwXTextTableCursor::GetDoc`` through ``GetSelectableFromAny``
    (``sw/source/core/unocore/unocrsrhelper.cxx``). ``GetDoc`` dereferences the table
    format that ``SwXTextTableCursor::Notify`` clears when the table is deleted
    (``sw/source/core/unocore/unotbl.cxx``), so re-selecting that cursor aborts
    LibreOffice. The class therefore asks the view cursor's table for its name
    (``SwXTextTable::getName`` throws once the format is gone) and leaves the
    selection where LibreOffice put it when the table is gone.
    """

    def __init__(self, controller: Any) -> None:
        self._controller: Any = controller
        self._saved: Any = None
        self._table: Any = None

    def __enter__(self) -> KeepViewSelection:
        controller = self._controller
        if controller is not None:
            selection = uno_read(lambda: controller.getSelection(), None)
            if selection is not None:
                self._saved = uno_read(lambda: _restorable_selection(selection), selection)
                if supports_service(self._saved, _TEXT_TABLE_CURSOR_SERVICE):
                    self._table = controller.getViewCursor().getPropertyValue("TextTable")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: Any,
    ) -> None:
        if self._saved is None:
            return
        if self._table is not None and uno_read(lambda: self._table.getName(), None) is None:
            return
        try:
            self._controller.select(self._saved)
        except Exception as restore_exc:
            if is_disposal(restore_exc):
                raise
            log.exception("could not restore the view selection")


def starts_at_or_after(text: Any, left: Any, right: Any) -> bool:
    """True when *left* starts at or after *right* in *text* (compareRegionStarts != 1).

    compareRegionStarts returns 1 when the first range starts before the second, 0 when they
    start at the same point, and -1 when after. When comparison fails, returns False.
    A disposed document raises DocumentDisposedError through uno_read.
    """
    if text is None:
        return False
    return uno_read(lambda: text.compareRegionStarts(left, right) != 1, False)


def get_writer_selection_positions(model: Any, selection: Any | None = None) -> tuple[Any, Any, Any] | None:
    """Return (text, sel_start_pos, sel_end_pos) or None when selection unavailable."""
    if model is None:
        return None
    try:
        if selection is not None:
            rng = selection
        else:
            controller = uno_call(model.getCurrentController, "Get current controller")
            rng = live_selection_range(controller)
        if not rng or not hasattr(rng, "getStart") or not hasattr(rng, "getEnd"):
            return None
        text = uno_call(rng.getText, "Get range text")
        return text, uno_call(rng.getStart, "Get range start"), uno_call(rng.getEnd, "Get range end")
    except UnoObjectError:
        return None


class _HeadingTreeRequired(TypedDict):
    level: int
    text: str
    para_index: int
    children: list["HeadingTreeNode"]
    body_paragraphs: int


class HeadingTreeNode(_HeadingTreeRequired, total=False):
    """Shape of nodes returned by :func:`build_heading_tree` (recursive heading tree).

    Optional ``chapter_number`` (Tools → Chapter Numbering paint label) is set
    only when present — omit the key when numbering is off. See
    :func:`chapter_number_from_para`.
    """

    chapter_number: str


def chapter_number_from_para(para: Any) -> str | None:
    """Read-only chapter / outline label, or ``None`` when numbering is off.

    Authoritative paint label is paragraph ``ListLabelString`` (discussion
    #876 / LO 25.2.3). ``NumberingStyleName`` can be ``\"Outline\"`` even
    when Chapter Numbering is off — do not use it as an on/off signal.
    ``OutlineLevel`` / ``getString()`` never include the label.

    Normalize on emit: strip a trailing ``.`` so Suffix=``\"\"`` and
    Suffix=``\".\"`` both become locator ``chapter_number:3.1``.
    """
    try:
        raw = str(para.getPropertyValue("ListLabelString") or "").rstrip(".")
    except Exception:
        return None
    return raw or None


def apply_chapter_number(node: HeadingTreeNode, para: Any) -> None:
    """Set optional ``chapter_number`` on a heading node; omit the key when off."""
    label = chapter_number_from_para(para)
    if label:
        node["chapter_number"] = label


PROPERTY_READONLY = 16  # com.sun.star.beans.PropertyAttribute.READONLY (udkapi/com/sun/star/beans/PropertyAttribute.idl)

# Deliberately narrower than setAllPropertiesToDefault: numbering, borders, and
# language are not the caller's to lose.
CLEARABLE_PARA_PROPERTIES = (
    "ParaTopMargin", "ParaBottomMargin", "ParaLeftMargin", "ParaRightMargin",
    "ParaFirstLineIndent", "ParaAdjust", "ParaBackColor", "ParaKeepTogether", "ParaSplit",
)

# Direct background of a paragraph; these names exist on SwXParagraph, not on a text cursor.
# Never add FillBitmapMode: makeRedline crashes on its out-of-pool OWN_ATTR_FILLBMP_MODE id,
# and FillBitmapStretch/FillBitmapTile already carry the mode (sw/source/core/unocore/unoparagraph.cxx:389-398).
# FillBitmapSizeX/Y do not read back what was set (metric item conversion), so they are left out.
PARA_FILL_PROPERTIES = (
    "FillStyle", "FillColor", "FillComplexColor", "FillBackground", "FillTransparence", "FillTransparenceGradient",
    "FillGradient", "FillGradientStepCount", "FillHatch",
    "FillBitmap", "FillBitmapLogicalSize", "FillBitmapOffsetX", "FillBitmapOffsetY",
    "FillBitmapPositionOffsetX", "FillBitmapPositionOffsetY", "FillBitmapRectanglePoint", "FillBitmapStretch", "FillBitmapTile",
)

_LANGUAGE_PROPERTIES = ("CharLocale", "CharLocaleAsian", "CharLocaleComplex")


def reset_properties_to_default(cursor: Any, names: Iterable[str]) -> list[str]:
    """Drop *names* as direct attributes on *cursor* so they fall back to the paragraph style."""
    names = tuple(names)
    if not names:
        return []
    try:
        cursor.setPropertiesToDefault(names)
        return list(names)
    except Exception as exc:
        reraise_if_disposed(exc)
        # no XMultiPropertyStates on this range — fall back to one at a time
    cleared = []
    for name in names:
        try:
            cursor.setPropertyToDefault(name)
            cleared.append(name)
        except Exception as exc:
            reraise_if_disposed(exc)
    return cleared


def set_paragraph_background(para: Any, color: int) -> None:
    """Set the direct background of paragraph *para* (``SwXParagraph``); -1 means no fill."""
    # Setting ParaBackColor on a cursor or paragraph writes only RES_BACKGROUND without
    # converting to fill attributes (only SwXStyle::SetPropertyValue in
    # sw/source/core/unocore/unostyle.cxx converts it), so it is lost on save and a style
    # fill wins over it. Fill properties exist only on SwXParagraph (FILL_PROPERTIES_SW in
    # sw/source/core/unocore/unomap1.cxx GetParagraphPropertyMap), and ParaBackColor reads
    # derive from them via getSvxBrushItemFromSourceSet
    # (svx/source/unodraw/unobrushitemhelper.cxx), returning COL_AUTO (-1) when FillStyle
    # is missing or NONE.
    if color == -1:
        para.setPropertyValue("FillStyle", uno.Enum("com.sun.star.drawing.FillStyle", "NONE"))
    else:
        para.setPropertyValue("FillColor", color)
        para.setPropertyValue("FillStyle", uno.Enum("com.sun.star.drawing.FillStyle", "SOLID"))


# An indent measured in characters, as East Asian Word files have, reads as None under its plain name,
# which cannot be written back. The unit name carries the number with its unit.
UNIT_PARA_PROPERTIES = {
    "ParaLeftMargin": "ParaLeftMarginUnit",
    "ParaRightMargin": "ParaRightMarginUnit",
    "ParaFirstLineIndent": "ParaFirstLineIndentUnit",
}

_TYPED_SEQUENCE_PROPS = {
    "ParaTabStops": "[]com.sun.star.style.TabStop",
    "ParaStyleConditions": "[]com.sun.star.beans.NamedValue",
    "CharInteropGrabBag": "[]com.sun.star.beans.PropertyValue",
    "ParaInteropGrabBag": "[]com.sun.star.beans.PropertyValue",
    "ListAutoFormat": "[]com.sun.star.beans.NamedValue",
}


def set_para_props(target: Any, props: Mapping[str, Any]) -> None:
    """Write *props* onto *target* in one ``setPropertyValues`` call.

    On a paragraph or cursor the call is one ``SwUnoCursorHelper::SetPropertyValues`` (``unoobj.cxx``) that
    applies the values in mapping order to one item set. So ``PageDescName`` before
    ``PageNumberOffset`` behaves like two writes in that order. A rejected value raises
    and none of the batch is set. A style target goes through ``SwXStyle::SetPropertyValues_Impl``
    (``unostyle.cxx``) instead: a style not yet inserted accepts any value, and a bad one raises
    later, from ``insertByName``.

    Sequence-typed properties in ``_TYPED_SEQUENCE_PROPS`` (``ParaTabStops`` as ``[]TabStop``
    for ``SvxTabStopItem::PutValue`` in ``editeng/source/items/paraitem.cxx``,
    ``CharInteropGrabBag`` / ``ParaInteropGrabBag`` as ``[]PropertyValue``, and
    ``ParaStyleConditions`` / ``ListAutoFormat`` as ``[]NamedValue``) are wrapped with
    ``uno_any`` because Writer rejects an untyped ``[]any``. ``uno.invoke`` keeps the
    nested ``uno.Any`` typed before LibreOffice 26.8.
    """
    if not props:
        return
    values = tuple(
        uno_any(_TYPED_SEQUENCE_PROPS[n], v) if n in _TYPED_SEQUENCE_PROPS else v
        for n, v in props.items()
    )
    uno.invoke(target, "setPropertyValues", cast("Any", (tuple(props), values)))


def direct_para_values(para: Any, names: Sequence[str]) -> dict[str, Any]:
    """Direct values of *names* on *para*; a solid fill is stored once under ``ParaBackColor``.

    Every name must exist on *para*: ``getPropertyStates`` rejects the whole batch otherwise.
    """
    names = tuple(names)
    direct = tuple(n for n, st in zip(names, para.getPropertyStates(names)) if st.value == "DIRECT_VALUE")
    kept = dict(zip(direct, para.getPropertyValues(direct))) if direct else {}
    # A direct solid fill lives in XATTR_FILL* (see set_paragraph_background) and is stored once
    # under ParaBackColor; a style-inherited fill is not captured.
    if "ParaBackColor" in kept and para.getPropertyValue("FillStyle").value == "SOLID":
        kept["ParaBackColor"] = para.getPropertyValue("FillColor")
    for name, unit_name in UNIT_PARA_PROPERTIES.items():
        if name in kept and kept[name] is None:
            del kept[name]
            kept[unit_name] = para.getPropertyValue(unit_name)
    return kept


def paragraph_at(text_obj: Any, pos: Any) -> Any | None:
    """Return the paragraph element containing ``pos.getStart()``, or ``None`` if unavailable."""
    para_cur = text_obj.createTextCursorByRange(pos.getStart())
    para_cur.gotoEndOfParagraph(True)
    return next(iter_elements(para_cur.createEnumeration()), None)


def writable_char_names(rng: Any) -> list[str] | None:
    """Return writable Char* property names on *rng*, or None when property info is missing."""
    info = rng.getPropertySetInfo()
    if info is None:
        return None
    return [
        p.Name for p in info.getProperties()
        if p.Name.startswith("Char") and not (getattr(p, "Attributes", 0) & PROPERTY_READONLY)
    ]


def char_value_compares_by_identity(name: str, value: Any) -> bool:
    """True when *value*, read from Char* property *name*, is a UNO object that pyuno compares by identity.

    pyuno treats two interface values as equal only when they wrap the same object
    (``PyUNO_cmp``, ``pyuno/source/module/pyuno.cxx``), and every ``*ComplexColor`` read builds a
    new ``XComplexColor`` (``model::color::createXComplexColor``,
    ``docmodel/source/uno/UnoComplexColor.cxx``), so two reads of one colour never compare equal.
    These are the only interface-typed ``Char*`` properties
    (``sw/source/core/unocore/unomapproperties.hxx``). ``Char*BorderComplexColor`` reads as
    ``None`` when no border line is set (``SvxBoxItem::QueryValue``,
    ``editeng/source/items/frmitems.cxx``), and ``None`` compares normally.
    """
    return name.endswith("ComplexColor") and value is not None


def language_at_start(rng: Any) -> dict[str, Any]:
    """Language properties of the first character of *rng*."""
    at_start = rng.getText().createTextCursorByRange(rng.getStart())
    return {name: at_start.getPropertyValue(name) for name in _LANGUAGE_PROPERTIES}


def uniform_language(rng: Any) -> dict[str, Any]:
    """Language properties over all of *rng*; a mixed-language range reads as None."""
    span = clone_text_range(rng)
    return {name: span.getPropertyValue(name) for name in _LANGUAGE_PROPERTIES}


_FONT_PROPERTIES = (
    "CharFontName", "CharFontNameAsian", "CharFontNameComplex",
    "CharHeight", "CharHeightAsian", "CharHeightComplex",
)


def uniform_font(rng: Any) -> dict[str, Any]:
    """Font family and size properties that have one value over all of *rng*; a mixed range reads as None."""
    values = {name: rng.getPropertyValue(name) for name in _FONT_PROPERTIES}
    return {name: value for name, value in values.items() if value is not None}


def reset_direct_char_formatting(cursor: Any, keep: Mapping[str, Any] | None = None) -> None:
    """Drop direct Char* formatting and the character style on *cursor*, but keep its language.

    Resetting any one Char* name on an empty paragraph drops its whole character
    attribute set, language included, so the language is read first and put back
    (*keep* is for callers that want other values put back instead).
    """
    names = writable_char_names(cursor)
    if names is None:
        return
    if keep is None:
        keep = language_at_start(cursor)
    reset_properties_to_default(cursor, names)
    for name, value in keep.items():
        if cursor.getPropertyValue(name) != value:
            cursor.setPropertyValue(name, value)


def clear_direct_numbering(cursor: Any) -> None:
    """Drop direct paragraph numbering so *cursor* reverts to the style's list rules.

    ``setPropertyToDefault`` leaves numbering untouched. Setting ``NumberingRules=None``
    runs ``SwDoc::DelNumRules`` (``sw/source/core/doc/docnum.cxx``), which resets a direct
    list but puts an empty list over a style's list, so style numbering is left alone.
    The state is read on the paragraph because the cursor reports the same state for
    direct and style lists.
    """
    def clear() -> None:
        para = next(iter_elements(cursor.createEnumeration()))
        if para.getPropertyState("NumberingStyleName").value == "DIRECT_VALUE":
            cursor.setPropertyValue("NumberingRules", None)

    best_effort(clear, "clear direct NumberingRules failed")


def iter_heading_nodes(node: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Yield heading children in document order (not the synthetic root)."""
    for child in node.get("children", []):
        yield child
        yield from iter_heading_nodes(child)


def find_heading_by_chapter_number(tree: Mapping[str, Any], label: str) -> Mapping[str, Any] | None:
    """Exact match on the emitted ``chapter_number`` field (after normalize).

    Does **not** invent a label from sibling ordinals. ``heading:1.2`` remains
    the ordinal path; this looks up the paint label only.
    """
    want = str(label or "").rstrip(".")
    if not want:
        return None
    for child in iter_heading_nodes(tree):
        if child.get("chapter_number") == want:
            return child
    return None


def _portion_type(portion: Any) -> str | None:
    return uno_read(lambda: portion.getPropertyValue("TextPortionType"), None, object_type="TextPortion")


def _is_draw_shape_text(text_range: Any) -> bool:
    """True when text_range is a draw shape (or its XText) in Writer, Calc, Draw or Impress."""
    return supports_service(text_range, _DRAW_SHAPE_SERVICE)


def _range_is_paragraph(text_range: Any) -> bool:
    """True when *text_range* is a paragraph: children are portions, not paragraphs.

    ``createEnumeration()`` on a document or multi-para cursor yields paragraphs.
    On a paragraph ``XTextRange`` it yields text portions (bold runs, redlines).
    Redlines must not be split as paragraph boundaries—extra newlines would appear between runs.
    """
    if supports_service(text_range, PARAGRAPH_SERVICE):
        return True

    def first_is_portion() -> bool:
        enum = text_range.createEnumeration()
        for elem in iter_elements(enum):
            return _portion_type(elem) is not None
        return False

    return uno_read(first_is_portion, False, object_type="TextRange")


def anchors_paragraph_objects(para: Any) -> bool:
    """True when *para* anchors any ``AT_PARAGRAPH`` object (frame, picture, shape, or embedded object).

    ``SwXParagraph::createContentEnumeration`` (``sw/source/core/unocore/unoparagraph.cxx``)
    calls ``CollectFrameAtNode(..., false)`` (``sw/source/core/unocore/unoobj2.cxx``), which
    lists paragraph-anchored objects and omits character-anchored, inline, and page-anchored ones.
    """
    return enum_has_more(para.createContentEnumeration("com.sun.star.text.TextContent"))


_PARAGRAPH_BREAK = 0  # com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK (offapi/com/sun/star/text/ControlCharacter.idl)


def range_covers_whole_text(text_obj: Any, text_range: Any) -> bool:
    """True when *text_range* spans from the start of *text_obj*'s first paragraph to *text_obj*'s end."""
    if text_obj.compareRegionStarts(text_range.getEnd(), text_obj.getEnd()) != 0:
        return False
    first = next(iter_elements(text_obj.createEnumeration()), None)
    return (
        first is not None
        and supports_service(first, PARAGRAPH_SERVICE)
        and text_obj.compareRegionStarts(text_range.getStart(), first.getStart()) == 0
    )


def append_guard_paragraph(text_obj: Any) -> tuple[Any, Any]:
    """Append a trailing guard paragraph and return ``(clamped_whole_text, guard)``.

    Inserting at ``text_obj.getEnd()`` expands a whole-text range past the break, so the
    returned range covers the original text only. Callers that must keep shapes while
    Track Changes is recording insert this untracked.
    """
    text_obj.insertControlCharacter(text_obj.getEnd(), _PARAGRAPH_BREAK, False)
    guard = text_obj.createTextCursorByRange(text_obj.getEnd())
    end = text_obj.createTextCursorByRange(guard)
    end.goLeft(1, False)
    clamped = text_obj.createTextCursorByRange(text_obj.getStart())
    clamped.gotoRange(end, True)
    return clamped, guard


def guard_whole_text(text_obj: Any, text_range: Any) -> tuple[Any, Any | None]:
    """Add a trailing guard paragraph when *text_range* spans all of *text_obj* and holds an ``AT_PARAGRAPH`` object.

    Deleting from start to end of a section takes its ``AT_PARAGRAPH`` frames and shapes with it
    (``IsSelectFrameAnchoredAtPara``, ``sw/source/core/undo/undobj.cxx:1763,1770``). Inserting a
    trailing paragraph shifts ``IsAtEndOfSection2`` off the replaced text until
    ``drop_guard_paragraph`` removes the guard. Returns ``(text_range, None)`` when no guard is
    needed, or ``(clamped_range, guard)`` because inserting at ``text_obj.getEnd()`` expands
    *text_range* past the break. Call only when Track Changes is off. A whole text containing a
    ``TextSection`` still loses its ``AT_PARAGRAPH`` objects.
    """
    if not range_covers_whole_text(text_obj, text_range) or not any(
        supports_service(el, PARAGRAPH_SERVICE) and anchors_paragraph_objects(el)
        for el in iter_elements(text_obj.createEnumeration())
    ):
        return text_range, None
    return append_guard_paragraph(text_obj)


def drop_guard_paragraph(text_obj: Any, guard: Any) -> None:
    """Remove the empty last paragraph, holding *guard*, added by ``guard_whole_text`` or ``append_guard_paragraph``."""
    paras = list(iter_elements(text_obj.createEnumeration()))
    # A Writer text cannot end with a table, so leave the trailing paragraph when one precedes guard.
    if len(paras) >= 2 and supports_service(paras[-2], TEXT_TABLE_SERVICE):
        return
    # Nothing was imported (or the whole text was emptied): deleting the break directly would cover
    # the whole text and take every anchored shape. When the guard paragraph itself carries no
    # anchored object, SwXParagraph::dispose calls DelFullPara
    # (sw/source/core/unocore/unoparagraph.cxx:1184), removing only the guard node without joining
    # so the first paragraph keeps its anchored objects, page style, and direct properties. When an
    # AT_CHARACTER shape (such as a header watermark) landed on the guard paragraph when the break
    # was inserted, disposing the guard would delete it; open an empty break at the start, join the
    # guard onto the middle paragraph so all shapes meet there, and dispose the empty leading node.
    if len(paras) == 2 and all(paragraph_cursor(text_obj, para).isCollapsed() for para in paras):
        guard_has_obj = anchors_paragraph_objects(paras[1]) or any(
            kind == "Frame" for _portion, kind in iter_portions(paras[1].createEnumeration())
        )
        if not guard_has_obj:
            paras[1].dispose()
            return
        text_obj.insertControlCharacter(text_obj.getStart(), _PARAGRAPH_BREAK, False)
        guard.goLeft(1, True)
        guard.setString("")
        next(iter_elements(text_obj.createEnumeration())).dispose()
        return
    guard.goLeft(1, True)
    guard.setString("")


def _paragraph_has_frame_portion(para: Any) -> bool:
    """True when *para* holds an ``AT_CHARACTER`` or ``AS_CHARACTER`` Frame portion."""
    return any(kind == "Frame" for _portion, kind in iter_portions(para.createEnumeration()))


def _clear_range_keeping_char_frames(text_obj: Any, doomed: Any) -> None:
    """Delete *doomed* in steps that keep Frame-portion anchors.

    LibreOffice keeps a shape when the delete covers one character, one paragraph break, or a
    paragraph's text with no shape anchored inside it, and does not cover the whole text
    (``IsDestroyFrameAnchoredAtChar`` and ``IsSelectFrameAnchoredAtPara``,
    ``sw/source/core/undo/undobj.cxx``). Empty paragraphs that have no Frame portion, then
    delete the rest one character or break at a time. A fieldmark's start, separator and end
    characters are only deleted together (``sw::CalcBreaks``,
    ``sw/source/core/doc/DocumentContentOperationsManager.cxx``).
    """
    for el in list(iter_elements(enumerable_range(doomed).createEnumeration())):
        if supports_service(el, PARAGRAPH_SERVICE) and not _paragraph_has_frame_portion(el):
            paragraph_cursor(text_obj, el).setString("")
    # Start from the end of the trailing guard and step left. After the empty
    # paragraph before the guard is joined away, collapseToStart stays in the
    # preceding paragraph so the guard break is left in place.
    cursor = text_obj.createTextCursorByRange(text_obj.getEnd())
    cursor.goLeft(1, False)
    while cursor.goLeft(1, True):
        cursor.setString("")
        cursor.collapseToStart()
    rest = paragraph_cursor(text_obj, text_obj)
    if not rest.isCollapsed():
        rest.setString("")


def clear_range_keeping_para_objects(
    text_obj: Any, doomed: Any, *, keep_char_frames: bool = False
) -> None:
    """Delete *doomed* while keeping anchored objects in its paragraphs.

    *keep_char_frames* is for a whole-text clear that must keep ``AT_CHARACTER``
    Frame portions, as header and footer rewrites do. The trailing guard paragraph
    must already be in place.

    Deletes follow the document's Track Changes state. A multi-paragraph ``setString("")``
    satisfies ``IsSelectFrameAnchoredAtPara`` (``sw/source/core/undo/undobj.cxx:1760-1774``)
    for objects on any interior paragraph or fully covered edge paragraph. Emptying each
    paragraph's clipped text first and then deleting each paragraph break one step at a time
    makes ``IsNotBackspaceHeuristic`` false so ``sw_JoinText`` moves surviving ``AT_PARAGRAPH``
    objects onto the joined paragraph instead of deleting them. With *keep_char_frames*, a
    paragraph that holds a Frame portion is cleared one character at a time so
    ``AT_CHARACTER`` anchors stay (``IsDestroyFrameAnchoredAtChar``, ``undobj.cxx``).
    Callers whose *doomed* covers all of
    *text_obj* must add a guard paragraph first via ``guard_whole_text`` or
    ``append_guard_paragraph`` so the final break or lone-paragraph delete does not hit
    ``IsAtStartOfSection2 && IsAtEndOfSection2``. A whole text containing a ``TextSection`` still
    loses its ``AT_PARAGRAPH`` objects.
    """
    if keep_char_frames:
        _clear_range_keeping_char_frames(text_obj, doomed)
        return
    elems = list(iter_elements(enumerable_range(doomed).createEnumeration()))
    if len(elems) < 2 or not any(
        supports_service(el, PARAGRAPH_SERVICE) and anchors_paragraph_objects(el)
        for el in elems
    ):
        doomed.setString("")
        return
    paras: list[Any] = []
    for el in elems:
        if supports_service(el, TEXT_TABLE_SERVICE):
            text_obj.removeTextContent(el)
        elif supports_service(el, PARAGRAPH_SERVICE):
            paras.append(el)
    if len(paras) < 2:
        doomed.setString("")
        return
    join = text_obj.createTextCursorByRange(doomed.getStart())
    end_pos = doomed.getEnd()
    for idx in range(len(paras) - 1, -1, -1):
        span = text_obj.createTextCursorByRange(join if idx == 0 else paras[idx].getStart())
        span.gotoRange(end_pos if idx == len(paras) - 1 else paras[idx].getEnd(), True)
        if not span.isCollapsed():
            span.setString("")
    for _idx in range(len(paras) - 1):
        if join.goRight(1, True):
            join.setString("")


@dataclass
class DeletionState:
    """Tracked-deletion state across consecutive paragraphs of one ``XText``.

    Redline marker portions exist only in a redline's start and end paragraphs
    (``lcl_FillRedlineArray`` in ``sw/source/core/unocore/unoportenum.cxx``). Pass one
    instance across every paragraph of a text, in order, so paragraphs between the
    markers are skipped too. A table reached while ``in_delete`` is true is struck whole:
    its cells carry no markers. ``saw_delete`` records that a Delete marker was read, for
    callers that must tell struck text from text they cannot read. ``visible_portions``
    resets ``para_live``, ``para_opens``, and ``para_frame`` for each paragraph, and ``lead_live``
    says whether the paragraph where the open deletion starts has visible content before it.
    ``para_frame`` says that the paragraph holds a struck inline frame or image, which
    ``getString()`` does not show.
    """

    in_delete: bool = False
    saw_delete: bool = False
    para_live: bool = False
    para_opens: bool = False
    lead_live: bool = False
    para_frame: bool = False

    def apply_marker(self, portion: Any) -> None:
        """Update the state from one ``Redline`` portion."""
        try:
            if str(portion.getPropertyValue("RedlineType")) == "Delete":
                self.saw_delete = True
                # A hidden Delete (RedlineDisplayType 1, or under type 3 a Delete stacked on an Insert,
                # which ``SwRangeRedline::ShowOriginal`` hides with it) has its text moved out of the
                # paragraph and no end, so it shows only a start marker (``lcl_FillRedlineArray``,
                # ``unoportenum.cxx``); there is nothing to skip.
                if portion.getPropertyValue("IsCollapsed"):
                    return
                # A Delete that ends at offset 0 of this paragraph shows only its end marker (IsStart=False), so a toggle would hide the paragraph.
                self.in_delete = bool(portion.getPropertyValue("IsStart"))
                if self.in_delete:
                    self.para_opens = True
                    self.lead_live = self.para_live
        except Exception as exc:
            log.debug("visible portion RedlineType unreadable (%s)", type(exc).__name__)

    def begin_paragraph(self) -> tuple[bool, bool]:
        """Return ``(opened, merged)`` before walking the next paragraph of one ``XText``.

        *opened* is True when the paragraph starts inside an open Delete redline; *merged* is
        True when that open deletion also had live content before it (``lead_live``).
        LibreOffice's Accept All (``SwDoc::DeleteAndJoin`` / ``sw_GetJoinFlags``,
        ``sw/source/core/doc/docedt.cxx``) and flat-ODF export (``SwRangeRedline::Hide`` →
        ``MoveToSection`` → ``MoveAndJoin``, ``sw/source/core/doc/docredln.cxx``) join such a
        paragraph onto its live predecessor, matching ``xhtml_style_postprocess.expand_tracked_deletions``
        (``stack[para].live``). Call ``end_paragraph(merged)`` after walking the paragraph.
        """
        opened = self.in_delete
        return opened, opened and self.lead_live

    def end_paragraph(self, merged: bool) -> None:
        """Keep ``lead_live`` set when a merged continuation opens another deletion without live text.

        Because *merged* means this paragraph already joins onto a live predecessor, a second
        deletion opened before any live text in this paragraph still has live content before it
        and joins the following paragraph onto the same host.
        """
        if merged and self.in_delete:
            self.lead_live = True

    def strikes_paragraph(self, para: Any, opened: bool) -> bool:
        """True when a pending deletion leaves nothing visible of *para*, the paragraph just walked.

        *opened*: the paragraph started inside a deletion. A real empty paragraph right after a
        struck one only holds the end marker and is not struck; one merged into live text is
        (``lead_live``: Backspace on a blank line).
        """
        if self.para_live:
            return False
        if not (
            self.para_opens
            or (opened and (self.in_delete or self.lead_live or self.para_frame or bool(para.getString().strip())))
        ):
            return False
        if opened and self.in_delete:
            # Middle of a multi-paragraph deletion: any anchored content is inside the deletion too.
            return True
        # AT_PARAGRAPH objects are not portions, so a paragraph holding one is still live on the FODT side.
        has_anchored = uno_read(lambda: anchors_paragraph_objects(para), False)
        return not has_anchored


_NESTING_PORTIONS = ("ContentControl", "InContentMetadata")
METADATA_FIELD_SERVICE = "com.sun.star.text.textfield.MetadataField"


def nested_portions(portion: Any, kind: str | None) -> Any | None:
    """Child portion enumeration when *portion* is a container, else None.

    A MetadataField is a ``TextField`` portion with an empty string; its text is only in the
    field's own enumeration (``lcl_CreateMetaPortion`` in unoportenum.cxx, ``SwXMeta::createEnumeration``).
    """
    if kind in _NESTING_PORTIONS:
        return portion.getPropertyValue(kind).createEnumeration()
    if kind == "TextField":
        field = uno_read(lambda: portion.getPropertyValue("TextField"), None, object_type="TextPortion")
        if field is not None and supports_service(field, METADATA_FIELD_SERVICE):
            return field.createEnumeration()
    return None


def iter_portions(portion_enum: Any, *, include_metadata_fields: bool = False) -> Iterator[tuple[Any, str | None]]:
    """Yield ``(portion, type)`` flattening ``ContentControl``, ``InContentMetadata``, and ``MetadataField``.

    ``lcl_ExportHints`` and ``lcl_CreateMetaPortion`` (``sw/source/core/unocore/unoportenum.cxx``)
    put those container portions' inner runs and redline markers into a child enumeration
    instead of emitting them at top level, leaving the outer portion's
    ``getString()`` empty. ``SwXContentControl::CreateXContentControl``
    (``unocontentcontrol.cxx``) and ``SwXMeta::CreateXMeta`` (``unorefmk.cxx``) refresh that
    list for each enumeration, including nested controls, so one recursive call flattens
    arbitrary nesting. When *include_metadata_fields* is True, a ``MetadataField`` is also
    yielded before its inner portions. Yields ``(None, None)`` when ``nextElement()`` fails
    (after ``reraise_if_disposed``), and ``(portion, None)`` when a portion's type or child
    enumeration is unreadable.
    """
    if portion_enum is None:
        return
    while enum_has_more(portion_enum):
        try:
            portion = portion_enum.nextElement()
        except Exception as exc:
            reraise_if_disposed(exc)
            yield None, None
            continue
        kind = _portion_type(portion)
        try:
            inner = nested_portions(portion, kind)
        except Exception as exc:
            reraise_if_disposed(exc)
            yield portion, None
            continue
        if inner is None:
            yield portion, kind
        else:
            if include_metadata_fields and kind == "TextField":
                yield portion, kind
            yield from iter_portions(inner, include_metadata_fields=include_metadata_fields)


def visible_portions(
    para: Any,
    *,
    abort_on_portion_error: bool = False,
    limit: int | None = None,
    truncated_out: list[int] | None = None,
    state: DeletionState | None = None,
    deletions: TrackedDeletions | None = None,
) -> Iterator[tuple[Any, str]]:
    """Yield ``(portion, text)`` for visible text, skipping tracked deletions.

    Shared by ``get_string_without_tracked_deletions`` and range_copy paint so
    an offset taken from the helper string indexes these chunks without drift.

    Paint (``range_copy.paint_direct_formatting``) passes
    ``abort_on_portion_error=True``: a failed ``nextElement`` / portion type
    would desync character offsets, so the walk stops. The helper continues
    past a bad portion so later runs can still contribute text.

    When *limit* stops the walk with more portions waiting, *truncated_out*
    (if given) receives the seen count so the caller can warn.

    Pass a shared *state* across consecutive paragraphs of one ``XText`` so
    deletions spanning multiple paragraphs stay hidden. With *deletions*, a
    Frame inside a deletion whose object Accept All keeps is yielded too.
    """
    if state is None:
        state = DeletionState()
    state.para_live = state.para_opens = state.para_frame = False
    try:
        portion_enum = para.createEnumeration()
    except Exception:
        state.in_delete = False
        return
    seen = 0
    for portion, portion_type in iter_portions(portion_enum):
        if limit is not None and seen >= limit:
            # Cap hit with more portions waiting — caller can warn that paint is partial.
            # The end marker was not read, and an open state would hide the rest of the document.
            state.in_delete = False
            if truncated_out is not None:
                truncated_out.append(seen)
            return
        seen += 1
        if portion_type is None:
            if abort_on_portion_error:
                # The end marker was not read, and an open state would hide the rest of the document.
                state.in_delete = False
                return
            continue
        if portion_type == "Redline":
            state.apply_marker(portion)
            continue
        if state.in_delete:
            if portion_type == "Frame":
                if deletions is not None and deletions.keeps_frame(portion):
                    state.para_live = True
                    yield portion, ""
                else:
                    state.para_frame = True
            continue
        try:
            chunk = portion.getString()
        except Exception as exc:
            log.debug("visible portion getString failed (%s)", type(exc).__name__)
            continue
        # A Frame has no text and a field can show none, but HTML export needs
        # both in place; they add zero to offsets.
        if chunk or portion_type in ("Frame", "TextField"):
            if chunk.strip() or not chunk:
                state.para_live = True
            yield portion, chunk


def _paragraph_visible_text(para: Any, state: DeletionState | None = None) -> str:
    """Visible text of one paragraph via ``visible_portions``."""
    return "".join(chunk for _unused, chunk in visible_portions(para, state=state))


def _sorts_after(run: list[tuple[Any, Any, Any]], bounds: tuple[Any, Any, Any]) -> bool:
    """True when *bounds* starts and ends no earlier than the last deletion of *run*.

    False when they cannot be compared through the run's text.
    """
    text = run[0][0]
    last = run[-1]
    return uno_read(
        lambda: text.compareRegionStarts(last[1], bounds[1]) >= 0
        and text.compareRegionStarts(last[2], bounds[2]) >= 0,
        False,
        object_type="TextRange",
    )


class SplitSegment(NamedTuple):
    para: Any
    opened: bool     # starts inside a tracked deletion
    start: int       # inclusive visible offset in SplitParagraph.visible
    end: int         # exclusive visible offset in SplitParagraph.visible


class SplitParagraph(NamedTuple):
    text: Any                            # the XText that owns the paragraph(s)
    segments: tuple[SplitSegment, ...]   # participating paragraphs in document order
    visible: str                         # visible text; U+007F for each character of a field, footnote number or other non-Text portion
    cuts: list[int]                      # visible offsets where a pending deletion is hidden


class TrackedDeletions:
    """The pending Delete redlines of a Writer document, read once.

    Share one instance across the reads of one request. Build a new one after the
    document is edited, stored, or exported, because an export hides deletions while
    it runs and collapses these ranges (``SwXMLExport::exportDoc`` in ``xmlexp.cxx``,
    ``SwRangeRedline::MoveToSection`` in ``docredln.cxx``).

    ``_runs`` holds the deletions in document order (redline table order,
    ``SwXRedlineEnumeration::nextElement``, ``unoredlines.cxx``), split wherever two
    neighbours overlap out of order or cannot be compared. Each run is binary searched,
    because a search asks about thousands of hits. Positions are passed as
    ``SwXTextRange``, which LibreOffice compares without the per-call membership check
    (``SwXText::compareRegionStarts``, ``unotext.cxx``).
    """

    def __init__(self, doc: Any) -> None:
        self._runs: list[list[tuple[Any, Any, Any]]] = []
        # False until every redline has been read. hidden_widths refuses an incomplete scan,
        # because a skipped deletion's characters would be counted as visible text.
        self._complete: bool = False
        missed: Any = object()

        def read(fn: Any) -> Any:
            box: list[Any] = []

            def _run() -> bool:
                box.append(fn())
                return True

            if not uno_read(_run, False):
                return missed
            return box[0]

        redlines = uno_read(lambda: doc.getRedlines(), None)
        if redlines is None:
            return
        has_elements = read(lambda: redlines.hasElements())
        if has_elements is missed:
            return
        if not has_elements:
            self._complete = True
            return
        # Every redline stays referenced until the scan ends (see held_redlines).
        items = read(lambda: held_redlines(redlines))
        if items is missed:
            return
        complete = True
        for rl in items:
            kind = read(lambda: str(rl.getPropertyValue("RedlineType")))
            if kind is missed:
                complete = False
                continue
            if kind != "Delete":
                continue
            bounds = uno_read(lambda: redline_bounds(rl), None)
            if bounds is None or bounds[0] is None:
                complete = False
                continue
            if self._runs and _sorts_after(self._runs[-1], bounds):
                self._runs[-1].append(bounds)
            else:
                self._runs.append([bounds])
        self._complete = complete

    def __bool__(self) -> bool:
        return bool(self._runs)

    def _first_ending_after(self, point: Any) -> Iterator[tuple[Any, Any]]:
        """Yield ``(text, start)`` of the first deletion in each run that ends after *point*.

        Starts and ends are both non-decreasing within a run, so if any deletion of the
        run contains *point* or overlaps a range starting there, this one does.
        """
        for run in self._runs:
            text = run[0][0]
            lo, hi = 0, len(run)
            try:
                # Hand-written search: bisect's key= needs Python 3.10, newer than some bundled runtimes.
                while lo < hi:
                    mid = (lo + hi) // 2
                    if text.compareRegionStarts(point, run[mid][2]) == 1:
                        hi = mid
                    else:
                        lo = mid + 1
            except Exception as exc:
                reraise_if_disposed(exc, object_type="TextRange")
                # *point* is in a text this run cannot be compared with, or a bound no longer
                # exists because the document was edited (see the class docstring).
                continue
            if lo < len(run):
                yield text, run[lo][1]

    def _covering_start(self, position: Any) -> Any | None:
        """Start of the pending deletion that contains *position*, or None."""
        for text, start in self._first_ending_after(position):
            # Half-open [start, end): the end marker sits at end and has already been passed.
            if uno_read(lambda: text.compareRegionStarts(start, position) >= 0, False, object_type="TextRange"):
                return start
        return None

    def state_at(self, text_range: Any) -> DeletionState:
        """Return ``DeletionState`` at the start of *text_range* (XText, cursor, paragraph, or table)."""
        if not self._runs:
            return DeletionState()
        if is_text_table(text_range):
            point = uno_read(lambda: text_range.getAnchor(), None, object_type="TextTable")
        else:
            point = None
            # getStart() skips a leading table; seed from the first enumerated element if it is a table.
            enum = uno_read(lambda: text_range.createEnumeration(), None, object_type="TextRange")
            if enum is not None:
                for first in iter_elements(enum):
                    if is_text_table(first):
                        point = uno_read(lambda: first.getAnchor(), None, object_type="TextTable")
                    break
            if point is None:
                point = uno_read(lambda: text_range.getStart(), None, object_type="TextRange")
        if point is None:
            return DeletionState()
        # XText.getStart() is a cursor (SwXText::getStart, unotext.cxx); its own start is an SwXTextRange.
        position = uno_read(lambda: point.getStart(), None, object_type="TextRange")
        if position is None:
            return DeletionState()
        return DeletionState(in_delete=self._covering_start(position) is not None)

    def visible_text(self, text_range: Any, *, merge_deleted_breaks: bool = False) -> str:
        """Visible text of *text_range*: a whole ``XText`` or any range inside one.

        Cursors come from the range's own text because a search hit in a cell enumerates the
        whole table (``SwXTextDocument::findFirst``, unotxdoc.cxx). Ranges spanning a table edge
        (Ctrl+A in a leading table, or a body range with an end in a cell) cannot be spanned on
        their own ``XText`` and fall back to enumerating *text_range*. When raw text before the
        range start contains an astral code point (U+10000+), the range is read from its
        paragraph start and the lead dropped because ``lcl_CreatePortions`` (unoportenum.cxx)
        skips UTF-16 units as code points. Pass ``merge_deleted_breaks=True`` to join paragraphs
        across live-lead deleted breaks (matching ``get_content`` HTML and Accept All).
        """
        text = text_range.getText()
        if uno_same(text, text_range):
            return get_string_without_tracked_deletions(
                text, self.state_at(text), merge_deleted_breaks=merge_deleted_breaks
            )

        def _span_cursor() -> Any | None:
            start_cur = text.createTextCursorByRange(text_range.getStart())
            end_cur = text.createTextCursorByRange(text_range.getEnd())
            start_cur.gotoRange(end_cur, True)
            return start_cur

        span = uno_read(_span_cursor, None, object_type="TextRange")
        if span is None:
            return get_string_without_tracked_deletions(
                text_range, self.state_at(text_range), merge_deleted_breaks=merge_deleted_breaks
            )

        lead = text.createTextCursorByRange(span.getStart())
        lead.gotoStartOfParagraph(False)
        lead.gotoRange(span.getStart(), True)
        # Only use the lead-drop walk when raw lead text has an astral code point (U+10000+);
        # otherwise read span directly so selections starting inside Input/Metadata fields work.
        if any(ord(ch) > 0xFFFF for ch in lead.getString()):
            wide = text.createTextCursorByRange(lead.getStart())
            wide.gotoRange(span.getEnd(), True)
            skip = len(get_string_without_tracked_deletions(lead, self.state_at(lead)))
            return get_string_without_tracked_deletions(
                wide, self.state_at(wide), merge_deleted_breaks=merge_deleted_breaks
            )[skip:]
        return get_string_without_tracked_deletions(
            span, self.state_at(span), merge_deleted_breaks=merge_deleted_breaks
        )

    def overlaps(self, text_range: Any) -> bool:
        """True when a pending Delete redline strikes part of *text_range*."""
        if not self._runs:
            return False
        edges = uno_read(
            lambda: (text_range.getStart().getStart(), text_range.getEnd().getStart()),
            None,
            object_type="TextRange",
        )
        if edges is None:
            return False
        first, last = edges
        return any(
            uno_read(lambda: text.compareRegionStarts(start, last) == 1, False, object_type="TextRange")
            for text, start in self._first_ending_after(first)
        )

    def hidden_widths(self, body: Any) -> list[tuple[Any, int]] | None:
        """``(end, hidden)`` for every pending deletion in *body*, or None when one cannot be placed there.

        Deleted paragraph breaks stay empty slots in ``_body_blocks``, so *hidden* is the raw
        length minus one per break inside the deletion. The raw text includes the deleted
        characters because ``SwUnoCursorHelper::GetTextFromPam`` (``unoobj.cxx``) writes through
        the ASCII writer with no layout. A deletion in a cell, frame, or header, one whose
        span contains a table, or one whose start is not a text node, cannot be placed in the
        body lead: its raw text is not that empty slot. None also when the scan did not
        read every redline, because a skipped deletion's characters would be counted as
        visible text.
        """
        if not self._complete:
            return None
        widths: list[tuple[Any, int]] = []
        for run in self._runs:
            for text, start, end in run:
                if not uno_same(text, body):
                    return None
                # createXTextCursorByRangeImpl rejects a point that is not a text node
                # (SwXBodyText, unotext.cxx). A deletion that starts on a table is the table
                # anchor, an SwXTextRange on the table node (SwXTextRange::SwXTextRange,
                # unoobj2.cxx); a section start stays an SwXTextSection (unoredline.cxx).
                point = start
                cursor = uno_read(lambda: body.createTextCursorByRange(point), None)
                if cursor is None:
                    return None
                cursor.gotoRange(end, True)
                elems = list(iter_elements(cursor.createEnumeration()))
                if any(is_text_table(el) for el in elems):
                    return None
                raw = len(normalize_linebreaks(cursor.getString()))
                widths.append((end, raw - max(0, len(elems) - 1)))
        return widths

    def joining_start(self, text: Any, para_start: Any) -> Any | None:
        """Start of the pending deletion covering the point just before *para_start*, or None.

        The walk then enters this paragraph inside that deletion
        (``DeletionState.begin_paragraph``). ``state_at(para_start)`` alone misses a deletion
        that ends exactly at the paragraph start: the end marker has already been passed, so
        the point just before *para_start* is the one still inside it.
        """
        if not self._runs:
            return None
        back = text.createTextCursorByRange(para_start)
        if not back.goLeft(1, False):
            return None
        return self._covering_start(back.getStart())

    def text_of(self, text_range: Any) -> str:
        """Text of *text_range*: ``getString()`` unless a pending deletion strikes part of it,
        then ``visible_text``. Reading ``getString()`` directly avoids a portion walk in the common
        case where nothing is struck. Both branches are line-normalized because ``getString()``
        goes through the ASCII writer, which emits the system line end (CRLF on Windows;
        ``SwUnoCursorHelper::GetTextFromPam``)."""
        raw_or_visible = (
            self.visible_text(text_range) if self.overlaps(text_range) else text_range.getString()
        )
        return normalize_linebreaks(raw_or_visible)

    @functools.cached_property
    def _split_paragraphs(self) -> list[SplitParagraph]:
        """Each paragraph (or live-lead merged paragraph group) split by a pending deletion, in redline order.

        Uses ``DeletionState.begin_paragraph`` / ``end_paragraph`` so literal search joins
        paragraphs across a live-lead deleted break the same way ``get_content`` HTML and
        Accept All do, while leading wholly struck deletions stay separate.
        """
        # Coalesce overlapping/adjacent paragraph spans per redline run so chained deletions
        # across breaks or within a merged tail are walked once in document order.
        groups: list[tuple[Any, Any, Any]] = []
        for bounds_run in self._runs:
            for text, start, end in bounds_run:
                p_start = uno_read(lambda: paragraph_cursor(text, start), None, object_type="TextRange")
                p_end = uno_read(lambda: paragraph_cursor(text, end), None, object_type="TextRange")
                if p_start is None or p_end is None:
                    continue
                g_start, g_end = p_start.getStart(), p_end.getEnd()
                if (
                    groups
                    and uno_same(groups[-1][0], text)
                    and uno_read(lambda: starts_at_or_after(text, groups[-1][2], g_start), False)
                ):
                    if uno_read(lambda: text.compareRegionStarts(groups[-1][2], g_end) == 1, False):
                        groups[-1] = (text, groups[-1][1], g_end)
                else:
                    groups.append((text, g_start, g_end))

        found: list[SplitParagraph] = []
        for g_text, g_start, g_end in groups:
            def _make_span() -> Any:
                cur = g_text.createTextCursorByRange(g_start)
                cur.gotoRange(g_end, True)
                return cur

            span = uno_read(_make_span, None, object_type="TextRange")
            if span is None:
                continue
            enum = uno_read(lambda: span.createEnumeration(), None, object_type="TextRange")
            if enum is None:
                continue
            state = self.state_at(g_start)
            segments: list[SplitSegment] = []
            parts: list[str] = []
            cuts: list[int] = []
            run = 0

            def _flush() -> None:
                if segments and cuts:
                    found.append(SplitParagraph(g_text, tuple(segments), "".join(parts), list(cuts)))

            for el in iter_elements(enum):
                if is_text_table(el):
                    continue
                opened, merged = state.begin_paragraph()
                if not merged and segments:
                    _flush()
                    segments.clear()
                    parts.clear()
                    cuts.clear()
                    run = 0
                seg_start = run
                need_merge_cut = merged and run > 0
                for portion, chunk in visible_portions(el, state=state):
                    if state.saw_delete or need_merge_cut:
                        if run > 0 and (not cuts or cuts[-1] != run):
                            cuts.append(run)
                        state.saw_delete = False
                        need_merge_cut = False
                    chunk = normalize_linebreaks(chunk)
                    # LibreOffice search sees a field as U+007F (lcl_CleanStr, findtxt.cxx), so a needle must not match inside one.
                    parts.append(chunk if _portion_type(portion) == "Text" else "\x7f" * len(chunk))
                    run += len(chunk)
                state.end_paragraph(merged)
                if run > seg_start:
                    segments.append(SplitSegment(el, opened, seg_start, run))
            _flush()
        return found

    def crossing_matches(self, pattern: re.Pattern[str]) -> Iterator[Any]:
        """Ranges where *pattern* matches visible text on both sides of a pending deletion."""
        def _point_at(segments: tuple[SplitSegment, ...], offset: int, *, at_end: bool) -> Any:
            for seg in segments:
                if (offset <= seg.end) if at_end else (offset < seg.end):
                    return visible_point_in_paragraph(seg.para, offset - seg.start, opened=seg.opened, at_end=at_end)[0]
            last = segments[-1]
            return visible_point_in_paragraph(last.para, offset - last.start, opened=last.opened, at_end=at_end)[0]

        for text, segments, visible, cuts in self._split_paragraphs:
            for m in pattern.finditer(visible):
                if any(m.start() < cut < m.end() for cut in cuts):
                    start = _point_at(segments, m.start(), at_end=False)
                    end = _point_at(segments, m.end(), at_end=True)
                    cursor = text.createTextCursorByRange(start)
                    cursor.gotoRange(end, True)
                    yield cursor

    def keeps_frame(self, portion: Any) -> bool:
        """True when *portion* is a Frame whose anchored object Accept All keeps."""
        contents = uno_read(lambda: portion.createContentEnumeration("com.sun.star.text.TextContent"), None)
        return any(not self.removes_anchored(shape) for shape in iter_elements(contents))

    def removes_anchored(self, shape: Any) -> bool:
        """True when accepting one pending deletion also removes *shape*, judged by its anchor."""
        if not self._runs:
            return False
        anchor = shape.getAnchor()
        if anchor is None:
            return False
        kind = shape.getPropertyValue("AnchorType").value
        return any(
            uno_read(lambda: _deletion_removes_anchor(b, kind, anchor), False, object_type="TextRange")
            for run in self._runs
            for b in run
        )


def paragraph_cursor(text: Any, position: Any) -> Any:
    """Cursor over the whole paragraph that holds the start of *position*."""
    cursor = text.createTextCursorByRange(position.getStart())
    cursor.gotoStartOfParagraph(False)
    cursor.gotoEndOfParagraph(True)
    return cursor


def _deletion_removes_anchor(bounds: tuple[Any, Any, Any], kind: str, anchor: Any) -> bool:
    """Match Writer's Accept-All frame deletion for ``AS_CHARACTER``, ``AT_CHARACTER``, and ``AT_PARAGRAPH``.

    Follows ``IsDestroyFrameAnchoredAtChar``, ``IsSelectFrameAnchoredAtPara``, and
    ``IsNotBackspaceHeuristic`` (``sw/source/core/undo/undobj.cxx``).
    """
    text, start, end = bounds
    if not same_text(text, anchor):
        return False
    point = anchor.getStart()
    after_start = text.compareRegionStarts(start, point)
    before_end = text.compareRegionStarts(point, end)
    if kind == "AS_CHARACTER":  # a character inside [start, end)
        return after_start >= 0 and before_end == 1
    if kind == "AT_CHARACTER" and after_start == 1 and before_end == 1:
        return True
    para = paragraph_cursor(text, point)
    if not bounds_cover(bounds, para):
        return False
    # getStart() skips a leading table (SwNodes::GoStartOfSection), so only treat [start, end]
    # as the whole text when the first enumerated element is not a table.
    first = next(iter_elements(text.createEnumeration()), None)
    if (
        not (first is not None and supports_service(first, TEXT_TABLE_SERVICE))
        and text.compareRegionStarts(start, text.getStart()) == 0
        and text.compareRegionEnds(text.getEnd(), end) == 0
    ):
        return True
    if text.compareRegionStarts(start, para) == 0 and text.compareRegionEnds(para, end) == 0:
        # Deleting just this paragraph's text keeps the paragraph (whole-text case handled above).
        return False
    # Deleting only the break between two paragraphs keeps both anchors (IsNotBackspaceHeuristic).
    step = text.createTextCursorByRange(start.getStart())
    return not (step.goRight(1, False) and text.compareRegionStarts(step, end) == 0)


def iter_table_paragraphs(table: Any) -> Iterator[tuple[Any, DeletionState]]:
    """Yield ``(para, state)`` for every paragraph in *table*, including nested tables.

    Each cell starts with a fresh ``DeletionState()``. Consumers must walk each
    paragraph with its yielded *state* before advancing to the next item.
    """
    try:
        names = table.getCellNames() or ()
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("iter_table_paragraphs: getCellNames failed: %s", exc)
        return
    for name in names:
        try:
            cell = table.getCellByName(name)
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("iter_table_paragraphs: getCellByName failed: %s", exc)
            continue
        if cell is not None:
            yield from iter_xtext_paragraphs(cell, DeletionState())


def iter_xtext_paragraphs(text_obj: Any, state: DeletionState) -> Iterator[tuple[Any, DeletionState]]:
    """Yield ``(para, state)`` for every paragraph in *text_obj*, including tables.

    Lazy: the consumer must walk each paragraph with the yielded *state* before
    advancing to the next item so ``state.in_delete`` reflects that paragraph's
    markers. A table reached while ``state.in_delete`` is true is skipped;
    otherwise each cell gets a fresh ``DeletionState()``.
    """
    try:
        enum = text_obj.createEnumeration()
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("iter_xtext_paragraphs: createEnumeration failed: %s", exc)
        return
    for el in iter_elements(enum):
        if is_text_table(el):
            if not state.in_delete:
                yield from iter_table_paragraphs(el)
            continue
        yield el, state


def table_visible_text(
    table: Any,
    opened: bool,
    *,
    deletions: TrackedDeletions | None = None,
) -> str:
    """Visible text of *table* cells in document order, cells joined like paragraphs."""
    if opened:
        return ""
    names: Any = uno_read(lambda: table.getCellNames() or (), (), object_type="TextTable")
    cells: list[str] = []
    for name in names:
        cell = uno_read(lambda: table.getCellByName(name), None, object_type="TextTable")
        if cell is not None:
            cells.append(
                deletions.text_of(cell) if deletions else get_string_without_tracked_deletions(cell)
            )
    return "\n".join(cells)


def _visible_blocks(
    para_enum: Any,
    state: DeletionState,
    *,
    deletions: TrackedDeletions | None = None,
) -> Iterator[tuple[Any, str, bool, bool, bool]]:
    """Yield ``(paragraph, visible_text, opened, struck, merged)`` per element of a text
    enumeration; paragraph is None for a table. One shared ``DeletionState`` covers the walk
    because redline markers may be in an earlier paragraph. A mid-walk error ends the walk
    with what was read (never falling back to ``getString()``, which would return deleted
    text); disposal raises DocumentDisposedError."""
    try:
        for element in iter_elements(para_enum):
            opened, merged = state.begin_paragraph()
            if is_text_table(element):
                yield None, table_visible_text(element, opened, deletions=deletions), opened, False, merged
            else:
                text = _paragraph_visible_text(element, state)
                state.end_paragraph(merged)
                yield element, text, opened, state.strikes_paragraph(element, opened), merged
    except Exception as exc:
        reraise_if_disposed(exc, object_type="TextRange")
        log.debug("visible blocks: walk stopped early", exc_info=True)


@main_thread_only
def get_string_without_tracked_deletions(
    text_range: Any,
    state: DeletionState | None = None,
    *,
    merge_deleted_breaks: bool = False,
) -> str:
    """Return *text_range* text while skipping tracked deletions when possible.

    A draw shape returns ``getString()`` directly. A paragraph
    (``com.sun.star.text.Paragraph``, or first child has ``TextPortionType``)
    concatenates visible portions without a mid-``\\n``. A document or
    multi-paragraph range still joins paragraphs with ``\\n`` (keeping
    deleted paragraph breaks, so a wholly struck paragraph keeps its slot as
    an empty line and offsets count that slot) unless *merge_deleted_breaks* is
    True, in which case paragraphs joined across a live-lead deleted break
    concatenate without ``\\n``. Includes table-cell text, including nested
    tables, unless the table falls inside an open tracked deletion.
    """
    try:
        # Draw-shape text is editeng, which never reports a Redline portion
        # (editeng/source/uno/unotext.cxx, WID_PORTIONTYPE case), and getString()
        # joins paragraphs with \n like the walk. Every content/portion enumeration
        # proxy registers in the shape's shared mvTextRanges and unregisters from
        # its destructor without the SolarMutex
        # (svx/source/unodraw/unoshtxt.cxx:SvxTextEditSourceImpl::removeRange),
        # so a remote (URP) client that discards those proxies while the next call
        # adds one corrupts the heap and aborts soffice. Writer shapes with an
        # attached text box (TextBox property true) also take this path and return
        # getString(), reading the frame text without filtering redlines.
        if _is_draw_shape_text(text_range):
            return text_range.getString()
        if _range_is_paragraph(text_range):
            return _paragraph_visible_text(text_range, state)
        para_enum = text_range.createEnumeration()
    except Exception:
        return text_range.getString()

    if state is None:
        state = DeletionState()
    if not merge_deleted_breaks:
        return "\n".join(chunk for _para, chunk, _opened, _struck, _merged in _visible_blocks(para_enum, state))
    parts: list[str] = []
    for _para, chunk, _opened, _struck, merged in _visible_blocks(para_enum, state):
        if merged and parts:
            parts[-1] += chunk
        else:
            parts.append(chunk)
    return "\n".join(parts)


@main_thread_only
def visible_range_text(doc: Any, text_range: Any) -> str:
    """Return visible text of *text_range* (any range or whole ``XText`` of *doc*)."""
    return TrackedDeletions(doc).visible_text(text_range)


@main_thread_only
def paragraph_deletion_flags(model: Any, elements: list[Any]) -> list[bool]:
    """For each element of a text enumeration: does it start inside a tracked deletion?

    For readers that jump to one paragraph. The list is all False, without a portion
    walk, when the document has no redlines.
    """
    # A portion walk costs 1.0–1.7 s per 1000 paragraphs over the bridge; hasElements() is under 1 ms.
    if not uno_read(lambda: model.getRedlines().hasElements() is True, False):
        return [False] * len(elements)
    state = TrackedDeletions(model).state_at(elements[0]) if elements else DeletionState()
    flags: list[bool] = []
    for element in elements:
        flags.append(state.in_delete)
        if supports_service(element, PARAGRAPH_SERVICE):
            for _unused in visible_portions(element, state=state):
                pass
    return flags


def live_paragraph_text(para: Any, starts_deleted: bool) -> str | None:
    """Visible text of *para*, or None when a tracked deletion strikes all of it.

    Blank visible text alone does not mean struck; it is struck when it starts inside a
    deletion, or has raw text and a Delete marker. An unenumerable paragraph reads ``""``.
    """
    state = DeletionState(starts_deleted)
    text = normalize_linebreaks(get_string_without_tracked_deletions(para, state))
    if not text.strip() and (starts_deleted or (state.saw_delete and para.getString().strip())):
        return None
    return text


@main_thread_only
def get_document_path(model: Any) -> str | None:
    """Return the local filesystem path for the document, or None if not a file URL (e.g. untitled)."""
    try:
        url = model.getURL()
        if not url:
            return None
        # normalize_file_url turns file:/path into file:///path; anything that is still not file:// is not a local file.
        url = _url_utils.normalize_file_url(str(url))
        if not url.startswith("file://"):
            return None
        return str(uno.fileUrlToSystemPath(url))
    except Exception as e:
        log.debug("get_document_path exception: %s", type(e).__name__)
        return None


def get_document_directory(model: Any) -> str | None:
    """Return the parent directory of the active document path, or None."""
    path = get_document_path(model)
    if not path:
        return None
    parent = os.path.dirname(os.path.normpath(os.path.abspath(path)))
    return parent if os.path.isdir(parent) else None


@main_thread_only
def build_heading_tree(model: Any, elements: list[Any] | None = None) -> HeadingTreeNode:
    """Build a hierarchical heading tree, skipping tracked-deleted heading text."""
    try:
        if model is None:
            raise UnoObjectError("Document Model is null", code="UNO_NULL_OBJECT")
        root: HeadingTreeNode = {"level": 0, "text": "root", "para_index": -1, "children": [], "body_paragraphs": 0}
        stack: list[HeadingTreeNode] = [root]

        if elements is not None:
            walked = elements
        else:
            text = uno_call(model.getText, "Get document text")
            enum = uno_call(text.createEnumeration, "Create enumeration")
            walked = uno_call(lambda: list(iter_elements(enum)), "Enumerate document text")
        flags = paragraph_deletion_flags(model, walked)

        for para_index, element in enumerate(walked):
            if uno_call(lambda: element.supportsService(PARAGRAPH_SERVICE), "Check supportsService Paragraph"):
                outline_level = 0
                try:
                    outline_level = uno_call(lambda: element.getPropertyValue("OutlineLevel"), "Get OutlineLevel")
                except UnoObjectError as e:
                    log.debug("build_heading_tree could not get OutlineLevel: %s", e)

                if outline_level > 0:
                    text = live_paragraph_text(element, flags[para_index])
                    if text is None:
                        stack[-1]["body_paragraphs"] += 1
                        continue
                    while len(stack) > 1 and stack[-1]["level"] >= outline_level:
                        stack.pop()
                    node: HeadingTreeNode = {
                        "level": outline_level,
                        "text": text,
                        "para_index": para_index,
                        "children": [],
                        "body_paragraphs": 0,
                    }
                    # OutlineLevel > 0 only — list-item ListLabelString is not a chapter label.
                    # Paint label only; the key is omitted when ListLabelString is empty.
                    apply_chapter_number(node, element)
                    stack[-1]["children"].append(node)
                    stack.append(node)
                else:
                    stack[-1]["body_paragraphs"] += 1
            elif is_text_table(element):
                stack[-1]["body_paragraphs"] += 1
        return root
    except UnoObjectError:
        # UnoObjectError must propagate—callers must not read a failed walk as an empty outline.
        log.exception("build_heading_tree error")
        raise


@main_thread_only
def get_selection_text(model: Any) -> str | None:
    """Return the selected text or None if selection is empty/unavailable/fails.

    Handles Writer (tracked deletions hidden; None when the selection is not text), Calc, and Draw.
    """
    if model is None:
        return None
    try:
        controller = uno_call(model.getCurrentController, "Get current controller")
        if not controller:
            return None

        doc_type = _doc_type.get_document_type(model)

        if doc_type == _doc_type.DocumentType.WRITER:
            # No view-cursor fallback: for cell, frame and shape selections SwXTextViewCursor::getString is empty (sw/source/uibase/uno/unotxvw.cxx).
            rng = selected_text_range(controller)
            if rng is not None:
                return uno_call(lambda: visible_range_text(model, rng), "Get selection string")
        elif doc_type == _doc_type.DocumentType.CALC:
            selection = uno_call(controller.getSelection, "Get selection")
            if selection and hasattr(selection, "getString"):
                return uno_call(selection.getString, "Get selection string")
        elif doc_type in (_doc_type.DocumentType.DRAW, _doc_type.DocumentType.IMPRESS):
            selection = uno_call(controller.getSelection, "Get selection")
            if selection and hasattr(selection, "getCount"):
                count = uno_call(selection.getCount, "Get selection count")
                parts = []
                for i in range(count):
                    shape = uno_call(lambda: selection.getByIndex(i), "Get selection shape")
                    if shape and hasattr(shape, "getString"):
                        parts.append(uno_call(shape.getString, "Get shape string"))
                if parts:
                    return "\n".join(parts)
    except Exception as exc:
        # A closed document must not read as "nothing selected".
        reraise_if_disposed(exc)
        log.debug("get_selection_text failed (%s)", type(exc).__name__)
    return None


def _visible_lead(body: Any, para: Any, position: Any, opened: bool) -> int:
    """Measure visible characters from *para* start to *position*.

    Measured per paragraph rather than from the document start because a range from the
    document start to a paragraph after a table drops that paragraph and its break.
    Walks ``visible_portions`` and slices inside a spanning portion (such as an ``Input``
    field or ``Text`` run) so positions inside an ``Input`` field are not snapped to the
    field's end. *opened* carries whether the paragraph began inside a deletion whose
    start marker was in an earlier paragraph.
    """
    total = 0
    for portion, chunk in visible_portions(para, state=DeletionState(opened)):
        p_start = portion.getStart()
        if body.compareRegionStarts(p_start, position) <= 0:
            break
        norm = normalize_linebreaks(chunk)
        p_end = portion.getEnd()
        if body.compareRegionStarts(p_end, position) >= 0:
            total += len(norm)
            continue
        # *position* falls strictly inside this portion (Text run or Input field).
        # Measure [position, p_end] rather than [p_start, position]: SwASC_AttrIter::OutAttr
        # (sw/source/filter/ascii/ascatr.cxx:114-135) writes the field's full ExpandField
        # text whenever getString()'s range starts at the attribute start.
        sub = body.createTextCursorByRange(position)
        sub.gotoRange(p_end, True)
        total += max(0, len(norm) - len(normalize_linebreaks(sub.getString())))
        break
    return total


class VisibleBlock(NamedTuple):
    para: Any | None  # None for a table
    text: str         # visible text, LF
    opened: bool      # starts inside a tracked deletion
    start: int        # visible offset
    struck: bool      # wholly struck by a pending deletion

    @property
    def end(self) -> int:
        return self.start + len(self.text)


def _body_blocks(model: Any, body: Any) -> Iterator[VisibleBlock]:
    """Each body element with its visible offset: the one place offsets are counted. Walks
    body.createEnumeration(), not a cursor: gotoStart skips a leading table
    (SwXTextCursor::gotoStart) and a cursor enumeration drops an empty last paragraph after a
    table (SwXParagraphEnumerationImpl::IgnoreLastElement)."""
    deletions = TrackedDeletions(model)
    state = deletions.state_at(body)
    start = 0
    for para, chunk, opened, struck, _merged in _visible_blocks(
        uno_call(body.createEnumeration, "Enumerate body"),
        state,
        deletions=deletions,
    ):
        block = VisibleBlock(para, normalize_linebreaks(chunk), opened, start, struck)
        yield block
        start = block.end + 1


def body_lead_widths(model: Any, body: Any, deletions: TrackedDeletions) -> list[tuple[Any, int]] | None:
    """Hidden widths for a one-call body lead, or None when that lead would disagree with ``_body_blocks``.

    None when the body is empty or starts with a table (``SwXBodyText::CreateTextCursor``
    skips a leading table, ``unotext.cxx``, and so does ``SwXTextCursor::gotoStart``,
    ``unoobj.cxx``), or when any text field is a check-box or drop-down form field.
    ``ModelToViewHelper`` expands those in portion text (``getNoTextFieldmarksIn``,
    ``modeltoviewhelper.cxx``) while the ASCII writer drops ``CH_TXT_ATR_FORMELEMENT``
    (``OutASC_SwTextNode``, ``ascatr.cxx``). ``getTextFields()`` lists every fieldmark,
    including ones in a header (``SwXFieldEnumeration``, ``unofield.cxx``;
    ``SwXFieldmark::getSupportedServiceNames``, ``unobkm.cxx``).
    """
    first = next(iter_elements(body.createEnumeration()), None)
    if first is None or is_text_table(first):
        return None
    fields = model.getTextFields().createEnumeration()
    if any(supports_service(field, _FORM_FIELDMARK_SERVICE) for field in iter_elements(fields)):
        return None
    return deletions.hidden_widths(body)


def visible_lead_length(body: Any, point: Any, widths: Sequence[tuple[Any, int]]) -> int:
    """Visible characters from the body start through *point*.

    Measured from ``createTextCursor()`` rather than ``gotoStart``, because ``gotoStart``
    skips a leading hidden section (``SwXTextCursor::gotoStart``, ``unoobj.cxx``). Each
    deletion in *widths* that ends at or before *point* is subtracted, which leaves the
    empty slots ``_body_blocks`` keeps for deleted paragraph breaks.
    """
    lead = body.createTextCursor()
    lead.gotoRange(point, True)
    counted = len(normalize_linebreaks(lead.getString()))
    hidden = sum(width for end, width in widths if body.compareRegionStarts(end, point) >= 0)
    return counted - hidden


class VisibleBodyRange(NamedTuple):
    cursor: Any
    start: int
    text: str

    @property
    def end(self) -> int:
        return self.start + len(self.text)


def _block_point(block: VisibleBlock, offset: int, *, at_end: bool) -> tuple[Any, int]:
    if block.para is None:
        raise ToolExecutionError(
            "Character offset %d is inside a table (offsets %d to %d). Use offsets in paragraphs, or search_text."
            % (offset, block.start, block.end),
            code="INVALID_PARAM",
        )
    point, rel = visible_point_in_paragraph(
        block.para, offset - block.start, opened=block.opened, at_end=at_end
    )
    return point, block.start + rel


@main_thread_only
def visible_body_range(model: Any, start: int, end: int) -> VisibleBodyRange | None:
    """Cursor over visible offsets [start, end) (caller ensures 0 <= start < end); end is cut to the
    text end; None when start is at or past it. Raises ToolExecutionError for an offset in a table."""
    body = uno_call(model.getText, "Get document text")
    parts: list[str] = []
    cursor: Any = None
    last_block: VisibleBlock | None = None
    for block in _body_blocks(model, body):
        last_block = block
        parts.append(block.text)
        if cursor is None and start <= block.end:
            point, start = _block_point(block, start, at_end=False)
            cursor = body.createTextCursorByRange(point)
        if cursor is not None and end <= block.end:
            point, end = _block_point(block, end, at_end=True)
            cursor.gotoRange(point, True)
            return VisibleBodyRange(cursor, start, "\n".join(parts)[start:end])
    text = "\n".join(parts)
    if cursor is None or start >= len(text):
        return None
    if last_block is None or last_block.para is None:
        raise ToolExecutionError("Could not reach the end of the document.", code="TOOL_EXECUTION_ERROR")
    cursor.gotoRange(last_block.para.getEnd(), True)
    return VisibleBodyRange(cursor, start, text[start:])


@main_thread_only
def read_visible_body(model: Any, positions: Sequence[Any] = ()) -> tuple[str, list[int | None], list[int]]:
    """Visible body text (the get_content document_length space), visible offsets of given
    positions in document order (None outside the body or not reached), and visible offsets of
    wholly struck body paragraphs. Walks the body rather than using ``CharacterCount`` (omits
    paragraph breaks) or cursor steps (fields and footnote anchors are one step but several
    visible characters). Raises UnoObjectError / DocumentDisposedError."""
    if model is None:
        raise UnoObjectError("Document Model is null", code="UNO_NULL_OBJECT")
    body = uno_call(model.getText, "Get document text")
    pending = deque(i for i, p in enumerate(positions) if uno_read(lambda: uno_same(p.getText(), body), False))
    offsets: list[int | None] = [None] * len(positions)
    struck_offsets: list[int] = []
    parts: list[str] = []
    for block in _body_blocks(model, body):
        parts.append(block.text)
        if block.struck:
            struck_offsets.append(block.start)
        if pending and block.para is not None:
            para_end = uno_read(block.para.getEnd, None)
            if para_end is not None:
                while pending and starts_at_or_after(body, para_end, positions[pending[0]]):
                    i = pending.popleft()
                    lead = uno_read(lambda: _visible_lead(body, block.para, positions[i], block.opened), None)
                    if lead is not None:
                        offsets[i] = block.start + lead
    return "\n".join(parts), offsets, struck_offsets


@main_thread_only
def get_document_length(model: Any) -> int:
    """Return total visible character length of the Writer body, or 0 for non-Writer / on error.

    Pending tracked deletions are hidden, paragraph breaks are counted, and fields /
    footnote numbers are measured as shown (matching ``get_content`` ``document_length``
    and ``read_visible_body``). When the body does not start with a table, no check-box
    or drop-down form field is present, every pending deletion lies in the body
    without covering a table, and every redline was read, the length is one ``getString()``
    from the body start minus those deletions' hidden widths. Otherwise it is
    ``len(read_visible_body(model)[0])``.
    Disposal still propagates; any other UNO failure still returns 0.
    """
    if model is None:
        return 0
    try:
        if _doc_type.get_document_type(model) == _doc_type.DocumentType.WRITER:
            body = uno_call(model.getText, "Get document text")
            widths = uno_call(
                lambda: body_lead_widths(model, body, TrackedDeletions(model)),
                "Check document length shortcut",
            )
            if widths is not None:
                return uno_call(
                    lambda: visible_lead_length(body, body.getEnd(), widths),
                    "Measure document length",
                )
            return len(read_visible_body(model)[0])
        return 0
    except UnoObjectError:
        log.exception("get_document_length failed")
        return 0


def clone_text_range(text_range: Any) -> Any:
    """Clone *text_range* via its own XText (nested table/frame safe).

    ``doc.getText().createTextCursorByRange(range)`` raises UNO
    RuntimeException ("End of content node doesn't have the proper start node")
    when the range lives in a table cell or frame. The range's XText is the
    cell, frame, or body that actually owns it.
    """
    return text_range.getText().createTextCursorByRange(text_range)


def is_whole_text(obj: Any) -> bool:
    """True when *obj* is a whole Writer text: body, header, footer, frame or note
    (``com.sun.star.text.Text``) or a table cell (``com.sun.star.text.CellProperties``,
    the only service ``SwXCell::getSupportedServiceNames`` reports, ``unotbl.cxx``).

    Checks services rather than ``uno_same`` because ``uno_same`` is main-thread only.
    """
    return supports_service(obj, "com.sun.star.text.Text") or supports_service(
        obj, "com.sun.star.text.CellProperties"
    )


def enumerable_range(rng: Any) -> Any:
    """Return what to call ``createEnumeration`` on to get the paragraphs and tables *rng* covers.

    A whole text comes back as it is: its own enumeration includes a leading table, while a
    cursor made over it starts after that table (``SwXBodyText::CreateTextCursor``,
    ``SwXHeadFootText::CreateTextCursor``, ``unotext.cxx``) or, in a cell that starts with a
    text section, stops at the section's end (``SwXTextCursor::gotoEnd``, ``unoobj.cxx``). Any
    other range is cloned on its own text (``clone_text_range``). A search hit in a table cell
    then yields its paragraphs, not the outer table (``SwXTextCursor::createEnumeration``,
    ``unoobj.cxx``; ``SwXCell::createXTextCursorByRangeImpl``, ``unotbl.cxx``), and a
    paragraph object yields itself, not its portions.
    """
    return rng if is_whole_text(rng) else clone_text_range(rng)


def cursor_spanning_range(rng: Any) -> Any:
    """Return a cursor over *rng* in its own XText with the Point at the end.

    ``SwXTextCursor::gotoRangeImpl`` (``sw/source/core/unocore/unoobj.cxx``)
    places the Point at the right end when expanding from ``getStart()`` to
    ``getEnd()``.
    """
    cursor = rng.getText().createTextCursorByRange(rng.getStart())
    cursor.gotoRange(rng.getEnd(), True)
    return cursor


def visible_point_in_paragraph(para: Any, offset: int, *, opened: bool, at_end: bool) -> tuple[Any, int]:
    """Collapsed position of visible *offset* in *para* (*opened*: it starts inside a deletion)
    and the paragraph-relative offset it really is.

    Walks portions rather than stepping from the paragraph start: ``goRight`` also counts struck
    text, and a field or footnote number is one step but several visible characters. An offset
    inside such a portion moves out to its edge. Struck text beside the offset is left out of a
    range that starts here (*at_end* False) or ends here (*at_end* True).
    """
    if at_end and offset == 0:
        return para.getStart(), 0
    run = 0
    for portion, chunk in visible_portions(para, state=DeletionState(opened)):
        run_end = run + len(normalize_linebreaks(chunk))
        if (offset <= run_end) if at_end else (offset < run_end):
            if _portion_type(portion) != "Text":
                return (portion.getEnd(), run_end) if at_end else (portion.getStart(), run)
            cursor = clone_text_range(portion.getStart())
            if not go_right(cursor, offset - run, False):  # one step per code point inside a Text portion
                raise ToolExecutionError(
                    "Could not reach character offset %d." % offset,
                    code="TOOL_EXECUTION_ERROR",
                )
            return cursor, offset
        run = run_end
    return para.getEnd(), offset


def with_view_cursor_left_body_locked(doc: Any, vc: Any, action_fn: Callable[[], _T]) -> _T:
    """Move the view cursor to the body start, lock controllers (via ``ControllerLock``, which leaves an outer lock alone), run *action_fn*, unlock, then put the view cursor back.

    The body's getText() cannot clone a cursor that sits in a table cell or frame, so the cursor is cloned through its own text first.
    """
    try:
        # Nested XText (table cell / frame): body getText() cannot clone this range.
        saved = clone_text_range(vc)
    except Exception as exc:
        # Failed clone: run action without moving the view cursor—no saved position means no restore jump.
        reraise_if_disposed(exc, object_type="ViewCursor")
        log.debug(
            "with_view_cursor_left_body_locked: clone failed; not moving the view cursor",
            exc_info=True,
        )
        return action_fn()
    in_body = False
    try:
        vc.gotoRange(doc.getText().getStart(), False)
        in_body = True
    except Exception as exc:
        log.debug("with_view_cursor_left_body_locked: gotoRange to body start failed (%s)", type(exc).__name__)
    try:
        if in_body:
            # Late import: text_helpers must stay importable without unohelper/pyuno.getClass.
            from plugin.doc.compound_undo import ControllerLock

            lock_ctx: Any = ControllerLock(doc)
        else:
            lock_ctx = contextlib.nullcontext()
        with lock_ctx:
            return action_fn()
    finally:
        try:
            vc.gotoRange(saved, False)
        except Exception as exc:
            log.debug("with_view_cursor_left_body_locked: restore view cursor failed (%s)", type(exc).__name__)


def jump_view_cursor_to_page(vc: Any, page: int) -> int | None:
    """Move the Writer view cursor to the start of 0-based *page* (first page = 0).

    Returns None when the cursor landed on *page*; otherwise returns the document's page
    count and leaves the cursor on the last page. XTextViewCursor.jumpToPage is 1-based and
    reports success for a missing page: SwRootFrame::SetCurrPage
    (sw/source/core/layout/trvlfrm.cxx) stops on the last page, and jumpToPage(0) lands
    there too, so the landed page is compared instead. jumpToPage takes a sal_Int16, so
    larger values raise CannotConvertException and are not passed.
    """
    if 0 <= page < 0x7FFF:
        vc.jumpToPage(page + 1)
        if int(vc.getPage()) == page + 1:
            return None
    vc.jumpToLastPage()
    return int(vc.getPage())


def page_not_found_message(page: int, total: int) -> str:
    """Format the error message for an out-of-range 0-based page index."""
    return f"Page {page} does not exist (document has {total} page(s); first page = 0)."


def iter_annotations(doc: Any) -> Iterator[Any]:
    """Yield every Annotation text field in *doc*."""
    fields = doc.getTextFields()
    enum = fields.createEnumeration()
    for field in iter_elements(enum):
        if supports_service(field, "com.sun.star.text.textfield.Annotation"):
            yield field


_STYLE_KEEPALIVE: deque[Any] = deque(maxlen=256)


def keep_style_alive(style: Any) -> None:
    """Hold a reference to *style* so SwXStyle destructor does not race SwXStyleFamily FindStyle.

    The last Python ref sends a oneway URP release. The destructor blocks on
    the SolarMutex at refcount 0. A concurrent or subsequent getByName that
    holds the mutex queryInterfaces that dying listener, and soffice aborts.
    Keeping proxies alive in a bounded deque ensures destruction never overlaps lookup.
    """
    if style is not None:
        _STYLE_KEEPALIVE.append(style)


def anchored_shapes(text_obj: Any) -> Iterator[Any]:
    """Yield the real (master) anchored objects listed in *text_obj*, never ``SwDrawVirtObj`` copies.

    ``SwXParagraph::createContentEnumeration`` collects ``AT_PARAGRAPH`` objects and
    ``SwXTextPortion`` (``Frame``) collects ``AT_CHARACTER`` and ``AS_CHARACTER`` objects
    (``CollectFrameAtNode``, ``sw/source/core/unocore/unoobj2.cxx``;
    ``sw/source/core/unocore/unoportenum.cxx:328, 925-937``). Both convert through
    ``FrameClientToXTextContent`` (``sw/source/core/unocore/unoobj2.cxx:1835-1850``),
    which queries ``SwDrawContact`` with ``sw::FindSdrObjectHint`` and always returns
    ``GetMaster()`` (``sw/source/core/draw/dcontact.cxx:422-424``). Tables are skipped:
    a shape in a cell has the cell as its anchor text. ``iter_portions`` flattens
    ``ContentControl``, ``InContentMetadata``, and ``MetadataField`` containers.
    """
    for para in iter_elements(text_obj.createEnumeration()):
        if not supports_service(para, PARAGRAPH_SERVICE):
            continue
        yield from iter_elements(para.createContentEnumeration("com.sun.star.text.TextContent"))
        for portion, kind in iter_portions(para.createEnumeration()):
            if kind == "Frame":
                yield from iter_elements(portion.createContentEnumeration("com.sun.star.text.TextContent"))


def writer_copy_anchor_text(shape: Any) -> Any | None:
    """Return *shape*'s anchor ``XText`` when it can spawn per-page layout copies, else ``None``.

    ``SwDrawContact::ConnectToLayout`` (``sw/source/core/draw/dcontact.cxx:1938-1944``)
    skips follow frames, so page-anchored shapes, body-text paragraphs, and inactive
    (stashed) headers/footers never have ``SwDrawVirtObj`` copies. Shapes in a repeated
    table heading row have ``SwXCell`` as their anchor text and do get copies.
    """
    anchor_type = uno_read(lambda: shape.getPropertyValue("AnchorType"), None)
    if anchor_type is None or anchor_type.value == "AT_PAGE":
        return None
    anchor = uno_read(lambda: shape.getAnchor(), None)
    if anchor is None:
        return None
    anchor_text = uno_read(lambda: anchor.getText(), None)
    if anchor_text is None:
        return None
    if uno_read(lambda: anchor_text.getImplementationName(), "") == "SwXBodyText":
        return None
    return anchor_text


def writer_copied_masters(
    shape: Any,
    anchor_text: Any,
    cache: list[tuple[Any, list[Any]]],
) -> list[Any]:
    """Return the real shapes *shape* may be a layout copy of; empty when *shape* is real.

    A shape counts as a copy only when *anchor_text* does not list it but does list a shape
    with the same name and shape type. A shape the walk misses altogether therefore stays
    visible and editable under its own slot. A failed walk caches no masters so every shape
    stays visible; disposal is re-raised.
    """
    masters = next((cached for text, cached in cache if uno_same(text, anchor_text)), None)
    if masters is None:
        try:
            masters = list(anchored_shapes(anchor_text))
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("Failed to list anchored objects", exc_info=True)
            masters = []
        cache.append((anchor_text, masters))
    if any(uno_same(shape, m) for m in masters):
        return []
    name = uno_read(lambda: str(shape.getName() or ""), "")
    shape_type = uno_read(lambda: str(shape.getShapeType()), "")
    return [
        m for m in masters
        if uno_read(lambda: str(m.getName() or ""), "") == name
        and uno_read(lambda: str(m.getShapeType()), "") == shape_type
    ]


def is_writer_layout_copy(shape: Any, cache: list[tuple[Any, list[Any]]]) -> bool:
    """True when *shape* is a Writer ``SwDrawVirtObj`` per-page layout copy."""
    anchor_text = writer_copy_anchor_text(shape)
    return anchor_text is not None and bool(writer_copied_masters(shape, anchor_text, cache))


def raw_children(xshapes: Any) -> Iterator[tuple[int, Any]]:
    try:
        count = xshapes.getCount()
    except Exception as exc:
        if is_disposal(exc):
            raise
        return
    for i in range(count):
        try:
            shape = xshapes.getByIndex(i)
        except Exception as exc:
            if is_disposal(exc):
                raise
            continue
        yield i, shape


def _pos_size_key(shape: Any) -> tuple[int, int, int, int] | None:
    def _read() -> tuple[int, int, int, int]:
        pos = shape.getPosition()
        size = shape.getSize()
        return int(pos.X), int(pos.Y), int(size.Width), int(size.Height)

    return uno_read(_read, None)


def resolve_writer_shape(page: Any, index: int, shape: Any) -> tuple[int, Any]:
    """Map a Writer header/footer layout copy on *page* to its real (master) ``(index, shape)``.

    A shape in a header or footer appears once per page on ``SwFmDrawPage``; every
    slot before the master is a ``SwDrawVirtObj`` (``SwDrawVirtObj::AddToDrawingPage``,
    ``sw/source/core/draw/dcontact.cxx:2374-2438``) where setting ``PolyPolygon``
    crashes LibreOffice (``SvxShapePolyPolygon::SetPolygon`` casts it to ``SdrPathObj``,
    ``svx/source/unodraw/unoshap2.cxx:1155-1161``) and ``dispose()``/``setString()``
    drop edits. A repeated ``FrameShape`` fly returns the same UNO object on every
    slot and resolves to the last one.
    """
    anchor_text = writer_copy_anchor_text(shape)
    # Body and page-anchored shapes have one slot, so they need no page walk.
    if anchor_text is None:
        return index, shape

    masters = writer_copied_masters(shape, anchor_text, [])
    if not masters:
        same = [(j, s) for j, s in raw_children(page) if uno_same(s, shape)]
        return same[-1] if same else (index, shape)

    if len(masters) > 1:
        wanted_box = _pos_size_key(shape)
        if wanted_box is not None:
            masters = [m for m in masters if _pos_size_key(m) == wanted_box] or masters

    slots = [(j, s) for j, s in raw_children(page) if any(uno_same(s, m) for m in masters)]
    if not slots:
        return index, shape
    return next((pair for pair in slots if pair[0] > index), slots[-1])


def writer_layout_master(shape: Any, doc: Any) -> Any:
    """Return the real shape when *shape* is a Writer layout copy, else *shape*.

    Header, footer, and repeated heading-row pictures appear as ``SwDrawVirtObj``
    copies on ``SwFmDrawPage``. Reading ``Graphic`` on a copy crashes LibreOffice
    (``SvxGraphicObject::getPropertyValueImpl`` casts it to ``SdrGrafObj``,
    ``svx/source/unodraw/unoshap2.cxx:1487``). Two header pictures can share a
    name, position, and size, so the master is the next matching draw-page slot
    after the copy (``resolve_writer_shape``).
    """
    # Body pictures and Calc/Draw/Impress selections have no per-page copies, so
    # they never need the draw page.
    if writer_copy_anchor_text(shape) is None:
        return shape
    page = doc.getDrawPage()
    idx = next((i for i, s in raw_children(page) if uno_same(s, shape)), None)
    return shape if idx is None else resolve_writer_shape(page, idx, shape)[1]
