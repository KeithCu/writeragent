# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Search descriptor helpers. No LibreOffice."""
from unittest.mock import MagicMock, patch
import pytest

from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
from plugin.writer import review_authors
from plugin.writer.search import (
    FormatChangeGuard,
    _compare_normalize_with_spans,
    _paragraph_matches_part,
    build_search_not_found_response,
    closest_mismatch,
    old_content_covers_most,
)
from plugin.writer.search_normalize import escape_for_lo_regex, normalize_search_string_for_find, prepare_old_content
from plugin.tests.testing_utils import DisposedException

# ---- D6: regex / case in the edit path --------------------------------------


# ---- 3) invalid regex is an error, not a clean miss ---------------------------

def _run_search(ctx, **kwargs):
    from plugin.writer.search import SearchInDocument
    from plugin.writer.search_options import DEFAULT_SEARCH_RESULTS

    defaults = {"max_results": DEFAULT_SEARCH_RESULTS, "regex": False, "return_offsets": False}
    defaults.update(kwargs)
    return SearchInDocument().execute(ctx, **defaults)


def _search_zero_hits(pattern, use_regex, icu_ok: bool = True, ctx=None):
    """Run SearchInDocument against a doc that finds nothing."""
    doc = MagicMock()
    doc.createSearchDescriptor.return_value = MagicMock()
    doc.findFirst.return_value = None
    doc.getDrawPage.return_value = []
    doc.getTextFields.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    if ctx is None:
        ctx = MagicMock()
    ctx.doc = doc
    ctx.ctx.ServiceManager.createInstanceWithContext.return_value.searchForward.return_value.subRegExpressions = (
        1 if icu_ok else 0
    )
    return _run_search(ctx, pattern=pattern, regex=use_regex)


def test_valid_regex_zero_hits_stays_ok():
    res = _search_zero_hits("nunca_existe_\\d+", True)
    assert res["status"] == "ok" and res["count"] == 0


def test_literal_zero_hits_stays_ok():
    ctx = MagicMock()
    res = _search_zero_hits("([a-", False, ctx=ctx)  # literal search for weird chars is legitimate
    assert res["status"] == "ok" and res["count"] == 0
    ctx.ctx.ServiceManager.createInstanceWithContext.assert_not_called()


def test_search_in_document_icu_only_regex_warns_on_shape_skip():

    doc = MagicMock()
    doc.createSearchDescriptor.return_value = MagicMock()
    doc.findFirst.return_value = None
    doc.getDrawPage.return_value = []
    doc.getTextFields.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    ctx = MagicMock()
    ctx.doc = doc
    ctx.ctx.ServiceManager.createInstanceWithContext.return_value.searchForward.return_value.subRegExpressions = 1

    res = _run_search(ctx, pattern=r"\p{Lu}\w+", regex=True)
    assert res["status"] == "ok"
    assert res.get("warning") == "shape/comment text not searched: pattern uses ICU-only syntax"


def test_search_return_offsets_rejects_regex():

    res = _run_search(MagicMock(doc=MagicMock()), pattern="a+", regex=True, return_offsets=True)
    assert res["status"] == "error" and res["code"] == "INVALID_PARAM"


def test_find_ranges_regex_case_caps_at_max_search_replacements():
    from plugin.writer.search import find_ranges_regex_case
    from plugin.writer.search_options import MAX_SEARCH_REPLACEMENTS

    doc = MagicMock()
    doc.createSearchDescriptor.return_value = MagicMock()
    doc.findFirst.return_value = MagicMock()
    doc.findNext.side_effect = lambda found, sd: MagicMock()
    out = find_ranges_regex_case(doc, "x", True, True, all_matches=True)
    assert len(out) == MAX_SEARCH_REPLACEMENTS


def test_not_found_hints_at_pending_tracked_deletions():
    """#43: visible text across a struck word is never found; say why instead of just 'shorter'."""

    doc = MagicMock()
    doc.getDrawPage.return_value = None
    with patch("plugin.writer.search.document_has_tracked_deletions", return_value=True):
        msg = build_search_not_found_response(doc, "needle")["message"]
    assert "pending tracked deletions" in msg
    doc2 = MagicMock()
    doc2.getDrawPage.return_value = None
    assert "pending tracked" not in build_search_not_found_response(doc2, "needle")["message"]


def test_search_in_document_zero_width_sets_truncated():

    doc = MagicMock()
    found = MagicMock()
    found.getString.return_value = ""
    doc.findFirst.return_value = found
    del doc.getDrawPage
    doc.getTextFields.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    ctx = MagicMock(doc=doc)

    res = _run_search(ctx, pattern="^", regex=True)
    doc.findNext.assert_not_called()
    assert res["status"] == "ok"
    assert res["count"] == 0
    assert res["matches"] == []
    assert res["truncated"] is True
    assert res["warning"] == "Search stopped on a zero-width match; count may be incomplete."


def test_search_in_document_getstring_failure_is_truncated(caplog):
    import logging

    doc = MagicMock()
    found = MagicMock()
    found.getString.side_effect = RuntimeError("read error")
    doc.findFirst.return_value = found
    del doc.getDrawPage
    doc.getTextFields.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    ctx = MagicMock(doc=doc)

    with caplog.at_level(logging.ERROR, logger="writeragent.writer"):
        res = _run_search(ctx, pattern="hello")

    assert res["status"] == "ok"
    assert res["count"] == 0
    assert res["truncated"] is True
    assert res["warning"] == "Text-model search ended early after a hit read failure; count may be incomplete."
    assert any(r.levelno >= logging.ERROR and r.exc_info for r in caplog.records)


@pytest.mark.parametrize("bad_val", [0, -1])
def test_search_in_document_max_results_rejects_non_positive(bad_val):

    doc = MagicMock()
    ctx = MagicMock(doc=doc)
    res = _run_search(ctx, pattern="test", max_results=bad_val)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    doc.createSearchDescriptor.assert_not_called()


@pytest.mark.parametrize("bad_val", [True, False, "twenty", 1.5])
def test_search_in_document_max_results_wrong_type_is_rejected_before_execute(bad_val):
    from types import SimpleNamespace

    from plugin.framework.tool import prepare_tool_call
    from plugin.writer.search import SearchInDocument

    ctx = SimpleNamespace(doc_type="writer", caller="test")
    prep = prepare_tool_call(SearchInDocument(), ctx, "search", {"pattern": "test", "max_results": bad_val})
    assert prep.error is not None
    assert prep.error["code"] == "VALIDATION_ERROR"
    assert prep.error["message"].startswith("Invalid type for max_results: expected integer")


def test_search_in_document_null_max_results_uses_the_default():
    from types import SimpleNamespace

    from plugin.framework.tool import prepare_tool_call
    from plugin.writer.search import SearchInDocument

    ctx = SimpleNamespace(doc_type="writer", caller="test")
    prep = prepare_tool_call(SearchInDocument(), ctx, "search", {"pattern": "test", "max_results": None})
    assert prep.error is None
    assert prep.kwargs == {
        "pattern": "test",
        "regex": False,
        "case_sensitive": False,
        "max_results": 20,
        "return_offsets": False,
    }


def test_search_in_document_default_max_results_is_20():
    from plugin.framework.tool import prepare_tool_call
    from plugin.writer.search import SearchInDocument

    doc = MagicMock()
    hits = [MagicMock(**{"getString.return_value": f"hit_{i}"}) for i in range(25)]
    doc.findFirst.return_value = hits[0]
    doc.findNext.side_effect = hits[1:] + [None]
    del doc.getDrawPage
    doc.getTextFields.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    ctx = MagicMock(doc=doc, doc_type="writer")

    prep = prepare_tool_call(SearchInDocument(), ctx, "search", {"pattern": "hit"})
    assert prep.error is None
    res = SearchInDocument().execute(ctx, **prep.kwargs)
    assert res["status"] == "ok"
    assert res["returned"] == 20
    assert res["count"] == 25
    assert "truncated" not in res
    assert "hint" in res
    assert "25" in res["hint"]


def test_find_next_after_match_stops_on_empty_string():
    from plugin.writer.search import find_next_after_match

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
    from plugin.writer.search import find_ranges_regex_case

    doc = MagicMock()
    found = MagicMock()
    found.getString.return_value = ""
    doc.findFirst.return_value = found
    out = find_ranges_regex_case(doc, "^", True, False, all_matches=True)
    assert out == [found]
    doc.findNext.assert_not_called()


def test_find_text_ranges_filters_body_and_measures_via_visible_body():
    from plugin.writer.search import find_text_ranges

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

    with patch("plugin.writer.search.uno_same", side_effect=lambda a, b: a is b), \
         patch("plugin.writer.search.TrackedDeletions") as td_cls, \
         patch(
             "plugin.writer.search.read_visible_body",
             side_effect=lambda _m, pos: ("ab hit1 cd hit2", [3, 7] if len(pos) == 2 else [3, 7, 11, 15], []),
         ):
        td_cls.return_value.overlaps.return_value = False
        res = find_text_ranges(model, "hit", limit=1)
    assert res == [{"start": 3, "end": 7, "text": "hit1"}]

    model.findFirst.return_value = hit_body
    model.findNext.side_effect = [hit_nested, hit_second, None]
    with patch("plugin.writer.search.uno_same", side_effect=lambda a, b: a is b), \
         patch("plugin.writer.search.TrackedDeletions") as td_cls, \
         patch(
             "plugin.writer.search.read_visible_body",
             side_effect=lambda _m, pos: ("ab hit1 cd hit2", [3, 7, 11, 15] if len(pos) == 4 else [], []),
         ):
        td_cls.return_value.overlaps.return_value = False
        res_all = find_text_ranges(model, "hit")
    assert res_all == [{"start": 3, "end": 7, "text": "hit1"}, {"start": 11, "end": 15, "text": "hit2"}]


def test_find_text_ranges_none_offset_raises():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.search import find_text_ranges

    b_obj = MagicMock()
    model = MagicMock()
    model.getText.return_value = b_obj
    hit = MagicMock()
    hit.getText.return_value = b_obj
    model.findFirst.return_value = hit
    model.findNext.return_value = None

    with patch("plugin.writer.search.uno_same", return_value=True), \
         patch("plugin.writer.search.TrackedDeletions") as td_cls, \
         patch("plugin.writer.search.read_visible_body", return_value=("text", [None, 3], [])):
        td_cls.return_value.overlaps.return_value = False
        with pytest.raises(ToolExecutionError):
            find_text_ranges(model, "hit")


def test_build_page_map_rebuilds_and_unlocks(caplog):
    import logging
    from plugin.writer.search import _build_page_map

    doc = MagicMock()
    controller = MagicMock()
    vc = MagicMock()
    doc.getCurrentController.return_value = controller
    controller.getViewCursor.return_value = vc

    para = MagicMock()
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False, True, False]
    enum.nextElement.return_value = para
    doc.getText.return_value.createEnumeration.return_value = enum
    vc.getPage.return_value = 3

    # Call twice -> rebuilt twice, no cache
    pm1 = _build_page_map(doc)
    pm2 = _build_page_map(doc)
    assert pm1 == {0: 2}
    assert pm2 == {0: 2}
    assert doc.getText.return_value.createEnumeration.call_count == 2
    assert doc.lockControllers.call_count == 2
    assert doc.unlockControllers.call_count == 2

    # gotoRange raises on restore
    doc.reset_mock()
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = para
    doc.getText.return_value.createEnumeration.return_value = enum
    vc.gotoRange.side_effect = [None, None, RuntimeError("restore failed")]
    vc.getPage.return_value = 5

    pm3 = _build_page_map(doc)
    assert pm3 == {0: 4}
    doc.unlockControllers.assert_called_once()

    # Controller failure returns {} and does not lock, logs exception
    doc.reset_mock()
    doc.getCurrentController.side_effect = RuntimeError("no controller")
    with caplog.at_level(logging.ERROR, logger="writeragent.writer"):
        pm_err = _build_page_map(doc)
    assert pm_err == {}
    doc.lockControllers.assert_not_called()
    assert any(r.levelno >= logging.ERROR and r.exc_info for r in caplog.records)


def test_advanced_search_missing_query():
    from plugin.writer.search import AdvancedSearch

    idx_svc = MagicMock()
    ctx = MagicMock()
    ctx.services.writer_index = idx_svc

    tool = AdvancedSearch()
    for bad_q in ({}, {"query": None}, {"query": "  "}, {"query": 1}):
        res = tool.execute(ctx, **bad_q)
        assert res["status"] == "error"
        assert res["code"] == "INVALID_PARAM"
        assert "query is required" in res["message"]
        idx_svc.search_boolean.assert_not_called()

    idx_svc.search_boolean.return_value = {"matches": []}
    res_ok = tool.execute(ctx, query="climate")
    assert res_ok["status"] == "ok"
    idx_svc.search_boolean.assert_called_once()


def test_advanced_search_invalid_syntax_returns_invalid_param():
    from plugin.writer.search import AdvancedSearch

    idx_svc = MagicMock()
    idx_svc.search_boolean.side_effect = ValueError("Boolean query syntax error near: AND")
    ctx = MagicMock()
    ctx.services.writer_index = idx_svc

    tool = AdvancedSearch()
    res = tool.execute(ctx, query="AND")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "Boolean query syntax error" in res["message"]


def test_advanced_search_around_page_is_zero_based():
    from plugin.writer.search import AdvancedSearch

    para0, para1, para2 = MagicMock(), MagicMock(), MagicMock()
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, True, True, False]
    enum.nextElement.side_effect = [para0, para1, para2]

    vc = MagicMock()
    vc.getPage.side_effect = [1, 0, 4]

    doc = MagicMock()
    doc.getText.return_value.createEnumeration.return_value = enum
    doc.getCurrentController.return_value.getViewCursor.return_value = vc

    idx_svc = MagicMock()
    idx_svc.search_boolean.return_value = {
        "matches": [
            {"paragraph_index": 0, "text": "first"},
            {"paragraph_index": 1, "text": "unlaid_out"},
            {"paragraph_index": 2, "text": "third"},
            {"paragraph_index": 99, "text": "unmapped"},
        ]
    }
    ctx = MagicMock()
    ctx.doc = doc
    ctx.services.writer_index = idx_svc

    res = AdvancedSearch().execute(ctx, query="test", around_page=0, page_radius=1)
    assert res["status"] == "ok"
    assert res["matches"] == [{"paragraph_index": 0, "text": "first", "page": 0}]
    assert res["returned"] == 1
    assert res["filtered_by_page"] == {"around_page": 0, "page_radius": 1, "before_filter": 4}


def test_search_in_document_missing_pattern_returns_invalid_param():
    ctx = MagicMock()
    res = _run_search(ctx, pattern="")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "pattern is required" in res["message"]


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
    with patch("plugin.writer.search.drawing_shape_containing", return_value="Box1"):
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
    with patch("plugin.writer.search.old_content_covers_most", return_value=True):
        res_oversized = build_search_not_found_response(doc_oversized, "longneedle", refuse_oversized=True)
        res_non_oversized = build_search_not_found_response(doc_oversized, "longneedle")
        res_non_old_content = build_search_not_found_response(doc_oversized, "longneedle", subject="search_text")
    assert res_oversized["status"] == "error"
    assert res_oversized["code"] == "OLD_CONTENT_TOO_LARGE"
    assert res_oversized["oversized"] is True
    assert res_oversized["replaced_count"] == 0
    assert res_non_oversized["code"] == "OLD_CONTENT_NOT_FOUND"
    assert res_non_old_content["code"] == "OLD_CONTENT_NOT_FOUND"


def test_search_hit_cap_includes_shapes():

    doc = MagicMock()
    body_hit = MagicMock(**{"getString.return_value": "hit_body"})
    doc.findFirst.return_value = body_hit
    doc.findNext.return_value = None

    # Floating shape
    shape = MagicMock()
    shape.getString.return_value = "hit_s1 hit_s2 hit_s3"
    shape.getPropertyValue.return_value = 0  # AnchorType not as-char, TextBox false
    shape.supportsService.return_value = False
    doc.getDrawPage.return_value.getCount.return_value = 1
    doc.getDrawPage.return_value.getByIndex.return_value = shape

    del doc.getTextFields

    ctx = MagicMock(doc=doc)
    with patch("plugin.writer.search.MAX_SEARCH_HITS", 2):
        res = _run_search(ctx, pattern="hit", max_results=10)

    assert res["status"] == "ok"
    assert res["count"] == 2
    assert res["truncated"] is True
    assert res["warning"] == "Search stopped after 2 matches; count may be incomplete."


def test_find_text_ranges_does_not_report_failure_as_no_hits():
    from plugin.writer.search import find_text_ranges

    model = MagicMock()
    model.createSearchDescriptor.side_effect = RuntimeError("search dead")
    with pytest.raises(RuntimeError, match="search dead"):
        find_text_ranges(model, "foo")


def test_return_offsets_does_not_report_failure_as_zero_hits():

    doc = MagicMock()
    doc.createSearchDescriptor.side_effect = DocumentDisposedError("closed", object_type="Document")
    ctx = MagicMock(doc=doc)
    with pytest.raises(DocumentDisposedError):
        _run_search(ctx, pattern="hello", return_offsets=True)


def test_find_first_range_chain_combine_failure_propagates():
    from plugin.writer.search import find_first_range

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
    with patch("plugin.writer.search.get_string_without_tracked_deletions", side_effect=["Hello", "World"]):
        with pytest.raises(RuntimeError, match="combine failed"):
            find_first_range(doc, "Hello\nWorld")


def test_find_first_range_chain_cross_text_is_skipped():
    from plugin.writer.search import find_first_range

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
    with patch("plugin.writer.search.get_string_without_tracked_deletions", side_effect=["Hello", "World"]):
        assert find_first_range(doc, "Hello\nWorld") is None
    assert n["i"] == 4


def test_occurrence_range_or_error_payloads():
    from plugin.writer.search import occurrence_range_or_error
    from plugin.writer.search_normalize import MatchMode

    doc = MagicMock()
    doc.getDrawPage.return_value = None

    # Bad occurrence
    rng, err, mode = occurrence_range_or_error(doc, "text", "bad", case_sensitive=False, subject="test_param")
    assert rng is None
    assert err is not None
    assert err["code"] == "INVALID_PARAM"
    assert mode == MatchMode(False, False)

    # Out of range (OccurrenceOutOfRange carries winning mode)
    from plugin.writer.search import OccurrenceOutOfRange

    with patch(
        "plugin.writer.search.find_occurrence_range",
        side_effect=OccurrenceOutOfRange("occurrence 2 out of range", MatchMode(True, False)),
    ):
        rng, err, mode = occurrence_range_or_error(doc, "text", 2, case_sensitive=None, subject="test_param")
        assert rng is None
        assert err is not None
        assert err["code"] == "OCCURRENCE_OUT_OF_RANGE"
        assert "occurrence 2 out of range" in err["message"]
        assert mode == MatchMode(True, False)

    # Not found (None)
    with patch("plugin.writer.search.find_occurrence_range", return_value=(None, MatchMode(True, False))):
        rng, err, mode = occurrence_range_or_error(doc, "text", 0, case_sensitive=True, subject="test_param")
        assert rng is None
        assert err is not None
        assert err["code"] == "OLD_CONTENT_NOT_FOUND"
        assert err["message"].startswith("test_param not found in document")
        assert mode == MatchMode(True, False)

    # Hit
    mock_found = MagicMock()
    with patch("plugin.writer.search.find_occurrence_range", return_value=(mock_found, MatchMode(True, False))) as mock_find:
        rng, err, mode = occurrence_range_or_error(doc, "text", 1, case_sensitive=True, subject="test_param")
        assert rng is mock_found
        assert err is None
        assert mode == MatchMode(True, False)
        mock_find.assert_called_once_with(doc, "text", occurrence=1, case_sensitive=True)


def test_uno_read_probes_raise_on_disposal_and_default_otherwise():
    from plugin.writer.search import _prop, _safe_name, describe_match_location, enclosing_paragraph_text

    class RuntimeException(Exception):
        pass

    closed = MagicMock()
    closed.getText.side_effect = DisposedException("closed")
    with pytest.raises(DocumentDisposedError):
        describe_match_location(closed, MagicMock())

    odd = MagicMock()
    odd.getText.side_effect = RuntimeException("uno")
    odd.getString.return_value = "raw"
    assert describe_match_location(odd, MagicMock()) == "body"
    assert enclosing_paragraph_text(odd, MagicMock()) == "raw"

    # getName/getPropertyValue failures still fall back to the attribute.
    obj = MagicMock()
    obj.getName.side_effect = RuntimeException("uno")
    obj.Name = "Shape 1"
    assert _safe_name(obj) == "Shape 1"
    obj.getPropertyValue.side_effect = RuntimeException("uno")
    obj.CellName = "B2"
    assert _prop(obj, "CellName") == "B2"


def test_search_in_document_disposed_get_string_propagates():
    from plugin.writer.search import SearchInDocument

    doc = MagicMock()
    found = MagicMock()
    found.getString.side_effect = DocumentDisposedError("gone")
    doc.findFirst.return_value = found
    res = SearchInDocument().execute_safe(
        MagicMock(doc=doc), pattern="x", max_results=20, regex=False, return_offsets=False
    )
    assert res.get("status") == "error"
    assert res.get("code") == "DOCUMENT_DISPOSED"


def test_header_footer_label_disposed_style_walk_propagates():
    from plugin.writer.search import _header_footer_label

    fake_text = MagicMock()
    fake_text.ImplementationName = "SwXHeadFootText"
    doc = MagicMock()
    doc.getStyleFamilies.side_effect = DocumentDisposedError("gone")
    with pytest.raises(DocumentDisposedError):
        _header_footer_label(fake_text, doc)


def test_search_in_document_and_sweep_shape_matches_parity():
    from plugin.writer.shape_text_search import sweep_draw_shape_preview_matches

    doc = MagicMock()
    doc.findFirst.return_value = None
    shape = MagicMock()
    shape.getString.return_value = "needle here"
    shape.getPropertyValue.return_value = 0
    shape.supportsService.return_value = False
    shape.Name = "Box 1"
    draw_page = MagicMock()
    draw_page.getCount.return_value = 1
    draw_page.getByIndex.return_value = shape
    doc.getDrawPage.return_value = draw_page
    del doc.getTextFields

    ctx = MagicMock(doc=doc)
    tool_matches = _run_search(ctx, pattern="needle", regex=False, case_sensitive=False)["matches"]
    sweep_matches = sweep_draw_shape_preview_matches(doc, "needle", False, False)

    tool_pairs = [(m["text"], m["location"]) for m in tool_matches]
    sweep_pairs = [(m["text"], m["location"]) for m in sweep_matches]
    assert tool_pairs == sweep_pairs == [("needle", "shape 'Box 1'")]


def test_search_in_document_and_sweep_comment_matches_parity():
    from plugin.writer.shape_text_search import sweep_comment_preview_matches

    doc = MagicMock()
    draw_page = MagicMock()
    draw_page.getCount.return_value = 0
    doc.getDrawPage.return_value = draw_page
    doc.findFirst.return_value = None

    field = MagicMock()
    field.supportsService.return_value = True
    field.Content = "needle in comment"
    field.Author = "Ana"

    def make_enum():
        enum = MagicMock()
        enum.hasMoreElements.side_effect = [True, False]
        enum.nextElement.return_value = field
        return enum

    doc.getTextFields.return_value.createEnumeration.side_effect = make_enum

    ctx = MagicMock(doc=doc)
    tool_matches = _run_search(ctx, pattern="needle", regex=False, case_sensitive=False)["matches"]
    sweep_matches = sweep_comment_preview_matches(doc, "needle", False, False)

    tool_pairs = [(m["text"], m["location"]) for m in tool_matches]
    sweep_pairs = [(m["text"], m["location"]) for m in sweep_matches]
    assert tool_pairs == sweep_pairs == [("needle", "comment by 'Ana'")]


def test_build_page_map_propagates_disposed_document():
    from plugin.writer.search import _build_page_map

    doc = MagicMock()
    enum = doc.getText.return_value.createEnumeration.return_value
    enum.hasMoreElements.side_effect = [True, False]
    vc = doc.getCurrentController.return_value.getViewCursor.return_value
    vc.getPage.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        _build_page_map(doc)


def test_pick_end_after_start_compare_error_treated_as_end():
    from plugin.writer.search import pick_end_after_start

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
    from plugin.writer.search import iter_literal_ranges
    from plugin.writer.search_normalize import MatchMode

    doc = MagicMock()
    deletions = TrackedDeletions(doc)
    frame_hit = MagicMock()
    body_hit = MagicMock()
    chain_hit = MagicMock()
    anchor = _chain_anchor(chain_hit)
    doc.findFirst.side_effect = lambda sd: _hit_for_search_string(sd.SearchString, frame_hit, anchor, body_hit)
    doc.findNext.return_value = None

    with patch("plugin.writer.search.get_string_without_tracked_deletions", side_effect=["Hello", "World"] * 2), \
         patch("plugin.writer.search.uno_same", return_value=True):
        mode = MatchMode(False, False)
        # 1. all_candidates=False: merges typed literal and chain hits, stopping before the collapsed source
        hits_default = list(iter_literal_ranges(doc, "Hello\nWorld", mode, deletions, all_candidates=False))
        assert hits_default == [frame_hit, chain_hit]

        # 2. all_candidates=True: yields merged typed-and-chain hits, then collapsed
        hits_all = list(iter_literal_ranges(doc, "Hello\nWorld", mode, deletions, all_candidates=True))
        assert hits_all == [frame_hit, chain_hit, body_hit]


class _SampleFakeCursor:
    def __init__(self, doc, pos=0):
        self.doc = doc
        self.pos = pos
        self.end_pos = pos

    def gotoStart(self, select=False):
        self.pos = 0
        if not select:
            self.end_pos = 0

    def gotoRange(self, r, select=False):
        target = r.pos if hasattr(r, "pos") else r
        if select:
            self.end_pos = target
        else:
            self.pos = target
            self.end_pos = target

    def getString(self):
        return self.doc.text[self.pos:self.end_pos]

    def goLeft(self, count=1, select=False):
        return False

    def goRight(self, count=1, select=False):
        return False

    def getPropertyValue(self, name):
        return None


class _SampleFakeRange:
    def __init__(self, doc, start, end):
        self.doc = doc
        self.start = start
        self.end = end

    @property
    def pos(self):
        return self.start

    def getString(self):
        return self.doc.text[self.start:self.end]

    def getStart(self):
        return _SampleFakeCursor(self.doc, self.start)

    def getEnd(self):
        return _SampleFakeCursor(self.doc, self.end)

    def getText(self):
        return self.doc


class _SampleFakeSearchDescriptor:
    def __init__(self):
        self.SearchString = ""
        self.SearchCaseSensitive = False
        self.SearchRegularExpression = False


class _SampleFakeDoc:
    def __init__(self, text):
        self.text = text
        self.controller = MagicMock()
        self.controller.getViewCursor.return_value = MagicMock()
        um = MagicMock()
        um.isLocked.return_value = False
        self.getUndoManager = MagicMock(return_value=um)
        # A document with no indexes and no sections.
        self.getDocumentIndexes = MagicMock(return_value=MagicMock(hasElements=MagicMock(return_value=False)))
        self.getTextSections = MagicMock(return_value=MagicMock(hasElements=MagicMock(return_value=False)))

    def getCurrentController(self):
        return self.controller

    def getText(self):
        return self

    def compareRegionStarts(self, left, right):
        lp = left.pos
        rp = right.pos
        return 1 if lp < rp else (-1 if lp > rp else 0)

    def createTextCursor(self):
        return _SampleFakeCursor(self, 0)

    def createTextCursorByRange(self, r):
        pos = r.pos if hasattr(r, "pos") else r
        return _SampleFakeCursor(self, pos)

    def createSearchDescriptor(self):
        return _SampleFakeSearchDescriptor()

    def _find_from(self, sd, start_pos):
        import re
        pat = sd.SearchString
        hay = self.text[start_pos:]
        if getattr(sd, "SearchRegularExpression", False):
            flags = 0 if getattr(sd, "SearchCaseSensitive", False) else re.IGNORECASE
            m = re.search(pat, hay, flags)
            if m:
                return _SampleFakeRange(self, start_pos + m.start(), start_pos + m.end())
            return None
        cs = getattr(sd, "SearchCaseSensitive", False)
        hay_cmp = hay if cs else hay.lower()
        pat_cmp = pat if cs else pat.lower()
        idx = hay_cmp.find(pat_cmp)
        if idx != -1:
            return _SampleFakeRange(self, start_pos + idx, start_pos + idx + len(pat))
        return None

    def findFirst(self, sd):
        return self._find_from(sd, 0)

    def findNext(self, pos_or_range, sd):
        start = pos_or_range.pos if hasattr(pos_or_range, "pos") else (pos_or_range if isinstance(pos_or_range, int) else 0)
        return self._find_from(sd, start)

    def getDrawPage(self):
        dp = MagicMock()
        dp.getCount.return_value = 0
        return dp

    def getTextFields(self):
        tf = MagicMock()
        tf.createEnumeration.return_value.hasMoreElements.return_value = False
        return tf

    def getRedlines(self):
        rl = MagicMock()
        rl.getCount.return_value = 0
        return rl


def _sample_apply_replace(doc, old_content, content, *, all_matches=False, case_sensitive=None):
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")

    def fake_replace_preserving(model, target_range, new_text, *args, **kwargs):
        model.text = model.text[:target_range.start] + new_text + model.text[target_range.end:]

    kwargs = {"content": [content], "target": "search", "old_content": old_content}
    if all_matches:
        kwargs["all_matches"] = True
    if case_sensitive is not None:
        kwargs["case_sensitive"] = case_sensitive

    with patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.apply_document_content.edit_review_wait_seconds", return_value=0), \
         patch("plugin.writer.edit_review.replace_preserving_format", side_effect=fake_replace_preserving), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=MagicMock()):
        return ApplyDocumentContent().execute(ctx, **kwargs)


def test_read_search_forgiving_edit_search_exact_first():
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.selection import SetSelection
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc = _SampleFakeDoc("Apple pie and apple tart")
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")

    # 1. search (read tool stays case-insensitive by default)
    s_default = _run_search(ctx, pattern="apple")
    assert s_default["status"] == "ok"
    assert [m["text"] for m in s_default["matches"]] == ["Apple", "apple"]
    assert s_default["matched_case_sensitive"] is False

    s_upper = _run_search(ctx, pattern="APPLE")
    assert [m["text"] for m in s_upper["matches"]] == ["Apple", "apple"]
    assert s_upper["matched_case_sensitive"] is False

    s_exact = _run_search(ctx, pattern="apple", case_sensitive=True)
    assert [m["text"] for m in s_exact["matches"]] == ["apple"]
    assert s_exact["matched_case_sensitive"] is True

    s_exact_miss = _run_search(ctx, pattern="APPLE", case_sensitive=True)
    assert s_exact_miss["matches"] == []
    assert s_exact_miss["matched_case_sensitive"] is True

    # 2. set_selection (exact-first ladder)
    sel_default = SetSelection().execute(ctx, search_text="apple")
    assert sel_default["status"] == "ok"
    assert sel_default["selected_text"] == "apple"
    assert sel_default["matched_case_sensitive"] is True

    sel_upper = SetSelection().execute(ctx, search_text="APPLE")
    assert sel_upper["status"] == "ok"
    assert sel_upper["selected_text"] == "Apple"
    assert sel_upper["matched_case_sensitive"] is False

    sel_exact_miss = SetSelection().execute(ctx, search_text="APPLE", case_sensitive=True)
    assert sel_exact_miss["status"] == "error"
    assert "search_text not found in document" in sel_exact_miss["message"]
    assert sel_exact_miss["matched_case_sensitive"] is True

    # 3. apply_content (dry_run preview)
    app_default = ApplyDocumentContent().execute(ctx, content="cherry", target="search", old_content="apple", dry_run=True)
    assert app_default["status"] == "ok"
    assert [m["text"] for m in app_default["replaceable"]] == ["apple"]
    assert app_default["matched_case_sensitive"] is True

    app_upper = ApplyDocumentContent().execute(ctx, content="cherry", target="search", old_content="APPLE", dry_run=True)
    assert [m["text"] for m in app_upper["replaceable"]] == ["Apple", "apple"]
    assert app_upper["matched_case_sensitive"] is False

    app_false = ApplyDocumentContent().execute(
        ctx, content="cherry", target="search", old_content="apple", case_sensitive=False, dry_run=True,
    )
    assert [m["text"] for m in app_false["replaceable"]] == ["Apple", "apple"]
    assert app_false["matched_case_sensitive"] is False

    app_none = ApplyDocumentContent().execute(
        ctx, content="cherry", target="search", old_content="apple", case_sensitive=None, dry_run=True,
    )
    assert [m["text"] for m in app_none["replaceable"]] == ["apple"]
    assert app_none["matched_case_sensitive"] is True

    # 4. apply_content non-dry-run replace with all_matches=True only replaces exact-case "apple"
    doc_replace = _SampleFakeDoc("Apple pie and apple tart")
    res_replace = _sample_apply_replace(doc_replace, "apple", "cherry", all_matches=True)
    assert res_replace["status"] == "ok"
    assert res_replace["replaced_count"] == 1
    assert res_replace["matched_case_sensitive"] is True
    assert doc_replace.text == "Apple pie and cherry tart"


def test_punctuation_only_needle_never_folds():
    doc = _SampleFakeDoc("e-mail")
    res = _sample_apply_replace(doc, "\u2013", " to ", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_NOT_FOUND"
    assert doc.text == "e-mail"


def test_straight_quote_replace_leaves_curly_quotes():
    doc = _SampleFakeDoc("It's and it\u2019s.")
    res = _sample_apply_replace(doc, "It's", "That's", all_matches=True)
    assert res["status"] == "ok"
    assert res["replaced_count"] == 1
    assert res["matched_folded"] is False
    assert doc.text == "That's and it\u2019s."


def test_folded_pass_when_typed_form_absent():
    doc = _SampleFakeDoc("It\u2019s ready.")
    res = _sample_apply_replace(doc, "It's", "That's")
    assert res["status"] == "ok"
    assert res["replaced_count"] == 1
    assert res["matched_case_sensitive"] is True
    assert res["matched_folded"] is True
    assert doc.text == "That\u2019s ready."


def test_compare_normalize_quotes_and_dashes():
    from plugin.writer.search_normalize import MatchMode

    assert _compare_normalize_with_spans("it’s", MatchMode(False, True))[0] == _compare_normalize_with_spans("it's", MatchMode(False, True))[0]
    assert _compare_normalize_with_spans("a–b", MatchMode(False, True))[0] == _compare_normalize_with_spans("a-b", MatchMode(False, True))[0]


def test_paragraph_matches_part_tail_and_middle():
    from plugin.writer.search_normalize import MatchMode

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
    from plugin.writer.search_normalize import MatchMode

    assert _paragraph_matches_part("ΟΣ", "ος", MatchMode(False, False), head=True)[0] is True
    assert _paragraph_matches_part("Ος", "ΟΣ", MatchMode(False, True))[0] is True
    assert _paragraph_matches_part("ΟΣ", "ος", MatchMode(True, False))[0] is False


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
    with patch("plugin.writer.search.get_document_length", return_value=200):
        assert old_content_covers_most(doc, 120) is True
        assert old_content_covers_most(doc, 100) is False
        assert old_content_covers_most(doc, 0) is False
    with patch("plugin.writer.search.get_document_length", return_value=0):
        assert old_content_covers_most(doc, 120) is False
    with patch("plugin.writer.search.get_document_length", return_value=150):
        assert old_content_covers_most(doc, 160) is True
    with patch("plugin.writer.search.get_document_length", return_value=50):
        assert old_content_covers_most(doc, 40) is False


def test_old_content_covers_most_boundaries():
    doc = MagicMock()
    with patch("plugin.writer.search.get_document_length", return_value=200):
        # Needle exactly half the body is not oversized
        assert old_content_covers_most(doc, 100) is False
        # Needle strictly more than half the body is oversized
        assert old_content_covers_most(doc, 101) is True
    # Needle under 100 chars is never oversized, even if it exceeds half the body
    with patch("plugin.writer.search.get_document_length", return_value=120):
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
        patch("plugin.writer.search.get_document_length", return_value=200),
        patch("plugin.writer.search.search_closest_mismatch", return_value=closest),
    ):
        resp = build_search_not_found_response(doc, needle)
    assert resp["status"] == "error"
    assert "target='full_document'" not in resp["message"]
    assert "closest match starts" in resp["message"]
    assert resp.get("oversized") is not True

    # When no closest mismatch is found, oversized refusal triggers
    with (
        patch("plugin.writer.search.get_document_length", return_value=200),
        patch("plugin.writer.search.search_closest_mismatch", return_value=None),
    ):
        resp_oversized = build_search_not_found_response(doc, needle, refuse_oversized=True)
    assert resp_oversized["status"] == "error"
    assert "target='full_document'" in resp_oversized["message"]
    assert resp_oversized.get("oversized") is True


# --- an empty replacement deletes a table only when it removes the last text --
# Regression: asked to delete a table, agents emptied its text with
# apply_content, got status ok, and reported success -- the shell stayed.
# Clearing one cell of a table that still has other text is a normal edit.

class _Cell:
    def __init__(self, text, table=None):
        self.text = text
        self.table = table

    def getString(self):
        return self.text

    def getText(self):
        return self

    def getStart(self):
        return None

    def createTextCursorByRange(self, start):
        return self

    def getPropertyValue(self, name):
        if name == "TextTable":
            return self.table
        return None


class _Match:
    def __init__(self, cell, text=None):
        self.cell = cell
        self._text = cell.getString() if text is None else text

    def getText(self):
        return self.cell

    def getString(self):
        return self._text

    def getStart(self):
        return None


def _names(ranges, content):
    from plugin.writer.emptied_tables import writer_tables_emptied_by_matches

    return [name for _table, name in writer_tables_emptied_by_matches(ranges, content)]


def test_a_body_match_and_a_hostile_range_delete_nothing():
    class _Body:
        def getText(self):
            raise RuntimeError("disposed")

    assert _names([_Body()], "") == []
    body = _Cell("paragraph")
    body.table = None
    assert _names([_Match(body)], "") == []


def test_crlf_normalized_for_search_and_chain_matching():
    """Windows UNO getString() emits CRLF paragraph breaks; search and chaining must treat CRLF as LF."""
    from plugin.doc.text_helpers import TrackedDeletions
    from plugin.writer.search import iter_literal_ranges
    from plugin.writer.search_normalize import MatchMode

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
    with patch("plugin.writer.search.get_string_without_tracked_deletions", side_effect=["Line1", "Line2"]), \
         patch("plugin.writer.search.uno_same", return_value=True):
        hits = list(iter_literal_ranges(doc, "Line1\r\nLine2", MatchMode(False, False), TrackedDeletions(doc)))

    assert hits == [chain_hit]
    assert searched == [escape_for_lo_regex("Line1\nLine2", fold=False), "Line1"]


def test_covered_deletion_hits_are_skipped_in_search_helpers_and_tool():
    from plugin.writer.search import _iter_descriptor_hits, find_text_ranges

    covered_hit = MagicMock(getString=lambda: "gone")
    live_hit = MagicMock(getString=lambda: "live")
    live_hit.getText.return_value.createTextCursor.return_value.getString.return_value = ""

    doc = MagicMock()
    doc.findFirst.return_value = covered_hit
    doc.findNext.side_effect = [covered_hit, live_hit, None]

    with patch("plugin.writer.search.TrackedDeletions") as td_cls, \
         patch("plugin.writer.search.uno_same", return_value=True), \
         patch("plugin.writer.search.enclosing_paragraph_text", return_value="live line"), \
         patch("plugin.writer.search.LocationLabeler") as labeler_cls, \
         patch("plugin.writer.search.iter_shape_hits", return_value=iter(())), \
         patch("plugin.writer.search.iter_comment_hits", return_value=iter(())):
        td = td_cls.return_value
        td.overlaps.side_effect = lambda r: r is covered_hit
        td.visible_text.return_value = ""
        td.crossing_matches.return_value = []
        labeler_cls.return_value.describe.return_value = "body"

        sd = MagicMock(SearchString="x", SearchRegularExpression=False, SearchCaseSensitive=False)
        assert list(_iter_descriptor_hits(doc, sd, td)) == [live_hit]

        doc.findFirst.return_value = covered_hit
        doc.findNext.side_effect = [live_hit, None]
        with patch("plugin.writer.search.read_visible_body", return_value=("live", [0, 4], [])):
            ranges = find_text_ranges(doc, "x")
        assert len(ranges) == 1
        assert ranges[0]["text"] == "live"

        doc.findFirst.return_value = covered_hit
        doc.findNext.side_effect = [live_hit, None]
        ctx = MagicMock(doc=doc)
        res = _run_search(ctx, pattern="x")
        assert res["count"] == 1
        assert res["matches"][0]["text"] == "live"


def test_find_text_ranges_skips_unmeasurable_hits_and_fills_limit():
    from plugin.writer.search import find_text_ranges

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
        patch("plugin.writer.search.uno_same", return_value=True),
        patch("plugin.writer.search.read_visible_body", side_effect=_measure),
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
        patch("plugin.writer.search.uno_same", return_value=True),
        patch("plugin.writer.search.read_visible_body", side_effect=_measure_many) as rvb,
    ):
        doc.findFirst.return_value = bad_hits[0]
        doc.findNext.side_effect = [*bad_hits[1:], good, None]
        rows_many = find_text_ranges(doc, "yy", limit=1)
    assert rows_many == [{"start": 5, "end": 7, "text": "yy"}]
    assert rvb.call_count <= 4


def test_in_body_and_starts_before_order_body_before_header_when_compare_does_not_throw():
    from plugin.writer.search import _in_body, _starts_before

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
    from plugin.writer.search import _merge_in_search_order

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
    from plugin.writer.search_normalize import MatchMode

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


def test_build_search_not_found_response_explains_field_or_object_in_visible_text():
    doc = MagicMock()
    doc.getDrawPage.return_value = None
    doc.getRedlines.return_value.hasElements.return_value = False
    doc.getDocumentIndexes.return_value.hasElements.return_value = False
    visible = "The Supplier (ACME Corp) shall deliver the Goods."
    with patch("plugin.writer.search.get_search_miss_haystack", return_value=visible) as mock_hay:
        resp = build_search_not_found_response(doc, "Supplier (ACME Corp) shall deliver")
    assert resp["status"] == "error"
    assert resp["code"] == "OLD_CONTENT_NOT_FOUND"
    assert "field" in resp["message"].lower()
    # Haystack is read once and shared by closest_mismatch and the visible-text check.
    mock_hay.assert_called_once_with(doc)

    doc.getDocumentIndexes.return_value.hasElements.return_value = True
    with patch("plugin.writer.search.get_search_miss_haystack", return_value=visible):
        resp_idx = build_search_not_found_response(doc, "Supplier (ACME Corp) shall deliver")
    assert "index" in resp_idx["message"].lower()


def test_search_not_found_note_uses_caller_subject_and_caps_kinds_separately():
    from plugin.writer.search import _MISS_ANCHOR_SCAN_LIMIT, build_search_not_found_response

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
        patch("plugin.writer.search.drawing_shape_containing", return_value=None),
        patch("plugin.writer.search.get_search_miss_haystack", return_value="Page A of the deal."),
        patch("plugin.writer.search.document_has_tracked_deletions", return_value=False),
    ):
        resp = build_search_not_found_response(doc, "Page of the", subject="search_text")

    assert resp["code"] == "OLD_CONTENT_NOT_FOUND"
    assert "field (shown as 'A')" in resp["message"]
    assert "use search_text for the text on one side of the field." in resp["message"]
    assert "old_content" not in resp["message"]


def test_iter_miss_anchors_counts_comments_toward_field_cap():
    from plugin.writer.search import _MISS_ANCHOR_SCAN_LIMIT, _iter_miss_anchors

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


def test_format_change_guard_refuses_foreign_and_tracks_own():
    """The guard raises MATCH_CROSSES_FORMAT_CHANGE for another author's Format redline and flags the agent's own."""
    doc = MagicMock()
    ranges = [MagicMock()]
    guard = FormatChangeGuard(doc)
    with patch("plugin.writer.search.redline_authors_per_range", return_value=[set()]):
        guard(ranges)
    assert guard.own is False

    with patch("plugin.writer.search.redline_authors_per_range", return_value=[{review_authors.INSERT_AUTHOR}]):
        guard(ranges)
    assert guard.own is True

    with patch("plugin.writer.search.redline_authors_per_range", return_value=[{"Bob"}]):
        with pytest.raises(ToolExecutionError) as exc:
            guard(ranges)
    assert exc.value.code == "MATCH_CROSSES_FORMAT_CHANGE"
