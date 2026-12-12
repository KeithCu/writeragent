# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for surgical formatting-preserving replace helpers (no UNO)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plugin.doc.compound_undo import UndoContextLeakError
from plugin.tests.testing_utils import FakeUnoEnum
from plugin.writer.range_copy import BookmarkPortionKind
from plugin.writer.review_authors import DELETE_AUTHOR, INSERT_AUTHOR
from plugin.writer.surgical_replace import (
    _BlockChange,
    _Segment,
    _block_redline_spans,
    _bookmark_forces_whole,
    _joins_struck_run_at_gap,
    _plan_sub_edits,
    _segment_holding,
    _touches_pending_change,
    _trim_bookmark_sub_edit,
    _trim_to_segment,
    _visible_sub_edits,
    record_preserve_replace,
)
from plugin.writer.word_diff_split import SubEdit, split_change
from plugin.writer.write_report import FORMATTING_FLATTENED, FORMATTING_KEPT


class _BlockPortion:
    def __init__(
        self,
        portion_type,
        text="",
        *,
        kind="",
        author="",
        is_start=True,
        bookmark="",
        collapsed: bool = False,
    ):
        self.TextPortionType = portion_type
        self._text = text
        self.RedlineType = kind
        self.RedlineAuthor = author
        self.IsStart = is_start
        self._bookmark = bookmark
        self._collapsed = collapsed

    def getString(self):
        return self._text

    def getStart(self):
        return self

    def getPropertyValue(self, name):
        if name == "TextPortionType":
            return self.TextPortionType
        if name == "Bookmark":
            return SimpleNamespace(getName=lambda: self._bookmark)
        if name == "IsCollapsed":
            return self._collapsed
        if name == "IsStart":
            return self.IsStart
        raise AssertionError(f"unexpected property: {name}")


class _BlockPara:
    def __init__(self, portions):
        self._portions = [
            p if isinstance(p, _BlockPortion) else _BlockPortion(p) for p in portions
        ]

    def supportsService(self, name):
        return name == "com.sun.star.text.Paragraph"

    def createEnumeration(self):
        return FakeUnoEnum(self._portions)


class _Block:
    def __init__(self, para_portions):
        self._paras = [_BlockPara(p) for p in para_portions]

    def getString(self):
        raise AssertionError("_block_redline_spans must not walk the block text")

    def createEnumeration(self):
        return FakeUnoEnum(self._paras)

    def getText(self):
        return SimpleNamespace(createTextCursorByRange=lambda rng: rng)


def test_block_redline_spans_clean_multi_para_and_field():
    assert _block_redline_spans(_Block([[_BlockPortion("Text", "hello "), _BlockPortion("Text", "world")]]), bookmark_offsets=set()) == []
    assert _block_redline_spans(_Block([["Text"], ["Text"]]), bookmark_offsets=set()) is None
    assert _block_redline_spans(_Block([["Text", "TextField", "Text"]]), bookmark_offsets=set()) is None
    assert _block_redline_spans(_Block([["Text", "Annotation", "Text"]]), bookmark_offsets=set()) is None
    assert _block_redline_spans(_Block([["Text", "Footnote", "Text"]]), bookmark_offsets=set()) is None
    assert _block_redline_spans(_Block([["Text", "Frame", "Text"]]), bookmark_offsets=set()) is None


def test_block_redline_spans_segments_around_fixed_portions():
    p_client = _BlockPortion("Text", "Client ")
    p_will = _BlockPortion("Text", " will ")
    p_x = _BlockPortion("Text", " x")
    p_dot = _BlockPortion("Text", ".")
    block = _Block([[
        p_client,
        _BlockPortion("TextField", "Acme Ltd"),
        p_will,
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=True),
        _BlockPortion("Text", "pay"),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=False),
        _BlockPortion("Text", " now"),
        _BlockPortion("Annotation", ""),
        p_x,
        _BlockPortion("AnnotationEnd", ""),
        _BlockPortion("Frame", ""),
        p_dot,
    ]])
    segments: list[_Segment] = []
    assert _block_redline_spans(block, bookmark_offsets=set(), segments=segments) == [
        _BlockChange(21, 24, "Insert", "Alice")
    ]
    assert segments == [
        _Segment(0, 7, p_client),
        _Segment(15, 28, p_will),
        _Segment(28, 30, p_x),
        _Segment(30, 31, p_dot),
    ]
    p_goods = _BlockPortion("Text", "Goods")
    p_a = _BlockPortion("Text", " a ")
    p_name = _BlockPortion("Text", "Name")
    p_b = _BlockPortion("Text", " b ")
    p_c = _BlockPortion("Text", "c")
    note_field_block = _Block([[
        p_goods,
        _BlockPortion("Footnote", "1"),
        p_a,
        _BlockPortion("TextFieldStart", ""),
        _BlockPortion("TextFieldSeparator", ""),
        p_name,
        _BlockPortion("TextFieldEnd", ""),
        p_b,
        _BlockPortion("TextFieldStartEnd", "☐"),
        p_c,
    ]])
    nf_segments: list[_Segment] = []
    assert _block_redline_spans(note_field_block, bookmark_offsets=set(), segments=nf_segments) == []
    assert nf_segments == [
        _Segment(0, 5, p_goods),
        _Segment(6, 9, p_a),
        _Segment(9, 13, p_name),
        _Segment(13, 16, p_b),
        _Segment(16, 17, p_c),
    ]
    assert _block_redline_spans(_Block([["Text", "ContentControl", "Text"]]), bookmark_offsets=set(), segments=[]) is None
    assert _block_redline_spans(_Block([["Text", "Ruby", "Text"]]), bookmark_offsets=set(), segments=[]) is None

    p_ab = _BlockPortion("Text", "ab")
    bm_block = _Block([[
        p_ab,
        _BlockPortion("Bookmark", bookmark="_GoBack", collapsed=True),
        _BlockPortion("Text", "cd"),
        _BlockPortion("Bookmark", bookmark="_Ref1", is_start=False),
        _BlockPortion("Text", "ef"),
        _BlockPortion("Bookmark", bookmark="_mcp_ab12"),
    ]])
    bm_segments: list[_Segment] = []
    recorded_bms: set[int] = set()
    recorded_kinds: dict[int, set[BookmarkPortionKind]] = {}
    assert (
        _block_redline_spans(
            bm_block,
            bookmark_offsets=recorded_bms,
            segments=bm_segments,
            bookmark_kinds=recorded_kinds,
        )
        == []
    )
    assert bm_segments == [_Segment(0, 6, p_ab)]
    assert recorded_bms == {2, 4, 6}
    assert recorded_kinds == {2: {"point"}, 4: {"end"}, 6: {"start"}}
    untracked_bms: set[int] = set()
    untracked_kinds: dict[int, set[BookmarkPortionKind]] = {}
    assert (
        _block_redline_spans(
            bm_block,
            bookmark_offsets=untracked_bms,
            bookmark_kinds=untracked_kinds,
        )
        == []
    )
    assert untracked_bms == {4}
    assert untracked_kinds == {}


def test_segment_holding_routes_edits_at_object_edges():
    s0 = _Segment(0, 7, "a0")
    s1 = _Segment(15, 30, "a1")
    s2 = _Segment(30, 40, "a2")
    segments = [s0, s1, s2]

    assert _segment_holding(SubEdit(1, 5, "lien", "LIEN"), segments) == s0
    assert _segment_holding(SubEdit(16, 20, "will", "must"), segments) == s1
    assert _segment_holding(SubEdit(5, 10, "t Acm", "t X"), segments) is None
    assert _segment_holding(SubEdit(8, 9, "c", "C"), segments) is None
    assert _segment_holding(SubEdit(30, 30, "", "x"), segments) == s1
    assert _segment_holding(SubEdit(30, 32, "ab", "cd"), segments) == s2
    assert _segment_holding(SubEdit(28, 32, "yzab", "YZAB"), segments) is None
    assert _segment_holding(SubEdit(10, 10, "", "x"), segments) is None


def test_joins_struck_run_at_gap_routes_deletions_beside_struck_text():
    gap_segments = [_Segment(0, 11, "a0"), _Segment(11, 30, "a1")]
    del_left = [_BlockChange(6, 11, "Delete", "A")]
    del_right = [_BlockChange(11, 17, "Delete", "A")]

    assert _joins_struck_run_at_gap(SubEdit(11, 17, "hotel ", ""), gap_segments, del_left) is True
    assert _joins_struck_run_at_gap(SubEdit(11, 16, "hotel", "motel"), gap_segments, del_left) is True
    assert _joins_struck_run_at_gap(SubEdit(6, 11, "golf ", ""), gap_segments, del_right) is True

    assert _joins_struck_run_at_gap(SubEdit(11, 11, "", "x"), gap_segments, del_left) is False
    assert _joins_struck_run_at_gap(SubEdit(11, 17, "hotel ", ""), gap_segments, [_BlockChange(6, 11, "Insert", "A")]) is False
    field_segments = [_Segment(0, 11, "a0"), _Segment(19, 30, "a1")]
    assert _joins_struck_run_at_gap(SubEdit(11, 17, "hotel ", ""), field_segments, del_left) is False

    # Pin the record_preserve_replace routing check so a deletion meeting a pending Delete at a
    # zero-width gap falls back to whole-block replace rather than staying surgical.
    block = _Block([[
        _BlockPortion("Text", "alpha "),
        _BlockPortion("Redline", kind="Delete", author="A", is_start=True),
        _BlockPortion("Text", "golf "),
        _BlockPortion("Redline", kind="Delete", author="A", is_start=False),
        _BlockPortion("Frame", ""),
        _BlockPortion("Text", "hotel india kilo mike november oscar papa."),
    ]])
    found = MagicMock()
    found.getString.return_value = "alpha golf hotel india kilo mike november oscar papa."
    sub_cursor = MagicMock()
    sub_cursor.createEnumeration.side_effect = block.createEnumeration
    sub_cursor.goRight.return_value = True
    sub_cursor.getString.return_value = "hotel "
    found.getText.return_value.createTextCursorByRange.return_value = sub_cursor

    doc = MagicMock()
    doc.getPropertyValue.return_value = True
    session = MagicMock()
    session.record_mutation.side_effect = lambda fn, **_kw: fn()
    written_ranges: list[list[object]] = []

    with patch(
        "plugin.writer.surgical_replace.replace_preserving_format",
        side_effect=lambda *_a, flattened, **_k: flattened.append(found),
    ):
        outcome = record_preserve_replace(
            session,
            doc,
            found,
            "alpha india kilo mike november oscar papa.",
            False,
            before_write=written_ranges.append,
        )

    assert outcome == FORMATTING_FLATTENED
    assert written_ranges == [[found]]


def test_offset0_insert_after_own_insertion_stays_surgical_for_edge_comment():
    """A zero-width comment at the paragraph end keeps an offset-0 insert surgical.

    The comment does not split the one text segment, so the plain-text gate has to see the
    fixed portion itself. The same insert on a paragraph with no fixed portion still goes whole.
    """
    old = "Beta clause text."
    new = "New Beta clause text."

    def _run(portions: list[object]) -> tuple[object, list[list[object]]]:
        block = _Block([portions])
        found = MagicMock()
        found.getString.return_value = old
        sub_cursor = MagicMock()
        sub_cursor.createEnumeration.side_effect = block.createEnumeration
        sub_cursor.getString.return_value = ""
        found.getText.return_value.createTextCursorByRange.return_value = sub_cursor
        doc = MagicMock()
        doc.getPropertyValue.return_value = True
        session = MagicMock()
        session.record_mutation.side_effect = lambda fn, **_kw: fn()
        written: list[list[object]] = []
        with (
            patch("plugin.writer.surgical_replace.follows_own_insertion", return_value=True),
            patch("plugin.writer.surgical_replace.run_in_undo_group", side_effect=lambda _d, _s, fn, **_k: fn()),
            patch("plugin.writer.surgical_replace.replace_preserving_format"),
        ):
            outcome = record_preserve_replace(
                session, doc, found, new, False, before_write=written.append,
            )
        assert outcome == FORMATTING_KEPT, outcome
        return found, written

    found, commented = _run([_BlockPortion("Text", old), _BlockPortion("Annotation", "")])
    # The surgical path selects the insertion from the text segment, not the whole block.
    assert commented == [[found.getText.return_value.createTextCursorByRange.return_value]]
    found, plain = _run([_BlockPortion("Text", old)])
    assert plain == [[found]]


def test_trim_to_segment_cuts_unchanged_text_across_fixed_portions():
    raw = "See Section 3.2, which applies."
    field_segments = [_Segment(0, 12, "a"), _Segment(15, 31, "b")]

    # Punctuation glued after a field trims to just the punctuation edit in the following segment.
    assert _trim_to_segment(SubEdit(12, 16, "3.2,", "3.2;"), field_segments, raw) == SubEdit(15, 16, ",", ";")
    assert _trim_to_segment(SubEdit(12, 16, "3.2,", "3.2"), field_segments, raw) == SubEdit(15, 16, ",", "")

    # Pure insertion directly after a field trims to a zero-width edit at the next segment start.
    raw_no_comma = "See Section 3.2 which"
    no_comma_segments = [_Segment(0, 12, "a"), _Segment(15, 21, "b")]
    assert _trim_to_segment(SubEdit(12, 15, "3.2", "3.2,"), no_comma_segments, raw_no_comma) == SubEdit(
        15, 15, "", ","
    )

    # Glued prefix before a field trims to the edit ending at the field start.
    raw_prefix = "See §3.2 now."
    prefix_segments = [_Segment(0, 5, "a"), _Segment(8, 13, "b")]
    assert _trim_to_segment(SubEdit(4, 8, "§3.2", "Sec.3.2"), prefix_segments, raw_prefix) == SubEdit(
        4, 5, "§", "Sec."
    )

    # Punctuation between two fields trims both ends.
    raw_two_fields = "See 3.2,4.1 ok."
    two_field_segments = [_Segment(0, 4, "a"), _Segment(7, 8, "b"), _Segment(11, 15, "c")]
    assert _trim_to_segment(SubEdit(4, 11, "3.2,4.1", "3.2;4.1"), two_field_segments, raw_two_fields) == SubEdit(
        7, 8, ",", ";"
    )

    # Zero-width gap at offset 7 (e.g. a point comment inside a word).
    raw_gap = "Hi, foobar."
    gap_segments = [_Segment(0, 7, "a"), _Segment(7, 11, "b")]
    assert _trim_to_segment(SubEdit(4, 10, "foobar", "foobaz"), gap_segments, raw_gap) == SubEdit(
        7, 10, "bar", "baz"
    )
    assert _trim_to_segment(SubEdit(4, 10, "foobar", "foo-bar"), gap_segments, raw_gap) == SubEdit(
        7, 7, "", "-"
    )

    # Unchanged returns: changed field text, edits changing both sides, or edits already in one segment.
    changed_field = SubEdit(12, 16, "3.2,", "3.3,")
    assert _trim_to_segment(changed_field, field_segments, raw) is changed_field

    raw_paren = "See (3.2) ok."
    paren_segments = [_Segment(0, 5, "a"), _Segment(8, 13, "b")]
    both_sides = SubEdit(4, 9, "(3.2)", "[3.2]")
    assert _trim_to_segment(both_sides, paren_segments, raw_paren) is both_sides

    inside_one = SubEdit(0, 3, "See", "Per")
    assert _trim_to_segment(inside_one, field_segments, raw) is inside_one


def test_block_redline_spans_ignores_zero_length_bookmarks():
    bookmarked = _Block([[
        _BlockPortion("Text", "See "),
        _BlockPortion("Bookmark", ""),
        _BlockPortion("Text", "Definitions"),
        _BlockPortion("Bookmark", ""),
        _BlockPortion("Text", " here."),
    ]])
    bm_offsets: set[int] = set()
    assert _block_redline_spans(bookmarked, bookmark_offsets=bm_offsets) == []
    assert bm_offsets == {4, 15}

    with_redline = _Block([[
        _BlockPortion("Bookmark", ""),
        _BlockPortion("Text", "Alpha "),
        _BlockPortion("Bookmark", ""),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=True),
        _BlockPortion("Text", "BETA"),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=False),
    ]])
    bm_offsets2: set[int] = set()
    assert _block_redline_spans(with_redline, bookmark_offsets=bm_offsets2) == [
        _BlockChange(6, 10, "Insert", "Alice")
    ]
    assert bm_offsets2 == {0, 6}


def test_trim_bookmark_sub_edit_routing():
    bm_offsets = {27, 36}
    # Punctuation append at interior bookmark end trims to pure insertion and stays surgical.
    assert _trim_bookmark_sub_edit(SubEdit(31, 36, "Goods", "Goods,"), bm_offsets, 50) == (
        SubEdit(36, 36, "", ","),
        False,
    )
    # A letter or digit append at an interior bookmark end routes to _whole() to expand the mark.
    assert _trim_bookmark_sub_edit(SubEdit(31, 36, "Goods", "Goods123"), bm_offsets, 50) == (
        SubEdit(31, 36, "Goods", "Goods123"),
        True,
    )
    # A combining mark continues the word like a letter, so it also routes to _whole().
    assert _trim_bookmark_sub_edit(SubEdit(31, 36, "Goods", "Goods\u0301"), bm_offsets, 50) == (
        SubEdit(31, 36, "Goods", "Goods\u0301"),
        True,
    )
    # Unrelated edit or non-append word replacement stays surgical.
    assert _trim_bookmark_sub_edit(SubEdit(0, 3, "The", "This"), bm_offsets, 50) == (
        SubEdit(0, 3, "The", "This"),
        False,
    )
    assert _trim_bookmark_sub_edit(SubEdit(31, 36, "Goods", "Products"), bm_offsets, 50) == (
        SubEdit(31, 36, "Goods", "Products"),
        False,
    )
    # Pure insertion at any bookmark offset stays surgical, at the hit's edges or interior.
    assert _trim_bookmark_sub_edit(SubEdit(36, 36, "", ","), bm_offsets, 50) == (
        SubEdit(36, 36, "", ","),
        False,
    )
    assert _trim_bookmark_sub_edit(SubEdit(9, 9, "", " and Services"), {0, 9}, 9) == (
        SubEdit(9, 9, "", " and Services"),
        False,
    )
    assert _trim_bookmark_sub_edit(SubEdit(0, 0, "", "Note: "), {0, 9}, 9) == (
        SubEdit(0, 0, "", "Note: "),
        False,
    )
    assert _trim_bookmark_sub_edit(SubEdit(36, 36, "", "Inc"), bm_offsets, 50) == (
        SubEdit(36, 36, "", "Inc"),
        False,
    )
    # Punctuation append at a bookmark ending at the hit's end also trims to a pure insertion.
    assert _trim_bookmark_sub_edit(SubEdit(4, 9, "Goods", "Goods, Inc."), {9}, 9) == (
        SubEdit(9, 9, "", ", Inc."),
        False,
    )
    # Half-open deletion bound: a point bookmark strictly at old_end < old_len survives in Writer
    # and stays surgical; at old_start, strictly inside, or at old_end == old_len routes to _whole().
    assert _trim_bookmark_sub_edit(SubEdit(3, 7, "not ", ""), {7}, 20) == (
        SubEdit(3, 7, "not ", ""),
        False,
    )
    assert _trim_bookmark_sub_edit(SubEdit(3, 7, "not ", ""), {3}, 20) == (
        SubEdit(3, 7, "not ", ""),
        True,
    )
    assert _trim_bookmark_sub_edit(SubEdit(14, 20, "today.", ""), {20}, 20) == (
        SubEdit(14, 20, "today.", ""),
        True,
    )


def test_block_redline_spans_tracks_insert_delete_and_clipped_boundaries():
    block = _Block([[
        _BlockPortion("Text", "Alpha "),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=True),
        _BlockPortion("Text", "BETA"),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=False),
        _BlockPortion("Redline", kind="Delete", author="Alice", is_start=True),
        _BlockPortion("Text", "beta"),
        _BlockPortion("Redline", kind="Delete", author="Alice", is_start=False),
        _BlockPortion("Text", " tail"),
    ]])
    assert _block_redline_spans(block, bookmark_offsets=set()) == [
        _BlockChange(6, 10, "Insert", "Alice"),
        _BlockChange(10, 14, "Delete", "Alice"),
    ]

    # End marker before any start (change started before range) -> starts at 0;
    # unclosed start marker (change ends after range) -> runs to end.
    clipped = _Block([[
        _BlockPortion("Text", "ETA"),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=False),
        _BlockPortion("Redline", kind="Delete", author="Alice", is_start=True),
        _BlockPortion("Text", "be"),
    ]])
    assert _block_redline_spans(clipped, bookmark_offsets=set()) == [
        _BlockChange(0, 3, "Insert", "Alice"),
        _BlockChange(3, 5, "Delete", "Alice"),
    ]


def test_visible_sub_edits_maps_offsets_across_deletions():
    raw = "Alpha BETAbeta gamma delta epsilon."
    spans = [_BlockChange(6, 10, "Insert", "Alice"), _BlockChange(10, 14, "Delete", "Alice")]

    res_delta = _visible_sub_edits(raw, "Alpha BETA gamma DELTA epsilon.", spans, 0.6)
    assert res_delta.sub_edits == [SubEdit(21, 26, "delta", "DELTA")]

    res_gamma = _visible_sub_edits(raw, "Alpha BETA GAMMA delta epsilon.", spans, 0.6)
    assert res_gamma.sub_edits == [SubEdit(15, 20, "gamma", "GAMMA")]

    res_beta = _visible_sub_edits(raw, "Alpha BETAX gamma delta epsilon.", spans, 0.6)
    assert res_beta.sub_edits == [SubEdit(6, 10, "BETA", "BETAX")]

    # Start-side seam: non-empty sub-edit right after a Delete maps after the struck run.
    res_seam = _visible_sub_edits(
        "Alpha old gamma delta.", "Alpha GAMMA delta.", [_BlockChange(6, 10, "Delete", "Alice")], 0.6
    )
    assert res_seam.sub_edits == [SubEdit(10, 15, "gamma", "GAMMA")]

    no_spans = _visible_sub_edits(raw, "Alpha BETAX gamma delta epsilon.", [], 0.6)
    direct = split_change(raw, "Alpha BETAX gamma delta epsilon.", 0.6)
    assert (no_spans.mode, no_spans.fraction_changed, no_spans.sub_edits) == (
        direct.mode,
        direct.fraction_changed,
        direct.sub_edits,
    )


def test_touches_pending_change_boundaries_and_authors():
    foreign_del = [_BlockChange(10, 14, "Delete", "Alice")]
    foreign_ins = [_BlockChange(6, 10, "Insert", "Alice")]
    # Untracked: abutting a foreign change stays surgical; sharing a character falls back.
    assert _touches_pending_change(SubEdit(14, 19, "gamma", "GAMMA"), foreign_del, recording=False) is False
    assert _touches_pending_change(SubEdit(13, 19, "dgamma", "DGAMMA"), foreign_del, recording=False) is True
    assert _touches_pending_change(SubEdit(0, 6, "Alpha ", "ALPHA "), foreign_ins, recording=False) is False
    assert _touches_pending_change(SubEdit(0, 7, "Alpha B", "ALPHA B"), foreign_ins, recording=False) is True
    assert _touches_pending_change(SubEdit(14, 14, "", "X"), foreign_del, recording=False) is False
    assert _touches_pending_change(SubEdit(8, 8, "", "X"), foreign_ins, recording=False) is True

    own_ins = [_BlockChange(6, 10, "Insert", INSERT_AUTHOR)]
    assert _touches_pending_change(SubEdit(6, 10, "BETA", "GAMMA"), own_ins, recording=False) is False

    own_del = [_BlockChange(10, 14, "Delete", DELETE_AUTHOR)]
    assert _touches_pending_change(SubEdit(8, 16, "x", "y"), own_del, recording=False) is True
    assert _touches_pending_change(SubEdit(14, 19, "gamma", "GAMMA"), own_del, recording=False) is False

    # Recording: edits overlapping a foreign Insert stay surgical; Deletes and Format do not.
    assert _touches_pending_change(SubEdit(8, 8, "", "X"), foreign_ins, recording=True) is False
    assert _touches_pending_change(SubEdit(6, 10, "BETA", "GAMMA"), foreign_ins, recording=True) is False
    assert _touches_pending_change(SubEdit(0, 7, "Alpha B", "ALPHA B"), foreign_ins, recording=True) is False
    assert _touches_pending_change(SubEdit(4, 12, "a beta g", "X"), foreign_ins, recording=True) is False
    assert (
        _touches_pending_change(
            SubEdit(8, 12, "x", "y"),
            [_BlockChange(6, 10, "Insert", "Alice"), _BlockChange(10, 14, "Delete", "Alice")],
            recording=True,
        )
        is True
    )
    assert _touches_pending_change(SubEdit(13, 19, "dgamma", "DGAMMA"), foreign_del, recording=True) is True
    assert (
        _touches_pending_change(
            SubEdit(6, 10, "BETA", "GAMMA"), [_BlockChange(6, 10, "Format", "Alice")], recording=True
        )
        is True
    )


def test_plan_sub_edits_routes_edits_over_foreign_insertions():
    # (a)/(b) Punctuation beside a cross-reference that is a foreign insertion: trimmed before
    # checking when recording, refused when untracked.
    xref_raw = "See Section 3.2, which applies."
    xref_new = "See Section 3.2; which applies."
    xref_segments = [_Segment(0, 12, "a"), _Segment(15, 31, "b")]
    xref_spans = [_BlockChange(12, 15, "Insert", "Alice")]
    assert _plan_sub_edits(xref_raw, xref_new, xref_spans, xref_segments, set(), {}) == [
        SubEdit(15, 16, ",", ";")
    ]
    assert _plan_sub_edits(xref_raw, xref_new, xref_spans, None, set(), {}) is None

    # (c)/(d) Word inside a foreign insertion: surgical when recording, refused when untracked.
    para = "Alpha beta gamma delta epsilon zeta eta theta."
    para_new = "Alpha beta GAMMA delta epsilon zeta eta theta."
    ins_spans = [_BlockChange(6, 17, "Insert", "Alice")]
    para_segments = [_Segment(0, len(para), "a")]
    assert _plan_sub_edits(para, para_new, ins_spans, para_segments, set(), {}) == [
        SubEdit(11, 16, "gamma", "GAMMA")
    ]
    assert _plan_sub_edits(para, para_new, ins_spans, None, set(), {}) is None

    # (e) Struck text inside an untrimmed edit blocks trimming so the edit stays whole-block.
    struck_raw = "See (Z3.2, which applies."
    struck_new = "See (Z3.2; which applies."
    struck_spans = [_BlockChange(5, 6, "Delete", "Alice")]
    struck_segments = [_Segment(0, 6, "a"), _Segment(9, 25, "b")]
    assert _plan_sub_edits(struck_raw, struck_new, struck_spans, struck_segments, set(), {}) is None

    # (f) Edits crossing either edge of, or covering, a foreign insertion: surgical when recording,
    # refused when untracked.
    edge_cases = [
        ("Alpha beta GAMMA DELTA epsilon zeta eta theta.", SubEdit(11, 22, "gamma delta", "GAMMA DELTA")),
        ("ALPHA BETA gamma delta epsilon zeta eta theta.", SubEdit(0, 10, "Alpha beta", "ALPHA BETA")),
        ("Alpha omega epsilon zeta eta theta.", SubEdit(6, 22, "beta gamma delta", "omega")),
    ]
    for edited, expected_sub in edge_cases:
        assert _plan_sub_edits(para, edited, ins_spans, para_segments, set(), {}) == [expected_sub]
        assert _plan_sub_edits(para, edited, ins_spans, None, set(), {}) is None


def test_bookmark_forces_whole_routes_recorded_bookmark_edges():
    cases: list[tuple[str, SubEdit, dict[int, set[BookmarkPortionKind]], bool]] = [
        ("first_word", SubEdit(0, 3, "The", "A"), {0: {"start"}, 60: {"end"}}, False),
        ("last_word", SubEdit(55, 60, "Site.", "Premises."), {0: {"start"}, 60: {"end"}}, False),
        ("range_over_word", SubEdit(29, 34, "Goods", "Products"), {29: {"start"}, 34: {"end"}}, False),
        ("point_at_start", SubEdit(29, 34, "Goods", "Products"), {29: {"point"}}, True),
        ("strictly_inside", SubEdit(29, 34, "Goods", "Products"), {31: {"start"}}, True),
        ("delete_at_range_start", SubEdit(0, 4, "The ", ""), {0: {"start"}, 60: {"end"}}, False),
        ("delete_at_range_end", SubEdit(54, 60, " Site.", ""), {0: {"start"}, 60: {"end"}}, False),
        ("delete_covering_range", SubEdit(29, 35, "Goods ", ""), {29: {"start"}, 35: {"end"}}, True),
        ("delete_at_point", SubEdit(29, 35, "Goods ", ""), {29: {"point"}}, True),
        ("insert_at_range_end", SubEdit(60, 60, "", " Today."), {0: {"start"}, 60: {"end"}}, False),
        ("insert_at_range_start", SubEdit(0, 0, "", "Note: "), {0: {"start"}, 60: {"end"}}, False),
        ("insert_between_marks", SubEdit(35, 35, "", "today "), {35: {"end", "start"}}, False),
        ("insert_at_hit_start_after_mark_end", SubEdit(0, 0, "", "Note: "), {0: {"end"}}, False),
        ("insert_at_point", SubEdit(60, 60, "", " Today."), {60: {"point"}}, True),
    ]
    for label, se, kinds, expected in cases:
        assert _bookmark_forces_whole(se, kinds) is expected, label

    p0 = "The Seller shall deliver the Goods to the Buyer at the Site."
    p0_new = "A Seller shall deliver the Goods to the Buyer at the Site."
    segs = [_Segment(0, len(p0), "a")]
    assert _plan_sub_edits(p0, p0_new, [], segs, {0, len(p0)}, {0: {"start"}, len(p0): {"end"}}) == [
        SubEdit(0, 3, "The", "A")
    ]
    assert _plan_sub_edits(p0, p0_new, [], segs, {0, len(p0)}, {0: {"point"}}) is None
    assert _plan_sub_edits(
        p0, p0.replace("Goods", "Goods, Inc."), [], segs, {29, 34}, {29: {"start"}, 34: {"end"}}
    ) == [SubEdit(34, 34, "", ", Inc.")]
    assert (
        _plan_sub_edits(p0, p0.replace("Goods", "Goods, Inc."), [], segs, {34}, {34: {"point"}}) is None
    )
    assert _plan_sub_edits(
        p0, p0.replace("Goods", "Goodsx"), [], segs, {29, 34}, {29: {"start"}, 34: {"end"}}
    ) == [SubEdit(29, 34, "Goods", "Goodsx")]
    assert _plan_sub_edits(
        p0, p0.replace("Goods", "Goods\u093e"), [], segs, {29, 34}, {29: {"start"}, 34: {"end"}}
    ) == [SubEdit(29, 34, "Goods", "Goods\u093e")]


def test_record_preserve_replace_leave_failure_raises_undo_context_leak():
    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_mgr.leaveUndoContext.side_effect = RuntimeError("leave failed")
    doc.getUndoManager.return_value = undo_mgr

    found = MagicMock()
    found.getString.return_value = "old text"
    session = MagicMock()
    session.changes = []
    session.record_mutation.side_effect = lambda fn, **_kw: fn()

    with patch("plugin.writer.surgical_replace.review_authors.split_author_colors", return_value=True), \
         patch("plugin.writer.surgical_replace._block_redline_spans", return_value=None), \
         patch("plugin.writer.surgical_replace.replace_preserving_format"):
        with pytest.raises(UndoContextLeakError) as exc_info:
            record_preserve_replace(session, doc, found, "new text", review=True)

    assert exc_info.value.code == "UNDO_CONTEXT_LEAK"
    assert "leave failed" in str(exc_info.value)
    undo_mgr.undo.assert_not_called()
