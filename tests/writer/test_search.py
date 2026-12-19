# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Search tool, page map, and the read/edit case-matching ladder. No LibreOffice."""
from unittest.mock import MagicMock, patch
import pytest

from plugin.framework.errors import DocumentDisposedError
from plugin.tests.testing_utils import DisposedException
from tests.writer.search_fakes import SampleFakeDoc, sample_apply_replace

# ---- D6: regex / case in the edit path --------------------------------------


# ---- 3) invalid regex is an error, not a clean miss ---------------------------

def _run_search(ctx, **kwargs):
    from plugin.writer.search import SearchInDocument
    from plugin.writer.search_options import DEFAULT_SEARCH_RESULTS

    defaults = {"max_results": DEFAULT_SEARCH_RESULTS, "regex": False, "return_offsets": False}
    defaults.update(kwargs)
    return SearchInDocument().execute(ctx, **defaults)


def test_literal_zero_hits_stays_ok():
    ctx = MagicMock()
    doc = MagicMock()
    doc.createSearchDescriptor.return_value = MagicMock()
    doc.findFirst.return_value = None
    doc.getDrawPage.return_value = []
    doc.getTextFields.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    ctx.doc = doc
    res = _run_search(ctx, pattern="([a-", regex=False)  # literal search for weird chars is legitimate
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

    doc = SampleFakeDoc(" ".join(f"hit_{i}" for i in range(25)))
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
    assert res["matches"][0]["edit_args"] == {"old_content": "hit", "occurrence": 0, "case_sensitive": True}
    assert res["matches"][19]["edit_args"] == {"old_content": "hit", "occurrence": 19, "case_sensitive": True}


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


def test_return_offsets_does_not_report_failure_as_zero_hits():

    doc = MagicMock()
    doc.createSearchDescriptor.side_effect = DocumentDisposedError("closed", object_type="Document")
    ctx = MagicMock(doc=doc)
    with pytest.raises(DocumentDisposedError):
        _run_search(ctx, pattern="hello", return_offsets=True)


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


def test_read_search_forgiving_edit_search_exact_first():
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.selection import SetSelection
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc = SampleFakeDoc("Apple pie and apple tart")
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
    doc_replace = SampleFakeDoc("Apple pie and apple tart")
    res_replace = sample_apply_replace(doc_replace, "apple", "cherry", all_matches=True)
    assert res_replace["status"] == "ok"
    assert res_replace["replaced_count"] == 1
    assert res_replace["matched_case_sensitive"] is True
    assert doc_replace.text == "Apple pie and cherry tart"


def test_search_edit_args_case_variants_cached_and_dry_run_match():
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer import search as search_mod
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc = SampleFakeDoc("Apple pie, apple tart, Apple cake, apple crisp")
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")

    with patch.object(search_mod, "find_replaceable_ranges", wraps=search_mod.find_replaceable_ranges) as spy:
        res = _run_search(ctx, pattern="apple")
    assert res["status"] == "ok"
    # Only two distinct literal matched strings ("Apple" and "apple"), not four calls.
    assert spy.call_count == 2
    assert [m["edit_args"] for m in res["matches"]] == [
        {"old_content": "Apple", "occurrence": 0, "case_sensitive": True},
        {"old_content": "apple", "occurrence": 0, "case_sensitive": True},
        {"old_content": "Apple", "occurrence": 1, "case_sensitive": True},
        {"old_content": "apple", "occurrence": 1, "case_sensitive": True},
    ]
    assert all("edit_via" not in m for m in res["matches"])

    tool = ApplyDocumentContent()
    for match in res["matches"]:
        dry = tool.execute(ctx, content="pear", target="search", dry_run=True, **match["edit_args"])
        assert dry["status"] == "ok", dry
        assert dry["selected_occurrence"] == match["edit_args"]["occurrence"]
        assert dry["selected_match"]["text"] == match["text"]


def test_search_edit_args_null_for_regex_shapes_comments_and_unchanged_offsets():
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer import search as search_mod

    doc = SampleFakeDoc("Apple pie and apple tart")
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")

    with patch.object(search_mod, "find_replaceable_ranges", wraps=search_mod.find_replaceable_ranges) as spy:
        regex_res = _run_search(ctx, pattern=r"appl\w+", regex=True)
    assert regex_res["status"] == "ok"
    assert regex_res["count"] == 2
    assert all(m["edit_args"] is None for m in regex_res["matches"])
    assert all("edit_via" not in m for m in regex_res["matches"])
    spy.assert_not_called()

    # Shape and comment hits get edit_args=None with edit_via.
    mock_doc = MagicMock()
    mock_doc.findFirst.return_value = None
    shape = MagicMock()
    shape.getString.return_value = "needle in shape"
    shape.getPropertyValue.return_value = 0
    shape.supportsService.return_value = False
    shape.Name = "Box 1"
    draw_page = MagicMock()
    draw_page.getCount.return_value = 1
    draw_page.getByIndex.return_value = shape
    mock_doc.getDrawPage.return_value = draw_page

    field = MagicMock()
    field.supportsService.return_value = True
    field.Content = "needle in comment"
    field.Author = "Ana"
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = field
    mock_doc.getTextFields.return_value.createEnumeration.return_value = enum

    sc_res = _run_search(MagicMock(doc=mock_doc), pattern="needle")
    assert [(m["location"], m["edit_args"], m["edit_via"]) for m in sc_res["matches"]] == [
        ("shape 'Box 1'", None, "shape"),
        ("comment by 'Ana'", None, "comment"),
    ]

    # return_offsets=True leaves the response shape unchanged (no edit_args).
    with patch("plugin.writer.search.find_text_ranges", return_value=[{"start": 0, "end": 5, "text": "Apple"}]):
        off_res = _run_search(ctx, pattern="Apple", return_offsets=True)
    assert off_res == {
        "status": "ok",
        "ranges": [{"start": 0, "end": 5, "text": "Apple"}],
        "matched_case_sensitive": False,
    }


def test_search_edit_args_walk_failure_falls_back_and_disposal_propagates(caplog):
    import logging
    from plugin.tests.testing_utils import TestingFactory

    doc = SampleFakeDoc("Apple pie and Apple cake")
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")

    with caplog.at_level(logging.ERROR, logger="writeragent.writer"), \
         patch("plugin.writer.search.find_replaceable_ranges", side_effect=RuntimeError("stale redline")):
        res = _run_search(ctx, pattern="Apple")
    assert res["status"] == "ok"
    assert res["count"] == 2
    assert [m["text"] for m in res["matches"]] == ["Apple", "Apple"]
    assert all(m["edit_args"] is None and "edit_via" in m for m in res["matches"])
    assert any(r.levelno >= logging.ERROR and r.exc_info for r in caplog.records)

    with patch("plugin.writer.search.find_replaceable_ranges", side_effect=DisposedException("gone")):
        with pytest.raises(DocumentDisposedError):
            _run_search(ctx, pattern="Apple")
