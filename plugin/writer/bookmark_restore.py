# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Bookmark save and restore around an HTML import or recorded replace: snapshot bookmarks in a replaced range, place tokenized range bookmarks after import, restore omitted ones, and extend range bookmarks over a recorded replace's inserted text."""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

from plugin.doc.text_helpers import (
    DeletionState,
    TrackedDeletions,
    bounds_cover,
    imported_span,
    iter_elements,
    iter_table_paragraphs,
)
from plugin.framework.errors import best_effort, uno_read
from plugin.framework.uno_context import supports_service, uno_same
from . import field_restore, html_import_prep
from .edit_locks import CROSSREF_BOOKMARK_PREFIXES
from .range_copy import attach_bookmark, iter_paragraph_bookmarks
from .record_changes import agent_insertion_bounds


class _SavedBookmark(NamedTuple):
    """Bookmark captured inside a range before it is replaced."""

    name: str
    is_range: bool
    para_index: int
    covers_whole_para: bool
    at_para_start: bool
    covers_whole_range: bool
    outline_level: int = 0
    range_para_count: int = 0


def existing_bookmark_checker(
    model: Any,
    replaced_names: frozenset[str] = frozenset(),
) -> Callable[[str], bool]:
    """Predicate returning True when *name* exists in *model* outside *replaced_names*.

    Uses ``hasByName`` rather than ``getElementNames`` because ``SwXBookmarks::getElementNames``
    (``sw/source/core/unocore/unocoll.cxx:1584``) omits ``CROSSREF_HEADING_BOOKMARK`` and
    ``CROSSREF_NUMITEM_BOOKMARK``, whereas ``hasByName`` (:1603) checks all bookmark types.
    """
    bookmarks = uno_read(model.getBookmarks, None)

    def _check(name: str) -> bool:
        if not name or name in replaced_names or bookmarks is None:
            return False
        return uno_read(lambda: bookmarks.hasByName(name), False) is True

    return _check


def _collect_para_bookmarks(
    para: Any,
    para_index: int,
    open_ranges: dict[str, tuple[int, int]],
    closed: list[tuple[str, bool, int, int, int, int]],
    state: DeletionState | None = None,
) -> int:
    """Record point and range bookmarks in *para* via ``iter_paragraph_bookmarks``; return length."""
    marks, offset = iter_paragraph_bookmarks(para, state=state)
    for bm in marks:
        if bm.kind == "point":
            closed.append((bm.name, False, para_index, bm.offset, para_index, bm.offset))
        elif bm.kind == "start":
            open_ranges[bm.name] = (para_index, bm.offset)
        else:
            start = open_ranges.pop(bm.name, None)
            if start is not None:
                closed.append((bm.name, True, start[0], start[1], para_index, bm.offset))
    return offset


def bookmarks_in_range(rng: Any) -> list[_SavedBookmark]:
    """Snapshot bookmarks wholly inside *rng* (its paragraphs and every table it covers)."""
    # A range inside a table cell enumerates as its outer TextTable (SwXTextRange::createEnumeration,
    # SwXParagraphEnumerationImpl::NextElement_Impl, sw/source/core/unocore/unoobj2.cxx), which would
    # snapshot every bookmark in that table. A cursor on the cell's text
    # (SwXCell::createXTextCursorByRangeImpl, sw/source/core/unocore/unotbl.cxx) enumerates as
    # SelectionInTable (SwXTextCursor::createEnumeration, sw/source/core/unocore/unoobj.cxx) and yields
    # only the range's paragraphs. Other texts keep their own enumeration, because a header or footer
    # XText passed whole would lose its leading table (SwXHeadFootText::CreateTextCursor,
    # sw/source/core/unocore/unotext.cxx).
    def _paragraphs() -> Any:
        text = rng.getText()
        if supports_service(text, "com.sun.star.text.CellProperties"):
            return text.createTextCursorByRange(rng).createEnumeration()
        return rng.createEnumeration()

    enum = uno_read(_paragraphs, None)
    if enum is None:
        return []
    # (name, is_range, start_para, start_off, end_para, end_off)
    closed: list[tuple[str, bool, int, int, int, int]] = []
    open_body: dict[str, tuple[int, int]] = {}
    # Bookmark names are unique per document, so matching start/end names belong to the same cell.
    open_cells: dict[str, tuple[int, int]] = {}
    body_state = DeletionState()
    para_lens: list[int] = []
    para_levels: list[int] = []
    for el in iter_elements(enum):
        if supports_service(el, "com.sun.star.text.TextTable"):
            for cell_para, cell_state in iter_table_paragraphs(el):
                _collect_para_bookmarks(cell_para, -1, open_cells, closed, state=cell_state)
            continue
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            continue
        idx = len(para_lens)
        para_lens.append(_collect_para_bookmarks(el, idx, open_body, closed, state=body_state))
        para_levels.append(int(uno_read(lambda: el.getPropertyValue("OutlineLevel"), 0) or 0))

    para_count = len(para_lens)
    saved: list[_SavedBookmark] = []
    seen: set[str] = set()
    for name, is_range, sp, so, ep, eo in closed:
        if name in seen:
            continue
        seen.add(name)
        covers_para = (
            is_range
            and sp >= 0
            and sp == ep
            and so == 0
            and eo == para_lens[sp]
        )
        # Only multi-paragraph ranges span across paragraph-count changes; a single-paragraph
        # bookmark stays attached to one paragraph instead of stretching over added paragraphs.
        covers_range = (
            is_range
            and para_count > 1
            and sp == 0
            and so == 0
            and ep == para_count - 1
            and eo == para_lens[-1]
        )
        saved.append(
            _SavedBookmark(
                name=name,
                is_range=is_range,
                para_index=sp,
                covers_whole_para=covers_para,
                at_para_start=sp >= 0 and so == 0,
                covers_whole_range=covers_range,
                outline_level=para_levels[sp] if 0 <= sp < para_count else 0,
                range_para_count=para_count,
            )
        )
    return saved


def dispose_bookmarks(model: Any, names: Iterable[str]) -> None:
    """Dispose existing bookmarks in *names* (records undo in the active undo group)."""
    bookmarks = uno_read(model.getBookmarks, None)
    if bookmarks is None:
        return
    for name in names:
        if uno_read(lambda: bookmarks.hasByName(name), False) is True:
            bookmarks.getByName(name).dispose()


class PlacedBookmarks(NamedTuple):
    """Result of ``place_bookmarks``: unplaced new-bookmark names and struck-bookmark marker spans."""

    unplaced: list[str]
    markers: dict[str, Any]


def place_bookmarks(
    model: Any,
    text_obj: Any,
    targets: Sequence[html_import_prep.BookmarkRangeTarget],
    nonce: str,
) -> PlacedBookmarks:
    """Replace ``[[WA-BM:<nonce>:S/E:<idx>]]`` tokens with range bookmarks and collect struck marker spans.

    Non-struck targets are attached as range bookmarks; failures are returned in ``unplaced``.
    Struck targets (names still sitting on struck old text) are never attached or reported as
    unplaced; when both tokens land in *text_obj*, ``markers`` maps the name to a text cursor
    spanning them so ``extend_bookmarks_over_insert`` can place the bookmark there.
    """
    if not targets:
        return PlacedBookmarks([], {})
    hits = field_restore.find_tokens(
        text_obj,
        html_import_prep.bookmark_token_prefix(nonce),
        html_import_prep.BOOKMARK_TOKEN_RE,
        model=model,
    )
    entries: list[tuple[Any, Any, str, int]] = []
    for cur, m in hits:
        pos = cur.getText().createTextCursorByRange(cur.getStart())
        entries.append((cur, pos, m.group(2), int(m.group(3))))
    # Delete token strings last-to-first so earlier token cursors stay valid while saved
    # collapsed positions (SwUnoCursor) track the shifts automatically.
    for cur, _pos, _kind, _idx in reversed(entries):
        cur.setString("")
    starts: dict[int, Any] = {}
    ends: dict[int, Any] = {}
    for _cur, pos, kind, idx in entries:
        if kind == "S":
            starts[idx] = pos
        else:
            ends[idx] = pos
    placed = 0
    unplaced: list[str] = []
    markers: dict[str, Any] = {}
    for target in targets:
        start_pos = starts.get(target.idx)
        end_pos = ends.get(target.idx)
        if target.struck:
            if (
                start_pos is not None
                and end_pos is not None
                and uno_same(start_pos.getText(), text_obj)
                and uno_same(end_pos.getText(), text_obj)
            ):
                span = text_obj.createTextCursorByRange(start_pos.getStart())
                span.gotoRange(end_pos.getStart(), True)
                markers[target.name] = span
            continue
        if start_pos is None or end_pos is None:
            unplaced.append(target.name)
            continue
        bm_text = start_pos.getText()
        if not uno_same(bm_text, end_pos.getText()):
            unplaced.append(target.name)
            continue
        if attach_bookmark(model, bm_text, start_pos, end_pos, target.name):
            placed += 1
        else:
            unplaced.append(target.name)
    if placed:
        best_effort(lambda: model.getTextFields().refresh(), "place_bookmarks: refresh text fields failed")
    return PlacedBookmarks(unplaced, markers)


def _pick_matching_para(new_paras: Sequence[Any], outline_level: int) -> Any:
    """Pick the single new paragraph best matching a replaced paragraph's outline level."""
    if outline_level > 0:
        levels = [int(uno_read(lambda: p.getPropertyValue("OutlineLevel"), 0) or 0) for p in new_paras]
        for para, lvl in zip(new_paras, levels):
            if lvl == outline_level:
                return para
        for para, lvl in zip(new_paras, levels):
            if lvl > 0:
                return para
    return new_paras[0]


def restore_omitted_replaced_bookmarks(
    model: Any,
    text_obj: Any,
    anchor: Any,
    end_cursor: Any,
    saved: Sequence[_SavedBookmark],
) -> None:
    """Restore whole-paragraph, paragraph-start, or whole-range bookmarks from a replaced range if omitted in the new HTML."""
    if not saved:
        return
    bookmarks = uno_read(model.getBookmarks, None)
    if bookmarks is None:
        return
    missing = [b for b in saved if uno_read(lambda: bookmarks.hasByName(b.name), True) is False]
    if not missing:
        return
    span_cur = imported_span(text_obj, anchor, end_cursor)
    new_paras = [
        el for el in iter_elements(span_cur.createEnumeration())
        if supports_service(el, "com.sun.star.text.Paragraph")
    ]
    if not new_paras:
        return
    old_para_count = saved[0].range_para_count
    restored = 0
    for bm in missing:
        # Checked first: a whole-range bookmark has para_index 0 and would otherwise fall into the same-count branch and attach nothing.
        if bm.covers_whole_range:
            if attach_bookmark(model, text_obj, new_paras[0].getStart(), new_paras[-1].getEnd(), bm.name):
                restored += 1
        elif len(new_paras) == old_para_count and 0 <= bm.para_index < len(new_paras):
            para = new_paras[bm.para_index]
            if bm.covers_whole_para:
                if attach_bookmark(model, text_obj, para.getStart(), para.getEnd(), bm.name):
                    restored += 1
            elif bm.at_para_start and not bm.is_range:
                if attach_bookmark(model, text_obj, para.getStart(), None, bm.name):
                    restored += 1
        elif (bm.covers_whole_para or (bm.at_para_start and not bm.is_range)) and (
            old_para_count == 1 or bm.para_index == 0
        ):
            para = _pick_matching_para(new_paras, bm.outline_level)
            end_rng = para.getEnd() if bm.covers_whole_para else None
            if attach_bookmark(model, text_obj, para.getStart(), end_rng, bm.name):
                restored += 1
    if restored:
        best_effort(
            lambda: model.getTextFields().refresh(),
            "restore_omitted_replaced_bookmarks: refresh text fields failed",
        )


class RecordedRangeBookmark(NamedTuple):
    """Range bookmark overlapping a recorded replace.

    ``para_index`` is its starting paragraph in the scanned span (0 when it starts at or before
    the first replaced paragraph). ``range_para_count`` is the number of paragraphs in that span.
    ``hidden`` and ``condition`` are ``BookmarkHidden`` and ``BookmarkCondition`` from the scan,
    restored when the bookmark is attached again after a later write deletes it with the pending
    insertion. ``in_agent_insertion`` is True when a later-paragraph bookmark of a range scan
    lay wholly inside the agent's own pending insertion before the write, so Reject All deletes
    it with that insertion.
    """

    name: str
    para_index: int
    outline_level: int
    bookmark: Any
    range_para_count: int
    hidden: bool
    condition: str
    in_agent_insertion: bool


def struck_bookmark_names(
    saved: Sequence[_SavedBookmark],
    recorded: Sequence[RecordedRangeBookmark],
) -> frozenset[str]:
    """Bookmark names still sitting on struck text during a recorded replace."""
    return frozenset(b.name for b in saved) | frozenset(b.name for b in recorded)


def recorded_range_bookmarks(
    model: Any, rng: Any, *, full_text: Any | None = None
) -> list[RecordedRangeBookmark]:
    """Range bookmarks overlapping *rng* (or all paragraphs of *full_text*) that need extension.

    Text inserted at a bookmark's start or end stays outside it (``SwTextNode::Update``,
    ``sw/source/core/txtnode/ndtxt.cxx``, i#29942), and a recorded deletion covering both ends of a
    bookmark removes it on Accept All (``isDeleteMark``, ``sw/source/core/doc/docbm.cxx``).
    Bookmarks strictly enclosing *rng* already contain the inserted text and are skipped, as are
    point bookmarks, table-cell bookmarks in another ``XText``, and LibreOffice's
    ``__RefHeading__``/``__RefNumPara__`` cross-reference marks (single-paragraph marks that
    multi-paragraph extension would downgrade).
    """
    if full_text is not None:
        text = full_text
        enum = uno_read(lambda: full_text.createEnumeration(), None)
    else:
        text = rng.getText()
        span = text.createTextCursorByRange(rng.getStart())
        span.gotoStartOfParagraph(False)
        span.gotoRange(rng.getEnd(), True)
        span.gotoEndOfParagraph(True)
        enum = span.createEnumeration()
    if enum is None:
        return []
    bookmarks = None
    agent_bounds: list[tuple[Any, Any, Any]] | None = None
    seen: set[str] = set()
    found: list[tuple[str, int, int, Any, bool, str, bool]] = []
    para_count = 0
    for el in iter_elements(enum):
        if supports_service(el, "com.sun.star.text.TextTable"):
            continue
        para_idx = para_count
        para_count += 1
        # skip_deleted=False: the marks of a bookmark over struck text sit inside the deletion.
        marks, _length = iter_paragraph_bookmarks(el, skip_deleted=False)
        for mark in marks:
            if mark.kind == "point" or mark.name in seen or mark.name.startswith(CROSSREF_BOOKMARK_PREFIXES):
                continue
            seen.add(mark.name)
            if bookmarks is None:
                bookmarks = model.getBookmarks()
            if not bookmarks.hasByName(mark.name):
                continue
            bookmark = bookmarks.getByName(mark.name)
            anchor = bookmark.getAnchor()
            if not uno_same(anchor.getText(), text):
                continue
            effective_para_idx = para_idx
            if full_text is None:
                # Skip disjoint/adjacent bookmarks (anchor.end <= rng.start or anchor.start >= rng.end)
                # and bookmarks strictly enclosing rng (already contain the inserted text).
                if text.compareRegionStarts(anchor.getStart(), rng.getEnd()) <= 0:
                    continue
                if text.compareRegionStarts(anchor.getEnd(), rng.getStart()) >= 0:
                    continue
                if text.compareRegionStarts(anchor, rng) > 0 and text.compareRegionEnds(anchor, rng) < 0:
                    continue
                if text.compareRegionStarts(anchor, rng) > 0:
                    effective_para_idx = 0
            level = int(uno_read(lambda: el.getPropertyValue("OutlineLevel"), 0) or 0)
            hidden = bool(bookmark.getPropertyValue("BookmarkHidden"))
            condition = str(bookmark.getPropertyValue("BookmarkCondition") or "")
            # Only a later-paragraph mark of a range scan can take the own-insertion rule in
            # extend_bookmarks_over_insert. The agent's insertion bounds are read once per scan
            # because the scan does not change the document.
            in_agent_insertion = False
            if full_text is None and effective_para_idx > 0:
                if agent_bounds is None:
                    agent_bounds = agent_insertion_bounds(model)
                in_agent_insertion = any(bounds_cover(b, anchor, strict=False) for b in agent_bounds)
            found.append((mark.name, effective_para_idx, level, bookmark, hidden, condition, in_agent_insertion))
    return [
        RecordedRangeBookmark(name, para_index, level, bookmark, para_count, hidden, condition, in_agent_insertion)
        for name, para_index, level, bookmark, hidden, condition, in_agent_insertion in found
    ]


def _ends_past_paragraph(text: Any, earlier: Any, later: Any) -> bool:
    """True when *later* ends after the paragraph that holds *earlier*'s end."""
    para_end = text.createTextCursorByRange(earlier.getEnd())
    para_end.gotoEndOfParagraph(False)
    # compareRegionEnds < 0: the first range ends after the second (XText::compareRegionEnds).
    return text.compareRegionEnds(later.getEnd(), para_end) < 0


def _end_follows_only_struck_text(text: Any, end: Any, deletions: TrackedDeletions) -> bool:
    """True when only struck text precedes *end* in its paragraph.

    Accept All moves such an end to the paragraph start, so the mark would hold the previous
    paragraph break. A visible character before the end, whitespace included, keeps the end
    where it is.
    """
    lead = text.createTextCursorByRange(end)
    lead.gotoStartOfParagraph(False)
    lead.gotoRange(end, True)
    return deletions.visible_text(lead) == "" and (bool(lead.getString()) or deletions.state_at(lead).in_delete)


def extend_bookmarks_over_insert(
    model: Any,
    text: Any,
    recorded: Sequence[RecordedRangeBookmark],
    added: Any | None,
    *,
    markers: Mapping[str, Any],
    block: bool = False,
    before_struck: Any | None = None,
    partial_first: bool = False,
) -> None:
    """Re-create each bookmark in *recorded* so the inserted *added* text stays inside it.

    After a recorded replace the bookmark still covers the struck old text, and *added* lies beside it.

    When the write carried a complete start/end marker pair for a bookmark (entry in *markers*),
    that span is the target regardless of paragraph counts: a later-paragraph bookmark (*i* > 0)
    moves wholly onto the marker span, and a first-paragraph bookmark uses the marker span as its
    target. When that target precedes a struck bookmark end, the end-clip below ends the mark on
    the marker span so Accept All keeps the exact reference and Reject All deletes the bookmark
    (reporting a missing target, per option a); when the new text follows the struck bookmark (for
    example an inline write inside one paragraph), the mark joins the marker span with its struck
    old extent so in-session Reject All restores the old text.

    When the target (marker span or new paragraph) precedes that bookmark and only struck text
    precedes the bookmark end in its paragraph, the recreated mark ends at the end of that target.
    ``MarkManager::deleteMarks`` (``sw/source/core/doc/docbm.cxx``) would otherwise move a bookmark
    end inside the struck paragraph to offset 0 of the next paragraph on Accept All, so the mark
    holds a paragraph break and Word's REF field splits the referring paragraph. Accept All then
    leaves the bookmark on the target, and ``SwGetRefField`` (``sw/source/core/fields/reffld.cxx``)
    shows the new text. Without a marker, that one paragraph is the outline-level match from
    ``_pick_matching_para``, so a recorded ``full_document`` write stops at the heading rather than
    every new paragraph up to the struck text. Reject All deletes that bookmark: it covers only the
    inserted text, and ``isDeleteMark`` (``sw/source/core/doc/docbm.cxx``) removes a bookmark
    wholly inside the rejected insertion, so the reference reports a missing target.

    A bookmark that starts on the replaced paragraph keeps that end when visible text,
    whitespace included, precedes the end in its paragraph. Accept All still covers the target
    and the paragraphs up to that end.

    When the new text instead follows the struck bookmark, the mark still spans both, so Accept
    All leaves it on the new text and in-session Reject All leaves it on the old text.

    A bookmark wholly inside or partly overlapping the replaced range survives Accept All over
    the new text, at the cost of widening to the insertion boundary on Reject All when the new
    text lands after the struck text (because one bookmark name cannot occupy two disjoint spans).

    Without a marker pair, block writes (*block* True) move a bookmark starting on a later
    replaced paragraph (*i* > 0) wholly onto the new paragraph at the same position, or onto the
    only new paragraph, clipped to *added*. After in-session Reject All,
    ``SwUndoSaveContent::DelContentIndex`` (``sw/source/core/undo/undobj.cxx``) deletes a
    bookmark that exactly covers whole deleted paragraphs. It never silently moves to paragraph 0.
    Non-block writes (*block* False: inline writes, and plain writes that strike a whole
    multi-paragraph range) without a marker pair leave a
    surviving later-paragraph bookmark on struck original or other-author text: exact after
    Reject, lost after Accept. Moving such a bookmark onto a merged paragraph would leave an
    empty bookmark in paragraph 0 after Reject All, so number and page references resolve to the
    wrong place. The exception is a surviving later-paragraph bookmark that lay inside the
    agent's own pending insertion before the write (struck, or left unstruck when the match lies
    strictly inside that insertion): it takes the first-paragraph rule with *added* as target
    (joined to the new text when the new text comes after or stays unstruck, or clipped to it
    when the new text comes first before a struck end), so Accept All keeps the reference and
    Reject All deletes the bookmark with that insertion (``lcl_RejectRedline`` in
    ``sw/source/core/doc/DocumentRedlineManager.cxx`` and ``isDeleteMark`` in
    ``sw/source/core/doc/docbm.cxx``); when the match starts mid-paragraph and ends at the
    insertion edge (so the deletion stacks and the new text lands strictly inside the insertion),
    Reject All leaves an empty bookmark at the restored paragraph's end.
    Block writes whose new paragraph count differs from the old one and is more than one (and
    carry no marker pair) also leave a later-paragraph bookmark on the struck text. A
    later-paragraph bookmark removed with the agent's own pending insertion is attached again over
    the matching new paragraph (or the only new paragraph) for both block and non-block writes.

    For block replaces (*block* True), the new paragraphs sit before the struck ones, or after
    the struck whole paragraphs when a recorded write starting at a paragraph start imports at
    the end paragraph's start. Without a marker, a first-paragraph bookmark matches its target
    paragraph via ``_pick_matching_para`` (excluding *before_struck* and later, which a
    trailing-table forward merge can put at *added*'s end). A bookmark that was removed with the
    agent's own pending insertion is attached again over the new text at the same target, unless
    the import re-created its name from the incoming HTML, in which case it is skipped.
    """
    if not recorded or added is None:
        return
    new_paras: list[Any] = []
    for el in iter_elements(added.createEnumeration()):
        if supports_service(el, "com.sun.star.text.TextTable"):
            continue
        if before_struck is not None and text.compareRegionStarts(el.getStart(), before_struck.getStart()) <= 0:
            break
        new_paras.append(el)
    if not new_paras:
        return
    bookmarks = model.getBookmarks()
    # Built on first need, once per call: the end-clip below asks whether only struck
    # text precedes the end in its paragraph. Visible text, whitespace included, precedes
    # the end and keeps it. TrackedDeletions is false when the scan finds no deletions,
    # so a later bookmark must not rebuild it with "or".
    struck_ends: TrackedDeletions | None = None
    for bm in recorded:
        mark = bookmarks.getByName(bm.name) if bookmarks.hasByName(bm.name) else None
        if mark is not None and not uno_same(mark, bm.bookmark):
            # The original was removed with the agent's own pending insertion and the import
            # re-created this name from the incoming HTML, so it already sits where intended.
            continue
        marker = markers.get(bm.name)
        # On inline/plain writes without a marker pair, a surviving later-paragraph bookmark that
        # lay inside the agent's own pending insertion before the write (struck, or left unstruck
        # when the match lies strictly inside it) takes the first-paragraph rule below (joined to
        # the new text, or clipped to it when the new text comes first before a struck end).
        # Reject All deletes that insertion and the bookmark inside it either way
        # (lcl_RejectRedline, isDeleteMark), and Accept All keeps the reference on the new text.
        joins_new_text = not block and marker is None and mark is not None and bm.in_agent_insertion
        if bm.para_index > 0 and not joins_new_text:
            if marker is not None:
                start = end = marker
            else:
                if not block and mark is not None:
                    # On inline/plain writes without a marker pair, a surviving bookmark on struck
                    # original or other-author text stays there, because moving it onto the merged
                    # paragraph would leave an empty bookmark in paragraph 0 on Reject All. A
                    # bookmark removed with the agent's own pending insertion has no struck anchor,
                    # so it is attached again over the new text below.
                    continue
                # Moved wholly onto the matching new paragraph (see docstring).
                if len(new_paras) == bm.range_para_count:
                    para = new_paras[bm.para_index]
                elif len(new_paras) == 1:
                    para = new_paras[0]
                else:
                    continue
                start = para if text.compareRegionStarts(para, added) <= 0 else added
                end = para if text.compareRegionEnds(para, added) >= 0 else added
        else:
            if marker is not None:
                target = marker
            elif block and not partial_first:
                target = _pick_matching_para(new_paras, bm.outline_level)
            else:
                target = added
            if mark is None:
                # Removed with the pending insertion; cover the whole new text at this target
                # (its old extent inside the deleted insertion is gone).
                start = end = target
            else:
                anchor = mark.getAnchor()
                start = anchor if text.compareRegionStarts(anchor, target) >= 0 else target
                end = anchor if text.compareRegionEnds(anchor, target) <= 0 else target
                # Clip when only struck text precedes the end in its paragraph, so Accept
                # All does not leave a paragraph break in the mark (Word's REF field would
                # split the referrer). Visible text, whitespace included, precedes the end
                # and keeps it. Reject All of this recorded rewrite then drops the _Ref
                # bookmark (Keith 2026-12-06, option a).
                if (
                    text.compareRegionStarts(target, anchor) >= 0
                    and _ends_past_paragraph(text, target, anchor)
                ):
                    if struck_ends is None:
                        struck_ends = TrackedDeletions(model)
                    if _end_follows_only_struck_text(text, anchor.getEnd(), struck_ends):
                        end = target
                if start is anchor and end is anchor:
                    continue
        start_pos = text.createTextCursorByRange(start.getStart())
        end_pos = text.createTextCursorByRange(end.getEnd())
        if mark is not None:
            mark.dispose()
        if attach_bookmark(model, text, start_pos, end_pos, bm.name):
            recreated = bookmarks.getByName(bm.name)
            recreated.setPropertyValue("BookmarkHidden", bm.hidden)
            recreated.setPropertyValue("BookmarkCondition", bm.condition)


def extend_recorded_bookmarks(
    model: Any,
    text: Any,
    recorded: Sequence[RecordedRangeBookmark],
    anchor: Any,
    end_cursor: Any,
    *,
    markers: Mapping[str, Any],
    block: bool = False,
    before_struck: Any | None = None,
    partial_first: bool = False,
) -> None:
    """Build the inserted span from *anchor* to *end_cursor* and extend *recorded* bookmarks over it."""
    if not recorded:
        return
    added = imported_span(text, anchor, end_cursor)
    extend_bookmarks_over_insert(
        model,
        text,
        recorded,
        added,
        markers=markers,
        block=block,
        before_struck=before_struck,
        partial_first=partial_first,
    )
