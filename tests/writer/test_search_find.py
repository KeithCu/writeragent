# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Literal and descriptor search. No LibreOffice."""
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.errors import ToolExecutionError
from plugin.writer.search_normalize import (
    MatchMode,
    escape_for_lo_regex,
    normalize_search_string_for_find,
    prepare_old_content,
)
from plugin.writer import search_find
from plugin.writer.search_find import (
    _compare_normalize_with_spans,
    _paragraph_matches_part,
)


def test_find_ranges_regex_case_caps_at_max_search_replacements():
    from plugin.writer.search_find import find_ranges_regex_case
    from plugin.writer.search_options import MAX_SEARCH_REPLACEMENTS

    doc = MagicMock()
    doc.createSearchDescriptor.return_value = MagicMock()
    doc.findFirst.return_value = MagicMock()
    doc.findNext.side_effect = lambda found, sd: MagicMock()
    out = find_ranges_regex_case(doc, "x", True, True, all_matches=True)
    assert len(out) == MAX_SEARCH_REPLACEMENTS


def test_find_next_after_match_stops_on_empty_string():
    from plugin.writer.search_find import find_next_after_match

    doc = MagicMock()
    found = MagicMock()
    found.getString.return_value = ""
    sd = MagicMock()
    res = find_next_after_match(doc, found, sd)
    assert res is None
    doc.findNext.assert_not_called()

    # Second case: getString raises, find_next_after_match propagates
    doc.reset_mock()
    found = MagicMock()
    found.getString.side_effect = RuntimeError("fail")
    with pytest.raises(RuntimeError, match="fail"):
        find_next_after_match(doc, found, sd)
    doc.findNext.assert_not_called()


def test_find_ranges_regex_case_stops_after_one_empty_match():
    from plugin.writer.search_find import find_ranges_regex_case

    doc = MagicMock()
    found = MagicMock()
    found.getString.return_value = ""
    doc.findFirst.return_value = found
    out = find_ranges_regex_case(doc, "^", True, False, all_matches=True)
    assert out == [found]
    doc.findNext.assert_not_called()


def test_find_text_ranges_filters_body_and_measures_via_visible_body():
    from plugin.writer.search_find import find_text_ranges

    b_obj = MagicMock()
    o_obj = MagicMock()

    model = MagicMock()
    model.getText.return_value = b_obj

    hit_body = MagicMock()
    hit_body.getText.return_value = b_obj
    hit_nested = MagicMock()
    hit_nested.getText.return_value = o_obj
    hit_second = MagicMock()
    hit_second.getText.return_value = b_obj

    model.findFirst.return_value = hit_body
    model.findNext.side_effect = [hit_nested, hit_second, None]

    with patch("plugin.writer.search_find.uno_same", side_effect=lambda a, b: a is b), \
         patch("plugin.writer.search_find.TrackedDeletions") as td_cls, \
         patch(
             "plugin.writer.search_find.read_visible_body",
             side_effect=lambda _m, pos: ("ab hit1 cd hit2", [3, 7] if len(pos) == 2 else [3, 7, 11, 15], []),
         ):
        td_cls.return_value.overlaps.return_value = False
        res = find_text_ranges(model, "hit", limit=1)
    assert res == [{"start": 3, "end": 7, "text": "hit1"}]

    model.findFirst.return_value = hit_body
    model.findNext.side_effect = [hit_nested, hit_second, None]
    with patch("plugin.writer.search_find.uno_same", side_effect=lambda a, b: a is b), \
         patch("plugin.writer.search_find.TrackedDeletions") as td_cls, \
         patch(
             "plugin.writer.search_find.read_visible_body",
             side_effect=lambda _m, pos: ("ab hit1 cd hit2", [3, 7, 11, 15] if len(pos) == 4 else [], []),
         ):
        td_cls.return_value.overlaps.return_value = False
        res_all = find_text_ranges(model, "hit")
    assert res_all == [{"start": 3, "end": 7, "text": "hit1"}, {"start": 11, "end": 15, "text": "hit2"}]


def test_find_text_ranges_none_offset_raises():
    from plugin.writer.search_find import find_text_ranges

    b_obj = MagicMock()
    model = MagicMock()
    model.getText.return_value = b_obj
    hit = MagicMock()
    hit.getText.return_value = b_obj
    model.findFirst.return_value = hit
    model.findNext.return_value = None

    with patch("plugin.writer.search_find.uno_same", return_value=True), \
         patch("plugin.writer.search_find.TrackedDeletions") as td_cls, \
         patch("plugin.writer.search_find.read_visible_body", return_value=("text", [None, 3], [])):
        td_cls.return_value.overlaps.return_value = False
        with pytest.raises(ToolExecutionError):
            find_text_ranges(model, "hit")


def test_find_text_ranges_does_not_report_failure_as_no_hits():
    from plugin.writer.search_find import find_text_ranges

    model = MagicMock()
    model.createSearchDescriptor.side_effect = RuntimeError("search dead")
    with pytest.raises(RuntimeError, match="search dead"):
        find_text_ranges(model, "foo")


def test_find_first_range_chain_combine_failure_propagates():
    from plugin.writer.search_find import find_first_range

    doc = MagicMock()
    found = MagicMock()
    found.getString.return_value = "Hello"
    text = MagicMock()
    found.getText.return_value = text
    n = {"i": 0}

    def _make(_arg):
        n["i"] += 1
        cursor = MagicMock()
        cursor.getStart.return_value.getText.return_value = text
        cursor.getEnd.return_value.getText.return_value = text
        if n["i"] == 5:
            raise RuntimeError("combine failed")
        return cursor

    text.createTextCursorByRange.side_effect = _make
    # Only the chain's anchor search ("Hello") hits; the typed needle and its collapsed form do not.
    doc.findFirst.side_effect = lambda sd: None if "World" in sd.SearchString else found
    with patch("plugin.writer.search_find.get_string_without_tracked_deletions", side_effect=["Hello", "World"]):
        with pytest.raises(RuntimeError, match="combine failed"):
            find_first_range(doc, "Hello\nWorld")


def test_find_first_range_chain_cross_text_is_skipped():
    from plugin.writer.search_find import find_first_range

    doc = MagicMock()
    found = MagicMock()
    found.getString.return_value = "Hello"
    text = MagicMock()
    found.getText.return_value = text
    doc.findNext.return_value = None
    # The chain's anchor search ("Hello") hits once; the typed needle and its collapsed form never do.
    anchor_hits = iter([found])
    doc.findFirst.side_effect = lambda sd: None if "World" in sd.SearchString else next(anchor_hits, None)
    body = object()
    other = object()
    n = {"i": 0}

    def _make(_arg):
        n["i"] += 1
        cursor = MagicMock()
        if n["i"] == 1:
            cursor.getStart.return_value.getText.return_value = body
        if n["i"] == 3:
            cursor.getEnd.return_value.getText.return_value = other
        return cursor

    text.createTextCursorByRange.side_effect = _make
    with patch("plugin.writer.search_find.get_string_without_tracked_deletions", side_effect=["Hello", "World"]):
        assert find_first_range(doc, "Hello\nWorld") is None
    assert n["i"] == 4


def test_occurrence_range_or_error_payloads():
    from plugin.writer.search_find import occurrence_range_or_error

    doc = MagicMock()
    doc.getDrawPage.return_value = None

    # Bad occurrence
    rng, err, mode = occurrence_range_or_error(doc, "text", "bad", case_sensitive=False, subject="test_param")
    assert rng is None
    assert err is not None
    assert err["code"] == "INVALID_PARAM"
    assert mode == MatchMode(False, False)

    # Out of range (OccurrenceOutOfRange carries winning mode)
    from plugin.writer.search_find import OccurrenceOutOfRange

    with patch(
        "plugin.writer.search_find.find_occurrence_range",
        side_effect=OccurrenceOutOfRange("occurrence 2 out of range", MatchMode(True, False)),
    ):
        rng, err, mode = occurrence_range_or_error(doc, "text", 2, case_sensitive=None, subject="test_param")
        assert rng is None
        assert err is not None
        assert err["code"] == "OCCURRENCE_OUT_OF_RANGE"
        assert "occurrence 2 out of range" in err["message"]
        assert mode == MatchMode(True, False)

    # Not found (None)
    with patch("plugin.writer.search_find.find_occurrence_range", return_value=(None, MatchMode(True, False))):
        rng, err, mode = occurrence_range_or_error(doc, "text", 0, case_sensitive=True, subject="test_param")
        assert rng is None
        assert err is not None
        assert err["code"] == "OLD_CONTENT_NOT_FOUND"
        assert err["message"].startswith("test_param not found in document")
        assert mode == MatchMode(True, False)

    # Hit
    mock_found = MagicMock()
    with patch("plugin.writer.search_find.find_occurrence_range", return_value=(mock_found, MatchMode(True, False))) as mock_find:
        rng, err, mode = occurrence_range_or_error(doc, "text", 1, case_sensitive=True, subject="test_param")
        assert rng is mock_found
        assert err is None
        assert mode == MatchMode(True, False)
        mock_find.assert_called_once_with(doc, "text", occurrence=1, case_sensitive=True)


def test_pick_end_after_start_compare_error_treated_as_end():
    from plugin.writer.search_find import pick_end_after_start

    shared_text = MagicMock()
    start_range = MagicMock()
    start_range.getText.return_value = shared_text
    start_boundary = MagicMock()
    start_boundary.getText.return_value = shared_text
    start_range.getEnd.return_value = start_boundary

    cand = MagicMock()
    cand.getText.return_value = shared_text
    shared_text.compareRegionStarts.side_effect = RuntimeError("compare failed")

    cursor, err = pick_end_after_start(start_range, [cand])
    assert cursor is None
    assert err == "end"


def _hit_for_search_string(search_string, typed, anchor, collapsed):
    """Hit for one source of iter_literal_ranges on a ``Hello\\nWorld`` style needle.

    The typed needle keeps its newline, the collapsed form turns spaces into a ``[...]+`` class,
    and the chain searches its anchor paragraph alone.
    """
    if "\n" in search_string:
        return typed
    return collapsed if "]+" in search_string else anchor


def _chain_anchor(result):
    """Anchor hit whose text hands out *result* for every cursor, so the paragraph chain returns *result*.

    Patch ``get_string_without_tracked_deletions`` with the paragraph texts the chain reads, and
    ``uno_same``, because mock ranges are not UNO objects.
    """
    anchor = MagicMock()
    anchor.getText.return_value.createTextCursorByRange.return_value = result
    return anchor


def test_iter_literal_ranges_all_candidates_yields_all():
    from plugin.doc.text_helpers import TrackedDeletions
    from plugin.writer.search_find import iter_literal_ranges

    doc = MagicMock()
    deletions = TrackedDeletions(doc)
    frame_hit = MagicMock()
    body_hit = MagicMock()
    chain_hit = MagicMock()
    anchor = _chain_anchor(chain_hit)
    doc.findFirst.side_effect = lambda sd: _hit_for_search_string(sd.SearchString, frame_hit, anchor, body_hit)
    doc.findNext.return_value = None

    with patch("plugin.writer.search_find.get_string_without_tracked_deletions", side_effect=["Hello", "World"] * 2), \
         patch("plugin.writer.search_find.uno_same", return_value=True):
        mode = MatchMode(False, False)
        # 1. all_candidates=False: merges typed literal and chain hits, stopping before the collapsed source
        hits_default = list(iter_literal_ranges(doc, "Hello\nWorld", mode, deletions, all_candidates=False))
        assert hits_default == [frame_hit, chain_hit]

        # 2. all_candidates=True: yields merged typed-and-chain hits, then collapsed
        hits_all = list(iter_literal_ranges(doc, "Hello\nWorld", mode, deletions, all_candidates=True))
        assert hits_all == [frame_hit, chain_hit, body_hit]


def test_compare_normalize_quotes_and_dashes():

    assert _compare_normalize_with_spans("it’s", MatchMode(False, True))[0] == _compare_normalize_with_spans("it's", MatchMode(False, True))[0]
    assert _compare_normalize_with_spans("a–b", MatchMode(False, True))[0] == _compare_normalize_with_spans("a-b", MatchMode(False, True))[0]


def test_paragraph_matches_part_tail_and_middle():

    folded_ci = MatchMode(False, True)
    exact = MatchMode(True, False)
    ok, off = _paragraph_matches_part("prefix and ‘tail’", "'tail'", folded_ci, tail=True)
    assert ok is True
    ok, off = _paragraph_matches_part("prefix and tail", "prefix", folded_ci, tail=True)
    assert ok is False
    ok, off = _paragraph_matches_part("middle–line", "middle-line", folded_ci)
    assert ok is True
    ok, off = _paragraph_matches_part("middle–line", "middle-line", exact)
    assert ok is False
    ok, off = _paragraph_matches_part("Hello", "hello", exact)
    assert ok is False
    ok, off = _paragraph_matches_part("middle line", "muddle line", folded_ci)
    assert ok is False


def test_paragraph_matches_part_greek_final_sigma():

    assert _paragraph_matches_part("ΟΣ", "ος", MatchMode(False, False), head=True)[0] is True
    assert _paragraph_matches_part("Ος", "ΟΣ", MatchMode(False, True))[0] is True
    assert _paragraph_matches_part("ΟΣ", "ος", MatchMode(True, False))[0] is False


def test_crlf_normalized_for_search_and_chain_matching():
    """Windows UNO getString() emits CRLF paragraph breaks; search and chaining must treat CRLF as LF."""
    from plugin.doc.text_helpers import TrackedDeletions
    from plugin.writer.search_find import iter_literal_ranges

    assert normalize_search_string_for_find("Line1\r\nLine2") == "Line1\nLine2"
    assert prepare_old_content("Line1\r\nLine2") == "Line1\nLine2"

    doc = MagicMock()
    searched: list[str] = []
    chain_hit = MagicMock()
    anchor = _chain_anchor(chain_hit)

    def _find_first(sd):
        searched.append(sd.SearchString)
        return _hit_for_search_string(sd.SearchString, None, anchor, None)

    doc.findFirst.side_effect = _find_first
    doc.findNext.return_value = None
    # The chain matches only if neither part keeps a trailing "\r".
    with patch("plugin.writer.search_find.get_string_without_tracked_deletions", side_effect=["Line1", "Line2"]), \
         patch("plugin.writer.search_find.uno_same", return_value=True):
        hits = list(iter_literal_ranges(doc, "Line1\r\nLine2", MatchMode(False, False), TrackedDeletions(doc)))

    assert hits == [chain_hit]
    assert searched == [escape_for_lo_regex("Line1\nLine2", fold=False), "Line1"]


def test_find_text_ranges_skips_unmeasurable_hits_and_fills_limit():
    from plugin.writer.search_find import find_text_ranges

    def _hit(label: str):
        h = MagicMock()
        h.getStart.return_value = f"{label}:s"
        h.getEnd.return_value = f"{label}:e"
        return h

    body = MagicMock()
    unmeasurable = _hit("field")
    good = _hit("body")
    for h in (unmeasurable, good):
        h.getText.return_value = body

    doc = MagicMock()
    doc.getText.return_value = body
    doc.getRedlines.return_value.hasElements.return_value = False

    def _measure(_model, positions):
        offsets = []
        for pos in positions:
            if pos == "field:s" or pos == "field:e":
                offsets.append(2)
            elif pos == "body:s":
                offsets.append(5)
            else:
                offsets.append(7)
        return "xx   yy", offsets, []

    with (
        patch("plugin.writer.search_find.uno_same", return_value=True),
        patch("plugin.writer.search_find.read_visible_body", side_effect=_measure),
    ):
        doc.findFirst.return_value = unmeasurable
        doc.findNext.side_effect = [good, None]
        rows = find_text_ranges(doc, "yy", limit=1)
    assert rows == [{"start": 5, "end": 7, "text": "yy"}]

    bad_hits = [_hit(f"f{i}") for i in range(5)]
    for h in bad_hits:
        h.getText.return_value = body

    def _measure_many(_model, positions):
        offsets = []
        for pos in positions:
            if pos == "body:s":
                offsets.append(5)
            elif pos == "body:e":
                offsets.append(7)
            else:
                offsets.append(2)
        return "xx   yy", offsets, []

    with (
        patch("plugin.writer.search_find.uno_same", return_value=True),
        patch("plugin.writer.search_find.read_visible_body", side_effect=_measure_many) as rvb,
    ):
        doc.findFirst.return_value = bad_hits[0]
        doc.findNext.side_effect = [*bad_hits[1:], good, None]
        rows_many = find_text_ranges(doc, "yy", limit=1)
    assert rows_many == [{"start": 5, "end": 7, "text": "yy"}]
    assert rvb.call_count <= 4


def test_in_body_and_starts_before_order_body_before_header_when_compare_does_not_throw():
    from plugin.writer.search_find import (
        _in_body,
        _starts_before,
    )

    body_start = object()
    body_end = object()
    body_rng = MagicMock()
    header_rng = MagicMock()

    # Simulate LO 25.2.0-25.2.6 (tdf#168008): compareRegionStarts does not throw on header_rng
    # and orders header_rng before body_start in node order.
    order_pos = {body_start: 1, body_rng: 2, body_end: 3, header_rng: 0}
    body = MagicMock()
    body.getStart.return_value = body_start
    body.getEnd.return_value = body_end
    body.compareRegionStarts.side_effect = lambda a, b: (
        1 if order_pos[a] < order_pos[b] else (-1 if order_pos[a] > order_pos[b] else 0)
    )

    assert _in_body(body, body_rng) is True
    assert _in_body(body, header_rng) is False
    assert _starts_before(body, body_rng, header_rng) is True
    assert _starts_before(body, header_rng, body_rng) is False


def test_merge_in_search_order_interleaves_and_breaks_ties_for_first():
    from plugin.writer.search_find import _merge_in_search_order

    body_start = object()
    body_end = object()
    chain_first = MagicMock()
    typed_mid = MagicMock()
    chain_late = MagicMock()
    typed_header = MagicMock()
    chain_frame = MagicMock()

    body_pos = {body_start: 0, chain_first: 1, typed_mid: 2, chain_late: 3, body_end: 4}
    body = MagicMock()
    body.getStart.return_value = body_start
    body.getEnd.return_value = body_end

    def _body_cmp(a, b):
        if a not in body_pos or b not in body_pos:
            raise RuntimeError("cross-text compare")
        return 1 if body_pos[a] < body_pos[b] else (-1 if body_pos[a] > body_pos[b] else 0)

    body.compareRegionStarts.side_effect = _body_cmp
    typed_header.getText.return_value.compareRegionStarts.side_effect = RuntimeError("cross-text compare")
    chain_frame.getText.return_value.compareRegionStarts.side_effect = RuntimeError("cross-text compare")

    merged = list(
        _merge_in_search_order(
            body,
            iter([typed_mid, typed_header]),
            iter([chain_first, chain_late, chain_frame]),
        )
    )
    assert merged == [chain_first, typed_mid, chain_late, typed_header, chain_frame]


def test_paragraph_matches_part_collapses_space_runs_tabs_and_soft_hyphens():

    exact = MatchMode(True, False)
    ok, off = _paragraph_matches_part("a  b KEY rest", "a b KEY", exact, head=True)
    assert ok is True and off == len("a  b KEY")

    ok, off = _paragraph_matches_part("Name:\tKEY rest", "Name: KEY", exact, head=True)
    assert ok is True and off == len("Name:\tKEY")

    ok, off = _paragraph_matches_part("prefix a  b KEY", "a b KEY", exact, tail=True)
    assert ok is True and off == len("prefix ")

    ok, off = _paragraph_matches_part("co\xadoperate KEY", "cooperate KEY", exact)
    assert ok is True

    ok, off = _paragraph_matches_part("re\u0301sume\u0301 rest", "r\xe9sum\xe9", exact, head=True)
    assert ok is True and off == len("re\u0301sume\u0301")


def test_paragraph_matches_part_multi_line_part_ignores_spaces_beside_breaks():
    exact = MatchMode(True, False)
    assert _paragraph_matches_part("one \n two", "one\ntwo", exact, head=True) == (True, 9)
    assert _paragraph_matches_part("x one \n two", "one\ntwo", exact, tail=True) == (True, 2)
    assert _paragraph_matches_part("one \n two", "one\ntwo", exact) == (True, None)
    assert _paragraph_matches_part("one two", "one\ntwo", exact)[0] is False
    assert _paragraph_matches_part("one \n two", "one ", exact, head=True) == (True, 4)
    # A needle edge space next to a break the part does not consume is literal text.
    assert _paragraph_matches_part("one\ntwo \n rest", "one\ntwo ", exact, head=True) == (True, 8)
    assert _paragraph_matches_part("bar\n foo\nB", " foo\nB", exact, tail=True) == (True, 4)
    assert _paragraph_matches_part("one\ntwo \n rest", "one\ntwo", exact, head=True) == (True, 7)
    assert _paragraph_matches_part("one\ntwo\n rest", "one\ntwo ", exact, head=True)[0] is False


def test_occurrence_and_first_range_skip_index_hits_and_error_when_only_in_index():
    from plugin.writer.search_find import (
        MatchOnlyInIndex,
        find_first_range,
        occurrence_range_or_error,
    )

    toc_hit = MagicMock(name="toc_hit")
    body_hit = MagicMock(name="body_hit")
    second_body_hit = MagicMock(name="second_body_hit")
    toc_hit.getString.return_value = "Budget plan"
    body_hit.getString.return_value = "Budget plan"
    second_body_hit.getString.return_value = "Budget plan"

    doc = MagicMock()
    doc.getDocumentIndexes.return_value.hasElements.return_value = True
    index_hits = {toc_hit}

    def fake_enclosing_index(rng):
        return MagicMock() if rng in index_hits else None

    with patch("plugin.writer.edit_locks.enclosing_index", side_effect=fake_enclosing_index), \
         patch("plugin.writer.search_find.uno_same", return_value=False):
        # 1. TOC hit before body hits: occurrence=0 gets first body hit, occurrence=1 gets second.
        doc.findFirst.return_value = toc_hit
        doc.findNext.side_effect = [body_hit, second_body_hit, None]
        found0, err0, mode0 = occurrence_range_or_error(doc, "Budget plan", 0, subject="search")
        assert found0 is body_hit and err0 is None
        assert mode0.skipped_index_matches == 1
        payload: dict[str, object] = {"status": "ok", "message": "Comment added."}
        mode0.apply_result_fields(payload)
        assert payload["skipped_index_matches"] == 1
        assert "Skipped 1 match in a table of contents / index." in str(payload["message"])

        doc.findNext.side_effect = [body_hit, second_body_hit, None]
        found1, err1, mode1 = occurrence_range_or_error(doc, "Budget plan", 1, subject="search")
        assert found1 is second_body_hit and err1 is None and mode1.skipped_index_matches == 1

        # Out of range notes skipped index match(es).
        doc.findNext.side_effect = [body_hit, None]
        found_oor, err_oor, _mode_oor = occurrence_range_or_error(doc, "Budget plan", 1, subject="search")
        assert found_oor is None and err_oor is not None
        assert err_oor["code"] == "OCCURRENCE_OUT_OF_RANGE"
        assert "skipped 1 match in a table of contents / index" in err_oor["message"]

        # find_first_range returns the body hit instead of the TOC hit.
        doc.findNext.side_effect = [body_hit, None]
        assert find_first_range(doc, "Budget plan") is body_hit

        # 2. Every match is inside an index: error says so with DOCUMENT_INDEX,
        # mode keeps the deduplicated skip count, and allow_index_fallback selects it.
        toc_text = MagicMock()
        toc_text.compareRegionStarts.return_value = 0
        toc_hit.getText.return_value = toc_text
        doc.findFirst.return_value = toc_hit
        doc.findNext.side_effect = None
        doc.findNext.return_value = None
        with patch("plugin.writer.search_find.uno_same", return_value=True):
            found_idx, err_idx, mode_idx = occurrence_range_or_error(doc, "Table of Contents", 0, subject="search")
            assert found_idx is None and err_idx is not None
            assert err_idx["code"] == "DOCUMENT_INDEX"
            assert "table of contents / index" in err_idx["message"]
            assert "manual line break" in err_idx["message"]
            assert mode_idx.skipped_index_matches == 1

            found_fb, err_fb, mode_fb = occurrence_range_or_error(
                doc, "Table of Contents", 0, subject="search_text", allow_index_fallback=True
            )
            assert found_fb is toc_hit and err_fb is None
            assert mode_fb.skipped_index_matches == 0

            with pytest.raises(MatchOnlyInIndex) as exc_info:
                find_first_range(doc, "Table of Contents")
            assert exc_info.value.mode.skipped_index_matches == 1


def test_skipped_index_hits_are_not_compared_pairwise():
    toc_hits = [MagicMock(name=f"toc{i}") for i in range(6)]
    body_hit = MagicMock(name="body")
    for hit in (*toc_hits, body_hit):
        hit.getString.return_value = "Budget plan"
    doc = MagicMock()
    doc.getDocumentIndexes.return_value.hasElements.return_value = True
    doc.findFirst.return_value = toc_hits[0]
    doc.findNext.side_effect = [*toc_hits[1:], body_hit]
    with patch("plugin.writer.edit_locks.enclosing_index", side_effect=lambda r: MagicMock() if r in toc_hits else None), \
         patch.object(search_find, "uno_same", return_value=False), \
         patch.object(search_find, "same_range", wraps=search_find.same_range) as spy:
        found, mode = search_find.find_occurrence_range(doc, "Budget plan")
    assert found is body_hit and mode.skipped_index_matches == 6
    assert spy.call_count < len(toc_hits)


def test_exact_whole_paragraph_beats_looser_literal_hit():
    doc = MagicMock()
    field_para = MagicMock(name="field_para")
    other_case_hit = MagicMock(name="other_case_hit")
    exact_hit = MagicMock(name="exact_hit")

    def fake_iter(_doc, _needle, mode, _deletions, **_kwargs):
        return iter([]) if mode.case_sensitive else iter([other_case_hit])

    with patch.object(search_find, "iter_literal_ranges", side_effect=fake_iter), \
         patch.object(search_find, "_skip_overlapping", side_effect=lambda it: it), \
         patch.object(search_find, "_whole_paragraph_ranges", return_value=([field_para], MatchMode(True, False))) as wp:
        hits, mode = search_find.find_literal_ranges(doc, "PART 1")
    assert hits == [field_para]
    assert mode == MatchMode(True, False)
    wp.assert_called_once()

    with patch.object(search_find, "iter_literal_ranges", return_value=iter([exact_hit])), \
         patch.object(search_find, "_skip_overlapping", side_effect=lambda it: it), \
         patch.object(search_find, "_whole_paragraph_ranges") as wp:
        hits, mode = search_find.find_literal_ranges(doc, "PART 1")
    assert hits == [exact_hit]
    assert mode == MatchMode(True, False)
    wp.assert_not_called()


def test_find_anchor_span_exact_whole_paragraph_beats_looser_end_hit():
    doc = MagicMock()
    start = MagicMock(name="start")
    looser_cursor = MagicMock(name="looser_cursor")
    exact_cursor = MagicMock(name="exact_cursor")
    field_para = MagicMock(name="field_para")
    other_case_hit = MagicMock(name="other_case_hit")

    def fake_iter(_doc, _needle, mode, _deletions, **_kwargs):
        return iter([]) if mode.case_sensitive else iter([other_case_hit])

    def fake_pick(_start, ends):
        items = list(ends)
        if items == [field_para]:
            return exact_cursor, None
        if items == [other_case_hit]:
            return looser_cursor, None
        return None, "end"

    with patch.object(search_find, "find_occurrence_range", return_value=(start, MatchMode(True, False))), \
         patch.object(search_find, "iter_literal_ranges", side_effect=fake_iter), \
         patch.object(search_find, "pick_end_after_start", side_effect=fake_pick), \
         patch.object(search_find, "_whole_paragraph_ranges", return_value=([field_para], MatchMode(True, False))) as wp:
        cursor, kind, mode = search_find.find_anchor_span(doc, "Intro.", "PART 1")
    assert cursor is exact_cursor
    assert kind is None
    assert mode == MatchMode(True, False)
    wp.assert_called_once()
