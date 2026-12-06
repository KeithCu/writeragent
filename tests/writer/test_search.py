# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Search tool, page map, and apply-content samples. No LibreOffice."""
from unittest.mock import MagicMock, patch
import pytest

from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
from plugin.tests.testing_utils import DisposedException
from plugin.writer import review_authors
from plugin.writer.replace_refusals import FormatChangeGuard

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
         patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.apply_document_content.edit_review_wait_seconds", return_value=0), \
         patch("plugin.writer.surgical_replace.replace_preserving_format", side_effect=fake_replace_preserving), \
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


def test_covered_deletion_hits_are_skipped_in_search_helpers_and_tool():
    from plugin.writer.search_find import (
        _iter_descriptor_hits,
        find_text_ranges,
    )

    covered_hit = MagicMock(getString=lambda: "gone")
    live_hit = MagicMock(getString=lambda: "live")
    live_hit.getText.return_value.createTextCursor.return_value.getString.return_value = ""

    doc = MagicMock()
    doc.findFirst.return_value = covered_hit
    doc.findNext.side_effect = [covered_hit, live_hit, None]

    td_cls = MagicMock()
    with patch("plugin.writer.search.TrackedDeletions", td_cls), \
         patch("plugin.writer.search_find.TrackedDeletions", td_cls), \
         patch("plugin.writer.search_find.uno_same", return_value=True), \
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
        with patch("plugin.writer.search_find.read_visible_body", return_value=("live", [0, 4], [])):
            ranges = find_text_ranges(doc, "x")
        assert len(ranges) == 1
        assert ranges[0]["text"] == "live"

        doc.findFirst.return_value = covered_hit
        doc.findNext.side_effect = [live_hit, None]
        ctx = MagicMock(doc=doc)
        res = _run_search(ctx, pattern="x")
        assert res["count"] == 1
        assert res["matches"][0]["text"] == "live"


def test_format_change_guard_refuses_foreign_and_tracks_own():
    """The guard raises MATCH_CROSSES_FORMAT_CHANGE for another author's Format redline and flags the agent's own."""
    doc = MagicMock()
    ranges = [MagicMock()]
    guard = FormatChangeGuard(doc)
    with patch("plugin.writer.replace_refusals.redline_authors_per_range", return_value=[set()]):
        guard(ranges)
    assert guard.own is False

    with patch("plugin.writer.replace_refusals.redline_authors_per_range", return_value=[{review_authors.INSERT_AUTHOR}]):
        guard(ranges)
    assert guard.own is True

    with patch("plugin.writer.replace_refusals.redline_authors_per_range", return_value=[{"Bob"}]):
        with pytest.raises(ToolExecutionError) as exc:
            guard(ranges)
    assert exc.value.code == "MATCH_CROSSES_FORMAT_CHANGE"
