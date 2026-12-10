# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.writer.record_changes."""

import sys
from unittest.mock import MagicMock
import pytest

from plugin.doc.text_helpers import bounds_cover
from plugin.framework.errors import DocumentDisposedError
from plugin.writer import record_changes as record_changes_mod, review_authors
from plugin.writer.record_changes import (
    agent_insertion_bounds,
    comment_portions,
    deletion_author_or_noop,
    follows_own_insertion,
    inside_insertion_by,
    insert_recorded_content,
    is_recording_changes,
    overlaps_foreign_insertion,
    record_changes,
    redline_kinds_covering,
    redline_spans,
    starts_in_own_insertion,
    strike_keeping_comments,
    tracked_change_before_point,
    tracked_change_spans_past,
)
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum


class _FakeDoc:
    def __init__(self, recording: bool = False):
        self.recording = recording

    def getPropertyValue(self, name: str):
        if name == "RecordChanges":
            return self.recording
        raise KeyError(name)

    def setPropertyValue(self, name: str, val):
        if name == "RecordChanges":
            self.recording = bool(val)


def test_is_recording_changes_reads_property():
    doc = _FakeDoc(recording=True)
    assert is_recording_changes(doc) is True

    doc.recording = False
    assert is_recording_changes(doc) is False


def test_is_recording_changes_handles_read_exception():
    doc = MagicMock()
    doc.getPropertyValue.side_effect = RuntimeError("failed to read property")
    assert is_recording_changes(doc) is False


def test_record_changes_context_manager_temporarily_sets_state():
    doc = _FakeDoc(recording=False)
    assert doc.recording is False

    with record_changes(doc, True) as was_recording:
        assert was_recording is False
        assert doc.recording is True

    assert doc.recording is False


def test_record_changes_preserves_initial_state_on_exception():
    doc = _FakeDoc(recording=True)

    with pytest.raises(ValueError, match="inside error"):
        with record_changes(doc, False) as was_recording:
            assert was_recording is True
            assert doc.recording is False
            raise ValueError("inside error")

    assert doc.recording is True


def test_record_changes_propagates_an_exception_that_refuses_attribute_writes():
    from tests.uno_fakes import PyUnoSimulatedException

    doc = _FakeDoc(recording=False)
    err = PyUnoSimulatedException("text interface and cursor not related")

    with pytest.raises(PyUnoSimulatedException) as caught:
        with record_changes(doc, True):
            raise err

    assert caught.value is err
    assert doc.recording is False


def test_record_changes_no_op_when_already_in_desired_state():
    doc = _FakeDoc(recording=True)
    with record_changes(doc, True) as was_recording:
        assert was_recording is True
        assert doc.recording is True
    assert doc.recording is True


class _ClosableDoc(_FakeDoc):
    def __init__(self, recording: bool = False):
        super().__init__(recording)
        self.closed = False

    def getPropertyValue(self, name: str):
        if self.closed:
            raise DisposedException("gone")
        return super().getPropertyValue(name)

    def setPropertyValue(self, name: str, val):
        if self.closed:
            raise DisposedException("gone")
        super().setPropertyValue(name, val)


def test_record_changes_keeps_the_block_error_when_the_document_closes():
    doc = _ClosableDoc(recording=False)
    err = ValueError("block failure")

    with pytest.raises(ValueError) as caught:
        with record_changes(doc, True):
            doc.closed = True
            raise err

    assert caught.value is err


def test_record_changes_raises_disposal_after_a_finished_block():
    doc = _ClosableDoc(recording=False)

    with pytest.raises(DocumentDisposedError):
        with record_changes(doc, True):
            doc.closed = True


def test_insert_recorded_content_cleans_up_placeholders_when_insert_raises():
    model = MagicMock()
    model.getPropertyValue.return_value = True
    host = MagicMock()
    span = MagicMock(name="span")
    middle = MagicMock(name="middle")
    tail = MagicMock(name="tail")
    head = MagicMock(name="head")
    host.createTextCursorByRange.side_effect = [span, middle, tail, head]
    host.insertTextContent.side_effect = RuntimeError("insert boom")
    cursor = MagicMock()

    with pytest.raises(RuntimeError, match="insert boom"):
        insert_recorded_content(model, host, cursor, MagicMock())

    host.insertString.assert_called_once_with(span, "xx", True)
    tail.setString.assert_called_once_with("")
    head.setString.assert_called_once_with("")


def test_insert_recorded_content_reports_recording():
    unrecorded = _FakeDoc(recording=False)
    host_off = MagicMock()
    cursor_off = MagicMock()
    assert insert_recorded_content(unrecorded, host_off, cursor_off, MagicMock()) is False
    host_off.insertTextContent.assert_called_once()

    recorded = _FakeDoc(recording=True)
    host_on = MagicMock()
    assert insert_recorded_content(recorded, host_on, MagicMock(), MagicMock()) is True


class _FakeText:
    def __init__(self, *, raise_on_compare: bool = False):
        self._raise_on_compare = raise_on_compare

    def compareRegionStarts(self, a, b):
        if self._raise_on_compare:
            raise RuntimeError("different text")
        return 1 if a[0] < b[0] else (0 if a[0] == b[0] else -1)

    def compareRegionEnds(self, a, b):
        if self._raise_on_compare:
            raise RuntimeError("different text")
        return 1 if a[1] < b[1] else (0 if a[1] == b[1] else -1)


class _BoundedText(_FakeText):
    def __init__(self, lo: int, hi: int):
        super().__init__()
        self._lo = lo
        self._hi = hi

    def createEnumeration(self):
        return FakeUnoEnum([])

    def getStart(self):
        return _FakePoint(self._lo, self._lo, text=self)

    def getEnd(self):
        return _FakePoint(self._hi, self._hi, text=self)


class _FakePoint:
    def __init__(self, lo, hi=None, *, text=None):
        self._lo = lo
        self._hi = lo if hi is None else hi
        self._text = text

    def __getitem__(self, idx):
        return (self._lo, self._hi)[idx]

    def getText(self):
        return self._text

    def getStart(self):
        return self


class _FakeRange:
    def __init__(self, lo, hi, *, text=None):
        self._lo = _FakePoint(lo, text=text)
        self._hi = _FakePoint(hi, text=text)

    def __getitem__(self, idx):
        return (self._lo._lo, self._hi._hi)[idx]

    def getText(self):
        return self._lo.getText()

    def getStart(self):
        return self._lo

    def getEnd(self):
        return self._hi


class _FakeRL:
    def __init__(self, kind, start, end, *, author="WriterAgent", comment=""):
        self._kind = kind
        self._author = author
        self._comment = comment
        self._start = start
        self._end = end

    def getPropertyValue(self, name):
        if name == "RedlineType":
            return self._kind
        if name == "RedlineAuthor":
            return self._author
        if name == "RedlineComment":
            return self._comment
        if name == "RedlineStart":
            return self._start
        if name == "RedlineEnd":
            return self._end
        raise KeyError(name)


class _FakeRedlines:
    def __init__(self, items):
        self._items = items
        self.read_indices: list[int] = []

    def getCount(self):
        return len(self._items)

    def getByIndex(self, idx):
        self.read_indices.append(idx)
        return self._items[idx]

    def createEnumeration(self):
        return FakeUnoEnum(self._items)


class _FakeRedlineDoc:
    def __init__(self, items):
        self._redlines = _FakeRedlines(items)

    def getRedlines(self):
        return self._redlines


def _streaming_doc(first, second):
    released: list[bool] = []
    seen: list[bool] = []

    class _TrackedRL(_FakeRL):
        def __del__(self):
            released.append(True)

    class _CheckingRL(_FakeRL):
        def getPropertyValue(self, name):
            if name == "RedlineType":
                seen.append(bool(released))
            return super().getPropertyValue(name)

    class _StreamingEnum:
        def __init__(self):
            self._step = 0

        def hasMoreElements(self):
            return self._step < 2

        def nextElement(self):
            self._step += 1
            if self._step == 1:
                return _TrackedRL(*first)
            return _CheckingRL(*second)

    class _StreamingRedlines:
        def getCount(self):
            return 2

        def createEnumeration(self):
            return _StreamingEnum()

    class _StreamingDoc:
        def getRedlines(self):
            return _StreamingRedlines()

    return _StreamingDoc(), released, seen


def test_redline_kinds_covering():
    text = _FakeText()
    bad_text = _FakeText(raise_on_compare=True)
    target = _FakePoint(5, 10, text=text)
    doc = _FakeRedlineDoc([
        _FakeRL("Delete", _FakePoint(0, 0, text=text), _FakePoint(15, 15, text=text)),   # covers
        _FakeRL("Insert", _FakePoint(5, 5, text=text), _FakePoint(10, 10, text=text)),   # exact match covers
        _FakeRL("Format", _FakePoint(6, 6, text=text), _FakePoint(12, 12, text=text)),   # starts after target
        _FakeRL("Format", _FakePoint(0, 0, text=bad_text), _FakePoint(15, 15, text=bad_text)),  # compare raises -> skipped
    ])
    assert redline_kinds_covering(redline_spans(doc), target) == {"Delete", "Insert"}

    # Every redline stays referenced until the scan finishes (held_redlines).
    streaming_doc, released, seen = _streaming_doc(
        ("Insert", _FakePoint(0, 0, text=text), _FakePoint(2, 2, text=text)),
        ("Delete", _FakePoint(3, 3, text=text), _FakePoint(5, 5, text=text)),
    )
    assert len(redline_spans(streaming_doc)) == 2
    assert seen == [False]
    assert released == [True]

    class _DisposedRL:
        def getPropertyValue(self, name):
            if name == "RedlineStart":
                raise DocumentDisposedError("gone")
            return _FakePoint(0, 0, text=text)

    with pytest.raises(DocumentDisposedError):
        redline_spans(_FakeRedlineDoc([_DisposedRL()]))


@pytest.mark.parametrize(
    "start,end,expected",
    [
        pytest.param(5, 15, True, id="overlaps_start"),
        pytest.param(15, 25, True, id="overlaps_end"),
        pytest.param(5, 25, True, id="contains_range"),
        pytest.param(12, 18, True, id="inside_range"),
        pytest.param(10, 20, True, id="exact_match"),
        pytest.param(0, 10, False, id="adjacent_before"),
        pytest.param(20, 30, False, id="adjacent_after"),
    ],
)
def test_overlaps_foreign_insertion_bounds(start, end, expected):
    text = _FakeText()
    ranges = [_FakeRange(10, 20, text=text)]
    doc = _FakeRedlineDoc([_FakeRL("Insert", _FakePoint(start, text=text), _FakePoint(end, text=text), author="Alice")])
    assert overlaps_foreign_insertion(doc, ranges, "WriterAgent") is expected


def test_overlaps_foreign_insertion():
    text = _FakeText()
    ranges = [_FakeRange(10, 20, text=text), _FakeRange(40, 50, text=text)]

    # Own author and non-Insert redlines are ignored even when overlapping.
    assert overlaps_foreign_insertion(_FakeRedlineDoc([
        _FakeRL("Insert", _FakePoint(12, text=text), _FakePoint(18, text=text), author="WriterAgent"),
        _FakeRL("Delete", _FakePoint(12, text=text), _FakePoint(18, text=text), author="Alice"),
        _FakeRL("Format", _FakePoint(12, text=text), _FakePoint(18, text=text), author="Alice"),
    ]), ranges, "WriterAgent") is False

    # Later range in a multi-range target is also checked.
    assert overlaps_foreign_insertion(_FakeRedlineDoc([
        _FakeRL("Insert", _FakePoint(42, text=text), _FakePoint(48, text=text), author="Alice"),
    ]), ranges, "WriterAgent") is True

    # One insertion that cannot be compared or read is skipped, so it does not mark the
    # ranges as overlapped; a readable overlapping one after it still counts.
    bad_text = _FakeText(raise_on_compare=True)
    incomparable = _FakeRL("Insert", _FakePoint(0, text=bad_text), _FakePoint(5, text=bad_text), author="Alice")
    unreadable = _FakeRL("Insert", object(), object(), author="Alice")
    assert overlaps_foreign_insertion(_FakeRedlineDoc([incomparable, unreadable]), ranges, "WriterAgent") is False
    assert overlaps_foreign_insertion(_FakeRedlineDoc([
        incomparable,
        _FakeRL("Insert", _FakePoint(42, text=text), _FakePoint(48, text=text), author="Alice"),
    ]), ranges, "WriterAgent") is True

    class _DisposedRL:
        def getPropertyValue(self, name):
            if name == "RedlineType":
                return "Insert"
            if name == "RedlineAuthor":
                return "Alice"
            if name == "RedlineStart":
                raise DocumentDisposedError("gone")
            return _FakePoint(0, text=text)

    with pytest.raises(DocumentDisposedError):
        overlaps_foreign_insertion(_FakeRedlineDoc([_DisposedRL()]), ranges, "WriterAgent")


def test_redline_kinds_covering_table_start():
    text = MagicMock()
    text.compareRegionStarts.return_value = 0
    text.compareRegionEnds.return_value = 0
    anchor = MagicMock()
    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table.getAnchor.return_value = anchor
    end = MagicMock()
    end.getText.return_value = text

    rl = MagicMock()
    rl.getPropertyValue.side_effect = lambda k: {
        "RedlineStart": table,
        "RedlineEnd": end,
        "RedlineType": "Delete",
    }[k]
    redlines = MagicMock()
    redlines.getCount.return_value = 1
    redlines.createEnumeration.return_value = MagicMock(
        hasMoreElements=MagicMock(side_effect=[True, False]),
        nextElement=MagicMock(return_value=rl),
    )
    doc = MagicMock()
    doc.getRedlines.return_value = redlines
    target = MagicMock()
    target.getText.return_value = text
    assert redline_kinds_covering(redline_spans(doc), target) == {"Delete"}
    text.compareRegionStarts.assert_called_once()
    assert text.compareRegionStarts.call_args[0][0] is anchor


@pytest.mark.parametrize(
    ("kind", "start_pos", "end_pos", "point_pos", "at_para_start", "prev_end_pos", "expected"),
    [
        # Insert/Delete starting at or after point -> False
        ("Insert", 5, 8, 5, False, None, False),
        ("Delete", 5, 8, 5, False, None, False),
        # Insert starting before point: ends before -> False, at -> True, after -> True
        ("Insert", 1, 4, 5, False, None, False),
        ("Insert", 1, 5, 5, False, None, True),
        ("Insert", 1, 7, 5, False, None, True),
        # Delete starting before point: ends before -> False, at (mid-para) -> False, after -> True
        ("Delete", 1, 4, 5, False, None, False),
        ("Delete", 1, 5, 5, False, None, False),
        ("Delete", 1, 7, 5, False, None, True),
        # Previous-paragraph arm when point is at paragraph start
        ("Insert", 1, 4, 5, True, 4, True),
        ("Delete", 1, 4, 5, True, 4, True),
        ("Insert", 1, 3, 5, True, 4, False),
        # Format redlines are ignored
        ("Format", 1, 7, 5, False, None, False),
    ],
)
def test_tracked_change_before_point(
    kind, start_pos, end_pos, point_pos, at_para_start, prev_end_pos, expected
):
    from plugin.writer.record_changes import tracked_change_before_point

    text = _FakeText()
    point = _FakePoint(point_pos, text=text)
    cur = MagicMock()
    cur.isStartOfParagraph.return_value = at_para_start
    if prev_end_pos is not None:
        cur.goLeft.return_value = True
        cur.getStart.return_value = _FakePoint(prev_end_pos, text=text)
    else:
        cur.goLeft.return_value = False
    text.createTextCursorByRange = lambda _r: cur

    rl = _FakeRL(kind, _FakePoint(start_pos, text=text), _FakePoint(end_pos, text=text), author="Alice")
    doc = _FakeRedlineDoc([rl])
    assert tracked_change_before_point(doc, point) is expected


@pytest.mark.parametrize(
    ("kind", "start_pos", "end_pos", "span_start", "span_end", "expected", "raise_cmp"),
    [
        ("Insert", 1, 10, 3, 7, True, False),
        ("Delete", 1, 10, 3, 7, True, False),
        ("Insert", 3, 10, 3, 7, False, False),  # equal start
        ("Delete", 1, 7, 3, 7, False, False),   # equal end
        ("Insert", 4, 6, 3, 7, False, False),   # inside span
        ("Delete", 0, 2, 3, 7, False, False),   # before span
        ("Insert", 8, 12, 3, 7, False, False),  # after span
        ("Format", 1, 10, 3, 7, False, False),  # Format ignored
        ("Delete", 1, 10, 3, 7, False, True),   # comparison raising -> False
    ],
)
def test_tracked_change_spans_past(kind, start_pos, end_pos, span_start, span_end, expected, raise_cmp):
    from plugin.writer.record_changes import tracked_change_spans_past

    text = _FakeText(raise_on_compare=raise_cmp)
    span = _FakePoint(span_start, span_end, text=text)

    rl = _FakeRL(
        kind,
        _FakePoint(start_pos, start_pos, text=text),
        _FakePoint(end_pos, end_pos, text=text),
        author="Alice",
    )
    doc = _FakeRedlineDoc([rl])
    assert tracked_change_spans_past(doc, span) is expected


def test_has_redline_covering_and_overlapping_skip_trailing_redlines():
    from plugin.writer.record_changes import has_redline_covering, has_redline_overlapping

    text = _FakeText()
    # Sorted by start, as SwRedlineTable keeps them: only redline #1 touches target [10, 12).
    items = [
        _FakeRL("Insert", _FakePoint(0, 0, text=text), _FakePoint(2, 2, text=text)),
        _FakeRL("Delete", _FakePoint(9, 9, text=text), _FakePoint(13, 13, text=text)),
        _FakeRL("Insert", _FakePoint(20, 20, text=text), _FakePoint(25, 25, text=text)),
        _FakeRL("Insert", _FakePoint(30, 30, text=text), _FakePoint(35, 35, text=text)),
        _FakeRL("Insert", _FakePoint(40, 40, text=text), _FakePoint(45, 45, text=text)),
    ]
    doc = _FakeRedlineDoc(items)
    redlines = doc.getRedlines()
    target = _FakeRange(10, 12, text=text)

    assert has_redline_covering(doc, target) is True
    assert redlines.read_indices
    assert 3 not in redlines.read_indices and 4 not in redlines.read_indices

    redlines.read_indices.clear()
    assert has_redline_overlapping(doc, target) is True
    assert redlines.read_indices
    assert 3 not in redlines.read_indices and 4 not in redlines.read_indices

    # Boundary-touching redline [0, 10) does not overlap [10, 12).
    edge_doc = _FakeRedlineDoc([
        _FakeRL("Delete", _FakePoint(0, 0, text=text), _FakePoint(10, 10, text=text)),
    ])
    assert has_redline_overlapping(edge_doc, target) is False

    # Target past all redlines: none cover or overlap.
    assert has_redline_covering(doc, _FakeRange(50, 52, text=text)) is False
    assert has_redline_overlapping(doc, _FakeRange(50, 52, text=text)) is False

    # Empty redline table short-circuits.
    assert has_redline_covering(_FakeRedlineDoc([]), target) is False
    assert has_redline_overlapping(_FakeRedlineDoc([]), target) is False

    # Failed compare fails closed for overlapping, returns False for covering.
    bad_text = _FakeText(raise_on_compare=True)
    bad_target = _FakeRange(10, 12, text=bad_text)
    bad_doc = _FakeRedlineDoc([_FakeRL("Format", _FakePoint(0, 0, text=bad_text), _FakePoint(1, 1, text=bad_text))])
    assert has_redline_covering(bad_doc, bad_target) is False
    assert has_redline_overlapping(bad_doc, bad_target) is True

    # Header redline in a foreign XText is skipped for both overlapping and covering,
    # even when compareRegionStarts would not raise.
    header_text = _FakeText()
    header_doc = _FakeRedlineDoc([
        _FakeRL("Delete", _FakePoint(0, 0, text=header_text), _FakePoint(50, 50, text=header_text)),
    ])
    assert has_redline_overlapping(header_doc, target) is False
    assert has_redline_covering(header_doc, target) is False


def test_tracked_change_scans_skip_foreign_text_without_throwing():
    body = _FakeText()
    header = _FakeText()
    point = _FakePoint(5, 5, text=body)
    cur = MagicMock()
    cur.isStartOfParagraph.return_value = False
    cur.goLeft.return_value = False
    body.createTextCursorByRange = lambda _r: cur

    # Foreign-text redline spans (1, 10) in node order around point 5 / span (3, 7) and does not raise.
    doc = _FakeRedlineDoc([
        _FakeRL("Insert", _FakePoint(1, 1, text=header), _FakePoint(10, 10, text=header), author="Alice"),
    ])
    assert tracked_change_before_point(doc, point) is False
    assert tracked_change_spans_past(doc, _FakePoint(3, 7, text=body)) is False


def test_tracked_change_scans_skip_a_redline_whose_type_cannot_be_read():
    """A non-disposal error reading RedlineType leaves that redline out of both guards."""
    text = _FakeText()
    point = _FakePoint(5, text=text)
    cur = MagicMock()
    cur.isStartOfParagraph.return_value = False
    cur.goLeft.return_value = False
    text.createTextCursorByRange = lambda _r: cur

    class _UnreadableType(_FakeRL):
        def getPropertyValue(self, name):
            if name == "RedlineType":
                raise RuntimeError("redline has no document")
            return super().getPropertyValue(name)

    start = _FakePoint(1, text=text)
    end = _FakePoint(10, text=text)
    span = _FakePoint(3, 7, text=text)
    readable = _FakeRedlineDoc([_FakeRL("Insert", start, end)])
    assert tracked_change_before_point(readable, point) is True
    assert tracked_change_spans_past(readable, span) is True

    unreadable = _FakeRedlineDoc([_UnreadableType("Insert", start, end)])
    assert tracked_change_before_point(unreadable, point) is False
    assert tracked_change_spans_past(unreadable, span) is False


def test_redline_authors_per_range_reads_redlines_once():
    from plugin.writer.record_changes import redline_authors_per_range

    text = _FakeText()
    bad_text = _FakeText(raise_on_compare=True)
    r1 = _FakeRange(1, 5, text=text)
    r2 = _FakeRange(10, 15, text=text)
    doc = _FakeRedlineDoc([
        _FakeRL("Insert", _FakePoint(2, 2, text=text), _FakePoint(4, 4, text=text), author="Alice"),
        _FakeRL("Insert", _FakePoint(11, 11, text=text), _FakePoint(13, 13, text=text), author="Bob"),
        _FakeRL("Insert", _FakePoint(0, 0, text=bad_text), _FakePoint(1, 1, text=bad_text), author="Carol"),
    ])
    enum_calls = 0
    orig_get_redlines = doc.getRedlines

    def counting_redlines():
        nonlocal enum_calls
        redlines = orig_get_redlines()
        orig_enum = redlines.createEnumeration

        def wrapped_enum():
            nonlocal enum_calls
            enum_calls += 1
            return orig_enum()

        redlines.createEnumeration = wrapped_enum
        return redlines

    doc.getRedlines = counting_redlines
    assert redline_authors_per_range(doc, [r1, r2], "Insert") == [{"Alice"}, {"Bob"}]
    assert enum_calls == 1


@pytest.mark.parametrize("scan_fn", [tracked_change_before_point, tracked_change_spans_past])
def test_tracked_change_scans_hold_every_redline_until_the_scan_ends(scan_fn):
    text = _FakeText()
    point = _FakePoint(5, 5, text=text)
    cur = MagicMock()
    cur.isStartOfParagraph.return_value = False
    cur.goLeft.return_value = False
    text.createTextCursorByRange = lambda _r: cur

    doc, released, seen = _streaming_doc(
        ("Format", _FakePoint(0, 0, text=text), _FakePoint(2, 2, text=text)),
        ("Insert", _FakePoint(1, 1, text=text), _FakePoint(8, 8, text=text)),
    )
    assert scan_fn(doc, point) is True
    assert seen == [False]
    assert released == [True]


def test_inside_insertion_by_respects_strict_and_same_text():
    body = _BoundedText(10, 50)
    header = _FakeText()
    doc = _FakeRedlineDoc([
        _FakeRL("Insert", _FakePoint(15, 15, text=body), _FakePoint(25, 25, text=body), author="WriterAgent"),
        _FakeRL("Delete", _FakePoint(10, 10, text=body), _FakePoint(40, 40, text=body), author="WriterAgent"),
        _FakeRL("Insert", _FakePoint(10, 10, text=body), _FakePoint(40, 40, text=body), author="Other"),
    ])

    # Non-strict includes exact bounds; strict requires the insertion to extend past both ends.
    assert inside_insertion_by(doc, [_FakeRange(16, 24, text=body)], "WriterAgent", strict=True) is True
    assert inside_insertion_by(doc, [_FakeRange(15, 25, text=body)], "WriterAgent", strict=False) is True
    assert inside_insertion_by(doc, [_FakeRange(15, 24, text=body)], "WriterAgent", strict=True) is False
    assert inside_insertion_by(doc, [_FakeRange(16, 25, text=body)], "WriterAgent", strict=True) is False
    assert inside_insertion_by(doc, [], "WriterAgent", strict=True) is False

    # Foreign-text range is rejected by same_text's bounds check rather than node-order comparison.
    foreign = _FakeRange(1, 3, text=header)
    assert inside_insertion_by(doc, [foreign], "WriterAgent", strict=False) is False
    assert inside_insertion_by(doc, [foreign], "WriterAgent", strict=True) is False

    # Disposal propagates rather than being swallowed as False.
    disposed_range = MagicMock()
    disposed_range.getText.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        inside_insertion_by(doc, [disposed_range], "WriterAgent", strict=True)


def test_portion_type_does_not_fall_back_to_attribute():
    from plugin.writer.record_changes import _portion_type

    class _AttrOnly:
        TextPortionType = "Redline"

        def getPropertyValue(self, name):
            raise RuntimeError(name)

    assert _portion_type(_AttrOnly()) is None


def test_portion_type_closed_document_raises():
    from plugin.writer.record_changes import _portion_type

    class _Closed:
        def getPropertyValue(self, name):
            raise DisposedException("closed")

    with pytest.raises(DocumentDisposedError):
        _portion_type(_Closed())


def test_portion_type_missing_property_is_not_a_redline():
    from plugin.writer.record_changes import _portion_type

    class _Paragraph:
        def getPropertyValue(self, name):
            raise RuntimeError("paragraph has no %s" % name)

    assert _portion_type(_Paragraph()) is None


def _failing_enum_range(exc: Exception) -> MagicMock:
    class _FailingEnum:
        def hasMoreElements(self):
            raise exc

    text_range = MagicMock()
    text_range.getText.return_value.compareRegionStarts.return_value = 0
    text_range.createEnumeration.return_value = _FailingEnum()
    return text_range


def test_range_has_redline_closed_document_raises():
    from plugin.writer.record_changes import range_has_redline

    text_range = _failing_enum_range(DisposedException("closed"))
    with pytest.raises(DocumentDisposedError):
        range_has_redline(MagicMock(), text_range)


def test_range_has_redline_walk_failure_refuses():
    from plugin.writer.record_changes import range_has_redline

    text_range = _failing_enum_range(RuntimeError("broken"))
    assert range_has_redline(MagicMock(), text_range) is True


def test_is_blocking_redline_unreadable_kind_refuses():
    from plugin.writer.record_changes import INSERT_DELETE_REDLINES, _is_blocking_redline

    class _UnreadableKind:
        def getPropertyValue(self, name):
            if name == "TextPortionType":
                return "Redline"
            raise RuntimeError(name)

    assert _is_blocking_redline(_UnreadableKind(), INSERT_DELETE_REDLINES) is True


def test_deletion_author_noop_when_review_authors_missing(monkeypatch):
    """LibrePy omits review_authors; tracked-delete helper must not ImportError."""
    import contextlib
    import sys

    monkeypatch.setitem(sys.modules, "plugin.writer.review_authors", None)
    cm = deletion_author_or_noop(object(), object(), strict=False)
    with cm:
        pass
    assert isinstance(cm, contextlib.nullcontext)


class _FakePortion:
    def __init__(self, kind: str, start: int, end: int):
        self._kind = kind
        self._start = start
        self._end = end

    def getPropertyValue(self, name: str):
        if name == "TextPortionType":
            return self._kind
        raise KeyError(name)

    def getStart(self):
        return self._start

    def getEnd(self):
        return self._end


class _FakePara:
    def __init__(self, portions, *, is_para: bool = True):
        self._portions = portions
        self._is_para = is_para

    def supportsService(self, svc: str) -> bool:
        return self._is_para and svc == "com.sun.star.text.Paragraph"

    def createEnumeration(self):
        return FakeUnoEnum(self._portions)


def test_comment_portions_lists_only_comment_portions_in_paragraphs():
    p_text = _FakePortion("Text", 0, 5)
    p_point = _FakePortion("Annotation", 5, 6)
    p_end = _FakePortion("AnnotationEnd", 10, 11)
    p_in_table = _FakePortion("Annotation", 20, 21)
    text_range = MagicMock()
    text_range.createEnumeration.return_value = FakeUnoEnum([
        _FakePara([p_text, p_point, p_end], is_para=True),
        _FakePara([p_in_table], is_para=False),
    ])
    assert comment_portions(text_range) == [p_point, p_end]


def test_strike_keeping_comments_splits_around_comment_portions_when_recording():
    cleared_spans: list[tuple[int, int]] = []

    class _PieceCursor:
        def __init__(self, start: int):
            self._start = start
            self._end = start

        def gotoRange(self, end: int, expand: bool):
            assert expand is True
            self._end = end

        def setString(self, value: str):
            assert value == ""
            cleared_spans.append((self._start, self._end))

    text = MagicMock()
    text.createTextCursorByRange.side_effect = _PieceCursor

    p_point = _FakePortion("Annotation", 5, 6)
    p_end = _FakePortion("AnnotationEnd", 12, 13)
    doomed = MagicMock()
    doomed.getText.return_value = text
    doomed.getStart.return_value = 0
    doomed.getEnd.return_value = 20
    doomed.createEnumeration.return_value = FakeUnoEnum([_FakePara([p_point, p_end])])

    assert strike_keeping_comments(_FakeDoc(recording=True), doomed) is True
    assert cleared_spans == [(0, 5), (6, 12), (13, 20)]
    doomed.setString.assert_not_called()

    # Recording with no comment portion in range clears in one call and returns False.
    no_comments = MagicMock()
    no_comments.createEnumeration.return_value = FakeUnoEnum([_FakePara([_FakePortion("Text", 0, 10)])])
    assert strike_keeping_comments(_FakeDoc(recording=True), no_comments) is False
    no_comments.setString.assert_called_once_with("")

    # Untracked: clears the whole range in one call without enumerating portions.
    untracked = MagicMock()
    assert strike_keeping_comments(_FakeDoc(recording=False), untracked) is False
    untracked.setString.assert_called_once_with("")
    untracked.createEnumeration.assert_not_called()


def test_agent_insertion_bounds_uses_insert_author_and_is_empty_without_review_authors(monkeypatch):
    import sys

    text = _FakeText()
    rng = _FakeRange(15, 25, text=text)
    agent_doc = _FakeRedlineDoc([
        _FakeRL("Insert", _FakePoint(15, 15, text=text), _FakePoint(25, 25, text=text), author="WriterAgent"),
    ])
    other_doc = _FakeRedlineDoc([
        _FakeRL("Insert", _FakePoint(15, 15, text=text), _FakePoint(25, 25, text=text), author="Other"),
    ])

    bounds = agent_insertion_bounds(agent_doc)
    assert len(bounds) == 1
    assert bounds_cover(bounds[0], rng, strict=False) is True
    assert agent_insertion_bounds(other_doc) == []

    monkeypatch.setitem(sys.modules, "plugin.writer.review_authors", None)
    assert agent_insertion_bounds(agent_doc) == []


def test_starts_in_own_insertion_counts_only_the_recording_author(monkeypatch):
    body = _BoundedText(0, 100)
    doc = _FakeRedlineDoc([
        _FakeRL("Insert", _FakePoint(10, 10, text=body), _FakePoint(30, 30, text=body), author="Counterparty"),
        _FakeRL("Insert", _FakePoint(50, 50, text=body), _FakePoint(70, 70, text=body), author="Alice Smith"),
    ])
    counterparty_range = _FakeRange(15, 25, text=body)
    alice_range = _FakeRange(55, 65, text=body)

    monkeypatch.setattr(record_changes_mod, "get_ctx", lambda: object())
    monkeypatch.setattr(review_authors, "recording_author", lambda _ctx: "Alice Smith")
    assert starts_in_own_insertion(doc, [counterparty_range]) is False
    assert starts_in_own_insertion(doc, [alice_range]) is True

    monkeypatch.setattr(review_authors, "recording_author", lambda _ctx: None)
    assert starts_in_own_insertion(doc, [counterparty_range]) is True

    monkeypatch.setitem(sys.modules, "plugin.writer.review_authors", None)
    assert starts_in_own_insertion(doc, [counterparty_range]) is True


def test_follows_own_insertion_needs_an_uncommented_own_insertion_ending_the_previous_paragraph(monkeypatch):
    """An own uncommented Insert that ends the previous paragraph is the only one LibreOffice would join."""
    body = _BoundedText(0, 100)
    monkeypatch.setattr(record_changes_mod, "get_ctx", lambda: object())
    monkeypatch.setattr(review_authors, "recording_author", lambda _ctx: "Alice Smith")

    def ask(author: str, end: int, *, comment: str = "", at_start: bool = True, go_left: bool = True) -> bool:
        cursor = MagicMock()
        cursor.isStartOfParagraph.return_value = at_start
        cursor.goLeft.return_value = go_left
        cursor.getStart.return_value = _FakePoint(40, text=body)
        para = MagicMock()
        para.getText.return_value.createTextCursorByRange.return_value = cursor
        doc = _FakeRedlineDoc([
            _FakeRL(
                "Insert",
                _FakePoint(30, text=body),
                _FakePoint(end, text=body),
                author=author,
                comment=comment,
            ),
        ])
        return follows_own_insertion(doc, para)

    assert ask("Alice Smith", 40) is True
    assert ask("Alice Smith", 40, comment="wa-review:1") is False
    assert ask("Counterparty", 40) is False
    assert ask("Alice Smith", 39) is False
    assert ask("Alice Smith", 40, at_start=False) is False
    assert ask("Alice Smith", 40, go_left=False) is False

    monkeypatch.setattr(review_authors, "recording_author", lambda _ctx: None)
    assert ask("Counterparty", 40) is True
