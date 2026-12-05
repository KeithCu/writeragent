# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Search miss diagnostics. No LibreOffice."""
from unittest.mock import MagicMock, patch

from plugin.writer.search_miss import (
    build_search_not_found_response,
    closest_mismatch,
    old_content_covers_most,
)


def test_not_found_hints_at_pending_tracked_deletions():
    """#43: visible text across a struck word is never found; say why instead of just 'shorter'."""

    doc = MagicMock()
    doc.getDrawPage.return_value = None
    with patch("plugin.writer.search_miss.document_has_tracked_deletions", return_value=True):
        msg = build_search_not_found_response(doc, "needle")["message"]
    assert "pending tracked deletions" in msg
    doc2 = MagicMock()
    doc2.getDrawPage.return_value = None
    assert "pending tracked" not in build_search_not_found_response(doc2, "needle")["message"]


def test_build_search_not_found_response_codes():
    doc = MagicMock()
    doc.getDrawPage.return_value = None

    # Standard miss
    res_standard = build_search_not_found_response(doc, "needle")
    assert res_standard["status"] == "error"
    assert res_standard["code"] == "OLD_CONTENT_NOT_FOUND"
    assert res_standard["replaced_count"] == 0

    # Custom subject miss
    res_subject = build_search_not_found_response(doc, "needle", subject="search_text")
    assert res_subject["message"].startswith("search_text not found")

    # Shape miss
    with patch("plugin.writer.search_miss.drawing_shape_containing", return_value="Box1"):
        res_shape = build_search_not_found_response(doc, "needle")
        assert res_shape["status"] == "error"
        assert res_shape["code"] == "SHAPE_TEXT_NEEDS_DELEGATION"
        assert res_shape["replaced_count"] == 0
        assert "Box1" in res_shape["message"]
        assert "old_content" in res_shape["message"]

        # Review mode shape miss
        res_review = build_search_not_found_response(doc, "needle", review=True)
        assert "In review mode" in res_review["message"]

    # Oversized refusal (opt-in via refuse_oversized=True)
    doc_oversized = MagicMock()
    doc_oversized.getDrawPage.return_value = None
    doc_oversized.getText.return_value.getString.return_value = "short"
    with patch("plugin.writer.search_miss.old_content_covers_most", return_value=True):
        res_oversized = build_search_not_found_response(doc_oversized, "longneedle", refuse_oversized=True)
        res_non_oversized = build_search_not_found_response(doc_oversized, "longneedle")
        res_non_old_content = build_search_not_found_response(doc_oversized, "longneedle", subject="search_text")
    assert res_oversized["status"] == "error"
    assert res_oversized["code"] == "OLD_CONTENT_TOO_LARGE"
    assert res_oversized["oversized"] is True
    assert res_oversized["replaced_count"] == 0
    assert res_non_oversized["code"] == "OLD_CONTENT_NOT_FOUND"
    assert res_non_old_content["code"] == "OLD_CONTENT_NOT_FOUND"


def test_closest_mismatch_near_miss():
    hay = "Preface. The revenue grew last year."
    needle = "The revenue grew fast"
    res = closest_mismatch(needle, hay, lenient=True)
    assert res is not None
    assert res["message"] == "closest match starts 'The revenue grew…', differs at character 17: f vs l"
    assert res["closest_match"] == "The revenue grew…"
    assert res["diff_at"] == 17


def test_closest_mismatch_no_useful_match_returns_none():
    hay = "The revenue grew last year."
    needle = "Completely unrelated search text"
    assert closest_mismatch(needle, hay, lenient=True) is None
    # Leading character mismatch should not trigger a near-miss report for position 0
    assert closest_mismatch("Revenue grew last year", hay, lenient=False) is None


def test_closest_mismatch_collapses_space_runs():
    hay = "Preface. The revenue  grew last year."
    needle = "The revenue grew fast"
    res = closest_mismatch(needle, hay, lenient=True)
    assert res is not None
    assert res["diff_at"] == 17
    assert res["closest_match"] == "The revenue  gre…"
    assert "differs at character 17: f vs l" in res["message"]


def test_closest_mismatch_lenient_quote_pair_returns_no_mismatch():
    needle = "it is fine with 'quotes'"
    hay = "it is fine with ’quotes’"
    assert closest_mismatch(needle, hay, lenient=True) is None
    res = closest_mismatch(needle, hay, lenient=False)
    assert res is not None
    assert res["diff_at"] == 16


def test_old_content_covers_most_proved_table():
    doc = MagicMock()
    with patch("plugin.writer.search_miss.get_document_length", return_value=200):
        assert old_content_covers_most(doc, 120) is True
        assert old_content_covers_most(doc, 100) is False
        assert old_content_covers_most(doc, 0) is False
    with patch("plugin.writer.search_miss.get_document_length", return_value=0):
        assert old_content_covers_most(doc, 120) is False
    with patch("plugin.writer.search_miss.get_document_length", return_value=150):
        assert old_content_covers_most(doc, 160) is True
    with patch("plugin.writer.search_miss.get_document_length", return_value=50):
        assert old_content_covers_most(doc, 40) is False


def test_old_content_covers_most_boundaries():
    doc = MagicMock()
    with patch("plugin.writer.search_miss.get_document_length", return_value=200):
        # Needle exactly half the body is not oversized
        assert old_content_covers_most(doc, 100) is False
        # Needle strictly more than half the body is oversized
        assert old_content_covers_most(doc, 101) is True
    # Needle under 100 chars is never oversized, even if it exceeds half the body
    with patch("plugin.writer.search_miss.get_document_length", return_value=120):
        assert old_content_covers_most(doc, 99) is False
        assert old_content_covers_most(doc, 100) is True


def test_build_search_not_found_response_oversized_with_near_miss():
    doc = MagicMock()
    doc.getDrawPage.return_value.getCount.return_value = 0
    doc.getRedlines.return_value.hasElements.return_value = False
    # 120-char needle is > half of 200-char doc, but has a closest mismatch
    needle = "A" * 120
    closest = {
        "closest_match": "A" * 16 + "…",
        "diff_at": 119,
        "message": "closest match starts '...', differs at character 119: A vs B",
    }
    with (
        patch("plugin.writer.search_miss.get_document_length", return_value=200),
        patch("plugin.writer.search_miss.search_closest_mismatch", return_value=closest),
    ):
        resp = build_search_not_found_response(doc, needle, refuse_oversized=True)
    assert resp["status"] == "error"
    assert "target='full_document'" not in resp["message"]
    assert "closest match starts" in resp["message"]
    assert resp.get("oversized") is not True

    # When no closest mismatch is found, oversized refusal triggers
    with (
        patch("plugin.writer.search_miss.get_document_length", return_value=200),
        patch("plugin.writer.search_miss.search_closest_mismatch", return_value=None),
    ):
        resp_oversized = build_search_not_found_response(doc, needle, refuse_oversized=True)
    assert resp_oversized["status"] == "error"
    assert "target='full_document'" in resp_oversized["message"]
    assert resp_oversized.get("oversized") is True


# --- an empty replacement deletes a table only when it removes the last text --
# Regression: asked to delete a table, agents emptied its text with
# apply_content, got status ok, and reported success -- the shell stayed.
# Clearing one cell of a table that still has other text is a normal edit.


def test_build_search_not_found_response_explains_field_or_object_in_visible_text():
    doc = MagicMock()
    doc.getDrawPage.return_value = None
    doc.getRedlines.return_value.hasElements.return_value = False
    doc.getDocumentIndexes.return_value.hasElements.return_value = False
    visible = "The Supplier (ACME Corp) shall deliver the Goods."
    with patch("plugin.writer.search_miss.get_search_miss_haystack", return_value=visible) as mock_hay:
        resp = build_search_not_found_response(doc, "Supplier (ACME Corp) shall deliver")
    assert resp["status"] == "error"
    assert resp["code"] == "OLD_CONTENT_NOT_FOUND"
    assert "field" in resp["message"].lower()
    # Haystack is read once and shared by closest_mismatch and the visible-text check.
    mock_hay.assert_called_once_with(doc)

    doc.getDocumentIndexes.return_value.hasElements.return_value = True
    with patch("plugin.writer.search_miss.get_search_miss_haystack", return_value=visible):
        resp_idx = build_search_not_found_response(doc, "Supplier (ACME Corp) shall deliver")
    assert "index" in resp_idx["message"].lower()


def test_search_not_found_note_uses_caller_subject_and_caps_kinds_separately():
    from plugin.writer.search_miss import (
        _MISS_ANCHOR_SCAN_LIMIT,
        build_search_not_found_response,
    )

    class _Cur:
        def __init__(self, left: str, right: str, side: str) -> None:
            self._left, self._right, self._side = left, right, side
            self._text = ""

        def gotoStartOfParagraph(self, _expand: bool) -> bool:
            self._text = self._left
            return True

        def gotoEndOfParagraph(self, _expand: bool) -> bool:
            self._text = self._right
            return True

        def getString(self) -> str:
            return self._text

    class _Text:
        def __init__(self, left: str, right: str) -> None:
            self._left, self._right = left, right

        def createTextCursorByRange(self, marker: str) -> _Cur:
            return _Cur(self._left, self._right, marker)

    class _Anchor:
        def __init__(self, left: str, shown: str, right: str) -> None:
            self._text = _Text(left, right)
            self._shown = shown

        def getText(self) -> _Text:
            return self._text

        def getStart(self) -> str:
            return "start"

        def getEnd(self) -> str:
            return "end"

        def getString(self) -> str:
            return self._shown

    class _Obj:
        def __init__(self, anchor: _Anchor) -> None:
            self._anchor = anchor

        def getAnchor(self) -> _Anchor:
            return self._anchor

        def supportsService(self, _name: str) -> bool:
            return False

    class _Indexed:
        def __init__(self, items: list[_Obj]) -> None:
            self._items = items

        def getCount(self) -> int:
            return len(self._items)

        def getByIndex(self, idx: int) -> _Obj:
            return self._items[idx]

    class _Enum:
        def __init__(self, items: list[_Obj]) -> None:
            self._it = iter(items)
            self._peek: list[_Obj] = []

        def hasMoreElements(self) -> bool:
            if self._peek:
                return True
            try:
                self._peek.append(next(self._it))
                return True
            except StopIteration:
                return False

        def nextElement(self) -> _Obj:
            return self._peek.pop()

    class _Fields:
        def __init__(self, items: list[_Obj]) -> None:
            self._items = items

        def createEnumeration(self) -> _Enum:
            return _Enum(self._items)

    class _Doc:
        def __init__(self, footnotes: list[_Obj], fields: list[_Obj]) -> None:
            self._footnotes = _Indexed(footnotes)
            self._endnotes = _Indexed([])
            self._fields = _Fields(fields)

        def getFootnotes(self) -> _Indexed:
            return self._footnotes

        def getEndnotes(self) -> _Indexed:
            return self._endnotes

        def getTextFields(self) -> _Fields:
            return self._fields

    # More than _MISS_ANCHOR_SCAN_LIMIT unrelated footnotes must not prevent checking fields.
    unrelated = [_Obj(_Anchor("unrelated ", str(i), " clause")) for i in range(_MISS_ANCHOR_SCAN_LIMIT + 5)]
    field_obj = _Obj(_Anchor("Page ", "A", " of the deal."))
    doc = _Doc(unrelated, [field_obj])

    with (
        patch("plugin.writer.search_miss.drawing_shape_containing", return_value=None),
        patch("plugin.writer.search_miss.get_search_miss_haystack", return_value="Page A of the deal."),
        patch("plugin.writer.search_miss.document_has_tracked_deletions", return_value=False),
    ):
        resp = build_search_not_found_response(doc, "Page of the", subject="search_text")

    assert resp["code"] == "OLD_CONTENT_NOT_FOUND"
    assert "field (shown as 'A')" in resp["message"]
    assert "use search_text for the text on one side of the field." in resp["message"]
    assert "old_content" not in resp["message"]


def test_iter_miss_anchors_counts_comments_toward_field_cap():
    from plugin.writer.search_miss import (
        _MISS_ANCHOR_SCAN_LIMIT,
        _iter_miss_anchors,
    )

    class _Field:
        def __init__(self, is_comment: bool) -> None:
            self._is_comment = is_comment

        def supportsService(self, name: str) -> bool:
            return self._is_comment and name == "com.sun.star.text.textfield.Annotation"

    class _Enum:
        def __init__(self, items: list[_Field]) -> None:
            self._it = iter(items)
            self._peek: list[_Field] = []
            self.next_calls = 0

        def hasMoreElements(self) -> bool:
            if self._peek:
                return True
            try:
                self._peek.append(next(self._it))
                return True
            except StopIteration:
                return False

        def nextElement(self) -> _Field:
            self.next_calls += 1
            return self._peek.pop()

    items = [_Field(True) for _idx in range(_MISS_ANCHOR_SCAN_LIMIT + 50)] + [_Field(False)]
    enum = _Enum(items)
    doc = MagicMock()
    doc.getFootnotes.return_value.getCount.return_value = 0
    doc.getEndnotes.return_value.getCount.return_value = 0
    doc.getTextFields.return_value.createEnumeration.return_value = enum

    assert list(_iter_miss_anchors(doc)) == []
    assert enum.next_calls <= _MISS_ANCHOR_SCAN_LIMIT
