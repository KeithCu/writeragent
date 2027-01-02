# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Plain-text replace that keeps each run's character formatting.

Untracked, the new text is written run by run, so bold, fonts, colours and
links stay on their characters. Objects outside the changed text are kept, and
an edit that would cross one is refused with ``OBJECT_IN_REPLACE_RANGE``.
``record_preserve_replace`` writes around checkboxes and drop-downs (``TextFieldStartEnd``)
that the new text shows in place (``form_field_gaps``); the untracked writer counts them
as zero width.
Recorded, the new text goes in after the longest run and the old text is
struck; over several paragraphs, only the changed paragraphs are struck, paired
as untracked. As-character pictures, frames and shapes, and the first at-character
one inside the range, are kept by striking only the text around them. So is each
comment's anchor character (``record_changes.strike_keeping_comments``): Accept
All keeps the comment as a point where the old text was, and Reject All restores
it with its range. Any other object in the range (a field or footnote) is struck
with the old text, so Accept removes it and Reject restores it.
HTML and block content go through ``html_import``.
"""

from __future__ import annotations

import contextlib
import difflib
import logging
from typing import Any, Callable, Iterable, Iterator, NamedTuple, Sequence

from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.doc.compound_undo import WriterCompoundUndo
from plugin.doc.text_helpers import (
    clear_range_keeping_para_objects,
    direct_para_values,
    drop_guard_paragraph,
    enumerable_range,
    go_right,
    guard_whole_text,
    iter_elements,
    normalize_linebreaks as _normalize,
)
from plugin.framework.errors import ToolExecutionError, best_effort, reraise_if_disposed, uno_read
from plugin.framework.i18n import _
from plugin.framework.uno_context import enum_has_more, supports_service
from . import hyperlink_fixup, record_changes
from .bookmark_restore import extend_bookmarks_over_insert, recorded_range_bookmarks
from .edit_locks import (
    BREAK_CHECK_PROPS,
    ZERO_RANGE_TEXT_PORTIONS,
    classify_portion,
    note_label,
    note_labels_in,
    portion_only_at_char_frames,
    raise_if_breaks_dropped,
)
from .nbsp_normalize import char_before_range, normalize_replaced_nbsp
from .record_changes import (
    comment_portions,
    deletion_author_or_noop,
    starts_in_own_insertion,
    strike_keeping_comments,
)
from .search_normalize import is_word_char
from .table_nesting import raise_if_range_hosts_nested_table

log = logging.getLogger("writeragent.writer")


def _text_runs(
    target_range: Any,
    *,
    beside_objects: bool = False,
    across_bookmarks: bool = False,
) -> tuple[list[Any], int | None]:
    """Non-empty text portions in *target_range*, or ([], None) when it holds anything but text.

    A break between paragraphs is in no run, so a range over several paragraphs adds up to
    less than its string. ``Redline`` boundary portions are skipped so recorded replaces
    across another author's change still keep formatting. *across_bookmarks* also skips
    ``Bookmark`` portions, for a caller that has already ruled out every bookmark except a
    range bookmark's start or end at the range's edges (a clipped enumeration reports those
    edge portions via ``lcl_FillBookmarkArray``, ``sw/source/core/unocore/unoportenum.cxx``).
    *beside_objects* also skips ``Frame`` portions (anchored pictures, frames and shapes),
    and returns the index of
    the run that ends at the first at-character object followed by another run in the same
    paragraph (None otherwise). A range enumeration is clipped to the range
    (``SwXTextCursor::createEnumeration``, ``sw/source/core/unocore/unoobj.cxx``), so text
    outside it is never a run. Recorded callers pass ``enumerable_range(target_range)``
    because a ``findFirst`` range in a table cell otherwise enumerates as its table.
    """
    runs: list[Any] = []
    after: int | None = None
    try:
        for para in iter_elements(target_range.createEnumeration()):
            para_start = len(runs)
            pending: int | None = None
            for portion in iter_elements(para.createEnumeration()):
                kind = portion.getPropertyValue("TextPortionType")
                if kind == "Redline" or (across_bookmarks and kind == "Bookmark"):
                    continue
                if beside_objects and kind == "Frame":
                    if (
                        after is None
                        and pending is None
                        and len(runs) > para_start
                        and portion_only_at_char_frames(portion)
                    ):
                        pending = len(runs) - 1
                    continue
                if kind not in ("Text", "SoftPageBreak"):
                    return [], None
                if portion.getString():
                    if after is None:
                        after = pending
                    runs.append(portion)
    except Exception as exc:
        reraise_if_disposed(exc)
        return [], None
    return runs, after


_ADVANCE_FAILED_MSG = "Could not replace that text in place (the selection did not advance)."


def _advance(cur: Any, n: int, expand: bool = False) -> None:
    if not go_right(cur, n, expand):
        raise ToolExecutionError(_ADVANCE_FAILED_MSG)


def _link_run_start(text: Any, added: Any, url: str) -> Any:
    """Return the start of the contiguous *url* run ending at *added*, or ``added.getStart()``."""
    anchor = added.getStart()
    cur = text.createTextCursorByRange(anchor)
    cur.gotoStartOfParagraph(False)
    cur.gotoEndOfParagraph(True)
    para = cur.createEnumeration().nextElement()
    link_start = None
    portions = para.createEnumeration()
    while enum_has_more(portions):
        portion = portions.nextElement()
        if text.compareRegionStarts(portion.getStart(), anchor) <= 0:
            break
        if portion.getPropertyValue("TextPortionType") != "Text":
            link_start = None
            continue
        if not portion.getString():
            continue
        if (portion.getPropertyValue("HyperLinkURL") or "") == url:
            if link_start is None:
                link_start = portion.getStart()
        else:
            link_start = None
    return link_start if link_start is not None else anchor


def _keep_link(text: Any, added: Any, url: str, props: dict[str, Any]) -> None:
    """Restore *url* on *added* if insertion dropped it.

    Text inserted at a link's end takes no link (``SwTextNode::Update``,
    ``sw/source/core/txtnode/ndtxt.cxx``, the ``*pEnd == nChangePos`` branch skips
    ``DontExpand`` hints). Writing from the start of the existing link run replaces the
    hint instead of splitting it ("may replace existing RES_TXTATR_INETFMT at overlap",
    ``sw/source/core/txtnode/thints.cxx``).
    """
    if (added.getPropertyValue("HyperLinkURL") or "") == url:
        return
    if not url:
        hyperlink_fixup.write_link(added, "", {})
        return
    target = text.createTextCursorByRange(_link_run_start(text, added, url))
    target.gotoRange(added.getEnd(), True)
    hyperlink_fixup.write_link(target, url, props)


def _insert_keeping_look(text: Any, added: Any, new: str) -> None:
    """Insert *new* at collapsed *added* and leave *added* spanning the new text.

    Away from the paragraph end, ``insertString`` with absorb is enough: ``SwTextNode::InsertText``
    (``sw/source/core/txtnode/ndtxt.cxx``) extends attributes that end at the insert point. At the
    paragraph end, UNO always passes ``SwInsertFlags::EMPTYEXPAND`` (``DocInsertStringSplitCR``,
    ``sw/source/core/unocore/unocrsrhelper.cxx:1187-1190``), so ``InsertText`` stretches an empty
    hint waiting there over the new text (``ndtxt.cxx:2527-2540``). Word stores paragraph-mark
    formatting in that hint (``DomainMapper_Impl::finishParagraph``,
    ``sw/source/writerfilter/dmapper/DomainMapper_Impl.cxx:2675-2687``). A temporary character
    takes the hint, *new* is inserted before it so it extends the last run, then the temporary
    character is deleted. ``EraseText`` keeps a hint that ends exactly at the deletion end
    (``ndtxt.cxx:2905-2921``), so the mark's look stays at the paragraph end.
    A range bookmark whose text was deleted, so both ends sit at the paragraph end, grows
    with typing there (``SwTextNode::Update``, ``ndtxt.cxx:1504-1540``, tdf#96479); the
    temporary character takes that growth, so the bookmark stays empty in front of *new*.
    The first insert at the paragraph end clears ``DontExpand`` on a last-run hint
    (``ndtxt.cxx:1390-1392``), so *new* extends a last run that was flagged not to expand.
    """
    if not new or added.isStartOfParagraph() or not added.isEndOfParagraph():
        text.insertString(added, new, True)
        return
    guard = text.createTextCursorByRange(added)
    text.insertString(guard, "x", True)
    added.gotoRange(guard.getStart(), False)
    text.insertString(added, new, True)
    guard = text.createTextCursorByRange(added.getEnd())
    _advance(guard, 1, True)
    guard.setString("")


def _replace_run_text(text: Any, main_cursor: Any, old: str, new: str, *, inside_run: bool) -> None:
    """Replace *old* with *new* inside one run of equal formatting.

    *inside_run* means *main_cursor* is past that run's first character. New text goes in
    before the old text is deleted. When a run character still follows the insert point, the
    new text takes that run's formatting (``SwTextNode::InsertText`` in
    ``sw/source/core/txtnode/ndtxt.cxx`` extends attributes that end at the insert point
    unless DontExpand, and attributes that start there only at paragraph start). When the
    first character kept for that insert is the whole last run, the insert point is the
    paragraph end, and ``_insert_keeping_look`` keeps the last run's look. A lone
    break is replaced in one step, because the point after it may be the next paragraph.
    Text inserted at a link's end takes no link (``SwTextNode::Update``, ``ndtxt.cxx``,
    the ``*pEnd == nChangePos`` branch skips ``DontExpand`` hints), so ``_keep_link``
    writes the URL back over the link run.
    """
    doomed = text.createTextCursorByRange(main_cursor)
    _advance(doomed, len(old), True)  # fails before anything is written
    if not new or old == "\n":
        doomed.setString(new)
        main_cursor.gotoRange(doomed.getEnd(), False)
        return
    url = doomed.getPropertyValue("HyperLinkURL") or ""
    props = hyperlink_fixup.read_link_props(doomed) if url else {}
    added = text.createTextCursorByRange(main_cursor)
    kept_first = 0 if inside_run else 1
    if kept_first:
        _advance(added, 1)
    _insert_keeping_look(text, added, new)  # absorb: added now spans the new text
    _keep_link(text, added, url, props)
    tail = text.createTextCursorByRange(added.getEnd())
    if len(old) > kept_first:
        _advance(tail, len(old) - kept_first, True)
        tail.setString("")
    if kept_first:
        head = text.createTextCursorByRange(main_cursor)
        head.gotoRange(added.getStart(), True)
        head.setString("")
    main_cursor.gotoRange(tail.getEnd(), False)


_HARMLESS_MARKER_PORTIONS = frozenset(("SoftPageBreak", "Bookmark", "Redline"))
_TEXT_HIDING_PORTIONS = frozenset(("ContentControl", "InContentMetadata"))
# sw::mark::ExpandFieldmark (sw/source/core/text/itrform2.cxx) shows a checkbox as U+2610 or U+2612;
# U+2611 is the ticked box a model may type instead.
_BALLOT_BOXES = frozenset("\u2610\u2611\u2612")
_FORM_FIELD_KINDS = frozenset(("TextFieldStartEnd",))


def _ballot_count(text: str) -> int:
    """Return how many ballot boxes (☐ ☑ ☒) *text* holds."""
    return sum(c in _BALLOT_BOXES for c in text)


def _object_in_replace_error(label: str) -> ToolExecutionError:
    return ToolExecutionError(
        f"Cannot replace text across a {label} in place without deleting or corrupting it; "
        "narrow the edit so it stays on one side of that object, or use the dedicated tool.",
        code="OBJECT_IN_REPLACE_RANGE",
    )


def _ambiguous_line_break_error() -> ToolExecutionError:
    return ToolExecutionError(
        "Cannot replace across these paragraphs because one of them contains a manual "
        "line break and the line count changed, so paragraph boundaries are ambiguous; "
        "edit one paragraph at a time or use HTML blocks.",
        code="AMBIGUOUS_LINE_BREAK",
    )


class _TextSegment(NamedTuple):
    runs: list[Any]
    offsets: list[tuple[int, int]]
    start: int
    end: int


class _ObjectBarrier(NamedTuple):
    kind: str
    label: str
    portion: Any
    start: int
    end: int


class _BookmarkSpan(NamedTuple):
    label: str
    start: int
    end: int
    whole: bool = True  # False when one end lies outside this clipped paragraph


class _ParsedPara(NamedTuple):
    para: Any
    portions: list[Any]
    text: str
    segments: list[_TextSegment]
    barriers: list[_ObjectBarrier]
    has_bookmarks: bool = False
    point_bookmark_offsets: frozenset[int] = frozenset()
    range_bookmark_ends: frozenset[int] = frozenset()
    bookmarks: tuple[_BookmarkSpan, ...] = ()
    ends_at_para_end: bool = False


class _SpanOp(NamedTuple):
    segment: _TextSegment | None
    anchor: Any | None
    i1: int
    i2: int
    new_sub: str


class _ParaPlan(NamedTuple):
    parsed: _ParsedPara
    ops: list[_SpanOp]


def _parse_paragraph(
    para: Any,
    portions: list[Any],
    *,
    ends_at_para_end: bool = False,
    field_glyphs: bool = True,
) -> _ParsedPara:
    """Partition *portions* of one clipped paragraph into editable Text segments and object barriers.

    With *field_glyphs* true (default), a ``TextFieldStartEnd`` portion (checkbox or drop-down)
    contributes its shown text; with *field_glyphs* false it counts as zero characters, matching
    ``range.getString()``. The recorded counterpart is ``surgical_replace._block_redline_spans``;
    the two follow different rules on purpose (how the paragraph is enumerated, which objects they
    accept, and whether form-field shown text is counted), so they are not one splitter.
    """
    segments: list[_TextSegment] = []
    barriers: list[_ObjectBarrier] = []
    parts: list[str] = []
    offset = 0
    cur_runs: list[Any] = []
    cur_offsets: list[tuple[int, int]] = []
    cur_start = 0
    has_bookmarks = False
    point_bms: set[int] = set()
    range_bm_ends: set[int] = set()
    bookmarks: list[_BookmarkSpan] = []
    open_bms: dict[str, tuple[str, int]] = {}

    def _flush() -> None:
        nonlocal cur_runs, cur_offsets
        if cur_runs:
            segments.append(_TextSegment(cur_runs, cur_offsets, cur_start, offset))
            cur_runs = []
            cur_offsets = []

    for portion in portions:
        kind = str(portion.getPropertyValue("TextPortionType") or "")
        ptext = _normalize(portion.getString())
        if kind == "Text":
            if ptext:
                if not cur_runs:
                    cur_start = offset
                cur_runs.append(portion)
                cur_offsets.append((offset, offset + len(ptext)))
                parts.append(ptext)
                offset += len(ptext)
        elif kind in _HARMLESS_MARKER_PORTIONS:
            # Zero-length marks (0 chars in getString(), 0 cursor steps in goRight)
            # leave adjacent Text portions in one contiguous editable segment.
            if kind == "Bookmark":
                has_bookmarks = True
                is_collapsed = bool(uno_read(lambda: portion.getPropertyValue("IsCollapsed"), False))
                is_start = bool(uno_read(lambda: portion.getPropertyValue("IsStart"), True))
                if is_collapsed:
                    point_bms.add(offset)
                elif not is_start:
                    range_bm_ends.add(offset)
                classified = classify_portion(portion, kind, single_paragraph=True)
                if classified:
                    bm_obj = classified[0]
                    if is_collapsed:
                        bookmarks.append(_BookmarkSpan(bm_obj.label, offset, offset))
                    elif is_start:
                        open_bms[bm_obj.name] = (bm_obj.label, offset)
                    else:
                        if bm_obj.name in open_bms:
                            label, start_off = open_bms.pop(bm_obj.name)
                            bookmarks.append(_BookmarkSpan(label, start_off, offset))
                        else:
                            bookmarks.append(_BookmarkSpan(bm_obj.label, offset, offset, whole=False))
            continue
        else:
            _flush()
            # SwFormatLineBreak (TextPortionType == "LineBreak") reports "" from
            # SwXTextPortion::getString() while SwASC_AttrIter::OutAttr
            # (sw/source/filter/ascii/ascatr.cxx:151) emits "\n" in range.getString().
            if kind == "LineBreak" and not ptext:
                ptext = "\n"
            if kind == "LineBreak":
                label = "line break (LineBreak)"
            else:
                classified = classify_portion(portion, kind, single_paragraph=True)
                label = classified[0].label if classified else kind
            if kind in ZERO_RANGE_TEXT_PORTIONS and not field_glyphs:
                ptext = ""
            barriers.append(_ObjectBarrier(kind, label, portion, offset, offset + len(ptext)))
            if ptext:
                parts.append(ptext)
                offset += len(ptext)
    for label, start_off in open_bms.values():
        bookmarks.append(_BookmarkSpan(label, start_off, offset, whole=False))
    _flush()
    return _ParsedPara(
        para,
        portions,
        "".join(parts),
        segments,
        barriers,
        has_bookmarks,
        frozenset(point_bms),
        frozenset(range_bm_ends),
        tuple(bookmarks),
        ends_at_para_end,
    )


def _raise_if_spans_cross_range_bookmark(
    bookmarks: Iterable[_BookmarkSpan],
    spans: Sequence[tuple[int, int]],
) -> None:
    """Refuse when *spans* strictly cross both ends of a whole range bookmark.

    ``SequenceMatcher`` can split a wholesale rewrite on accidental matches inside a range
    bookmark; refusing when the resulting spans strictly cross both of its ends catches those
    rewrites even when no single span covers the whole bookmark.
    """
    for bm in bookmarks:
        if (
            bm.whole
            and bm.start < bm.end
            and any(i1 < bm.start < i2 for i1, i2 in spans)
            and any(i1 < bm.end < i2 for i1, i2 in spans)
        ):
            raise _object_in_replace_error(bm.label)


def _check_bookmark_edit_hazard(parsed: _ParsedPara, i1: int, i2: int, new_sub: str) -> None:
    """Refuse a plain-text edit span that deletes or strictly crosses over a bookmark.

    Point bookmarks follow Writer's half-open deletion rule (``isDeleteMark``,
    ``lcl_GreaterThan`` / ``lcl_Lower`` in ``sw/source/core/doc/docbm.cxx:61-83, 994-995``):
    ``i1 <= bm.start < i2`` deletes the mark, while ``bm.start == i2`` survives unless ``i2``
    is the paragraph end (``parsed.ends_at_para_end`` and ``i2 == len(parsed.text)``). A mark
    at offset ``b`` survives a non-empty replacement only when the run starting at ``b`` still
    gets replacement text (``b - i1 < len(new_sub)``).
    """
    end_is_para_end = parsed.ends_at_para_end and i2 == len(parsed.text)
    for bm in parsed.bookmarks:
        # Partial spans have their other end outside this clip: port enumeration includes marks at
        # both clip edges (unoportenum.cxx:599-607), so an in-clip edit only shrinks the bookmark.
        if not bm.whole:
            continue
        if bm.start == bm.end:
            if i1 < i2 and (
                (i1 <= bm.start < i2 and bm.start - i1 >= len(new_sub))
                or (not new_sub and end_is_para_end and bm.start == i2)
            ):
                raise _object_in_replace_error(bm.label)
        else:
            if not new_sub and i1 <= bm.start and bm.end <= i2:
                raise _object_in_replace_error(bm.label)
            if i1 < bm.start and bm.end < i2:
                raise _object_in_replace_error(bm.label)


def _enumerate_parsed_paragraphs(
    text: Any, target_range: Any, *, field_glyphs: bool = True
) -> list[_ParsedPara] | None:
    """Enumerate clipped paragraphs and portions of *target_range*, or None if unreadable.

    Enumerates through ``enumerable_range(target_range)`` so a cell ``findFirst`` hit yields
    the cell's paragraphs rather than the outer ``TextTable`` and a paragraph object yields
    itself rather than its portions.
    """
    parsed: list[_ParsedPara] = []
    try:
        elems = list(iter_elements(enumerable_range(target_range).createEnumeration()))
        last_at_end = uno_read(
            lambda: bool(text.createTextCursorByRange(target_range.getEnd()).isEndOfParagraph()), False
        )
        for idx, elem in enumerate(elems):
            if supports_service(elem, "com.sun.star.text.TextTable"):
                raise _object_in_replace_error("TextTable")
            portions = list(iter_elements(elem.createEnumeration()))
            at_end = True if idx < len(elems) - 1 else last_at_end
            parsed.append(_parse_paragraph(elem, portions, ends_at_para_end=at_end, field_glyphs=field_glyphs))
    except ToolExecutionError:
        raise
    except Exception as exc:
        reraise_if_disposed(exc)
        return None
    return parsed or None


def _common_affix_lengths(old: str, new: str) -> tuple[int, int]:
    """Return ``(prefix, suffix)`` character counts shared by *old* and *new* without overlap."""
    old_len = len(old)
    new_len = len(new)
    limit = min(old_len, new_len)
    cp = 0
    while cp < limit and old[cp] == new[cp]:
        cp += 1
    cs = 0
    while cs < limit - cp and old[old_len - 1 - cs] == new[new_len - 1 - cs]:
        cs += 1
    return cp, cs


def _changed_spans(old_text: str, new_text: str) -> Iterator[tuple[int, int, int, int]]:
    """Yield ``(i1, i2, j1, j2)`` for each non-equal opcode of *old_text* -> *new_text*
    after trimming the common prefix and suffix (offsets are into the untrimmed strings).
    """
    cp, cs = _common_affix_lengths(old_text, new_text)
    old_mid = old_text[cp : len(old_text) - cs]
    new_mid = new_text[cp : len(new_text) - cs]
    matcher = difflib.SequenceMatcher(None, old_mid, new_mid, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            yield i1 + cp, i2 + cp, j1 + cp, j2 + cp


def _covers_note(barrier: _ObjectBarrier, i1: int, i2: int) -> bool:
    """True when the changed span ``[i1, i2)`` covers all of a footnote or endnote barrier.

    ``lcl_ExportHints`` emits ``RES_TXTATR_FTN`` as ``PORTION_FOOTNOTE`` (``"Footnote"`` in
    ``SwXTextPortion::getTextPortionType``, ``sw/source/core/unocore/unoportenum.cxx`` /
    ``unoport.cxx``), which is the same portion type for footnotes and endnotes.
    """
    return barrier.kind == "Footnote" and i1 < i2 and i1 <= barrier.start and barrier.end <= i2


def _barrier_hit(barrier: _ObjectBarrier, i1: int, i2: int, new_sub: str) -> bool:
    """True when the changed span ``[i1, i2) -> new_sub`` crosses, modifies, or writes at *barrier*.

    A non-empty barrier is hit by any overlap or interior insert. A zero-width barrier is hit when
    a span strictly crosses it, and a zero-width ``TextFieldStartEnd`` barrier is also hit when
    non-empty *new_sub* lands at its offset, because typed text there reads as a new value for the
    checkbox or drop-down rather than changing the field.
    """
    if barrier.end > barrier.start:
        return (i1 < barrier.end and barrier.start < i2) or (i1 == i2 and barrier.start < i1 < barrier.end)
    if barrier.kind == "TextFieldStartEnd" and new_sub and i1 <= barrier.start <= i2:
        return True
    return i1 < barrier.start < i2


def _plan_paragraph_edits(
    parsed: _ParsedPara,
    new_text: str,
    doomed: list[Any] | None = None,
    *,
    edit_span: tuple[int, int] | None = None,
) -> _ParaPlan:
    """Plan untracked edits for one paragraph without mutating the document.

    With *edit_span* ``(start, end)``, *new_text* replaces only ``parsed.text[start:end]`` via
    ``_changed_spans`` shifted by *start* (skipping the plain-paragraph whole-span shortcut) so
    no edit can fall outside that slice.

    Raises ``ToolExecutionError`` (``OBJECT_IN_REPLACE_RANGE``) naming the object when a changed
    span crosses or modifies a non-text object barrier, when new text is written at a zero-width
    checkbox or drop-down (``_barrier_hit``), including into an empty paragraph holding one, when
    a span would delete or strictly cross a bookmark (``_check_bookmark_edit_hazard``), or when
    the planned spans together cross both ends of a range bookmark. When *doomed* is a list and a
    changed span covers a whole footnote or endnote barrier (``_covers_note``) without hitting
    any other barrier, the note portion is appended to *doomed* and no span op is planned for
    that span so the caller can delete the note(s) and plan again.
    """
    if edit_span is None:
        old_text = parsed.text
        if old_text == new_text:
            return _ParaPlan(parsed, [])
        if not old_text:
            for barrier in parsed.barriers:
                if _barrier_hit(barrier, 0, 0, new_text):
                    raise _object_in_replace_error(barrier.label)
            anchor = parsed.portions[0].getStart() if parsed.portions else parsed.para.getStart()
            return _ParaPlan(parsed, [_SpanOp(None, anchor, 0, 0, new_text)])
        if not parsed.barriers and not parsed.has_bookmarks:
            # Plain paragraph without bookmarks or object barriers: map runs by position in one span.
            # Bookmarked paragraphs go through SequenceMatcher below so separate edits stay separate
            # ops and do not shift inline formatting across unchanged text.
            return _ParaPlan(parsed, [_SpanOp(parsed.segments[0], None, 0, len(old_text), new_text)])
        span_offset = 0
        span_old = old_text
    else:
        span_offset, span_end = edit_span
        span_old = parsed.text[span_offset:span_end]

    # Trim common prefix/suffix first so unchanged runs around a range bookmark stay
    # untouched and edits inside the bookmark keep its full extent.
    ops: list[_SpanOp] = []
    for i1, i2, j1, j2 in _changed_spans(span_old, new_text):
        i1 += span_offset
        i2 += span_offset
        new_sub = new_text[j1:j2]
        notes: list[Any] = []
        for barrier in parsed.barriers:
            if not _barrier_hit(barrier, i1, i2, new_sub):
                continue
            if doomed is not None and _covers_note(barrier, i1, i2):
                notes.append(barrier.portion)
            else:
                raise _object_in_replace_error(barrier.label)
        if doomed is not None and notes:
            doomed.extend(notes)
            continue
        # Per-op hazard checks refuse a rewrite whose own deletion would remove a mark, matching that deletion sent alone.
        _check_bookmark_edit_hazard(parsed, i1, i2, new_sub)
        if i1 < i2:
            owner = next((s for s in parsed.segments if s.start <= i1 and i2 <= s.end), None)
            if owner is None:
                raise _object_in_replace_error(parsed.barriers[0].label)
            ops.append(_SpanOp(owner, None, i1, i2, new_sub))
        else:
            owner = next((s for s in parsed.segments if s.start <= i1 <= s.end), None)
            if owner is not None:
                ops.append(_SpanOp(owner, None, i1, i2, new_sub))
            else:
                after_b = next((b for b in parsed.barriers if b.end == i1), None)
                if after_b is not None:
                    anchor = after_b.portion.getEnd()
                else:
                    before_b = next((b for b in parsed.barriers if b.start == i1), parsed.barriers[0])
                    anchor = before_b.portion.getStart()
                ops.append(_SpanOp(None, anchor, i1, i2, new_sub))
    _raise_if_spans_cross_range_bookmark(parsed.bookmarks, [(op.i1, op.i2) for op in ops])
    ops.reverse()
    return _ParaPlan(parsed, ops)


def _apply_span_op(
    text: Any,
    old_text: str,
    op: _SpanOp,
    *,
    point_bookmark_offsets: frozenset[int] = frozenset(),
    range_bookmark_ends: frozenset[int] = frozenset(),
) -> None:
    """Apply one planned edit inside a contiguous Text segment (or at a collapsed anchor)."""
    if op.segment is None:
        cur = text.createTextCursorByRange(op.anchor)
        text.insertString(cur, op.new_sub, False)
        return

    runs = op.segment.runs
    run_offsets = op.segment.offsets
    i1, i2, new_sub = op.i1, op.i2, op.new_sub

    if i1 == i2:
        if i1 > run_offsets[0][0]:
            idx = next(k for k, (rs, re_) in enumerate(run_offsets) if rs < i1 <= re_)
            r_start, r_end = run_offsets[idx]
            local_pos = i1 - r_start
            cur = text.createTextCursorByRange(runs[idx].getStart())
            near_point_bm = not point_bookmark_offsets.isdisjoint((i1 - 1, i1))
            url = runs[idx].getPropertyValue("HyperLinkURL") or ""
            at_link_end = i1 == r_end and bool(url)
            at_range_end = i1 == r_end and i1 in range_bookmark_ends and i1 < len(old_text)
            is_punct_end = bool(new_sub) and not is_word_char(new_sub[0]) and (at_link_end or at_range_end)
            if near_point_bm or is_punct_end:
                # Bare insertString keeps a collapsed mark at i1 in front of the new text
                # (SwTextNode::Update, sw/source/core/txtnode/ndtxt.cxx:1504-1540, i#29942) and
                # avoids deleting a neighbour character at i1 - 1 or i1 (isDeleteMark,
                # docbm.cxx:975-995). At a link end or interior range-bookmark end, punctuation
                # or whitespace stays outside the mark, while a letter, digit or combining mark
                # (search_normalize.is_word_char) continues a link via _keep_link (known gap: a
                # word continuation at a range-bookmark end next to a point mark also stays
                # outside the range mark).
                _advance(cur, local_pos)
                if at_link_end and new_sub and is_word_char(new_sub[0]):
                    props = hyperlink_fixup.read_link_props(runs[idx])
                    text.insertString(cur, new_sub, True)
                    _keep_link(text, cur, url, props)
                else:
                    text.insertString(cur, new_sub, False)
                return
            if local_pos > 1:
                _advance(cur, local_pos - 1)
            prev_ch = old_text[i1 - 1]
            _replace_run_text(text, cur, prev_ch, prev_ch + new_sub, inside_run=local_pos > 1)
        else:
            cur = text.createTextCursorByRange(runs[0].getStart())
            if i1 in point_bookmark_offsets:
                text.insertString(cur, new_sub, False)
                return
            first_ch = old_text[i1]
            _replace_run_text(text, cur, first_ch, new_sub + first_ch, inside_run=False)
        return

    first = next(k for k, (_start, re_) in enumerate(run_offsets) if re_ > i1)
    last = max(k for k, (rs, _end) in enumerate(run_offsets) if rs < i2)
    main_cursor = text.createTextCursorByRange(runs[first].getStart())
    for idx in range(first, last + 1):
        r_start, r_end = run_offsets[idx]
        seg_start = max(r_start, i1)
        seg_end = min(r_end, i2)
        rel = seg_start - i1
        seg_len = seg_end - seg_start
        # The last overlapping run absorbs any extra replacement length, keeping its formatting.
        rep = new_sub[rel : rel + seg_len] if idx < last else new_sub[rel:]
        old_seg = old_text[seg_start:seg_end]
        if seg_start > r_start:
            _advance(main_cursor, seg_start - r_start)
        if old_seg == rep:
            _advance(main_cursor, seg_len)
        else:
            p, s = _common_affix_lengths(old_seg, rep)
            if p == seg_len and not s and not is_word_char(rep[seg_len]) and runs[idx].getPropertyValue("HyperLinkURL"):
                _advance(main_cursor, seg_len)
                text.insertString(main_cursor, rep[seg_len:], False)
            else:
                if p + s == seg_len:
                    if p:
                        p -= 1
                    else:
                        s -= 1
                if p:
                    _advance(main_cursor, p)
                # MarkManager::deleteMarks (sw/source/core/doc/docbm.cxx:994-995) deletes a point
                # bookmark when a deletion starts at its exact offset. Inserting at the mark first
                # (inside_run=True) keeps the mark before the inserted text and shifts the old text
                # strictly past it before deletion.
                at_point_bm = (seg_start + p) in point_bookmark_offsets
                _replace_run_text(
                    text,
                    main_cursor,
                    old_seg[p : seg_len - s],
                    rep[p : len(rep) - s],
                    inside_run=(seg_start + p > r_start) or at_point_bm,
                )
                if s:
                    _advance(main_cursor, s)
        if idx < last and r_end > seg_end:
            _advance(main_cursor, r_end - seg_end)


def _apply_para_plan(text: Any, plan: _ParaPlan) -> None:
    for op in plan.ops:
        _apply_span_op(
            text,
            plan.parsed.text,
            op,
            point_bookmark_offsets=plan.parsed.point_bookmark_offsets,
            range_bookmark_ends=plan.parsed.range_bookmark_ends,
        )


# SequenceMatcher.ratio() is quadratic in paragraph length, and _pair_replace_block runs on
# Writer's main thread for both recorded and untracked multi-paragraph pairing. Above this
# combined length, quick_ratio() stays O(n) while still separating a short heading from an
# edited body, avoiding multi-second main-thread stalls on both paths.
_PAIR_EXACT_RATIO_MAX_CHARS = 2000


def _pair_replace_block(old_slice: list[str], new_slice: list[str]) -> list[tuple[int, int]]:
    """Order-preserving max-similarity pairing of ``min(len(old_slice), len(new_slice))`` items.

    Keeps an edited body paragraph paired with itself (preserving its paragraph style) when
    a neighbouring heading or paragraph is dropped or inserted inside the same replace block.
    """
    m, n = len(old_slice), len(new_slice)
    # When m*n > 100, pair by position: the DP below makes up to one ratio call per (old, new) pair.
    if m == n or m * n > 100:
        return [(idx, idx) for idx in range(min(m, n))]
    swapped = n > m
    longer, shorter = (new_slice, old_slice) if swapped else (old_slice, new_slice)
    L, S = len(longer), len(shorter)
    # dp[a][b]: best total similarity matching shorter[:b] into longer[:a] (b <= a).
    dp: list[list[float]] = [[-1.0] * (S + 1) for _row in range(L + 1)]
    take: list[list[bool]] = [[False] * (S + 1) for _row in range(L + 1)]
    for a in range(L + 1):
        dp[a][0] = 0.0
    for a in range(1, L + 1):
        for b in range(1, min(a, S) + 1):
            left, right = longer[a - 1], shorter[b - 1]
            matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
            ratio = (
                matcher.quick_ratio()
                if len(left) + len(right) > _PAIR_EXACT_RATIO_MAX_CHARS
                else matcher.ratio()
            )
            best_match = dp[a - 1][b - 1] + ratio
            best_skip = dp[a - 1][b] if a > b else -1.0
            if best_match >= best_skip:
                dp[a][b] = best_match
                take[a][b] = True
            else:
                dp[a][b] = best_skip
    pairs: list[tuple[int, int]] = []
    a, b = L, S
    while b > 0:
        if take[a][b]:
            pairs.append((b - 1, a - 1) if swapped else (a - 1, b - 1))
            a -= 1
            b -= 1
        else:
            a -= 1
    pairs.reverse()
    return pairs


class _ParaPairing(NamedTuple):
    edits: dict[int, str]                 # old paragraph index -> its new text (may equal the old text)
    deletes: set[int]                     # old paragraphs with no new line
    inserts_before: dict[int, list[str]]  # new paragraphs before this old index (len(paras) = after the last)


def _pair_paragraphs(para_texts: list[str], new_text: str) -> _ParaPairing | None:
    """Pair old paragraph texts with lines of *new_text*.

    Unchanged leading and trailing paragraphs are matched first (including any embedded manual
    line breaks). When any remaining old paragraph holds a manual line break, lines are dealt
    out by position if total line counts match and ``None`` is returned otherwise, because
    ``getString()`` reads both paragraph breaks and manual line breaks as ``"\\n"``. Otherwise
    ``difflib`` plus ``_pair_replace_block`` keep an edited paragraph in its slot.
    """
    count = len(para_texts)
    line_counts = [t.count("\n") + 1 for t in para_texts]
    new_lines = new_text.split("\n")

    # Trim unchanged leading and trailing paragraphs first (matching each paragraph's own
    # embedded soft breaks verbatim) so an untouched paragraph containing Shift+Enter breaks
    # does not block merging or splitting later paragraphs.
    lead_p = 0
    lead_l = 0
    while lead_p < count:
        sub = para_texts[lead_p].split("\n")
        if new_lines[lead_l : lead_l + len(sub)] == sub:
            lead_p += 1
            lead_l += len(sub)
        else:
            break
    trail_p = 0
    trail_l = 0
    while lead_p + trail_p < count:
        sub = para_texts[count - 1 - trail_p].split("\n")
        rem_end = len(new_lines) - trail_l
        if rem_end - len(sub) >= lead_l and new_lines[rem_end - len(sub) : rem_end] == sub:
            trail_p += 1
            trail_l += len(sub)
        else:
            break

    mid_start = lead_p
    mid_end = count - trail_p
    old_mid = para_texts[mid_start:mid_end]
    mid_new = new_lines[lead_l : len(new_lines) - trail_l]

    if any("\n" in t for t in old_mid):
        if sum(line_counts) != len(new_lines):
            return None
        positional: dict[int, str] = {}
        off = 0
        for idx, lc in enumerate(line_counts):
            positional[idx] = "\n".join(new_lines[off : off + lc])
            off += lc
        return _ParaPairing(positional, set(), {})

    edits: dict[int, str] = {}
    deletes: set[int] = set()
    inserts_before: dict[int, list[str]] = {}

    matcher = difflib.SequenceMatcher(None, old_mid, mid_new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "delete":
            deletes.update(range(mid_start + i1, mid_start + i2))
        elif tag == "insert":
            inserts_before.setdefault(mid_start + i1, []).extend(mid_new[j1:j2])
        else:  # replace
            pairs = _pair_replace_block(old_mid[i1:i2], mid_new[j1:j2])
            matched_old = {a for a, _b in pairs}
            for a in range(i2 - i1):
                if a not in matched_old:
                    deletes.add(mid_start + i1 + a)
            next_new = 0
            for a, b in pairs:
                if b > next_new:
                    inserts_before.setdefault(mid_start + i1 + a, []).extend(
                        mid_new[j1 + next_new : j1 + b]
                    )
                edits[mid_start + i1 + a] = mid_new[j1 + b]
                next_new = b + 1
            if next_new < j2 - j1:
                inserts_before.setdefault(mid_start + i2, []).extend(
                    mid_new[j1 + next_new : j2]
                )
    return _ParaPairing(edits, deletes, inserts_before)


class _ClippedParas(NamedTuple):
    """Paragraphs of a multi-paragraph range, clipped to *target_range* at both ends.

    Bounds are read when asked for, because inserting a paragraph break at a paragraph's end
    moves its ``SwXParagraph`` to the new paragraph after it
    (``SwTextNode::SplitContentNode``, ``sw/source/core/txtnode/ndtxt.cxx``). The last clipped
    end must grow over an insert at its position, which holds for text cursors
    (``SwContentIndexReg::Update``, ``sw/source/core/bastyp/index.cxx``; a mark-backed
    ``SwXTextRange`` would not move, ``SwTextNode::Update``, ``ndtxt.cxx``), so a trailing
    insert lands after an edited last paragraph's new text. Paragraph text is read through a
    cursor from ``span()`` because ``SwXParagraph::getString``
    (``sw/source/core/unocore/unoparagraph.cxx``) returns the whole paragraph even when the
    range clips it.
    """

    target_range: Any
    paras: list[Any]

    def start(self, idx: int) -> Any:
        return self.target_range.getStart() if idx == 0 else self.paras[idx].getStart()

    def end(self, idx: int) -> Any:
        return self.target_range.getEnd() if idx == len(self.paras) - 1 else self.paras[idx].getEnd()

    def span(self, text: Any, idx: int) -> Any:
        cur = text.createTextCursorByRange(self.start(idx))
        cur.gotoRange(self.end(idx), True)
        return cur


def _insert_new_paragraphs(
    text: Any,
    clipped: _ClippedParas,
    inserts_before: dict[int, list[str]],
    *,
    first_empty_text: str = "",
) -> None:
    """Insert new paragraphs in reverse boundary order while existing clipped ends are intact.

    *first_empty_text* is written after the last new break at ``pos == 0`` for an empty first
    paragraph (see the caller in ``_replace_untracked_multi_para``).
    """
    for pos in sorted(inserts_before, reverse=True):
        lines = inserts_before[pos]
        if pos > 0:
            ins_cur = text.createTextCursorByRange(clipped.end(pos - 1))
            for line in lines:
                text.insertControlCharacter(ins_cur, PARAGRAPH_BREAK, False)
                if line:
                    text.insertString(ins_cur, line, False)
        else:
            ins_cur = text.createTextCursorByRange(clipped.start(0))
            for line in lines:
                if line:
                    text.insertString(ins_cur, line, False)
                text.insertControlCharacter(ins_cur, PARAGRAPH_BREAK, False)
            if first_empty_text:
                text.insertString(ins_cur, first_empty_text, False)


def _removed_paragraph_spans(
    text: Any, clipped: _ClippedParas, deletes: set[int]
) -> Iterator[Any]:
    """Yield one cursor per contiguous run of removed paragraphs, last run first.

    Each cursor is built when yielded (after the caller has processed the previous run).
    """
    sorted_deletes = sorted(deletes)
    runs_to_delete: list[tuple[int, int]] = []
    for idx in sorted_deletes:
        if runs_to_delete and idx == runs_to_delete[-1][1] + 1:
            runs_to_delete[-1] = (runs_to_delete[-1][0], idx)
        else:
            runs_to_delete.append((idx, idx))
    for d_start, d_end in reversed(runs_to_delete):
        if d_start > 0:
            del_cur = text.createTextCursorByRange(clipped.end(d_start - 1))
            del_cur.gotoRange(clipped.end(d_end), True)
        else:
            del_cur = text.createTextCursorByRange(clipped.start(0))
            del_cur.gotoRange(clipped.start(d_end + 1), True)
        yield del_cur


def _kept_object_label(parsed: _ParsedPara, delete_notes: bool) -> str | None:
    """First barrier or bookmark label that prevents erasing *parsed*, or None.

    When *delete_notes* is True, ``Footnote`` barriers (footnotes and endnotes) are skipped
    because erasing the paragraph deletes their anchor characters cleanly via
    ``SwTextNode::EraseText`` (``sw/source/core/txtnode/ndtxt.cxx``).
    """
    for barrier in parsed.barriers:
        if delete_notes and barrier.kind == "Footnote":
            continue
        return barrier.label
    if parsed.bookmarks:
        return parsed.bookmarks[0].label
    return None


def _note_portions(paras: Iterable[_ParsedPara]) -> list[Any]:
    """Return every ``Footnote`` barrier portion in *paras*."""
    return [b.portion for p in paras for b in p.barriers if b.kind == "Footnote"]


def _iter_para_offsets(parsed_paras: Iterable[_ParsedPara]) -> Iterator[tuple[int, _ParsedPara]]:
    """Yield ``(start_offset, para)`` for each paragraph in the ``"\\n"``-joined text."""
    offset = 0
    for para in parsed_paras:
        yield offset, para
        offset += len(para.text) + 1


def _joined_barriers(parsed_paras: Iterable[_ParsedPara], kind: str) -> list[_ObjectBarrier]:
    """Return every *kind* barrier in *parsed_paras* with offsets in the ``"\\n"``-joined text."""
    return [
        b._replace(start=b.start + offset, end=b.end + offset)
        for offset, para in _iter_para_offsets(parsed_paras)
        for b in para.barriers
        if b.kind == kind
    ]


def _drop_barrier_text(joined: str, barriers: list[_ObjectBarrier]) -> str:
    """Return *joined* without the spans of *barriers* (in offset order, as ``_joined_barriers`` returns them)."""
    parts: list[str] = []
    pos = 0
    for barrier in barriers:
        if barrier.start > pos:
            parts.append(joined[pos : barrier.start])
        if barrier.end > pos:
            pos = barrier.end
    parts.append(joined[pos:])
    return "".join(parts)


def _field_gap_bounds(fields: Sequence[_ObjectBarrier], length: int) -> list[tuple[int, int]]:
    """Return ``(start, end)`` of the text gap before each field in *fields* and after the last, in a text of *length*."""
    return list(zip([0] + [f.end for f in fields], [f.start for f in fields] + [length]))


def _anchored_gap_texts(joined: str, fields: list[_ObjectBarrier], new_text: str) -> list[str] | None:
    """Split *new_text* at each field's shown text, found in field order, or return ``None``.

    Used when the diff of *joined* against *new_text* hits a field, for example when a word moves
    across a checkbox. Returns ``None`` unless the split leaves no doubt about where each field
    sits: every shown text is non-empty and absent from the old gaps, each field stays in its
    paragraph (a recorded split or join around a fieldmark has not been proven to survive Accept,
    Reject, and export), a shown text that starts or ends with a letter or digit is not glued to
    one (so ``Yesterday`` cannot anchor a ``Yes`` drop-down), no new gap holds a field's shown
    text, and the new gaps hold no more ballot boxes than the old ones. Because each field's exact
    shown text sits at its slot, a checkbox state never changes.
    """
    old_gaps = [joined[a:b] for a, b in _field_gap_bounds(fields, len(joined))]
    shown = [joined[f.start : f.end] for f in fields]
    pieces: list[str] = []
    pos = 0
    for field, label in zip(fields, shown):
        at = new_text.find(label, pos) if label and not any(label in g for g in old_gaps) else -1
        end = at + len(label)
        if (
            at < 0
            or new_text.count("\n", 0, at) != joined.count("\n", 0, field.start)
            or (label[0].isalnum() and at > 0 and new_text[at - 1].isalnum())
            or (label[-1].isalnum() and end < len(new_text) and new_text[end].isalnum())
        ):
            return None
        pieces.append(new_text[pos:at])
        pos = end
    pieces.append(new_text[pos:])
    if any(label in p for label in shown for p in pieces) or _ballot_count("".join(pieces)) > _ballot_count("".join(old_gaps)):
        return None
    return pieces


def _field_gap_texts(
    joined: str,
    fields: list[_ObjectBarrier],
    new_text: str,
    *,
    bookmarks: Sequence[_BookmarkSpan] = (),
) -> list[str] | None:
    """Split *new_text* into one gap string before each field in *fields* and one after the last.

    *joined* and *bookmarks* use ``_iter_para_offsets`` offsets. Returns ``len(fields) + 1`` gap
    strings when *new_text* keeps every field's shown text in place: an insertion right before a
    field's shown text lands in the gap before it, and one right after lands in the gap after it.
    When a changed span hits a field (such as a word moved across it) without writing
    non-whitespace text over a non-ballot field's slot (new words over a drop-down's slot mean
    its entry changed, and anchoring would keep the stale value), ``_anchored_gap_texts`` first
    tries to anchor every field in order; if that succeeds, the per-gap changed spans are checked
    against *bookmarks* and the split pieces are returned. Otherwise, returns ``None`` when a
    field is
    left out, its shown text changed, text is written at a zero-width field, or anchoring is
    ambiguous. Raises ``ToolExecutionError`` (``OBJECT_IN_REPLACE_RANGE``) when a ballot box is
    written over a checkbox's glyph, because LibreOffice records no tracked change for checkbox
    state (``CheckboxFieldmark::SetChecked``, ``sw/source/core/crsr/bookmark.cxx``); when a field
    cannot be anchored while *new_text* keeps a ballot box beyond literal ones outside *fields*,
    because falling back to ``getString()`` drops the fieldmark and would type the glyph as
    literal text (deleting the real checkbox on Accept when recording); or when the changed spans
    cross both ends of a whole range bookmark in *bookmarks*.
    """
    spans = list(_changed_spans(joined, new_text))
    hits = [
        (f, new_text[j1:j2])
        for i1, i2, j1, j2 in spans
        for f in fields
        if _barrier_hit(f, i1, i2, new_text[j1:j2])
    ]
    if (
        hits
        and all(
            joined[f.start : f.end] in _BALLOT_BOXES or not new_sub.strip()
            for f, new_sub in hits
        )
        and (anchored := _anchored_gap_texts(joined, fields, new_text)) is not None
    ):
        # Each gap is written as its own block, so check per-gap spans rather than the whole-text diff.
        _raise_if_spans_cross_range_bookmark(
            bookmarks,
            [
                (i1 + a, i2 + a)
                for (a, b), piece in zip(_field_gap_bounds(fields, len(joined)), anchored)
                for i1, i2, _j1, _j2 in _changed_spans(joined[a:b], piece)
            ],
        )
        return anchored
    for f, new_sub in hits:
        if joined[f.start:f.end] in _BALLOT_BOXES and not _BALLOT_BOXES.isdisjoint(new_sub):
            raise _object_in_replace_error(f.label)
    if hits:
        # Returning None hands the edit to fallback planners that diff against getString(),
        # which drops fieldmarks, so any ballot box beyond pre-existing literal ones would
        # land as typed text (and delete the real checkbox on Accept while recording).
        if any(joined[f.start:f.end] in _BALLOT_BOXES for f in fields) and (
            _ballot_count(new_text) > _ballot_count(_drop_barrier_text(joined, fields))
        ):
            target = next(
                (f for f, _sub in hits if joined[f.start:f.end] in _BALLOT_BOXES),
                hits[0][0],
            )
            raise _object_in_replace_error(target.label)
        return None
    _raise_if_spans_cross_range_bookmark(bookmarks, [(i1, i2) for i1, i2, _j1, _j2 in spans])
    pieces: list[str] = []
    pos = 0
    for f in fields:
        start = f.start + sum((j2 - j1) - (i2 - i1) for i1, i2, j1, j2 in spans if i2 <= f.start)
        pieces.append(new_text[pos:start])
        pos = start + f.end - f.start
    pieces.append(new_text[pos:])
    return pieces


def form_field_gaps(
    target_range: Any, new_text: str, *, untracked: bool
) -> list[tuple[Any, str]] | None:
    """Return changed ``(gap_cursor, gap_text)`` pairs around shown checkboxes and drop-downs, or ``None``.

    ``SwXTextPortion::getString`` (``sw/source/core/unocore/unoport.cxx``) expands a
    ``TextFieldStartEnd`` portion via ``sw::mark::ExpandFieldmark``
    (``sw/source/core/text/itrform2.cxx``), while ``target_range.getString()`` drops
    ``CH_TXT_ATR_FORMELEMENT`` (``OutASC_SwTextNode``, ``sw/source/filter/ascii/ascatr.cxx``).
    When *target_range* holds checkboxes or drop-downs and *new_text* keeps every field's shown
    text (in place, or with words moved across it when every field's shown text can be found
    once, in order, in its own paragraph), returns each changed text gap around them as a
    field-free cursor paired with its replacement text; an empty list means every field was
    echoed and nothing changed. Returns ``None`` when *target_range* holds no form field, when
    its portion text does not reconcile with ``getString()``, or when *new_text* leaves a field
    out, changes a non-ballot field entry, or cannot anchor the fields unambiguously. Raises
    ``OBJECT_IN_REPLACE_RANGE`` when *new_text* writes a ballot box over a checkbox's glyph,
    keeps a ballot glyph beyond literal ones while a field cannot be anchored, or when
    *untracked* is true and the changed spans cross both ends of a whole range bookmark.
    """
    text = target_range.getText()
    # Enumerate a cursor on *text* because a findFirst range in a table cell enumerates as its
    # outer TextTable (see _enumerate_parsed_paragraphs).
    if not record_changes.range_portions(text.createTextCursorByRange(target_range), _FORM_FIELD_KINDS):
        return None
    parsed = _enumerate_parsed_paragraphs(text, target_range) or []
    fields = _joined_barriers(parsed, "TextFieldStartEnd")
    joined = "\n".join(p.text for p in parsed)
    if not fields or _drop_barrier_text(joined, fields) != _normalize(target_range.getString()):
        return None
    bookmarks = (
        [
            bm._replace(start=bm.start + offset, end=bm.end + offset)
            for offset, para in _iter_para_offsets(parsed)
            for bm in para.bookmarks
        ]
        if untracked
        else ()
    )
    pieces = _field_gap_texts(joined, fields, _normalize(new_text), bookmarks=bookmarks)
    if pieces is None:
        return None
    starts = [target_range.getStart()] + [f.portion.getEnd() for f in fields]
    ends = [f.portion.getStart() for f in fields] + [target_range.getEnd()]
    olds = [joined[a:b] for a, b in _field_gap_bounds(fields, len(joined))]
    gaps: list[tuple[Any, str]] = []
    for start, end, old, new in zip(starts, ends, olds, pieces):
        if new != old:
            gap = text.createTextCursorByRange(start)
            gap.gotoRange(end, True)
            gaps.append((gap, new))
    return gaps


def _note_labels(portions: Iterable[Any]) -> list[str]:
    """Return ``note_label`` for each ``Footnote`` portion; call before deleting any anchor."""
    return [note_label(p.getPropertyValue("Footnote")) for p in portions]


def _replace_untracked_multi_para(
    text: Any,
    target_range: Any,
    parsed_paras: list[_ParsedPara],
    new_text: str,
    deleted_notes: list[str] | None = None,
    before_write: Callable[[], None] | None = None,
) -> list[Any]:
    """Replace a multi-paragraph range untracked, keeping paragraph breaks, styles, and objects.

    A write that would lose a paragraph's direct break or page style is refused.

    When *deleted_notes* is a list, notes covered by a changed span or deleted paragraph are
    allowed: if any surviving paragraph covers a note, returns the note portions the caller must
    delete before re-planning (including notes in deleted paragraphs) without mutating; otherwise
    records any deleted-paragraph or emptied-range note labels in *deleted_notes*, applies the
    replace, and returns ``[]``.
    """
    allow_notes = deleted_notes is not None
    if not new_text:
        for p in parsed_paras:
            if (label := _kept_object_label(p, allow_notes)) is not None:
                raise _object_in_replace_error(label)
        raise_if_breaks_dropped([p.para for p in parsed_paras[1:]])
        if before_write is not None:
            before_write()
        if deleted_notes is not None:
            deleted_notes.extend(_note_labels(_note_portions(parsed_paras)))
        guarded, guard = guard_whole_text(text, target_range)
        clear_range_keeping_para_objects(text, text.createTextCursorByRange(guarded))
        if guard is not None:
            drop_guard_paragraph(text, guard)
        return []

    pairing = _pair_paragraphs([p.text for p in parsed_paras], new_text)
    if pairing is None:
        raise _ambiguous_line_break_error()

    doomed: list[Any] | None = [] if allow_notes else None
    edits = {idx: _plan_paragraph_edits(parsed_paras[idx], line, doomed) for idx, line in pairing.edits.items()}

    # Pre-flight validate every deleted paragraph before any mutation.
    for idx in sorted(pairing.deletes):
        if (label := _kept_object_label(parsed_paras[idx], allow_notes)) is not None:
            raise _object_in_replace_error(label)
    # The first paragraph's break always stays. When that paragraph is removed, the first surviving
    # one takes its direct break and page style (sw_JoinText, sw/source/core/doc/docedt.cxx), so the
    # survivor's own are lost unless they are the same.
    kept = next(idx for idx in range(len(parsed_paras)) if idx not in pairing.deletes)
    lost = pairing.deletes - {0}
    if kept and direct_para_values(parsed_paras[kept].para, BREAK_CHECK_PROPS) != direct_para_values(
        parsed_paras[0].para, BREAK_CHECK_PROPS
    ):
        lost.add(kept)
    raise_if_breaks_dropped([parsed_paras[idx].para for idx in sorted(lost)])
    gone = _note_portions(parsed_paras[idx] for idx in sorted(pairing.deletes))
    if doomed:
        # The caller deletes the returned portions and re-plans with deleted_notes=None;
        # include notes in deleted paragraphs here too so the second pass does not refuse them.
        return doomed + gone
    if before_write is not None:
        before_write()
    if deleted_notes is not None:
        deleted_notes.extend(_note_labels(gone))

    clipped = _ClippedParas(target_range, [p.para for p in parsed_paras])

    # When an empty first paragraph gets both new paragraphs before it and replacement text,
    # write that text right after the last break at pos 0: SwTextNode::SplitContentNode leaves
    # the empty portion's start anchor before the new breaks, while writing edits[0] first pushes
    # target_range.getStart() past the inserted text so pos == 0 splits at its end instead.
    first_empty_text = ""
    if 0 in pairing.inserts_before and 0 in edits and not parsed_paras[0].text:
        edits.pop(0)
        first_empty_text = pairing.edits[0]

    # 1. Insert new paragraphs first (reverse boundary order) while existing clipped ends are intact.
    _insert_new_paragraphs(text, clipped, pairing.inserts_before, first_empty_text=first_empty_text)

    # 2. Apply in-place edits on surviving paragraphs (reverse order).
    for idx in sorted(edits, reverse=True):
        _apply_para_plan(text, edits[idx])

    # 3. Delete removed paragraphs in contiguous runs (reverse order).
    for span in _removed_paragraph_spans(text, clipped, pairing.deletes):
        clear_range_keeping_para_objects(text, span)
    return []


def _replace_runs_beside_objects(
    model: Any,
    text: Any,
    runs: list[Any],
    after: int | None,
    new_text: str,
    author_deletion: bool,
) -> Any | None:
    """Recorded replace of the text *runs* around anchored objects, keeping the objects.

    Striking the whole range would also strike an as-character object's anchor character,
    so Accept All would delete it. Each run is struck on its own instead; a recorded
    deletion leaves the struck text in place, so the insert point taken first stays at
    the chosen run's end. An at-character object takes no character, so the struck runs
    on either side of it touch, and Writer joins touching deletions by one author into one
    (``DocumentRedlineManager::PreAppendDeleteRedline``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``). Accept All then deletes an object
    anchored strictly inside a deletion (``IsDestroyFrameAnchoredAtChar``,
    ``sw/source/core/undo/undobj.cxx``). So when *after* names the run ending at the first
    such object, the new text goes in there and keeps the two deletions apart, taking that
    run's formatting. Otherwise it goes after the longest run. Only that first object is
    kept apart, and an empty *new_text* keeps none apart. The author is decided once for
    the span from the first run to the last, strictly when new text goes in after the
    deletion (as in the two-step path of ``_replace_recorded``). Returns a cursor selecting
    the new text, or None when *new_text* is empty.
    """
    cursors = [text.createTextCursorByRange(run) for run in runs]
    lead = cursors[after] if after is not None else max(cursors, key=lambda cur: len(cur.getString()))
    point = text.createTextCursorByRange(lead.getEnd())
    span = text.createTextCursorByRange(cursors[0].getStart())
    span.gotoRange(cursors[-1].getEnd(), True)
    with deletion_author_or_noop(model, span, strict=bool(new_text)) if author_deletion else contextlib.nullcontext():
        for cur in cursors:
            cur.setString("")
    if new_text:
        text.insertString(point, new_text, True)
        return point
    return None


def _paragraph_break_offsets(text: Any, target_range: Any) -> set[int]:
    """Offsets in the normalized string of *target_range* of the "\\n"s that are paragraph breaks.

    getString reads a manual line break and a paragraph break both as "\\n". Every paragraph but
    the last ends at a paragraph break. Each offset is a running sum of that paragraph's clipped
    length plus one per earlier break.
    """
    paras = list(iter_elements(enumerable_range(target_range).createEnumeration()))
    clipped = _ClippedParas(target_range, paras)
    offsets: set[int] = set()
    offset = -1
    for i in range(len(paras) - 1):
        offset += len(_normalize(clipped.span(text, i).getString())) + 1
        offsets.add(offset)
    return offsets


def _mark_paragraph_breaks(old_text: str, para_breaks: set[int], new_text: str) -> str:
    """Return *new_text* with "\\r" for each "\\n" that stands for a paragraph break.

    DocInsertStringSplitCR (sw/source/core/unocore/unocrsrhelper.cxx), behind both insertString
    and setString, starts a paragraph only at "\\r" and inserts "\\n" as a manual line break.
    Lines equal to the old text at the start and at the end keep the break that followed them.
    The breaks between keep their kinds in order when their count is unchanged, are paragraph
    breaks when the old text there held only paragraph breaks, and otherwise raise
    AMBIGUOUS_LINE_BREAK as the untracked path does. When the line count changes, the break
    after the last unchanged leading line and the break before the first unchanged trailing
    line are the kept breaks beside the changed lines and are part of that check, so a
    different kind among them, or a new break beside a manual line break, raises too.
    A range inside one paragraph (no *para_breaks*) keeps every "\\n" as a line break.
    """
    if not para_breaks:
        return new_text
    kinds = [i in para_breaks for i, ch in enumerate(old_text) if ch == "\n"]
    old_lines = old_text.split("\n")
    new_lines = new_text.split("\n")
    limit = min(len(old_lines), len(new_lines)) - 1
    lead = 0
    while lead < limit and old_lines[lead] == new_lines[lead]:
        lead += 1
    trail = 0
    while lead + trail < limit and old_lines[-1 - trail] == new_lines[-1 - trail]:
        trail += 1
    old_mid = kinds[lead : len(kinds) - trail]
    mid_count = len(new_lines) - 1 - lead - trail
    # The break after the last unchanged leading line and the break before the first unchanged
    # trailing line are the kept breaks beside the changed lines. When the line count changes,
    # a different kind among those kept breaks is ambiguous, and so is a new break when any of
    # them is a manual line break.
    checked = list(old_mid)
    if lead:
        checked.append(kinds[lead - 1])
    if trail:
        checked.append(kinds[len(kinds) - trail])
    if len(old_mid) == mid_count:
        new_mid = old_mid
    elif (lead or trail) and any(kind != checked[0] for kind in checked):
        raise _ambiguous_line_break_error()
    elif all(checked) or not mid_count:
        new_mid = [True] * mid_count
    else:
        raise _ambiguous_line_break_error()
    new_kinds = kinds[:lead] + new_mid + kinds[len(kinds) - trail :]
    out = [new_lines[0]]
    for is_para, line in zip(new_kinds, new_lines[1:]):
        out.append(("\r" if is_para else "\n") + line)
    return "".join(out)


def _replace_recorded(
    model: Any,
    text: Any,
    target_range: Any,
    old_text: str,
    new_text: str,
    author_deletion: bool,
    *,
    new_after_old: bool = False,
    across_bookmarks: bool = False,
) -> Any | None:
    """Return a cursor selecting the new text inserted beside struck text, or None when nothing was struck.

    *new_after_old* puts the new text after the struck text and skips the one-call ``setString``
    (which inserts before it), because LibreOffice merges an own insertion ending one paragraph
    with one starting the next (``IsPrevPos``, ``PreAppendInsertRedline``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``), and Reject All would remove the paragraph
    break between them. A range over several paragraphs reaches here only when
    ``_replace_recorded_paragraphs`` declines it, turning each paragraph-break ``\\n`` into
    ``\\r`` before the insert so Accept All keeps the paragraphs; an ambiguous Shift+Enter
    line-count change raises ``AMBIGUOUS_LINE_BREAK`` before anything is written.
    """
    if not old_text:
        # Nothing to strike (an empty cell, one holding only a picture, or a word-level
        # insertion), so insert at the start; Accept All then keeps any anchor and a range with
        # no text keeps its paragraph breaks.
        text.insertString(text.createTextCursorByRange(target_range.getStart()), new_text, False)
        return None
    # A range over several paragraphs needs "\r" wherever the new text starts a paragraph.
    if "\n" in new_text:
        new_text = _mark_paragraph_breaks(old_text, _paragraph_break_offsets(text, target_range), new_text)
    # Track Changes: run-by-run redlines scramble the edit, so insert the new text once after
    # the longest run (leaving the deletion in two parts when that run is not last).
    cursor = text.createTextCursorByRange(target_range)
    runs = _text_runs(cursor, across_bookmarks=across_bookmarks)[0]
    lengths = [len(run.getString()) for run in runs]
    if new_text and runs and sum(lengths) == len(old_text):
        # Text inserted at a run's end takes that run's formatting (SwTextNode::InsertText, ndtxt.cxx).
        # The longest run stands for a mixed range.
        longest = lengths.index(max(lengths))
        split = sum(lengths[: longest + 1])
        # "" when the range is only partly linked or spans several links: the new text gets no link.
        url = cursor.getPropertyValue("HyperLinkURL") or ""
        props = hyperlink_fixup.read_link_props(runs[longest]) if url else {}
        added = text.createTextCursorByRange(target_range.getStart())
        _advance(added, split)
        text.insertString(added, new_text, True)  # insert first: a failure never leaves a bare deletion
        try:
            if (added.getPropertyValue("HyperLinkURL") or "") != url:
                with record_changes.record_changes(model, False):
                    _keep_link(text, added, url, props)
            tail = text.createTextCursorByRange(added.getEnd())
            if len(old_text) > split:
                _advance(tail, len(old_text) - split, True)
            head = text.createTextCursorByRange(target_range.getStart())  # target_range may have grown
            head.gotoRange(added.getStart(), True)
            # The author is decided on the old text together with the new text: only when the new text
            # joined an earlier insertion does one insertion cover the whole span, and only then may the
            # old text leave it outright (see review_authors.deletion_author).
            span = text.createTextCursorByRange(head.getStart())
            span.gotoRange(tail.getEnd(), True)
            with deletion_author_or_noop(model, span, strict=False) if author_deletion else contextlib.nullcontext():
                if len(old_text) > split:
                    tail.setString("")
                head.setString("")
        except Exception:
            best_effort(lambda: added.setString(""), "replace_preserving_format: could not take back the insertion")
            raise
        return added
    beside, after = (
        ([], None) if runs else _text_runs(cursor, beside_objects=True, across_bookmarks=across_bookmarks)
    )
    if beside:
        return _replace_runs_beside_objects(model, text, beside, after, new_text, author_deletion)
    if not author_deletion and not new_after_old and not comment_portions(cursor):
        # Single atomic path: used for single-author (one-color) rendering and to keep the
        # replace all-or-nothing when no rollback context is open, provided the range holds no
        # comment. One setString records the whole tracked replace (Delete+Insert, or Delete-only
        # when new_text is "") or changes nothing, never a partial deletion.
        cursor.setString(new_text)
        return cursor if new_text else None
    # Two steps: split-author coloring inside the caller's open rollback context, a multi-paragraph
    # paired edit that places new text after the struck text, or a range holding a comment, whose
    # anchor character must stay out of the deletion (strike_keeping_comments). Comment and
    # paired-paragraph ranges take this path even when author_deletion is False because callers run
    # under record_mutation's UndoStepOrRollback (the WriterCompoundUndo below only groups actions
    # for Ctrl+Z and does not roll back); the restore on insert failure is a best-effort extra net.
    original = cursor.getString()
    with deletion_author_or_noop(model, cursor, strict=bool(new_text)) if author_deletion else contextlib.nullcontext():
        strike_keeping_comments(model, cursor)
    if new_text:
        try:
            added = text.createTextCursorByRange(cursor.getEnd() if new_after_old else cursor.getStart())
            text.insertString(added, new_text, True)
            return added
        except Exception:
            try:
                text.insertString(cursor, original, False)
            except Exception:
                log.warning(
                    "replace_preserving_format: insert failed AND restore failed; range may be left partial",
                    exc_info=True,
                )
            raise
    return None


def _replace_recorded_keeping_bookmarks(
    model: Any,
    text: Any,
    target_range: Any,
    old_text: str,
    new_text: str,
    author_deletion: bool,
    *,
    new_after_old: bool = False,
    flattened: list[Any] | None = None,
    across_bookmarks: bool = False,
) -> None:
    """Record a replace of *target_range* and extend any overlapping range bookmarks over the insert.

    When *flattened* is a list, non-empty *target_range* is appended first unless it holds a
    single text run (skipping anchored ``Frame`` portions, since ``_replace_runs_beside_objects``
    keeps that single run's formatting), because the new text otherwise takes only one run's
    formatting. *across_bookmarks* skips edge ``Bookmark`` portions when reading text runs so a
    replacement at a range bookmark's edge keeps the old run's formatting.
    """
    # Count text runs beside anchored frames so an at-character frame at a sub-edit's edge
    # keeps its single run's formatting: _replace_runs_beside_objects still inserts after that
    # run. Read through enumerable_range so a cell findFirst hit yields its paragraphs rather
    # than the outer table.
    if (
        flattened is not None
        and target_range.getString()
        and len(
            _text_runs(
                enumerable_range(target_range),
                beside_objects=True,
                across_bookmarks=across_bookmarks,
            )[0]
        )
        != 1
    ):
        flattened.append(target_range)
    extend_bms = recorded_range_bookmarks(model, target_range)
    added = _replace_recorded(
        model,
        text,
        target_range,
        old_text,
        new_text,
        author_deletion,
        new_after_old=new_after_old,
        across_bookmarks=across_bookmarks,
    )
    extend_bookmarks_over_insert(model, text, extend_bms, added, markers={})


def raise_if_struck_note_kept(model: Any, text: Any, target_range: Any, new_text: str) -> None:
    """Refuse a recorded whole strike of *target_range* that would lose a kept footnote or endnote number.

    A recorded strike deletes each note in the range on Accept All and inserts *new_text* as plain
    text. A note may be struck only when a changed span covers its whole number (``_covers_note``);
    otherwise this raises ``OBJECT_IN_REPLACE_RANGE``, because a kept or partly edited number would
    come back as typed digits (Accept: ``DeleteAndJoin`` in ``lcl_AcceptRedline``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``).
    """
    notes = note_labels_in(model, target_range)
    if not notes:
        return
    parsed = _enumerate_parsed_paragraphs(text, target_range, field_glyphs=False)
    joined = "\n".join(p.text for p in parsed) if parsed else None
    barriers = _joined_barriers(parsed or (), "Footnote")
    # A note nested in a content control or metadata field has no portion of its own here, and
    # text such a portion hides makes offsets diverge, so either case counts as kept.
    if joined is None or joined != _normalize(target_range.getString()) or len(barriers) < len(notes):
        raise _object_in_replace_error(notes[0])
    spans = [(i1, i2) for i1, i2, _j1, _j2 in _changed_spans(joined, _normalize(new_text))]
    label = next(
        (b.label for b in barriers if not any(_covers_note(b, i1, i2) for i1, i2 in spans)),
        None,
    )
    if label is not None:
        raise _object_in_replace_error(label)


def _replace_recorded_paragraphs(
    model: Any,
    text: Any,
    target_range: Any,
    new_text: str,
    author_deletion: bool,
    edit_paragraph: Callable[[Any, str], bool] | None = None,
    flattened: list[Any] | None = None,
    *,
    check_notes: bool = False,
) -> bool:
    """Replace a recorded multi-paragraph range by pairing paragraphs, keeping styles and bookmarks.

    Unchanged paragraphs are untouched. Each edited paragraph is first offered to
    *edit_paragraph*, and one it declines is struck with its new text after the struck text so
    Accept All keeps its paragraph style and inner bookmarks; removed paragraphs are struck
    together with their break; new paragraphs are tracked insertions. When *flattened* is a list,
    each paragraph declined by *edit_paragraph* and struck whole over several runs is appended
    to it.

    Edits run before inserts because inserting a paragraph break at a paragraph's end moves its
    ``SwXParagraph`` to the new paragraph after it (``SwTextNode::SplitContentNode``,
    ``sw/source/core/txtnode/ndtxt.cxx``). A paragraph *edit_paragraph* declines places its new
    text after the struck text because LibreOffice merges an own insertion ending one paragraph
    with one starting the next (``IsPrevPos``, ``PreAppendInsertRedline``,
    ``sw/source/core/doc/DocumentRedlineManager.cxx``), which would make Reject All remove the
    paragraph break between them; ``surgical_replace._paired_paragraph_words`` refuses pure
    insertions at offset 0 for the same reason. An empty old paragraph that gets text, a removed first
    paragraph holding an overlapping range bookmark (which the whole-range fallback keeps on
    Accept All), a changed or removed paragraph starting inside an own pending insertion (which
    striking removes outright), or a range containing a ``TextTable`` (such as a tracked-deleted
    table inside a search match) returns False so the caller falls back to a whole-range strike
    instead of starting an insertion at offset 0, dropping a first-paragraph bookmark, silently
    deleting a pending paragraph, or calling paragraph methods on a table. When *check_notes* is
    True, any changed paragraph whose recorded strike would lose a kept or partly edited footnote
    or endnote number raises ``OBJECT_IN_REPLACE_RANGE`` before anything is written. Returns False
    without writing anything when pairing declines the range.
    """
    paras = list(iter_elements(enumerable_range(target_range).createEnumeration()))
    if len(paras) < 2 or any(supports_service(p, "com.sun.star.text.TextTable") for p in paras):
        return False
    clipped = _ClippedParas(target_range, paras)
    spans = [clipped.span(text, idx) for idx in range(len(paras))]
    old_texts = [_normalize(span.getString()) for span in spans]
    pairing = _pair_paragraphs(old_texts, new_text)
    if pairing is None:
        return False
    changed = sorted((idx for idx, line in pairing.edits.items() if line != old_texts[idx]), reverse=True)
    if (
        any(not old_texts[idx] for idx in changed)
        or (0 in pairing.deletes and recorded_range_bookmarks(model, spans[0]))
        or starts_in_own_insertion(
            model,
            [spans[idx] for idx in changed if pairing.edits[idx]]
            + [spans[idx] for idx in sorted(pairing.deletes)],
        )
    ):
        return False
    if check_notes:
        for idx in changed:
            raise_if_struck_note_kept(model, text, spans[idx], pairing.edits[idx])
    for idx in changed:
        if edit_paragraph is not None and edit_paragraph(spans[idx], pairing.edits[idx]):
            continue
        _replace_recorded_keeping_bookmarks(
            model,
            text,
            spans[idx],
            old_texts[idx],
            pairing.edits[idx],
            author_deletion,
            new_after_old=True,
            flattened=flattened,
        )
    _insert_new_paragraphs(text, clipped, pairing.inserts_before)
    for span in _removed_paragraph_spans(text, clipped, pairing.deletes):
        _replace_recorded(model, text, span, span.getString(), "", author_deletion)
    return True


def _relabel_kept_notes(
    old_text: str,
    new_text: str,
    kept_notes: list[tuple[int, str, Any]],
) -> str:
    """Splice renumbered labels of surviving automatic notes into *new_text*.

    Each entry in *kept_notes* is ``(start, old_label, note)`` with *start* in *old_text*.
    Any note whose current anchor string differs from *old_label* is mapped through
    ``SequenceMatcher(None, old_text, new_text, autojunk=False)`` and spliced right-to-left;
    notes that do not map to an equal block are left untouched so the caller's retry refuses.
    """
    changed: list[tuple[int, str, str]] = []
    for start, old_label, note in kept_notes:
        cur_label = note.getAnchor().getString()
        if cur_label != old_label:
            changed.append((start, old_label, cur_label))
    if not changed:
        return new_text
    blocks = difflib.SequenceMatcher(None, old_text, new_text, autojunk=False).get_matching_blocks()
    splices: list[tuple[int, int, str]] = []
    for start, old_label, cur_label in changed:
        end = start + len(old_label)
        for a, b, size in blocks:
            if a <= start and end <= a + size:
                pos = b + (start - a)
                splices.append((pos, pos + len(old_label), cur_label))
                break
    updated = new_text
    for pos_start, pos_end, cur_label in sorted(splices, reverse=True):
        updated = updated[:pos_start] + cur_label + updated[pos_end:]
    return updated


# lcl_ExportHints (sw/source/core/unocore/unoportenum.cxx) carries RES_TXTATR_AUTOFMT, _CHARFMT and
# _INETFMT as properties of a "Text" portion, so two runs of one segment can only look different through these.
_RUN_LOOK_PROPS = (
    "CharAutoStyleName",
    "CharStyleNames",
    "HyperLinkURL",
    "HyperLinkTarget",
    "HyperLinkName",
    "VisitedCharStyleName",
    "UnvisitedCharStyleName",
)


def _moves_run_formatting(parsed_paras: list[_ParsedPara]) -> bool:
    """True when an untracked replace over *parsed_paras* maps differently formatted runs by position.

    ``_plan_paragraph_edits`` keeps each changed span inside one segment, and ``_apply_span_op``
    writes over several runs at their old offsets. Equal automatic styles share one pooled name
    (``SwFormatAutoFormat::QueryValue`` in ``sw/source/core/txtnode/fmtatr2.cxx`` via
    ``StylePool::nameOf`` in ``svl/source/items/stylepool.cxx``). ``CharStyleNames`` is void or a
    sequence per paragraph node (``getCursorPropertyValue`` / ``FN_UNO_CHARFMT_SEQUENCE`` in
    ``sw/source/core/unocore/unocrsrhelper.cxx``), which is why looks are compared only inside one
    paragraph. Several paragraphs count any second run, because paragraphs are paired by
    similarity.
    """
    if len(parsed_paras) > 1:
        return sum(len(seg.runs) for p in parsed_paras for seg in p.segments) > 1
    return any(
        len(seg.runs) > 1
        and len({tuple(run.getPropertyValues(_RUN_LOOK_PROPS)) for run in seg.runs}) > 1
        for seg in parsed_paras[0].segments
    )


def _astral_clipped_prefix(text: Any, target_range: Any) -> str | None:
    """Return normalized text before *target_range* in its paragraph when it contains an astral char."""
    prefix = text.createTextCursorByRange(target_range.getStart())
    prefix.gotoStartOfParagraph(True)
    prefix_text = _normalize(prefix.getString())
    return prefix_text if any(ord(ch) > 0xFFFF for ch in prefix_text) else None


def _replace_untracked_astral_clipped(
    text: Any,
    target_range: Any,
    prefix_text: str,
    old_text: str,
    new_text: str,
    *,
    deleted_notes: list[str] | None = None,
    remapped: list[Any] | None = None,
    before_write: Callable[[], None] | None = None,
) -> tuple[list[Any], _ParsedPara] | None:
    """Work around LibreOffice shifting a clipped portion enumeration past astral chars before the range.

    ``lcl_CreatePortions`` (``sw/source/core/unocore/unoportenum.cxx:1361``) passes UTF-16
    ``i_nStartPos`` to ``SwUnoCursor::Right()``, which steps by Unicode code points, so each
    supplementary-plane character (e.g. an emoji) earlier in the paragraph shifts the clipped
    enumeration right by one character — which can skip an object at the range's start or even
    read into the next paragraph. Enumerate the paragraph from offset 0 (where ``i_nStartPos == 0``),
    verify only the prefix and matched slice, and reuse ``_plan_paragraph_edits`` with
    ``edit_span`` so every barrier and bookmark rule matches the normal path and edits stay inside
    the match. Returns ``None`` after writing; otherwise, when *deleted_notes* is a list and a
    changed span covers a note, nothing is written and it returns ``(doomed, clipped_para)`` so
    the caller can delete the notes and plan again. This workaround exists only for that
    LibreOffice bug and can be removed once upstream fixes it.
    """
    start = len(prefix_text)
    end = start + len(old_text)
    full = text.createTextCursorByRange(target_range.getStart())
    full.gotoStartOfParagraph(False)
    full.gotoEndOfParagraph(True)
    full_parsed = _enumerate_parsed_paragraphs(text, full, field_glyphs=False)
    if (
        not full_parsed
        or len(full_parsed) != 1
        or full_parsed[0].text[:start] != prefix_text
        or full_parsed[0].text[start:end] != old_text
    ):
        raise ToolExecutionError(_ADVANCE_FAILED_MSG)
    only = full_parsed[0]
    # Give the planner what a correct clipped read would have given it: only runs overlapping
    # the match, no zero-width form field sitting beside the match, and only bookmark ends
    # strictly before the match's end (keep full text, other barriers, and bookmark spans).
    segments: list[_TextSegment] = []
    for seg in only.segments:
        keep = [(r, o) for r, o in zip(seg.runs, seg.offsets) if o[0] < end and o[1] > start]
        if keep:
            segments.append(
                _TextSegment(
                    [r for r, _o in keep],
                    [o for _r, o in keep],
                    keep[0][1][0],
                    keep[-1][1][1],
                )
            )

    def _outside_form_field(b: _ObjectBarrier) -> bool:
        return b.kind == "TextFieldStartEnd" and (
            text.compareRegionStarts(b.portion.getStart(), target_range.getStart()) > 0
            or text.compareRegionStarts(b.portion.getStart(), target_range.getEnd()) <= 0
        )

    only = only._replace(
        segments=segments,
        barriers=[b for b in only.barriers if not _outside_form_field(b)],
        range_bookmark_ends=frozenset(o for o in only.range_bookmark_ends if o < end),
    )
    doomed: list[Any] | None = [] if deleted_notes is not None else None
    plan = _plan_paragraph_edits(only, new_text, doomed, edit_span=(start, end))
    if doomed:
        clipped_para = only._replace(
            text=old_text,
            barriers=[
                b._replace(start=b.start - start, end=b.end - start)
                for b in only.barriers
                if b.start >= start and b.end <= end
            ],
        )
        return doomed, clipped_para
    if remapped is not None and _moves_run_formatting([only]):
        remapped.append(target_range)
    if before_write is not None:
        before_write()
    _apply_para_plan(text, plan)
    return None


def _delete_doomed_notes(
    text: Any,
    target_range: Any,
    parsed_paras: Sequence[_ParsedPara],
    doomed: Sequence[Any],
    old_text: str,
    new_text: str,
    deleted_notes: list[str],
    *,
    remapped: list[Any] | None = None,
    before_write: Callable[[], None] | None = None,
) -> None:
    """Delete *doomed* note anchors, record labels, and re-run ``_replace_untracked`` with relabeled notes.

    Deleting a note's anchor character deletes the note (``SwTextNode::EraseText``,
    ``sw/source/core/txtnode/ndtxt.cxx``) and renumbers any surviving automatic notes.
    Records kept notes before deleting so their updated labels can be spliced into
    the requested text, then plans the rest of the edit without the deleted note
    numbers (and with ``deleted_notes=None`` so recursion terminates); any other object
    crossed still refuses and the caller's ``record_mutation`` rolls the note deletion back.
    """
    kept_notes: list[tuple[int, str, Any]] = []
    para_offset = 0
    for p in parsed_paras:
        for b in p.barriers:
            if b.kind == "Footnote" and not any(b.portion is d for d in doomed):
                start = para_offset + b.start
                old_label = old_text[start : start + (b.end - b.start)]
                kept_notes.append((start, old_label, b.portion.getPropertyValue("Footnote")))
        para_offset += len(p.text) + 1
    if before_write is not None:
        before_write()
    deleted_notes.extend(_note_labels(doomed))
    notes = [portion.getPropertyValue("Footnote") for portion in doomed]
    guard = None
    if not new_text:
        target_range, guard = guard_whole_text(text, target_range)
    for note in notes:
        text.createTextCursorByRange(note.getAnchor()).setString("")
    next_text = _relabel_kept_notes(old_text, new_text, kept_notes)
    _replace_untracked(text, target_range, _normalize(target_range.getString()), next_text, remapped=remapped)
    if guard is not None:
        drop_guard_paragraph(text, guard)


def _replace_untracked(
    text: Any,
    target_range: Any,
    old_text: str,
    new_text: str,
    *,
    deleted_notes: list[str] | None = None,
    remapped: list[Any] | None = None,
    before_write: Callable[[], None] | None = None,
) -> None:
    """Replace *old_text* with *new_text* in *target_range* without Track Changes.

    Walks clipped paragraphs and text portions so cursor steps never drift across comments,
    fields, footnotes, inline frames, or paragraph breaks. Non-text portions outside the
    changed span are left untouched; any edit that would cross or overwrite a non-text
    portion is refused with ``OBJECT_IN_REPLACE_RANGE`` naming that portion, except that
    when *deleted_notes* is a list a footnote or endnote whose entire number is covered by a
    changed span or deleted paragraph is deleted instead (appending its ``note_label`` to
    *deleted_notes* before any anchor is removed), and any surviving automatic notes that
    renumber after the deletion get their updated labels in the requested text before
    planning the remaining edits. Checkboxes and drop-downs (``TextFieldStartEnd``) count as
    zero characters, matching ``range.getString()``: new text written at or across one is refused
    by ``_barrier_hit``, while ``record_preserve_replace`` splits writes that show them in place
    (``form_field_gaps``). *remapped*, when a list, collects *target_range* when
    ``_moves_run_formatting`` says the write maps differently formatted runs by position.
    """
    # Do not pump processEvents inside this edit. A queued tool or a keystroke
    # would run on the main thread, inside the caller's undo context.
    if old_text and (astral_prefix := _astral_clipped_prefix(text, target_range)) is not None:
        astral_result = _replace_untracked_astral_clipped(
            text,
            target_range,
            astral_prefix,
            old_text,
            new_text,
            deleted_notes=deleted_notes,
            remapped=remapped,
            before_write=before_write,
        )
        if astral_result is not None and deleted_notes is not None:
            doomed_astral, clipped_para = astral_result
            _delete_doomed_notes(
                text,
                target_range,
                [clipped_para],
                doomed_astral,
                old_text,
                new_text,
                deleted_notes,
                remapped=remapped,
                before_write=before_write,
            )
        return
    parsed_paras = _enumerate_parsed_paragraphs(text, target_range, field_glyphs=False)
    has_fields = any(
        b.kind == "TextFieldStartEnd" for p in parsed_paras or () for b in p.barriers
    )
    if not old_text and not has_fields:
        # getString() omits checkboxes and drop-downs, so a field-only range skips this
        # shortcut and lets _plan_paragraph_edits refuse text written at the field.
        if before_write is not None:
            before_write()
        cursor = text.createTextCursorByRange(target_range.getStart())
        last = text.createTextCursorByRange(cursor)
        # Word stores paragraph-mark formatting in w:pPr/w:rPr. LibreOffice keeps those
        # Char* values as an empty hint at the paragraph end
        # (DomainMapper_Impl::finishParagraph,
        # sw/source/writerfilter/dmapper/DomainMapper_Impl.cxx:2675-2687; the erase of
        # the empty hint is commented out). insertString at that point takes the hint.
        # _insert_keeping_look gives the new text the last character's look instead.
        # Text added after a link stays outside the link, as a bare insertString already does.
        if (
            cursor.isEndOfParagraph()
            and not cursor.isStartOfParagraph()
            and last.goLeft(1, True)
            and not last.getPropertyValue("HyperLinkURL")
        ):
            added = text.createTextCursorByRange(cursor)
            _insert_keeping_look(text, added, new_text)
            return
        text.insertString(cursor, new_text, False)
        return
    if not parsed_paras:
        raise ToolExecutionError(_ADVANCE_FAILED_MSG)

    joined = "\n".join(p.text for p in parsed_paras)
    if joined != old_text:
        # A _TEXT_HIDING_PORTIONS entry whose getString() omits text present in range.getString()
        # makes offsets diverge.
        barriers = [b for p in parsed_paras for b in p.barriers]
        if barriers:
            chosen = next((b for b in barriers if b.kind in _TEXT_HIDING_PORTIONS), barriers[0])
            raise _object_in_replace_error(chosen.label)
        raise ToolExecutionError(_ADVANCE_FAILED_MSG)

    if remapped is not None and _moves_run_formatting(parsed_paras):
        remapped.append(target_range)

    if len(parsed_paras) == 1:
        only = parsed_paras[0]
        doomed: list[Any] | None = [] if deleted_notes is not None else None
        plan = _plan_paragraph_edits(only, new_text, doomed)
        if not doomed:
            if before_write is not None:
                before_write()
            guard = None
            if not new_text:
                _guarded, guard = guard_whole_text(text, target_range)
            _apply_para_plan(text, plan)
            if guard is not None:
                drop_guard_paragraph(text, guard)
            return
    else:
        doomed = _replace_untracked_multi_para(
            text, target_range, parsed_paras, new_text, deleted_notes, before_write=before_write
        )

    if deleted_notes is None or not doomed:
        return
    _delete_doomed_notes(
        text,
        target_range,
        parsed_paras,
        doomed,
        old_text,
        new_text,
        deleted_notes,
        remapped=remapped,
        before_write=before_write,
    )


def replace_preserving_format(
    model: Any,
    target_range: Any,
    new_text: str,
    in_undo_context: bool = False,
    split_author: bool = True,
    deleted_notes: list[str] | None = None,
    edit_paragraph: Callable[[Any, str], bool] | None = None,
    flattened: list[Any] | None = None,
    across_bookmarks: bool = False,
    remapped: list[Any] | None = None,
    allow_host_cell: bool = False,
    before_write: Callable[[], None] | None = None,
) -> bool:
    """Replace text in *target_range* with *new_text* run by run, preserving formatting.

    Untracked new text takes the run's formatting (bold, italic, font, color, link, etc.).
    Recorded single-paragraph plain replaces insert after the longest run so the new text
    inherits its formatting, and carry the common link only when the whole range shares one URL.

    Cursors are created on ``target_range.getText()`` (the cell, frame, or body
    ``XText`` that owns the range), not ``model.getText()``. The range must lie
    entirely within that text object.

    Refuses a host cell that contains a nested TextTable unless *allow_host_cell*
    is True (callers editing a single host paragraph that never spans the nested
    table pass True; setString / whole-range replace would delete the table).

    When recording tracked changes, single-paragraph plain-text ranges insert the new text
    after the longest run first, then delete the old text in one or two parts (regardless of
    ``in_undo_context``). For single-paragraph deletions, fields, and whole-range multi-paragraph
    fallbacks, *split_author* selects the rendering: ``True`` (default) authors the deletion and
    insertion separately so LibreOffice's by-author coloring shows removed vs new text in two
    distinct colors; ``False`` records those replaces as a single atomic op authored once (one
    color). For those single-paragraph and whole-range writes, the split-author two-step is used
    only when BOTH ``split_author`` and ``in_undo_context`` hold; otherwise the atomic single-op
    path keeps them all-or-nothing, except a range holding a comment, which is always struck
    around the comment's anchor character, then inserted
    (``record_changes.strike_keeping_comments``). Recorded ranges over several paragraphs pair
    changed paragraphs as with Track Changes off so each keeps its style and inner bookmarks;
    paired multi-paragraph writes perform several writes (per-paragraph edits, inserts, deletes)
    regardless of *split_author* or *in_undo_context* and rely on the caller's ``record_mutation``
    rollback on failure, as the untracked multi-paragraph path does. An empty replacement, an
    empty old paragraph that gets text, a removed first paragraph holding an overlapping range
    bookmark, a changed or removed paragraph starting inside an own pending insertion, a range
    containing a ``TextTable``, or a manual-line-break count change falls back to a whole-range
    strike (using ``_mark_paragraph_breaks`` so Accept All keeps paragraph breaks, or refusing
    with ``AMBIGUOUS_LINE_BREAK``).

    Returns False when *new_text* already equals the range text, so nothing was written.
    When *deleted_notes* is a list, with Track Changes off a footnote or endnote whose entire
    number is covered by a changed span or deleted paragraph is deleted instead of refusing and
    its ``note_label`` is appended to *deleted_notes*; while recording, such a note is struck
    (without appending to *deleted_notes*, since Reject restores it), and a note the write would
    strike while *new_text* keeps or partly edits its number refuses with ``OBJECT_IN_REPLACE_RANGE``.
    *edit_paragraph*, used only while recording, is offered each changed paired paragraph's span
    and new line, and returns False to strike that paragraph whole.
    *flattened*, used only while recording, collects each range struck whole over several runs
    (the whole range on the fallback, including a surgical sub-edit's range, or a paired paragraph
    that *edit_paragraph* declined).
    *across_bookmarks*, used only while recording on a single-paragraph range, reads the text runs
    across ``Bookmark`` portions at the range's edges. ``surgical_replace`` passes it for
    sub-edits it has checked to touch bookmarks safely.
    *remapped*, used only with Track Changes off, collects the range when the untracked write moves
    run formatting (``_moves_run_formatting``).
    *before_write*, used only with Track Changes off, is called once after planning and right
    before the first mutation (not when unchanged or refused before writing).
    """
    # Use the range's OWN text object, not the document body. When target_range
    # lives inside a table cell, model.getText() (the body) is the wrong XText and
    # createTextCursorByRange() raises "End of content node doesn't have the proper
    # start node". target_range.getText() resolves to the cell (or body) correctly,
    # matching the markup path which already uses found.getText().
    if not allow_host_cell:
        raise_if_range_hosts_nested_table(target_range)
    text = target_range.getText()
    old_text = _normalize(target_range.getString())
    new_text = _normalize(new_text)
    if "\xa0" in new_text:
        new_text = normalize_replaced_nbsp(old_text, new_text, prev_char=char_before_range(target_range))

    if new_text == old_text:
        return False

    # One replace is several UNO actions; group them so one Ctrl+Z reverts it.
    with WriterCompoundUndo(model, _("WriterAgent: Replace text")):
        if record_changes.is_recording_changes(model):
            author_deletion = split_author and in_undo_context
            check_notes = deleted_notes is not None
            if not (
                "\n" in old_text
                and new_text
                and _replace_recorded_paragraphs(
                    model,
                    text,
                    target_range,
                    new_text,
                    author_deletion,
                    edit_paragraph,
                    flattened,
                    check_notes=check_notes,
                )
            ):
                if check_notes:
                    raise_if_struck_note_kept(model, text, target_range, new_text)
                _replace_recorded_keeping_bookmarks(
                    model,
                    text,
                    target_range,
                    old_text,
                    new_text,
                    author_deletion,
                    flattened=flattened,
                    across_bookmarks=across_bookmarks,
                )
        else:
            _replace_untracked(
                text,
                target_range,
                old_text,
                new_text,
                deleted_notes=deleted_notes,
                remapped=remapped,
                before_write=before_write,
            )
    return True
