# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Search descriptor helpers. No LibreOffice."""
from unittest.mock import MagicMock, patch
import pytest

from plugin.writer.search import (
    _compare_normalize_with_spans,
    _paragraph_matches_part,
    build_search_not_found_response,
    closest_mismatch,
    DASH_CLASS,
    drawing_shape_containing,
    escape_for_lo_regex,
    HORIZONTAL_SPACE_CLASS,
    normalize_search_string_for_find,
    old_content_covers_most,
    plain_old_content_for_diff,
    prepare_old_content,
    SINGLE_QUOTE_CLASS,
)
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum

# ---- D6: regex / case in the edit path --------------------------------------

def test_find_ranges_regex_case_builds_descriptor():
    from plugin.writer.search import find_ranges_regex_case

    doc = MagicMock()
    sd = MagicMock()
    doc.createSearchDescriptor.return_value = sd
    doc.findFirst.return_value = None
    find_ranges_regex_case(doc, r"cl\w+", True, False, all_matches=False)
    assert sd.SearchString == r"cl\w+"
    assert sd.SearchRegularExpression is True and sd.SearchCaseSensitive is False


def test_find_ranges_regex_case_all_matches_walks_next():
    from plugin.writer.search import find_ranges_regex_case

    doc = MagicMock()
    doc.createSearchDescriptor.return_value = MagicMock()
    a, b = MagicMock(), MagicMock()
    doc.findFirst.return_value = a
    doc.findNext.side_effect = [b, None]
    out = find_ranges_regex_case(doc, "x", False, True, all_matches=True)
    assert out == [a, b]

# ---- 3) invalid regex is an error, not a clean miss ---------------------------

def _run_search(ctx, **kwargs):
    from plugin.writer.search import DEFAULT_SEARCH_RESULTS, SearchInDocument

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


def test_invalid_regex_zero_hits_is_error():
    res = _search_zero_hits("([a-", True, icu_ok=False)
    assert res["status"] == "error" and res["code"] == "INVALID_REGEX"
    assert "regex=false" in res["message"]


def test_valid_regex_zero_hits_stays_ok():
    res = _search_zero_hits("nunca_existe_\\d+", True)
    assert res["status"] == "ok" and res["count"] == 0


def test_literal_zero_hits_stays_ok():
    ctx = MagicMock()
    res = _search_zero_hits("([a-", False, ctx=ctx)  # literal search for weird chars is legitimate
    assert res["status"] == "ok" and res["count"] == 0
    ctx.ctx.ServiceManager.createInstanceWithContext.assert_not_called()


def test_validate_icu_regex_accepts_valid_and_rejects_invalid():
    from plugin.writer.search import ICU_REGEX_REJECTED, validate_icu_regex

    ctx = MagicMock()
    ts = ctx.ServiceManager.createInstanceWithContext.return_value
    ts.searchForward.return_value.subRegExpressions = 1
    assert validate_icu_regex(ctx, r"\p{Lu}+") is None

    ts.searchForward.return_value.subRegExpressions = 0
    assert validate_icu_regex(ctx, "([a-") == ICU_REGEX_REJECTED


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


def test_shape_sweep_skip_reason():
    from plugin.writer.search import shape_sweep_skip_reason

    assert shape_sweep_skip_reason(r"\p{Lu}", True) == (
        "shape/comment text not searched: pattern uses ICU-only syntax"
    )
    assert shape_sweep_skip_reason(r"\p{Lu}", False) is None
    assert shape_sweep_skip_reason("a.c", True) is None


def test_search_return_offsets_rejects_regex():

    res = _run_search(MagicMock(doc=MagicMock()), pattern="a+", regex=True, return_offsets=True)
    assert res["status"] == "error" and res["code"] == "INVALID_PARAM"


def test_find_ranges_regex_case_caps_at_max_search_replacements():
    from plugin.writer.search import find_ranges_regex_case, MAX_SEARCH_REPLACEMENTS

    doc = MagicMock()
    doc.createSearchDescriptor.return_value = MagicMock()
    doc.findFirst.return_value = MagicMock()
    doc.findNext.side_effect = lambda found, sd: MagicMock()
    out = find_ranges_regex_case(doc, "x", True, True, all_matches=True)
    assert len(out) == MAX_SEARCH_REPLACEMENTS


def test_find_all_ranges_caps_at_max_search_replacements():
    from plugin.writer.search import find_all_ranges, MAX_SEARCH_REPLACEMENTS

    doc = MagicMock()
    doc.createSearchDescriptor.return_value = MagicMock()
    doc.findFirst.return_value = MagicMock()
    doc.findNext.side_effect = lambda found, sd: MagicMock()
    out = find_all_ranges(doc, "x")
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


def test_shape_text_hits_case_insensitive_after_dotted_capital_i():
    from plugin.writer.search import shape_text_hits

    assert shape_text_hits("İa", "a", False, False) == ["a"]
    assert shape_text_hits("İ", "i", False, False) == ["İ"]
    assert shape_text_hits("İstanbul", "stan", False, False) == ["stan"]
    assert shape_text_hits("İa", "a", False, True) == ["a"]


def test_shape_text_hits_regex_drops_empty_groups_only():
    from plugin.writer.search import shape_text_hits

    assert shape_text_hits("ab", r"a*", True, True) == ["a"]


def test_shape_text_spans_and_hits_regex():
    from plugin.writer.search import (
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
    from plugin.writer.search import (
        _DOUBLE_QUOTE_CODEPOINTS,
        _SINGLE_QUOTE_CODEPOINTS,
        shape_text_hits,
        shape_text_span,
    )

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


def test_find_text_ranges_limit_none_runs_search():
    from plugin.writer.search import find_text_ranges

    model = MagicMock()
    model.findFirst.return_value = None
    res = find_text_ranges(model, "foo", limit=None)
    assert res == []
    model.createSearchDescriptor.assert_called_once()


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


def test_shape_text_hits_regex_timeout():
    import threading
    from plugin.writer import search as search_mod

    started = threading.Event()
    release = threading.Event()

    def _slow(*_args, **_kwargs):
        started.set()
        release.wait(2)
        return iter(())

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(search_mod.re_mod, "finditer", _slow)
    monkeypatch.setattr(search_mod, "_SHAPE_REGEX_TIMEOUT_SEC", 0.05)
    search_mod._shape_regex_inflight = None
    try:
        assert search_mod.shape_text_hits("abc", "a+", True, True) == []
        assert started.wait(1)
    finally:
        release.set()
        handle = search_mod._shape_regex_inflight
        if handle is not None:
            handle.join(2)
        search_mod._shape_regex_inflight = None
        monkeypatch.undo()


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
    from plugin.writer.search import MatchMode, occurrence_range_or_error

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


def test_find_occurrence_range_repeated_text_and_past_end():
    from plugin.writer.search import find_occurrence_range

    doc = MagicMock()
    sd = MagicMock()
    doc.createSearchDescriptor.return_value = sd

    first = MagicMock()
    first.getString.return_value = "hit"
    second = MagicMock()
    second.getString.return_value = "hit"

    doc.findFirst.return_value = first
    doc.findNext.side_effect = [second, None]

    # occurrence 0
    res0, unused_mode0 = find_occurrence_range(doc, "hit", occurrence=0)
    assert res0 is first
    doc.findNext.assert_not_called()

    # occurrence 1
    doc.findFirst.return_value = first
    doc.findNext.side_effect = [second, None]
    res1, unused_mode1 = find_occurrence_range(doc, "hit", occurrence=1)
    assert res1 is second

    # occurrence past end
    doc.findFirst.return_value = first
    doc.findNext.side_effect = [second, None]
    with pytest.raises(IndexError, match=r"occurrence 5 out of range \(found 2 match\(es\), use 0\.\.1\)\."):
        find_occurrence_range(doc, "hit", occurrence=5)


def test_find_occurrence_range_case_sensitive_flags():
    from plugin.writer.search import find_occurrence_range

    doc = MagicMock()
    sd = MagicMock()
    doc.createSearchDescriptor.return_value = sd
    hit = MagicMock()
    hit.getString.return_value = "Word"
    doc.findFirst.return_value = hit

    # case_sensitive = True
    find_occurrence_range(doc, "Word", case_sensitive=True)
    assert sd.SearchCaseSensitive is True

    # case_sensitive = False
    find_occurrence_range(doc, "Word", case_sensitive=False)
    assert sd.SearchCaseSensitive is False


def test_find_occurrence_range_escapes_literal_dot():
    from plugin.writer.search import find_occurrence_range

    doc = MagicMock()
    sd = MagicMock()
    doc.createSearchDescriptor.return_value = sd
    doc.findFirst.return_value = None

    find_occurrence_range(doc, "file.txt")
    assert r"\." in sd.SearchString


def test_find_occurrence_range_normalizes_nbsp_and_multispace():
    from plugin.writer.search import find_occurrence_range

    doc = MagicMock()
    sd = MagicMock()
    doc.createSearchDescriptor.return_value = sd
    doc.findFirst.return_value = None

    find_occurrence_range(doc, "hello\u00a0world    again")
    assert sd.SearchRegularExpression is True
    assert "hello" in sd.SearchString and "world" in sd.SearchString


def test_find_occurrence_range_newline_passage():
    from plugin.writer.search import find_occurrence_range

    doc = MagicMock()
    sd = MagicMock()
    doc.createSearchDescriptor.return_value = sd

    doc.findFirst.return_value = None

    rng, unused_mode = find_occurrence_range(doc, "Para 1\nPara 2")
    assert rng is None


def test_find_first_range_default_tries_exact_then_insensitive():
    from plugin.writer.search import find_first_range

    doc = MagicMock()
    sd = MagicMock()
    doc.createSearchDescriptor.return_value = sd

    hit = MagicMock()
    hit.getString.return_value = "lower"

    doc.findFirst.side_effect = [None, hit]

    res = find_first_range(doc, "LOWER")
    assert res is hit
    assert sd.SearchCaseSensitive is False
    assert doc.findFirst.call_count == 2


def test_parse_non_negative_int():
    from plugin.writer.search import parse_non_negative_int

    # None returns None, None
    assert parse_non_negative_int(None) == (None, None)

    # Without coerce: only strict non-negative int
    assert parse_non_negative_int(0) == (0, None)
    assert parse_non_negative_int(2) == (2, None)
    assert parse_non_negative_int(-1) == (None, "occurrence must be a non-negative integer.")
    assert parse_non_negative_int("2") == (None, "occurrence must be a non-negative integer.")
    assert parse_non_negative_int(1.0) == (None, "occurrence must be a non-negative integer.")
    assert parse_non_negative_int("") == (None, "occurrence must be a non-negative integer.")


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


def test_iter_floating_shape_texts_disposed_draw_page_propagates():
    from plugin.writer.search import iter_floating_shape_texts

    doc = MagicMock()
    doc.getDrawPage.side_effect = DocumentDisposedError("gone")
    with pytest.raises(DocumentDisposedError):
        list(iter_floating_shape_texts(doc))


def test_comment_matches_disposed_enumeration_propagates():
    from plugin.writer.search import iter_comment_hits

    doc = MagicMock()
    doc.getTextFields.return_value.createEnumeration.side_effect = DocumentDisposedError("gone")
    with pytest.raises(DocumentDisposedError):
        list(iter_comment_hits(doc, "x", False, False))


def test_header_footer_label_disposed_style_walk_propagates():
    from plugin.writer.search import _header_footer_label

    fake_text = MagicMock()
    fake_text.ImplementationName = "SwXHeadFootText"
    doc = MagicMock()
    doc.getStyleFamilies.side_effect = DocumentDisposedError("gone")
    with pytest.raises(DocumentDisposedError):
        _header_footer_label(fake_text, doc)


def test_search_in_document_and_sweep_shape_matches_parity():
    from plugin.writer.search import sweep_draw_shape_preview_matches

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
    from plugin.writer.search import sweep_comment_preview_matches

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


def test_search_in_document_counts_one_hit():

    doc = MagicMock()
    found = MagicMock()
    found.getString.return_value = "hit"
    doc.findFirst.return_value = found
    doc.findNext.return_value = None
    del doc.getDrawPage
    del doc.getTextFields

    ctx = MagicMock(doc=doc)
    res = _run_search(ctx, pattern="hit", regex=False, case_sensitive=False)
    assert res["status"] == "ok"
    assert res["count"] == 1


def test_build_page_map_propagates_disposed_document():
    from plugin.writer.search import _build_page_map

    doc = MagicMock()
    enum = doc.getText.return_value.createEnumeration.return_value
    enum.hasMoreElements.side_effect = [True, False]
    vc = doc.getCurrentController.return_value.getViewCursor.return_value
    vc.getPage.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        _build_page_map(doc)


def test_pick_end_after_start_selection():
    from plugin.writer.search import pick_end_after_start

    shared_text = MagicMock()
    start_range = MagicMock()
    start_range.getText.return_value = shared_text
    start_boundary = MagicMock()
    start_boundary.getText.return_value = shared_text
    start_range.getEnd.return_value = start_boundary
    start_point = MagicMock()
    start_range.getStart.return_value = start_point

    # compareRegionStarts returns 1 (starts before boundary) then -1 (starts after boundary).
    # The first candidate (e.g. from chaining) is skipped, second range wins.
    cand1 = MagicMock()
    cand1.getText.return_value = shared_text
    cand2 = MagicMock()
    cand2.getText.return_value = shared_text
    end2_point = MagicMock()
    cand2.getEnd.return_value = end2_point

    # cand1 starts before boundary_end (1) and before boundary_start (1) -> skipped.
    # cand2 starts after boundary_end (-1) -> wins.
    shared_text.compareRegionStarts.side_effect = [1, 1, -1]
    created_cursor = MagicMock()
    shared_text.createTextCursorByRange.return_value = created_cursor

    cursor, err = pick_end_after_start(start_range, [cand1, cand2])
    assert err is None
    assert cursor is created_cursor
    shared_text.createTextCursorByRange.assert_called_with(start_point)
    created_cursor.gotoRange.assert_called_with(end2_point, True)


def test_pick_end_after_start_zero_accepted():
    from plugin.writer.search import pick_end_after_start

    shared_text = MagicMock()
    start_range = MagicMock()
    start_range.getText.return_value = shared_text
    start_boundary = MagicMock()
    start_boundary.getText.return_value = shared_text
    start_range.getEnd.return_value = start_boundary
    start_range.getStart.return_value = MagicMock()

    cand = MagicMock()
    cand.getText.return_value = shared_text
    shared_text.compareRegionStarts.return_value = 0
    created_cursor = MagicMock()
    shared_text.createTextCursorByRange.return_value = created_cursor

    cursor, err = pick_end_after_start(start_range, [cand])
    assert err is None
    assert cursor is created_cursor


def test_pick_end_after_start_different_xtext_skips_to_valid_candidate():
    from plugin.writer.search import pick_end_after_start

    start_text = MagicMock()
    different_text = MagicMock()
    start_range = MagicMock()
    start_range.getText.return_value = start_text
    start_boundary = MagicMock()
    start_boundary.getText.return_value = start_text
    start_range.getEnd.return_value = start_boundary

    cand1 = MagicMock()
    cand1.getText.return_value = different_text
    cand2 = MagicMock()
    cand2.getText.return_value = start_text
    start_text.compareRegionStarts.return_value = 0
    created_cursor = MagicMock()
    start_text.createTextCursorByRange.return_value = created_cursor

    ends = iter([cand1, cand2])
    cursor, err = pick_end_after_start(start_range, ends)
    assert cursor is created_cursor
    assert err is None


def test_pick_end_after_start_different_xtext_stops():
    from plugin.writer.search import pick_end_after_start

    start_text = MagicMock()
    different_text = MagicMock()
    start_range = MagicMock()
    start_range.getText.return_value = start_text
    start_boundary = MagicMock()
    start_boundary.getText.return_value = start_text
    start_range.getEnd.return_value = start_boundary

    cand1 = MagicMock()
    cand1.getText.return_value = different_text

    ends = iter([cand1])
    cursor, err = pick_end_after_start(start_range, ends)
    assert cursor is None
    assert err == "different_text"


def test_find_anchor_span_missing_start():
    from plugin.writer.search import MatchMode, find_anchor_span

    doc = MagicMock()
    with patch("plugin.writer.search.find_occurrence_range", return_value=(None, MatchMode(False, False))):
        cursor, err, mode = find_anchor_span(doc, "missing", "end")
        assert cursor is None
        assert err == "start"
        assert mode == MatchMode(False, False)


def test_pick_end_after_start_empty_iterator():
    from plugin.writer.search import pick_end_after_start

    start_range = MagicMock()
    cursor, err = pick_end_after_start(start_range, [])
    assert cursor is None
    assert err == "end"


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


def test_iter_descriptor_hits_with_after():
    from plugin.doc.text_helpers import TrackedDeletions
    from plugin.writer.search import _iter_descriptor_hits

    doc = MagicMock()
    sd = MagicMock()
    after_range = MagicMock()
    first_hit = MagicMock()
    first_hit.getString.return_value = "hit1"
    end_range = MagicMock()
    first_hit.getEnd.return_value = end_range
    doc.findNext.side_effect = [first_hit, None]

    hits = list(_iter_descriptor_hits(doc, sd, TrackedDeletions(doc), after=after_range))
    assert hits == [first_hit]
    doc.findFirst.assert_not_called()
    doc.findNext.assert_any_call(after_range, sd)


def test_iter_literal_ranges_yields_candidate_matches():
    from plugin.doc.text_helpers import TrackedDeletions
    from plugin.writer.search import MatchMode, iter_literal_ranges

    doc = MagicMock()
    hit1 = MagicMock()
    hit1.getString.return_value = "hello"
    hit1.getEnd.return_value = MagicMock()
    doc.findFirst.return_value = hit1
    doc.findNext.return_value = None

    hits = list(iter_literal_ranges(doc, "hello", MatchMode(True, False), TrackedDeletions(doc)))
    assert hits == [hit1]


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
    from plugin.writer.search import MatchMode, iter_literal_ranges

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


def test_find_anchor_span_skips_foreign_candidate_to_find_same_text():
    from plugin.writer.search import MatchMode, find_anchor_span

    doc = MagicMock()
    body_text = MagicMock()
    frame_text = MagicMock()

    start_match = MagicMock()
    start_match.getText.return_value = body_text
    start_start = MagicMock()
    start_match.getStart.return_value = start_start
    start_boundary = MagicMock()
    start_boundary.getText.return_value = body_text
    start_match.getEnd.return_value = start_boundary

    frame_hit = MagicMock()
    frame_hit.getText.return_value = frame_text

    body_hit = MagicMock()
    body_hit.getText.return_value = body_text
    body_hit.getStart.return_value = MagicMock()
    body_hit.getEnd.return_value = MagicMock()

    body_text.compareRegionStarts.return_value = 0
    created_cursor = MagicMock()
    body_text.createTextCursorByRange.return_value = created_cursor

    # End searches resume from the start match's start: the typed needle hits in a frame, the chain's
    # anchor finds nothing, and the collapsed needle hits in the body.
    doc.findNext.side_effect = lambda after, sd: (
        _hit_for_search_string(sd.SearchString, frame_hit, None, body_hit) if after is start_start else None
    )

    with patch("plugin.writer.search.find_occurrence_range", return_value=(start_match, MatchMode(True, False))):
        cursor, err, mode = find_anchor_span(doc, "start", "Hello\nWorld")
        assert err is None
        assert cursor is created_cursor
        assert mode == MatchMode(True, False)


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


def test_all_matches_en_dash_keeps_hyphens():
    doc = _SampleFakeDoc("e-mail 2020\u20132021")
    res = _sample_apply_replace(doc, "\u2013", " to ", all_matches=True)
    assert res["status"] == "ok"
    assert res["replaced_count"] == 1
    assert res["matched_folded"] is False
    assert doc.text == "e-mail 2020 to 2021"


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


def test_match_modes_ladder():
    from plugin.writer.search import MatchMode, match_modes

    assert match_modes("Seller's", None) == [
        MatchMode(True, False),
        MatchMode(True, True),
        MatchMode(False, False),
        MatchMode(False, True),
    ]
    assert match_modes("Seller", None) == [MatchMode(True, False), MatchMode(False, False)]
    assert match_modes("\u2013", None) == [MatchMode(True, False), MatchMode(False, False)]
    assert match_modes("x", True) == [MatchMode(True, False)]


# ---- replace_text_in_shape ---------------------------------------------------

from plugin.framework.errors import DocumentDisposedError
from plugin.writer.search import replace_text_in_shape


def test_replace_text_in_shape_reraises_disposal():
    shape = MagicMock()
    shape.getText.side_effect = DisposedException("closed")
    with pytest.raises(DocumentDisposedError):
        replace_text_in_shape(shape, "a", "b")


def test_replace_text_in_shape_returns_false_on_ordinary_error():
    shape = MagicMock()
    shape.getText.side_effect = RuntimeError("boom")
    assert replace_text_in_shape(shape, "a", "b") is False


def test_replace_text_in_shape_folds_quotes():
    xtext = MagicMock()
    xtext.getString.return_value = "He said \u201cHi,\u201d"
    cursor = MagicMock()
    xtext.createTextCursorByRange.return_value = cursor
    shape = MagicMock()
    shape.getText.return_value = xtext

    assert replace_text_in_shape(shape, '"Hi,"', "Bye") is True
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

    assert replace_text_in_shape(shape, "world", "Universe", case_sensitive=False) is True
    cursor.goRight.assert_any_call(6, False)
    cursor.goRight.assert_any_call(5, True)
    cursor.setString.assert_called_once_with("Universe")

    assert replace_text_in_shape(shape, "world", "Universe", case_sensitive=True) is False


def test_replace_text_in_shape_regex():
    xtext = MagicMock()
    xtext.getString.return_value = "say hello!"
    cursor = MagicMock()
    xtext.createTextCursorByRange.return_value = cursor
    shape = MagicMock()
    shape.getText.return_value = xtext

    assert replace_text_in_shape(shape, "h.+o", "goodbye", use_regex=True) is True
    cursor.goRight.assert_any_call(4, False)
    cursor.goRight.assert_any_call(5, True)
    cursor.setString.assert_called_once_with("goodbye")


def test_replace_text_in_shape_regex_empty_match_returns_false():
    xtext = MagicMock()
    xtext.getString.return_value = "hello"
    cursor = MagicMock()
    xtext.createTextCursorByRange.return_value = cursor
    shape = MagicMock()
    shape.getText.return_value = xtext

    for pat in ("x*", "^"):
        assert replace_text_in_shape(shape, pat, "bar", use_regex=True) is False
    cursor.setString.assert_not_called()
    cursor.goRight.assert_not_called()


def test_replace_text_in_shape_regex_skips_leading_empty():
    xtext = MagicMock()
    xtext.getString.return_value = "ab"
    cursor = MagicMock()
    xtext.createTextCursorByRange.return_value = cursor
    shape = MagicMock()
    shape.getText.return_value = xtext

    assert replace_text_in_shape(shape, "b*", "B", use_regex=True) is True
    cursor.goRight.assert_any_call(1, False)
    cursor.goRight.assert_any_call(1, True)
    cursor.setString.assert_called_once_with("B")


def test_normalize_search_string_collapses_nbsp():
    nbsp = "\u00a0"
    em_space = "\u2003"
    cjk_space = "\u3000"
    assert normalize_search_string_for_find("foo" + nbsp + nbsp + "bar") == "foo bar"
    assert normalize_search_string_for_find("foo" + em_space + cjk_space + "bar") == "foo bar"
    assert normalize_search_string_for_find("line1\nline2") == "line1\nline2"


def test_escape_for_lo_regex_expands_ascii_space_runs():
    assert escape_for_lo_regex("a  b", fold=True) == "a" + HORIZONTAL_SPACE_CLASS + "+" + "b"
    assert escape_for_lo_regex("hello world", fold=True) == "hello" + HORIZONTAL_SPACE_CLASS + "+" + "world"


def test_escape_for_lo_regex_normalizes_exotic_spaces_in_needle():
    nbsp = "\u00a0"
    # NBSP in needle is normalized to ASCII space, then expanded to the flex space class.
    assert escape_for_lo_regex("a" + nbsp + "b", fold=True) == "a" + HORIZONTAL_SPACE_CLASS + "+" + "b"


def test_escape_for_lo_regex_escapes_regex_metacharacters():
    assert escape_for_lo_regex("a.b", fold=True) == r"a\.b"
    assert escape_for_lo_regex("(test)", fold=True) == r"\(test\)"


def test_prepare_old_content_strips_tags_and_preserves_newlines():
    assert prepare_old_content("<p>Hello <b>World</b></p>") == "Hello World"
    assert prepare_old_content("<p>Hello</p><p>World</p>") == "Hello\nWorld"
    assert prepare_old_content("C:&#92;new&#92;table.txt") == "C:\\new\\table.txt"
    assert prepare_old_content("write &#x5c;(x\\) inline") == "write \\(x\\) inline"
    assert prepare_old_content(None) == ""
    assert prepare_old_content("   ") == ""


def test_compare_normalize_quotes_and_dashes():
    from plugin.writer.search import MatchMode

    assert _compare_normalize_with_spans("it’s", MatchMode(False, True))[0] == _compare_normalize_with_spans("it's", MatchMode(False, True))[0]
    assert _compare_normalize_with_spans("a–b", MatchMode(False, True))[0] == _compare_normalize_with_spans("a-b", MatchMode(False, True))[0]


def test_escape_for_lo_regex_quotes_and_dashes():
    assert escape_for_lo_regex("it's", fold=True) == escape_for_lo_regex("it’s", fold=True)
    assert SINGLE_QUOTE_CLASS in escape_for_lo_regex("it's", fold=True)
    assert DASH_CLASS in escape_for_lo_regex("a-b", fold=True)
    assert escape_for_lo_regex("\u2013", fold=False) == "\u2013"


def test_paragraph_matches_part_tail_and_middle():
    from plugin.writer.search import MatchMode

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
    from plugin.writer.search import MatchMode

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


class _Table:
    def __init__(self, name, cells):
        self.name = name
        self.cells = cells
        for cell in cells.values():
            cell.table = self

    def getName(self):
        return self.name

    def getCellNames(self):
        return list(self.cells)

    def getCellByName(self, name):
        return self.cells[name]


class _Nested:
    def getName(self):
        return "Inner"

    def supportsService(self, name):
        return name == "com.sun.star.text.TextTable"


class _HostCell(_Cell):
    """A cell whose enumeration contains a nested table."""

    def createEnumeration(self):
        return FakeUnoEnum([_Nested(), _Cell(self.text)])


def _names(ranges, content):
    from plugin.writer.apply_document_content import writer_tables_emptied_by_matches

    return [name for _table, name in writer_tables_emptied_by_matches(ranges, content)]


def test_empty_replacement_of_the_only_text_marks_the_table():
    table = _Table("Fee", {"A1": _Cell("Custas"), "B1": _Cell("")})
    assert _names([_Match(table.cells["A1"])], "") == ["Fee"]


@pytest.mark.parametrize(
    "value, value_2",
    [
        pytest.param("Honorarios", "", id="test_clearing_one_cell_while_another_has_text_keeps_the_table"),
        pytest.param("", "novo valor", id="test_non_empty_replacement_does_not_delete"),
    ],
)
def test_clearing_one_cell_while_another_has_text_keeps_the_table(value, value_2):
    table = _Table("Fee", {"A1": _Cell("Custas"), "B1": _Cell(value)})
    assert _names([_Match(table.cells["A1"])], value_2) == []


def test_substring_clear_keeps_the_table():
    table = _Table("Fee", {"A1": _Cell("Custas processuais"), "B1": _Cell("")})
    assert _names([_Match(table.cells["A1"], text="Custas")], "") == []

def test_matches_that_together_cover_every_cell_mark_the_table():
    table = _Table("Fee", {"A1": _Cell("Custas"), "B1": _Cell("Honorarios")})
    ranges = [_Match(table.cells["A1"]), _Match(table.cells["B1"])]
    assert _names(ranges, "") == ["Fee"]


def test_a_table_that_hosts_a_nested_table_is_not_auto_deleted():
    host = _HostCell("Caption")
    _Table("Outer", {"A1": host, "B1": _Cell("")})
    assert _names([_Match(host)], "") == []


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
    from plugin.writer.search import MatchMode, iter_literal_ranges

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
    assert searched == ["Line1\nLine2", "Line1"]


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


def test_search_tool_builds_tracked_deletions_once():

    hit1 = MagicMock(getString=lambda: "hit1")
    hit2 = MagicMock(getString=lambda: "hit2")
    doc = MagicMock()
    doc.findFirst.return_value = hit1
    doc.findNext.side_effect = [hit2, None]

    with patch("plugin.writer.search.TrackedDeletions") as td_cls, \
         patch("plugin.writer.search.get_string_without_tracked_deletions", side_effect=["ctx1", "ctx2"]), \
         patch("plugin.writer.search.LocationLabeler") as labeler_cls, \
         patch("plugin.writer.search.iter_shape_hits", return_value=iter(())), \
         patch("plugin.writer.search.iter_comment_hits", return_value=iter(())):
        td_cls.return_value.overlaps.return_value = False
        labeler_cls.return_value.describe.return_value = "body"
        res = _run_search(MagicMock(doc=doc), pattern="hit")

    assert [m["context"] for m in res["matches"]] == ["ctx1", "ctx2"]
    td_cls.assert_called_once_with(doc)


def test_multiline_miss_builds_tracked_deletions_once():
    from plugin.writer.search import find_literal_ranges

    doc = MagicMock()
    doc.findFirst.return_value = None

    with patch("plugin.writer.search.TrackedDeletions") as td_cls:
        hits, _mode = find_literal_ranges(doc, "a\nb")

    assert hits == []
    td_cls.assert_called_once_with(doc)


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


def test_unrecorded_replace_refusals_per_range():
    from plugin.writer.search import unrecorded_replace_refusals

    doc = MagicMock()
    d = MagicMock(name="deleted")
    i = MagicMock(name="inserted")
    plain = MagicMock(name="plain")

    class _FakeDeletions:
        def overlaps(self, rng):
            return rng is d

    with patch(
        "plugin.writer.search.redline_authors_per_range",
        return_value=[{"Alice"}, {"WriterAgent"}],
    ) as scan:
        assert unrecorded_replace_refusals(doc, _FakeDeletions(), []) == []
        scan.assert_not_called()
        assert unrecorded_replace_refusals(doc, _FakeDeletions(), [d, i, plain]) == [
            "MATCH_CROSSES_DELETION",
            "MATCH_IN_PENDING_INSERTION",
            None,
        ]
    scan.assert_called_once_with(doc, [i, plain], "Insert")


def test_format_change_check_skips_redlines_when_ranges_empty():
    from plugin.writer.search import format_change_check

    class _NoRedlineReadDoc:
        def getRedlines(self):
            raise AssertionError("getRedlines must not be read when ranges is empty")

    kept, refusal, own = format_change_check(_NoRedlineReadDoc(), [])
    assert kept == []
    assert refusal is None
    assert own is False


def test_format_change_check_all_matches_one_scan():
    from plugin.writer.search import format_change_check

    doc = MagicMock()
    r_own = MagicMock(name="own")
    r_foreign = MagicMock(name="foreign")
    r_plain = MagicMock(name="plain")

    with patch(
        "plugin.writer.search.redline_authors_per_range",
        return_value=[{"WriterAgent"}, {"Bob"}, set()],
    ) as scan:
        kept, refusal, own = format_change_check(
            doc, [r_own, r_foreign, r_plain], skip_crossing=True
        )

    assert kept == [r_own, r_plain]
    assert refusal is None
    assert own is True
    scan.assert_called_once_with(doc, [r_own, r_foreign, r_plain], "Format")


def test_replace_refusal_routes_by_recorded():
    from plugin.writer.search import (
        SELECTION_CROSSES_DELETION_MESSAGE,
        UNRECORDED_REFUSAL_MESSAGES,
        _SELECTION_UNRECORDED_REFUSAL_MESSAGES,
        replace_refusal,
    )

    assert set(_SELECTION_UNRECORDED_REFUSAL_MESSAGES) == set(UNRECORDED_REFUSAL_MESSAGES)

    doc = MagicMock()
    found = MagicMock()

    with (
        patch("plugin.writer.search.TrackedDeletions") as td_cls,
        patch("plugin.writer.search.unrecorded_replace_refusals", return_value=["MATCH_IN_PENDING_INSERTION"]),
        patch("plugin.writer.search.format_change_check") as fmt_check,
    ):
        refused, own = replace_refusal(doc, found, recorded=False)
    assert refused["code"] == "MATCH_IN_PENDING_INSERTION"
    assert refused["message"].startswith("The matched text")
    assert own is False
    fmt_check.assert_not_called()
    td_cls.assert_called_once_with(doc)

    # When unrecorded Delete/Insert checks pass, format_change_check still guards Format redlines.
    with (
        patch("plugin.writer.search.TrackedDeletions"),
        patch("plugin.writer.search.unrecorded_replace_refusals", return_value=[None]),
        patch(
            "plugin.writer.search.format_change_check",
            return_value=([], {"status": "error", "code": "MATCH_CROSSES_FORMAT_CHANGE"}, False),
        ) as fmt_check,
    ):
        refused, own = replace_refusal(doc, found, recorded=False)
    assert refused["code"] == "MATCH_CROSSES_FORMAT_CHANGE"
    assert own is False
    fmt_check.assert_called_once_with(doc, [found])

    with (
        patch("plugin.writer.search.TrackedDeletions"),
        patch("plugin.writer.search.unrecorded_replace_refusals", return_value=["MATCH_IN_PENDING_INSERTION"]),
    ):
        refused, own = replace_refusal(doc, found, recorded=False, selection=True)
    assert refused["code"] == "MATCH_IN_PENDING_INSERTION"
    assert refused["message"].startswith("The selected text")
    assert own is False

    with (
        patch("plugin.writer.search.TrackedDeletions"),
        patch("plugin.writer.search.unrecorded_replace_refusals", return_value=["MATCH_CROSSES_DELETION"]),
    ):
        refused, own = replace_refusal(doc, found, recorded=False, selection=True)
    assert refused["code"] == "MATCH_CROSSES_DELETION"
    assert refused["message"].startswith(SELECTION_CROSSES_DELETION_MESSAGE)
    assert own is False

    with (
        patch("plugin.writer.search.TrackedDeletions") as td_cls,
        patch(
            "plugin.writer.search.format_change_check",
            return_value=([], {"status": "error", "code": "MATCH_CROSSES_FORMAT_CHANGE"}, False),
        ) as fmt_check,
    ):
        refused, own = replace_refusal(doc, found, recorded=True)
    assert refused["code"] == "MATCH_CROSSES_FORMAT_CHANGE"
    assert own is False
    td_cls.assert_not_called()
    fmt_check.assert_called_once_with(doc, [found])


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


def test_prepare_old_content_strips_export_list_labels():
    from plugin.writer.search import prepare_old_content

    exported = (
        '<ol><li><p class="P1" style="margin-left:0cm;">'
        '<span class="Numbering_20_Symbols" style="display:block;float:left;min-width:0.7cm;">1.</span>'
        'Item one<span class="odfLiEnd"/>\xa0</p></li></ol>'
    )
    assert prepare_old_content(exported) == "Item one"


def test_replace_text_in_shape_normalizes_echoed_nbsp():
    from plugin.writer.search import replace_text_in_shape

    shape = MagicMock()
    xtext = MagicMock()
    cursor = MagicMock()
    shape.getText.return_value = xtext
    xtext.getString.return_value = "Hello old world"
    xtext.createTextCursorByRange.return_value = cursor

    assert replace_text_in_shape(shape, "old", "new \xa0value and\xa0nbsp") is True
    cursor.setString.assert_called_once_with("new  value and\xa0nbsp")


def test_normalize_and_prepare_keep_edge_spaces_and_strip_soft_hyphens():
    assert normalize_search_string_for_find(" of ") == " of "
    assert normalize_search_string_for_find("  \u202f: 10\u202f  ") == " : 10 "
    assert normalize_search_string_for_find("\n of \n") == " of "
    assert normalize_search_string_for_find("   \t\u00a0  ") == ""
    assert normalize_search_string_for_find("co\xadoperate KEY") == "cooperate KEY"
    assert normalize_search_string_for_find("\xad") == ""
    assert normalize_search_string_for_find("cafe\u0301 and") == "caf\xe9 and"
    assert prepare_old_content(" of ") == " of "
    assert prepare_old_content("KEY trail ") == "KEY trail "


def test_prepare_old_content_strips_export_annotation_spans():
    html = (
        '<p data-lo-style="Standard">The Buyer shall'
        '<span title="annotation" class="annotation_style_by_filter">'
        '<br/>[ANNOTATION:<br/><span title="dc:creator">BY \'Ana\'</span>'
        '<br/><span>NOTE: \'Check amount.\'</span>]</span>'
        ' pay the Price.</p>'
    )
    assert prepare_old_content(html) == "The Buyer shall pay the Price."


def test_prepare_old_content_annotation_only_keeps_newlines_and_edges():
    assert prepare_old_content('A\n<span title="annotation">note</span>B') == "A\nB"
    assert plain_old_content_for_diff('A\n<span title="annotation">note</span>B') == "A\nB"
    assert prepare_old_content('The Buyer shall <span title="annotation">x</span>') == "The Buyer shall "


def test_edge_space_needle_matches_bounded_word_not_substring():
    doc = _SampleFakeDoc("The office of the clerk KEY.")
    res = _sample_apply_replace(doc, " of ", " for ")
    assert res["status"] == "ok"
    assert res["replaced_count"] == 1
    assert doc.text == "The office for the clerk KEY."


def test_edge_space_needle_all_matches_skips_embedded_substring():
    doc = _SampleFakeDoc("So is this: it is so.")
    res = _sample_apply_replace(doc, " is ", " was ", all_matches=True)
    assert res["status"] == "ok"
    assert res["replaced_count"] == 2
    assert doc.text == "So was this: it was so."


def test_exotic_edge_space_not_doubled():
    doc = _SampleFakeDoc("prix\u202f: 10\u202f\u20ac KEY")
    res = _sample_apply_replace(doc, "\u202f: 10\u202f", "\u202f: 12\u202f")
    assert res["status"] == "ok"
    assert doc.text == "prix\u202f: 12\u202f\u20ac KEY"


def test_entity_escaped_needle_matches_literal_characters():
    doc = _SampleFakeDoc("Fees for R&D and <u> tag.")
    res1 = _sample_apply_replace(doc, "R&amp;D", "R&amp;D work")
    assert res1["status"] == "ok"
    assert doc.text == "Fees for R&D work and <u> tag."

    res2 = _sample_apply_replace(doc, "and &lt;u&gt; tag", "and &lt;u&gt; mark")
    assert res2["status"] == "ok"
    assert doc.text == "Fees for R&D work and <u> mark."


def test_nfd_and_nfc_needles_match_across_forms():
    doc = _SampleFakeDoc("caf\xe9 and re\u0301sume\u0301 here.")
    res1 = _sample_apply_replace(doc, "cafe\u0301 and", "tea and")
    assert res1["status"] == "ok"
    assert doc.text == "tea and re\u0301sume\u0301 here."

    res2 = _sample_apply_replace(doc, "r\xe9sum\xe9 here", "CV here")
    assert res2["status"] == "ok"
    assert doc.text == "tea and CV here."


def test_paragraph_matches_part_collapses_space_runs_tabs_and_soft_hyphens():
    from plugin.writer.search import MatchMode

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


def test_project_lenient_replacement_preserves_untouched_document_characters():
    from plugin.writer.search import project_lenient_replacement

    # Curly quotes and en dash preserved around changed word
    assert (
        project_lenient_replacement(
            "\u201cSupplier\u201d means Acme\u2019s parent, 2020\u20132021.",
            '"Supplier" means Acme\'s parent, 2020-2021.',
            '"Supplier" means Beta\'s parent, 2020-2021.',
        )
        == "\u201cSupplier\u201d means Beta\u2019s parent, 2020\u20132021."
    )
    # Identity on folded match leaves document text untouched
    assert (
        project_lenient_replacement(
            "\u201cSupplier\u201d means Acme\u2019s parent, 2020\u20132021.",
            '"Supplier" means Acme\'s parent, 2020-2021.',
            '"Supplier" means Acme\'s parent, 2020-2021.',
        )
        == "\u201cSupplier\u201d means Acme\u2019s parent, 2020\u20132021."
    )
    # Quotes around replaced word preserved
    assert project_lenient_replacement("\u201cSupplier\u201d", '"Supplier"', '"Vendor"') == "\u201cVendor\u201d"
    # NBSP, narrow NBSP, tabs, double spaces, case, soft hyphens preserved
    assert (
        project_lenient_replacement(
            "Pay 10\xa0km or 5\u202f% of it.",
            "Pay 10 km or 5 % of it.",
            "Pay 10 km or 6 % of it.",
        )
        == "Pay 10\xa0km or 6\u202f% of it."
    )
    assert project_lenient_replacement("Name:\tJohn Smith", "Name: John Smith", "Name: Jane Smith") == "Name:\tJane Smith"
    assert (
        project_lenient_replacement(
            "Rate:  5 percent  per year",
            "Rate: 5 percent per year",
            "Rate: 6 percent per year",
        )
        == "Rate:  6 percent  per year"
    )
    assert (
        project_lenient_replacement(
            "The SUPPLIER shall pay the Buyer.",
            "The Supplier shall pay the Buyer.",
            "The Supplier shall pay the Seller.",
        )
        == "The SUPPLIER shall pay the Seller."
    )
    # Replacing a case-folded word does not leak uppercase letters into the new word
    assert (
        project_lenient_replacement(
            "The SUPPLIER shall pay.",
            "The Supplier shall pay.",
            "The Vendor shall pay.",
        )
        == "The Vendor shall pay."
    )
    assert (
        project_lenient_replacement(
            "The con\xadtract and the docu\xadment are binding.",
            "The contract and the document are binding.",
            "The contract and the document are final.",
        )
        == "The con\xadtract and the docu\xadment are final."
    )
    # Explicit quote/space change in old_text -> new_text IS applied
    assert project_lenient_replacement("\u201cSupplier\u201d", "\u201cSupplier\u201d", '"Supplier"') == '"Supplier"'
    assert project_lenient_replacement("The \u201cSupplier\u201d  paid", 'The "Supplier"  paid', 'The "Supplier" paid') == "The \u201cSupplier\u201d paid"


def test_pick_end_after_start_overlap_and_identical_cases():
    from plugin.writer.search import pick_end_after_start

    def _run_case(start_span, cand_spans):
        shared_text = MagicMock()
        positions = {}

        def _pt(pos):
            p = MagicMock()
            p.getText.return_value = shared_text
            positions[p] = pos
            return p

        def _rng(a, b):
            r = MagicMock()
            r.getText.return_value = shared_text
            r.getStart.return_value = _pt(a)
            r.getEnd.return_value = _pt(b)
            return r

        def _cmp(p1, p2):
            a, b = positions[p1], positions[p2]
            return 1 if a < b else (-1 if a > b else 0)

        shared_text.compareRegionStarts.side_effect = _cmp
        created = MagicMock()
        shared_text.createTextCursorByRange.return_value = created
        start_rng = _rng(*start_span)
        cands = [_rng(a, b) for a, b in cand_spans]
        cursor, err = pick_end_after_start(start_rng, cands)
        end_pos = positions[created.gotoRange.call_args[0][0]] if cursor is not None else None
        return cursor is not None, err, end_pos

    # Partially overlapping end anchor extending past start wins over later occurrence
    ok, err, end_pos = _run_case((0, 26), [(19, 37), (100, 118)])
    assert ok is True and err is None and end_pos == 37

    # End anchor ending at start's end (suffix of start) wins over later occurrence
    ok, err, end_pos = _run_case((0, 17), [(7, 17), (50, 60)])
    assert ok is True and err is None and end_pos == 17

    # Exact identical span advances to next occurrence
    ok, err, end_pos = _run_case((0, 4), [(0, 4), (30, 34)])
    assert ok is True and err is None and end_pos == 34

    # End anchor ending strictly inside start refuses with 'overlap' instead of jumping ahead
    ok, err, end_pos = _run_case((0, 26), [(4, 12), (80, 88)])
    assert ok is False and err == "overlap" and end_pos is None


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


@pytest.mark.parametrize(
    ("doc_text", "old_text", "new_text", "expected"),
    [
        # Deletions: take one separating space, never glue surrounding words together
        (" paragrafo ", " paragrafo ", "", " "),
        (" paragrafo", " paragrafo", "", ""),
        ("paragrafo ", "paragrafo ", "", ""),
        (" x ", " x ", " ", " "),
        ("\u202fparagrafo\u202f", " paragrafo ", "", "\u202f"),
        # Replacements: edge spaces on old_text alone act as match context
        (" paragrafo inteiro", " paragrafo inteiro", " inteiro", " inteiro"),
        ("Primeiro ", "Primeiro ", "Um", "Um "),
        (" is ", " is ", "was", " was "),
        (" is ", " is ", " was ", " was "),
        ("\u202f: 10\u202f", " : 10 ", ": 12", "\u202f: 12\u202f"),
        ("foo", "foo", " bar", " bar"),
        # Symbol replaced with space stays a replacement
        ("_", "_", " ", " "),
        ("x", "x", "", ""),
    ],
)
def test_project_lenient_replacement_edge_space_context(doc_text, old_text, new_text, expected):
    from plugin.writer.search import project_lenient_replacement

    assert project_lenient_replacement(doc_text, old_text, new_text) == expected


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
