# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Text in floating draw shapes, Word text boxes and comments."""
from unittest.mock import MagicMock

import pytest

from plugin.framework.errors import DocumentDisposedError
from plugin.tests.testing_utils import DisposedException
from plugin.writer.shape_text_search import drawing_shape_containing, replace_text_in_shape


def test_shape_sweep_skip_reason():
    from plugin.writer.shape_text_search import shape_sweep_skip_reason

    assert shape_sweep_skip_reason(r"\p{Lu}", True) == (
        "shape/comment text not searched: pattern uses ICU-only syntax"
    )
    assert shape_sweep_skip_reason(r"\p{Lu}", False) is None
    assert shape_sweep_skip_reason("a.c", True) is None


def test_shape_text_hits_case_insensitive_after_dotted_capital_i():
    from plugin.writer.shape_text_search import shape_text_hits

    assert shape_text_hits("İa", "a", False, False) == ["a"]
    assert shape_text_hits("İ", "i", False, False) == ["İ"]
    assert shape_text_hits("İstanbul", "stan", False, False) == ["stan"]
    assert shape_text_hits("İa", "a", False, True) == ["a"]


def test_shape_text_hits_regex_drops_empty_groups_only():
    from plugin.writer.shape_text_search import shape_text_hits

    assert shape_text_hits("ab", r"a*", True, True) == ["a"]


def test_shape_text_spans_and_hits_regex():
    from plugin.writer.shape_text_search import (
        iter_shape_text_spans,
        shape_text_hits,
        shape_text_span,
    )

    assert list(iter_shape_text_spans("say hello!", "hel+o", case_sensitive=False, use_regex=True)) == [(4, 9)]
    assert shape_text_span("say hello!", "hel+o", case_sensitive=False, use_regex=True) == (4, 9)
    assert shape_text_hits("say hello!", "hel+o", True, False) == ["hello"]

    assert list(iter_shape_text_spans("say hello!", "h.+o", case_sensitive=False, use_regex=True)) == [(4, 9)]
    assert shape_text_span("say hello!", "h.+o", case_sensitive=False, use_regex=True) == (4, 9)
    assert shape_text_hits("say hello!", "h.+o", True, False) == ["hello"]

    assert shape_text_span("say hello!", "Hel+o", case_sensitive=True, use_regex=True) is None
    assert shape_text_hits("say hello!", "Hel+o", True, True) == []
    assert shape_text_span("say hello!", "Hel+o", case_sensitive=False, use_regex=True) == (4, 9)
    assert shape_text_hits("say hello!", "Hel+o", True, False) == ["hello"]

    assert list(iter_shape_text_spans("ab", r"a*", case_sensitive=True, use_regex=True)) == [(0, 1)]
    assert shape_text_span("ab", r"a*", case_sensitive=True, use_regex=True) == (0, 1)

    assert list(iter_shape_text_spans("ab", r"b*", case_sensitive=True, use_regex=True)) == [(1, 2)]
    assert shape_text_span("ab", r"b*", case_sensitive=True, use_regex=True) == (1, 2)
    assert shape_text_hits("ab", r"b*", True, True) == ["b"]

    assert list(iter_shape_text_spans("hello", r"x*", case_sensitive=True, use_regex=True)) == []
    assert shape_text_span("hello", r"x*", case_sensitive=True, use_regex=True) is None
    assert shape_text_hits("hello", r"x*", True, True) == []

    assert list(iter_shape_text_spans("hello", r"^", case_sensitive=True, use_regex=True)) == []
    assert shape_text_span("hello", r"^", case_sensitive=True, use_regex=True) is None
    assert shape_text_hits("hello", r"^", True, True) == []

    assert shape_text_hits("İstanbul", "i", True, False) == ["İ"]
    assert shape_text_span("İstanbul", "i", case_sensitive=False, use_regex=True) == (0, 1)

    assert shape_text_hits("He said \u201cHi,\u201d", '"Hi,"', True, False) == []
    assert shape_text_span("He said \u201cHi,\u201d", '"Hi,"', case_sensitive=False, use_regex=True) is None


def test_shape_text_hits_folds_quotes_and_returns_document_text():
    from plugin.writer.search_normalize import _DOUBLE_QUOTE_CODEPOINTS, _SINGLE_QUOTE_CODEPOINTS
    from plugin.writer.shape_text_search import shape_text_hits, shape_text_span

    assert shape_text_hits("He said \u201cHi,\u201d", '"hi,"', False, False) == ["\u201cHi,\u201d"]
    assert shape_text_hits("He said \u201cHi,\u201d", '"Hi,"', False, True) == ["\u201cHi,\u201d"]
    assert shape_text_hits('He said "Hi,"', "\u201chi,\u201d", False, False) == ['"Hi,"']
    assert shape_text_hits("He said \u201cHi,\u201d", '"Hi,"', True, True) == []
    assert shape_text_hits("end\u2014ash", "end-ash", False, False) == []
    assert shape_text_hits("end\u2014ash", "end-ash", False, True) == []
    assert shape_text_hits("İ“x”", '"X"', False, False) == ["“x”"]

    assert shape_text_span("He said \u201cHi,\u201d", '"hi,"', False) == (8, 13)
    assert shape_text_span("He said \u201cHi,\u201d", '"Hi,"', True) == (8, 13)
    assert shape_text_span("He said \u201cHi,\u201d", '"hi,"', True) is None
    assert shape_text_span("İ“x”", '"X"', False) == (1, 4)

    for cp in _SINGLE_QUOTE_CODEPOINTS:
        ch = chr(cp)
        assert shape_text_hits(f"a{ch}b", "a'b", False, True) == [f"a{ch}b"]
        assert shape_text_hits(f"a{ch}b", "a'b", False, False) == [f"a{ch}b"]

    for cp in _DOUBLE_QUOTE_CODEPOINTS:
        ch = chr(cp)
        assert shape_text_hits(f'a{ch}b', 'a"b', False, True) == [f'a{ch}b']
        assert shape_text_hits(f'a{ch}b', 'a"b', False, False) == [f'a{ch}b']

    for cp in (0x2032, 0x02BC, 0x00AB):
        ch = chr(cp)
        assert shape_text_hits(f"a{ch}b", "a'b", False, False) == []
        assert shape_text_hits(f'a{ch}b', 'a"b', False, False) == []


def test_shape_text_hits_regex_timeout():
    import threading
    from plugin.writer import shape_text_search

    started = threading.Event()
    release = threading.Event()

    def _slow(*_args, **_kwargs):
        started.set()
        release.wait(2)
        return iter(())

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(shape_text_search.re_mod, "finditer", _slow)
    monkeypatch.setattr(shape_text_search, "_SHAPE_REGEX_TIMEOUT_SEC", 0.05)
    shape_text_search._shape_regex_inflight = None
    try:
        assert shape_text_search.shape_text_hits("abc", "a+", True, True) == []
        assert started.wait(1)
    finally:
        release.set()
        handle = shape_text_search._shape_regex_inflight
        if handle is not None:
            handle.join(2)
        shape_text_search._shape_regex_inflight = None
        monkeypatch.undo()


def test_iter_floating_shape_texts_disposed_draw_page_propagates():
    from plugin.writer.shape_text_search import iter_floating_shape_texts

    doc = MagicMock()
    doc.getDrawPage.side_effect = DocumentDisposedError("gone")
    with pytest.raises(DocumentDisposedError):
        list(iter_floating_shape_texts(doc))


def test_comment_matches_disposed_enumeration_propagates():
    from plugin.writer.shape_text_search import iter_comment_hits

    doc = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = DocumentDisposedError("gone")
    with pytest.raises(DocumentDisposedError):
        list(iter_comment_hits(doc, "x", False, False))


# ---- replace_text_in_shape ---------------------------------------------------

def test_replace_text_in_shape_reraises_disposal():
    shape = MagicMock()
    shape.getText.side_effect = DisposedException("closed")
    with pytest.raises(DocumentDisposedError):
        replace_text_in_shape(shape, "a", "b")


def test_replace_text_in_shape_returns_zero_on_ordinary_error():
    shape = MagicMock()
    shape.getText.side_effect = RuntimeError("boom")
    assert replace_text_in_shape(shape, "a", "b") == 0


def test_replace_text_in_shape_folds_quotes():
    xtext = MagicMock()
    xtext.getString.return_value = "He said \u201cHi,\u201d"
    cursor = MagicMock()
    xtext.createTextCursorByRange.return_value = cursor
    shape = MagicMock()
    shape.getText.return_value = xtext

    assert replace_text_in_shape(shape, '"Hi,"', "Bye") == 1
    cursor.goRight.assert_any_call(8, False)
    cursor.goRight.assert_any_call(5, True)
    cursor.setString.assert_called_once_with("Bye")


def test_replace_text_in_shape_case_sensitivity():
    xtext = MagicMock()
    xtext.getString.return_value = "Hello World"
    cursor = MagicMock()
    xtext.createTextCursorByRange.return_value = cursor
    shape = MagicMock()
    shape.getText.return_value = xtext

    assert replace_text_in_shape(shape, "world", "Universe", case_sensitive=False) == 1
    cursor.goRight.assert_any_call(6, False)
    cursor.goRight.assert_any_call(5, True)
    cursor.setString.assert_called_once_with("Universe")

    assert replace_text_in_shape(shape, "world", "Universe", case_sensitive=True) == 0


def test_replace_text_in_shape_regex():
    xtext = MagicMock()
    xtext.getString.return_value = "say hello!"
    cursor = MagicMock()
    xtext.createTextCursorByRange.return_value = cursor
    shape = MagicMock()
    shape.getText.return_value = xtext

    assert replace_text_in_shape(shape, "h.+o", "goodbye", use_regex=True) == 1
    cursor.goRight.assert_any_call(4, False)
    cursor.goRight.assert_any_call(5, True)
    cursor.setString.assert_called_once_with("goodbye")


def test_replace_text_in_shape_regex_empty_match_returns_zero():
    xtext = MagicMock()
    xtext.getString.return_value = "hello"
    cursor = MagicMock()
    xtext.createTextCursorByRange.return_value = cursor
    shape = MagicMock()
    shape.getText.return_value = xtext

    for pat in ("x*", "^"):
        assert replace_text_in_shape(shape, pat, "bar", use_regex=True) == 0
    cursor.setString.assert_not_called()
    cursor.goRight.assert_not_called()


def test_replace_text_in_shape_regex_skips_leading_empty():
    xtext = MagicMock()
    xtext.getString.return_value = "ab"
    cursor = MagicMock()
    xtext.createTextCursorByRange.return_value = cursor
    shape = MagicMock()
    shape.getText.return_value = xtext

    assert replace_text_in_shape(shape, "b*", "B", use_regex=True) == 1
    cursor.goRight.assert_any_call(1, False)
    cursor.goRight.assert_any_call(1, True)
    cursor.setString.assert_called_once_with("B")


def test_replace_text_in_shape_normalizes_echoed_nbsp():
    from plugin.writer.shape_text_search import replace_text_in_shape

    shape = MagicMock()
    xtext = MagicMock()
    cursor = MagicMock()
    shape.getText.return_value = xtext
    xtext.getString.return_value = "Hello old world"
    xtext.createTextCursorByRange.return_value = cursor

    assert replace_text_in_shape(shape, "old", "new \xa0value and\xa0nbsp") == 1
    cursor.setString.assert_called_once_with("new  value and\xa0nbsp")


def test_replace_text_in_shape_all_matches_replaces_last_to_first():
    buf = "Dup dup dup"

    class _FakeCursor:
        def __init__(self):
            self._start = 0
            self._end = 0

        def goRight(self, count, expand):
            if expand:
                self._end += count
            else:
                self._start += count
                self._end = self._start

        def setString(self, value):
            nonlocal buf
            buf = buf[: self._start] + value + buf[self._end :]

    xtext = MagicMock()
    xtext.getString.side_effect = lambda: buf
    xtext.createTextCursorByRange.side_effect = lambda _r: _FakeCursor()
    shape = MagicMock()
    shape.getText.return_value = xtext

    assert replace_text_in_shape(shape, "dup", "longer", case_sensitive=False, all_matches=True) == 3
    assert buf == "longer longer longer"


def test_replace_text_in_shape_all_matches_false_replaces_first_only():
    buf = "Dup dup dup"

    class _FakeCursor:
        def __init__(self):
            self._start = 0
            self._end = 0

        def goRight(self, count, expand):
            if expand:
                self._end += count
            else:
                self._start += count
                self._end = self._start

        def setString(self, value):
            nonlocal buf
            buf = buf[: self._start] + value + buf[self._end :]

    xtext = MagicMock()
    xtext.getString.side_effect = lambda: buf
    xtext.createTextCursorByRange.side_effect = lambda _r: _FakeCursor()
    shape = MagicMock()
    shape.getText.return_value = xtext

    assert replace_text_in_shape(shape, "dup", "new", case_sensitive=False, all_matches=False) == 1
    assert buf == "new dup dup"


def test_replace_text_in_shape_all_matches_nbsp_does_not_leak():
    buf = "aold and old"

    class _FakeCursor:
        def __init__(self):
            self._start = 0
            self._end = 0

        def goRight(self, count, expand):
            if expand:
                self._end += count
            else:
                self._start += count
                self._end = self._start

        def setString(self, value):
            nonlocal buf
            buf = buf[: self._start] + value + buf[self._end :]

    xtext = MagicMock()
    xtext.getString.side_effect = lambda: buf
    xtext.createTextCursorByRange.side_effect = lambda _r: _FakeCursor()
    shape = MagicMock()
    shape.getText.return_value = xtext

    # Processed last to first: the second "old" follows a space (so leading \xa0 becomes " "),
    # while the first follows "a" (so leading \xa0 must stay).
    assert replace_text_in_shape(shape, "old", "\xa0x", all_matches=True) == 2
    assert buf == "a\xa0x and  x"


# --- drawing_shape_containing (C7): actionable "text is inside a shape" diagnostic -----------

class _FakeShape:
    def __init__(self, text, name="", raise_on_get=False):
        self._text = text
        self.Name = name
        self._raise = raise_on_get

    def getString(self):
        if self._raise:
            raise RuntimeError("shape getString boom")
        return self._text


class _FakeDrawPage:
    def __init__(self, shapes, raise_count=False):
        self._shapes = shapes
        self._raise_count = raise_count

    def getCount(self):
        if self._raise_count:
            raise RuntimeError("count boom")
        return len(self._shapes)

    def getByIndex(self, i):
        return self._shapes[i]


class _FakeDocWithShapes:
    def __init__(self, shapes, raise_count=False):
        self._dp = _FakeDrawPage(shapes, raise_count=raise_count)

    def getDrawPage(self):
        return self._dp


@pytest.mark.parametrize(
    "value, name, value_2, expected",
    [
        pytest.param("body of box", "Caixa de Texto 8", "of box", "Caixa de Texto 8", id="test_drawing_shape_containing_returns_name"),
        pytest.param("<O QUE ORIGINOU A DEMANDA?>", "", "ORIGINOU", "(unnamed shape)", id="test_drawing_shape_containing_unnamed_shape"),
    ],
)
def test_drawing_shape_containing_returns_name(value, name, value_2, expected):
    doc = _FakeDocWithShapes([_FakeShape(value, name=name)])
    assert drawing_shape_containing(doc, value_2) == expected


@pytest.mark.parametrize(
    "value, value_2",
    [
        pytest.param("something else", "missing", id="test_drawing_shape_containing_not_found_returns_none"),
        pytest.param("anything", "   ", id="test_drawing_shape_containing_empty_needle_returns_none"),
    ],
)
def test_drawing_shape_containing_not_found_returns_none(value, value_2):
    doc = _FakeDocWithShapes([_FakeShape(value)])
    assert drawing_shape_containing(doc, value_2) is None


def test_drawing_shape_containing_no_draw_page_returns_none():
    assert drawing_shape_containing(object(), "x") is None


def test_drawing_shape_containing_skips_failing_shape():
    # A shape whose getString raises must be skipped, not abort the scan -- the match is in the next.
    doc = _FakeDocWithShapes([_FakeShape("", raise_on_get=True), _FakeShape("here is the marker")])
    assert drawing_shape_containing(doc, "marker") == "(unnamed shape)"


def test_drawing_shape_containing_fails_safe_on_count_error():
    doc = _FakeDocWithShapes([_FakeShape("marker")], raise_count=True)
    assert drawing_shape_containing(doc, "marker") is None
