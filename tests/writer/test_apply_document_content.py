# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""ApplyDocumentContent tool coverage (plugin/writer/apply_document_content.py). No LibreOffice."""
from contextlib import ExitStack
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
from plugin.writer import html_insert, html_replace, write_report
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.search_normalize import MatchMode
from plugin.writer.shape_text_search import replace_text_in_shape
from plugin.tests.testing_utils import DisposedException
from tests.writer.search_fakes import SampleFakeDoc, sample_apply_replace


@pytest.fixture(autouse=True)
def _matches_outside_protected_cells():
    """Mock matches read as unprotected; the protection refusals have their own UNO tests."""
    with patch("plugin.writer.apply_document_content.edit_lock", return_value=None):
        yield

def _edit_ctx():
    ctx = MagicMock()
    ctx.doc.getUndoManager.return_value.isLocked.return_value = False
    ctx.doc.getPropertyValue.return_value = False
    # dry_run sweeps shapes/comments; bare MagicMock enumerations never terminate.
    # Outline-hyperlink preview also walks portions; that stop is `enum_has_more`
    # (UNO True only), not this stub.
    ctx.doc.getDrawPage.return_value = []
    ctx.doc.getTextFields.return_value.createEnumeration.return_value.hasMoreElements.return_value = False
    ctx.doc.getRedlines.return_value.getCount.return_value = 0
    return ctx


def _icu_rejects(ctx):
    ctx.ctx.ServiceManager.createInstanceWithContext.return_value.searchForward.return_value.subRegExpressions = 0
    return ctx

# ---- D1: dry_run ------------------------------------------------------------


def test_dry_run_requires_search_target():
    res = ApplyDocumentContent().execute(_edit_ctx(), content=["x"], target="end", dry_run=True)
    assert res["status"] == "error" and "search" in res["message"]


@pytest.mark.timeout(5)
def test_dry_run_marshals_to_main_thread(monkeypatch):
    import threading

    r1 = MagicMock()
    r1.getString.return_value = "clause 3.2 text"
    ctx = _edit_ctx()

    fake_bg = MagicMock()
    fake_bg.name = "worker-thread"
    monkeypatch.setattr(threading, "current_thread", lambda: fake_bg)
    monkeypatch.setattr(threading, "main_thread", lambda: MagicMock())

    posts = []

    def fake_execute(fn, *args, **kwargs):
        posts.append(fn)
        # Mock executing the lambda and returning a tuple with result
        return fn()

    with patch("plugin.framework.queue_executor.main.call", fake_execute), \
         patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1], MatchMode(True, False))), \
         patch("plugin.writer.match_location.describe_match_location", return_value="body"), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyDocumentContent().execute(ctx, content=["x"], target="search", old_content="clause 3.2", dry_run=True)

    assert res["status"] == "ok" and res["dry_run"] is True and res["count"] == 1
    assert len(posts) == 1


def test_dry_run_invalid_regex():
    ctx = _icu_rejects(_edit_ctx())
    ctx.services.get.return_value = MagicMock()
    with patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyDocumentContent().execute(
            ctx, content=["x"], target="search", old_content="([a-", dry_run=True, regex=True)
    assert res["status"] == "error" and res["code"] == "INVALID_REGEX"


def test_dry_run_icu_only_regex_warns_on_shape_skip():
    ctx = _edit_ctx()
    ctx.ctx.ServiceManager.createInstanceWithContext.return_value.searchForward.return_value.subRegExpressions = 1
    ctx.services.get.return_value = MagicMock()
    with patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.search_find.find_ranges_regex_case", return_value=[]):
        res = ApplyDocumentContent().execute(
            ctx, content=["x"], target="search", old_content=r"\p{Lu}\w+", dry_run=True, regex=True)
    assert res["status"] == "ok"
    assert res.get("warning") == "shape/comment text not searched: pattern uses ICU-only syntax"


# ---- 5) position='before'/'after' contract ------------------------------------

def test_position_param_validation():
    tool = ApplyDocumentContent()
    ctx = MagicMock()
    ctx.doc.getUndoManager.return_value.isLocked.return_value = False
    ok, err = tool.validate({"content": ["<p>x</p>"], "target": "search", "old_content": "y", "position": "sideways"})
    assert not ok and err is not None and "position" in err
    res = tool.execute(ctx, content=["<p>x</p>"], target="search", old_content="y",
                       position="after", all_matches=True)
    assert res["status"] == "error" and "all_matches" in res["message"]
    # Silently ignoring position on an insert target would teach a parameter that "works" by
    # accident — it must be rejected.
    res = tool.execute(ctx, content=["<p>x</p>"], target="end", position="after")
    assert res["status"] == "error" and "target='search'" in res["message"]


def _next_to_match_found(*, at_paragraph_edge: bool, leftover: str = ""):
    """A match whose cursors all share one mock: not in a table cell, edges configurable."""
    found = MagicMock()
    cursor = found.getText.return_value.createTextCursorByRange.return_value
    cursor.getPropertyValue.return_value = None
    cursor.isStartOfParagraph.return_value = at_paragraph_edge
    cursor.isEndOfParagraph.return_value = at_paragraph_edge
    if leftover:
        cursor.getString.return_value = leftover
    else:
        cursor.getString.side_effect = ["", "\n", "\n", "\n"]
    return found, cursor


def test_position_after_block_opens_a_paragraph_after_the_matched_one():
    """#59: a block imported at the match end split "... EM DOBRO" mid-paragraph and glued the
    first block onto it. It must go into a fresh paragraph after the matched one, and the empty
    paragraph the import leaves behind must be removed."""

    found, cursor = _next_to_match_found(at_paragraph_edge=False)
    ctx = _edit_ctx()
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch.object(html_insert, "insert_inline_at_cursor") as inline, \
         patch.object(html_insert, "insert_html_at_cursor") as ins:
        res = ApplyDocumentContent().execute(
            ctx, content=["<p>NOVO A</p><p>NOVO B</p>"], target="search", old_content="EM", position="after")

    assert res["status"] == "ok" and res["snapped_to_paragraph"] is True
    assert "paragraph that contains the match" in res["message"]
    cursor.gotoEndOfParagraph.assert_any_call(False)
    found.getText.return_value.insertControlCharacter.assert_called_once_with(cursor, 0, False)
    ins.assert_called_once()
    inline.assert_not_called()
    # Leftover empty paragraph: select the break before it and delete it.
    cursor.goLeft.assert_called_once_with(1, True)
    cursor.setString.assert_called_once_with("")


def test_position_after_block_keeps_a_non_empty_paragraph_after_import():

    found, cursor = _next_to_match_found(at_paragraph_edge=True, leftover="texto do usuario")
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch.object(html_insert, "insert_html_at_cursor", return_value=write_report.WriteReport(tables_added=0)), \
         patch.object(html_insert, "insert_html_after_paragraph", return_value=write_report.WriteReport(tables_added=0)):
        res = ApplyDocumentContent().execute(
            _edit_ctx(), content=["<p>novo</p>"], target="search", old_content="fim.", position="after")
    assert res["status"] == "ok" and "snapped_to_paragraph" not in res
    cursor.setString.assert_not_called()


def test_position_before_block_goes_to_paragraph_start_without_a_break():

    found, cursor = _next_to_match_found(at_paragraph_edge=False)
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch.object(html_insert, "insert_html_at_cursor") as ins:
        res = ApplyDocumentContent().execute(
            _edit_ctx(), content=["<h2>Nova</h2>"], target="search", old_content="meio", position="before")
    assert res["status"] == "ok" and res["snapped_to_paragraph"] is True
    cursor.gotoStartOfParagraph.assert_called_once_with(False)
    found.getText.return_value.insertControlCharacter.assert_not_called()
    ins.assert_called_once()


def test_position_before_inline_stays_at_the_exact_match_edge():
    """#59: plain text went through <p> wrapping and split the paragraph around the word."""

    found, cursor = _next_to_match_found(at_paragraph_edge=False)
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch.object(html_insert, "insert_inline_at_cursor") as inline, \
         patch.object(html_insert, "insert_html_at_cursor") as ins:
        res = ApplyDocumentContent().execute(
            _edit_ctx(), content=["bem "], target="search", old_content="inteiro.", position="before")
    assert res["status"] == "ok" and "snapped_to_paragraph" not in res
    inline.assert_called_once()
    ins.assert_not_called()
    cursor.gotoStartOfParagraph.assert_not_called()


def test_position_before_inline_forwards_bookmark_warnings():
    found, _cursor = _next_to_match_found(at_paragraph_edge=False)
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch.object(
             html_insert,
             "insert_inline_at_cursor",
             return_value=write_report.WriteReport(
                 duplicate_bookmarks=["Dup"],
                 unplaced_bookmarks=["Lost"],
             ),
         ):
        res = ApplyDocumentContent().execute(
            _edit_ctx(),
            content=['<a id="Dup"></a>bem '],
            target="search",
            old_content="inteiro.",
            position="before",
        )
    assert res["status"] == "ok"
    codes = {w["code"] for w in res.get("warnings", [])}
    assert {"BOOKMARK_DUPLICATE_IGNORED", "BOOKMARK_RANGE_LOST"} <= codes


@pytest.mark.parametrize("content", ["Novo A\n\nNovo B", "Novo A\\n\\nNovo B"])
def test_position_after_plain_text_with_line_breaks_is_block(content):
    """Plain text with line breaks on the inline path went in as manual line breaks glued onto
    the matched paragraph ("inteiro.Novo A\\n\\nNovo B")."""

    found, _cursor = _next_to_match_found(at_paragraph_edge=True)
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch.object(html_insert, "insert_inline_at_cursor") as inline, \
         patch.object(html_insert, "insert_html_at_cursor") as ins:
        res = ApplyDocumentContent().execute(
            _edit_ctx(), content=[content], target="search", old_content="inteiro.", position="after")
    assert res["status"] == "ok"
    ins.assert_called_once()
    inline.assert_not_called()


def test_apply_document_content_validate_accepts_string_or_array():
    """UNO tests pass one string. The schema was array-only, so validate rejected it.

    execute() still treats a string as one block and joins a list with newlines.
    A dict is not either shape.
    """

    tool = ApplyDocumentContent()
    samples = [
        (
            "<p>Intro</p>"
            '<math xmlns="http://www.w3.org/1998/Math/MathML"><mrow><mi>q</mi></mrow></math>'
            "<p>Outro</p>"
        ),
        "<b>replaced</b>",
        "Line 1\nLine 2\n\nParagraph 2",
        "Line A\r\nLine B\nUNIQUE_CRLF_TEST",
        "zBertTicklez",
        "zNormaGlintez",
        "zGordonStumpz",
        ["<p>A</p>", "<p>B</p>"],
    ]
    for content in samples:
        ok, err = tool.validate({"content": content, "target": "end"})
        assert ok is True and err is None, (content, err)
    ok, err = tool.validate({"content": {"html": "<p>x</p>"}, "target": "end"})
    assert ok is False
    assert err is not None and "Invalid type for content" in err


def test_suggested_call_omitted_when_style_unresolvable():
    ctx = _edit_ctx()
    fam = MagicMock()
    fam.getElementNames.return_value = ["Standard"]
    fam.hasByName.side_effect = lambda n: n == "Standard"
    ctx.doc.getStyleFamilies.return_value.getByName.return_value = fam
    found = MagicMock()
    found.getString.return_value = "old"

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks") as cap_links, \
         patch.object(html_replace, "replace_single_range_with_content", return_value=write_report.WriteReport(style_skips=["STYLE_IGNORED_PARTIAL_MATCH"], style_tokens=["UnknownStyle"])):
        cap_links.return_value.links = []
        cap_links.return_value.preserve_url = None
        res = ApplyDocumentContent().execute(
            ctx, content='<p data-lo-style="UnknownStyle">new</p>', target="search", old_content="old"
        )
    assert res["status"] == "ok"
    assert "warnings" in res
    diag = res["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert "suggested_call" not in diag


def test_suggested_call_omitted_when_text_has_newlines():
    ctx = _edit_ctx()
    fam = MagicMock()
    fam.getElementNames.return_value = ["Heading 2", "Standard"]
    fam.hasByName.side_effect = lambda n: n in ("Heading 2", "Standard")
    ctx.doc.getStyleFamilies.return_value.getByName.return_value = fam
    found = MagicMock()
    found.getString.return_value = "old"
    post_range = MagicMock()

    content = '<p data-lo-style="Heading2">a</p><p data-lo-style="Heading2">b</p>'
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.search_find.find_all_ranges", return_value=[post_range]), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks") as cap_links, \
         patch.object(html_replace, "replace_single_range_with_content", return_value=write_report.WriteReport(style_skips=["STYLE_IGNORED_PARTIAL_MATCH"], style_tokens=["Heading2"])):
        cap_links.return_value.links = []
        cap_links.return_value.preserve_url = None
        res = ApplyDocumentContent().execute(
            ctx, content=content, target="search", old_content="old"
        )
    assert res["status"] == "ok"
    assert "warnings" in res
    diag = res["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert "suggested_call" not in diag


def test_suggested_call_omitted_for_selection_target():

    ctx = _edit_ctx()
    fam = MagicMock()
    fam.getElementNames.return_value = ["Heading 2", "Standard"]
    fam.hasByName.side_effect = lambda n: n in ("Heading 2", "Standard")
    ctx.doc.getStyleFamilies.return_value.getByName.return_value = fam

    with patch("plugin.writer.apply_document_content.request_insert_range", return_value=(None, False)), \
         patch.object(html_insert, "insert_content_at_position", return_value=write_report.WriteReport(style_skips=["STYLE_IGNORED_PARTIAL_MATCH"], style_tokens=["Heading2"])):
        res = ApplyDocumentContent().execute(
            ctx, content='<p data-lo-style="Heading2">new</p>', target="selection"
        )
    assert res["status"] == "ok"
    assert "warnings" in res
    diag = res["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert "suggested_call" not in diag


def test_suggested_call_omitted_when_post_match_count_mismatches():
    ctx = _edit_ctx()
    fam = MagicMock()
    fam.getElementNames.return_value = ["Heading 2", "Standard"]
    fam.hasByName.side_effect = lambda n: n in ("Heading 2", "Standard")
    ctx.doc.getStyleFamilies.return_value.getByName.return_value = fam
    found = MagicMock()
    found.getString.return_value = "old"

    # Post-write search finds 2 matches instead of expected 1
    m1, m2 = MagicMock(), MagicMock()
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.search_find.find_all_ranges", return_value=[m1, m2]), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks") as cap_links, \
         patch.object(html_replace, "replace_single_range_with_content", return_value=write_report.WriteReport(style_skips=["STYLE_IGNORED_PARTIAL_MATCH"], style_tokens=["Heading2"])):
        cap_links.return_value.links = []
        cap_links.return_value.preserve_url = None
        res = ApplyDocumentContent().execute(
            ctx, content='<p data-lo-style="Heading2">new</p>', target="search", old_content="old"
        )
    assert res["status"] == "ok"
    assert "warnings" in res
    diag = res["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert "suggested_call" not in diag


def _make_edit_params(**kwargs: Any):
    from plugin.writer.apply_document_content import EditParams

    defaults: dict[str, Any] = {
        "content": '<p data-lo-style="Heading2">new</p>',
        "plain": "new",
        "use_preserve": False,
        "has_markup": True,
        "has_table": False,
        "target": "search",
        "position": "replace",
        "occurrence": None,
        "all_matches": False,
        "track_reviewable": False,
    }
    defaults.update(kwargs)
    return EditParams(**defaults)


def _mock_doc_with_styles(styles=("Heading 2", "Standard")):
    doc = MagicMock()
    fam = MagicMock()
    fam.getElementNames.return_value = list(styles)
    fam.hasByName.side_effect = lambda n: n in styles
    doc.getStyleFamilies.return_value.getByName.return_value = fam
    return doc


def test_partial_match_style_suggestion_happy_path_all_matches():
    from plugin.writer.apply_document_content import _partial_match_style_suggestion
    from tests.framework.suggested_call_access import assert_valid_suggested_call

    doc = _mock_doc_with_styles()
    params = _make_edit_params(all_matches=True)
    with patch("plugin.writer.search_find.find_all_ranges", return_value=[MagicMock(), MagicMock()]):
        suggestion = _partial_match_style_suggestion(doc, params, "Heading2", 2)

    assert suggestion == {
        "tool": "apply_style",
        "arguments": {
            "target": "search",
            "old_content": "new",
            "style": "Heading 2",
            "case_sensitive": True,
            "all_matches": True,
        },
    }
    assert_valid_suggested_call(suggestion)


def test_partial_match_style_suggestion_gate_selection_target():
    from plugin.writer.apply_document_content import _partial_match_style_suggestion

    doc = _mock_doc_with_styles()
    params = _make_edit_params(target="selection")
    assert _partial_match_style_suggestion(doc, params, "Heading2", 1) is None


@pytest.mark.parametrize("plain", ["a\nb", "a\rb", ""])
def test_partial_match_style_suggestion_gate_newlines_or_empty(plain: str):
    from plugin.writer.apply_document_content import _partial_match_style_suggestion

    doc = _mock_doc_with_styles()
    params = _make_edit_params(plain=plain)
    assert _partial_match_style_suggestion(doc, params, "Heading2", 1) is None


@pytest.mark.parametrize("token", [None, ""])
def test_partial_match_style_suggestion_gate_missing_style_token(token: str | None):
    from plugin.writer.apply_document_content import _partial_match_style_suggestion

    doc = _mock_doc_with_styles()
    params = _make_edit_params()
    assert _partial_match_style_suggestion(doc, params, token, 1) is None


def test_partial_match_style_suggestion_gate_unresolvable_style_fallback():
    from plugin.writer.apply_document_content import _partial_match_style_suggestion

    doc = _mock_doc_with_styles()
    params = _make_edit_params()
    assert _partial_match_style_suggestion(doc, params, "UnresolvedStyle", 1) is None


def test_partial_match_style_suggestion_gate_style_family_unavailable():
    from plugin.writer.apply_document_content import _partial_match_style_suggestion

    doc = MagicMock()
    doc.getStyleFamilies.side_effect = RuntimeError("family lookup failed")
    params = _make_edit_params()
    assert _partial_match_style_suggestion(doc, params, "Heading2", 1) is None


@pytest.mark.parametrize("find_mock", [
    [MagicMock(), MagicMock()],  # too many matches
    [],                          # no matches
    ValueError("search error"),  # search exception
])
def test_partial_match_style_suggestion_gate_match_count_mismatch(find_mock: Any):
    from plugin.writer.apply_document_content import _partial_match_style_suggestion

    doc = _mock_doc_with_styles()
    params = _make_edit_params()
    side_effect = find_mock if isinstance(find_mock, Exception) else None
    return_value = None if side_effect is not None else find_mock

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=(return_value, MatchMode(True, False)) if side_effect is None else None, side_effect=side_effect):
        assert _partial_match_style_suggestion(doc, params, "Heading2", 1) is None


def test_position_after_string_with_backslash_is_not_block():

    found, cursor = _next_to_match_found(at_paragraph_edge=False)
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch.object(html_insert, "insert_inline_at_cursor") as inline, \
         patch.object(html_insert, "insert_html_at_cursor") as ins:
        res = ApplyDocumentContent().execute(
            _edit_ctx(), content="<b>C:\\new</b>", target="search", old_content="inteiro.", position="after"
        )
    assert res["status"] == "ok"
    assert "snapped_to_paragraph" not in res
    inline.assert_called_once()
    ins.assert_not_called()


def test_target_end_entity_decoded_proposed_preview():
    from plugin.writer.edit_review import EditReviewSession

    ctx = _edit_ctx()
    with patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch.object(html_insert, "insert_content_at_position", return_value=write_report.WriteReport()), \
         patch.object(EditReviewSession, "record_mutation", return_value=write_report.WriteReport()) as mock_record:
        res = ApplyDocumentContent().execute(
            ctx, target="end", content="&lt;b&gt;hi&lt;/b&gt;"
        )
    assert res["status"] == "ok"
    mock_record.assert_called_once()
    assert mock_record.call_args[1]["proposed_preview"] == "<b>hi</b>"


def test_shape_replace_leak_is_not_reported_as_replaced():
    ctx = _edit_ctx()
    shape = MagicMock()
    shape.Name = "TestShape"
    undo = MagicMock()
    undo.isLocked.return_value = False
    undo.leaveUndoContext.side_effect = RuntimeError("leave undo failed")
    ctx.doc.getUndoManager.return_value = undo

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(shape, 1)]), \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=MagicMock()), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape", return_value=1):
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="foo", content="bar"
        )
    assert res["status"] == "error"
    assert res["code"] == "UNDO_CONTEXT_LEAK"
    assert "leave undo failed" in res["message"]
    assert "review_bypassed" not in res


def test_content_list_item_must_be_string():
    ctx = _edit_ctx()
    with patch("plugin.writer.html_insert.insert_content_at_position") as mock_insert:
        res = ApplyDocumentContent().execute(ctx, content=[None], target="end")
    assert res["status"] == "error"
    assert "content list items must be strings." in res["message"]
    mock_insert.assert_not_called()


def test_content_none_rejected():
    ctx = _edit_ctx()
    res = ApplyDocumentContent().execute(ctx, content=None, target="end")
    assert res["status"] == "error"
    assert "content must be a string or a list of strings." in res["message"]


@pytest.mark.parametrize("target", ["end", "beginning", "selection"])
@pytest.mark.parametrize("content", ["", "   ", "\n"])
def test_empty_insert_at_end_beginning_selection(target, content):
    ctx = _edit_ctx()
    with patch("plugin.writer.html_insert.insert_content_at_position") as mock_insert:
        res = ApplyDocumentContent().execute(ctx, content=content, target=target)
    assert res["status"] == "error"
    assert "content is empty; nothing was inserted." in res["message"]
    mock_insert.assert_not_called()


def test_empty_full_document_is_not_the_insert_error():
    ctx = _edit_ctx()
    with patch("plugin.writer.html_replace.replace_full_document") as mock_replace:
        mock_replace.return_value = write_report.WriteReport()
        res = ApplyDocumentContent().execute(ctx, content="", target="full_document")
    assert res["status"] == "ok"
    assert "content is empty; nothing was inserted." not in (res.get("message") or "")
    mock_replace.assert_called_once()


def test_apply_document_content_propagates_mid_edit_failure():
    ctx = _edit_ctx()
    session_mock = MagicMock()

    tool = ApplyDocumentContent()
    with patch("plugin.writer.apply_document_content.EditReviewSession", return_value=session_mock), \
         patch.object(
             ApplyDocumentContent,
             "_dispatch_edit",
             side_effect=RuntimeError("boom mid-edit"),
         ):
        with pytest.raises(RuntimeError, match="boom mid-edit"):
            tool.execute(ctx, content="test", target="end")


def test_apply_document_content_main_thread_uses_is_current():
    from plugin.writer.apply_document_content import ApplyDocumentContent, _run_on_main_thread

    tool = ApplyDocumentContent()
    # When is_current returns True, is_async returns False (when wait mode is disabled globally)
    with patch("plugin.framework.queue_executor.main.is_current", return_value=True), \
         patch.object(tool, "_wait_enabled_globally", return_value=False):
        assert tool.is_async() is False

    # When is_current returns False, is_async returns True
    with patch("plugin.framework.queue_executor.main.is_current", return_value=False), \
         patch.object(tool, "_wait_enabled_globally", return_value=False):
        assert tool.is_async() is True

    # _run_on_main_thread calls fn directly when is_current() is True
    called = []
    with patch("plugin.framework.queue_executor.main.is_current", return_value=True), \
         patch("plugin.framework.queue_executor.main.call") as mock_exec:
        result = _run_on_main_thread(lambda: called.append(True) or 42)
        assert result == 42
        assert called == [True]
        mock_exec.assert_not_called()

    # When is_current() is False, _run_on_main_thread marshals to main.call
    with patch("plugin.framework.queue_executor.main.is_current", return_value=False), \
         patch("plugin.framework.queue_executor.main.call", return_value=99) as mock_exec:
        result = _run_on_main_thread(lambda: 100)
        assert result == 99
        mock_exec.assert_called_once()


def test_outline_undo_says_when_rollback_fails():
    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc.getUndoManager.return_value = mgr
    session = MagicMock()
    session.changes = ["change1"]

    def failing_run():
        session.changes.append("change2")
        raise RuntimeError("boom")

    mgr.getAllUndoActionTitles.side_effect = [(), ("Agent Edit",)]
    mgr.undo.side_effect = RuntimeError("undo failed")
    with patch("plugin.writer.apply_document_content.next_agent_edit_undo_title", return_value="Agent Edit"):
        with pytest.raises(ToolExecutionError) as exc_info:
            ApplyDocumentContent()._outline_undo(doc, session, failing_run)
    assert exc_info.value.code == "ROLLBACK_FAILED"
    assert "undo failed" in str(exc_info.value)
    assert "boom" in str(exc_info.value)

    mgr.undo.side_effect = None
    mgr.getAllUndoActionTitles.side_effect = [(), ("Agent Edit",)]
    with patch("plugin.writer.apply_document_content.next_agent_edit_undo_title", return_value="Agent Edit"):
        with pytest.raises(ToolExecutionError) as exc_info2:
            ApplyDocumentContent()._outline_undo(doc, session, failing_run)
    assert exc_info2.value.code == "HYPERLINK_UPDATE_FAILED"
    assert "was rolled back" in str(exc_info2.value)
    assert "could not be rolled back" not in str(exc_info2.value)


def test_outline_undo_raises_undo_context_leak():
    from plugin.doc.compound_undo import UndoContextLeakError, UndoOutcome
    from plugin.framework.errors import format_error_payload

    doc = MagicMock()
    session = MagicMock()
    leak = UndoContextLeakError(RuntimeError("leave failed"))
    with patch(
        "plugin.writer.apply_document_content.commit_or_rollback",
        return_value=UndoOutcome(error=format_error_payload(leak), leak_failure=leak),
    ):
        with pytest.raises(ToolExecutionError) as exc_info:
            ApplyDocumentContent()._outline_undo(doc, session, lambda: [])
    assert exc_info.value.code == "UNDO_CONTEXT_LEAK"
    assert "leave failed" in str(exc_info.value)


def test_outline_undo_propagates_disposed_document():
    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    mgr.getAllUndoActionTitles.side_effect = [(), ("Agent Edit",)]
    doc.getUndoManager.return_value = mgr
    session = MagicMock()
    session.changes = []

    def disposed_run():
        raise DisposedException("gone")

    with patch("plugin.writer.apply_document_content.next_agent_edit_undo_title", return_value="Agent Edit"):
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent()._outline_undo(doc, session, disposed_run)
    mgr.undo.assert_called_once()


def test_shape_edit_refuses_without_undo_context():
    ctx = _edit_ctx()
    ctx.doc.getUndoManager.return_value.isLocked.return_value = True
    shape = MagicMock()
    shape.Name = "Box"
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(shape, 1)]), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape") as replace:
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="foo", content="bar")
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    replace.assert_not_called()

    ctx.doc.getUndoManager.return_value.isLocked.return_value = False
    ctx.doc.getUndoManager.return_value.enterUndoContext.side_effect = RuntimeError("no undo")
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(shape, 1)]), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape") as replace:
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="foo", content="bar")
    assert res["code"] == "UNDO_UNAVAILABLE"
    replace.assert_not_called()


def test_shape_edit_enter_disposed_reraises():
    ctx = _edit_ctx()
    ctx.doc.getUndoManager.side_effect = DisposedException("gone")
    shape = MagicMock()
    shape.Name = "Box"
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(shape, 1)]), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape") as replace:
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(
                ctx, target="search", old_content="foo", content="bar")
    replace.assert_not_called()


def test_shape_edit_rolls_back_when_replace_returns_false():
    ctx = _edit_ctx()
    mgr = ctx.doc.getUndoManager.return_value
    mgr.isLocked.return_value = False
    mgr.getAllUndoActionTitles.side_effect = lambda: ("WriterAgent edit#1",) if mgr.enterUndoContext.called else ()
    shape = MagicMock()
    shape.Name = "Box"
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(shape, 1)]), \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=MagicMock()), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape", return_value=0), \
         patch("plugin.writer.apply_document_content.next_agent_edit_undo_title", return_value="WriterAgent edit#1"):
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="foo", content="bar")
    assert res["status"] == "error"
    assert res["replaced_count"] == 0
    mgr.undo.assert_called_once()


def test_shape_edit_refuses_when_shape_ref_missing():
    ctx = _edit_ctx()
    shape = MagicMock()
    shape.Name = "Box"
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(shape, 1)]), \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=None), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape") as mock_replace:
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="foo", content="bar")
    assert res["status"] == "error"
    assert res["code"] == "SHAPE_TEXT_NEEDS_DELEGATION"
    assert res["replaced_count"] == 0
    mock_replace.assert_not_called()


def test_shape_edit_regex_shares_stripped_pattern():
    ctx = _edit_ctx()
    shape = MagicMock()
    shape.Name = "Box"
    with patch("plugin.writer.search_find.find_ranges_regex_case", return_value=[]), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(shape, 1)]) as mock_find_shape, \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=MagicMock()), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape", return_value=1) as mock_replace:
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="hel+o  x", content="BAR", regex=True)

    assert res["status"] == "ok"
    assert res["replaced_count"] == 1
    mock_find_shape.assert_called_once_with(
        ctx.doc, "hel+o  x", use_regex=True, case_sensitive=False
    )
    mock_replace.assert_called_once_with(
        shape, "hel+o  x", "BAR", case_sensitive=False, use_regex=True, all_matches=False, occurrence=0
    )
    assert mock_replace.call_args[0][1] != "hel+o x"


def test_shape_edit_all_matches_reports_count_and_warns_on_markup():
    ctx = _edit_ctx()
    shape = MagicMock()
    shape.Name = "Box"
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(shape, 1)]), \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=MagicMock()), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape", return_value=3) as mock_replace:
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content="<b>new</b>", all_matches=True)

    assert res["status"] == "ok"
    assert res["replaced_count"] == 3
    assert "Replaced 3 occurrences inside drawing shape 'Box'" in res["message"]
    assert res.get("warnings")
    assert res["warnings"][0]["code"] == "SHAPE_FORMATTING_DROPPED"
    assert "delegate_to_subagent domain='shapes'" in res["warnings"][0]["message"]
    mock_replace.assert_called_once_with(
        shape, "dup", "new", case_sensitive=False, use_regex=False, all_matches=True, occurrence=0
    )


@pytest.mark.parametrize("content", ["new", ["<p>new</p>"], "&lt;b&gt;x"])
def test_shape_edit_plain_and_unformatted_content_have_no_warning(content):
    ctx = _edit_ctx()
    shape = MagicMock()
    shape.Name = "Box"
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(shape, 1)]), \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=MagicMock()), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape", return_value=1):
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content=content)

    assert res["status"] == "ok"
    assert "warnings" not in res


def _fake_writer_shape(name: str, text: str):
    buf = {"s": text}

    class _Cur:
        def __init__(self):
            self._start = 0
            self._end = 0

        def goRight(self, count, expand):
            if expand:
                self._end += count
            else:
                self._start += count
                self._end = self._start

        def getString(self):
            return buf["s"][self._start : self._end]

        def setString(self, value):
            buf["s"] = buf["s"][: self._start] + value + buf["s"][self._end :]

    xtext = MagicMock()
    xtext.getString.side_effect = lambda: buf["s"]
    xtext.createTextCursorByRange.side_effect = lambda _r: _Cur()
    shape = MagicMock()
    shape.Name = name
    shape.getText.return_value = xtext
    shape.getString.side_effect = lambda: buf["s"]
    return shape, lambda: buf["s"]


def test_shape_edit_occurrence_selects_match_across_shapes_and_checks_bounds():
    ctx = _edit_ctx()
    s1, b1 = _fake_writer_shape("Box1", "dup one dup")
    s2, b2 = _fake_writer_shape("Box2", "dup two")
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(s1, 2), (s2, 1)]), \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=MagicMock()), \
         patch("plugin.writer.apply_document_content.edit_text_with_undo", side_effect=lambda _d, _t, _r, fn: fn()), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"):
        oor = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content="NEW", occurrence=7
        )
        assert oor["status"] == "error"
        assert oor["code"] == "OCCURRENCE_OUT_OF_RANGE"
        assert oor["details"]["count"] == 3
        assert "occurrence 7 out of range (found 3 match(es), use 0..2)." in oor["message"]
        assert b1() == "dup one dup"
        assert b2() == "dup two"

        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content="NEW", occurrence=2
        )

    assert res["status"] == "ok"
    assert res["replaced_count"] == 1
    assert res["occurrence"] == 2
    assert "inside drawing shape 'Box2'" in res["message"]
    assert b1() == "dup one dup"
    assert b2() == "NEW two"


def test_dry_run_occurrence_oor_on_shape_only_matches():
    ctx = _edit_ctx()
    s1, _ = _fake_writer_shape("Box1", "dup one dup")
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(s1, 2)]), \
         patch("plugin.writer.shape_text_search.sweep_draw_shape_preview_matches", return_value=[
             {"location": "shape 'Box1'", "text": "dup"},
             {"location": "shape 'Box1'", "text": "dup"},
         ]), \
         patch("plugin.writer.shape_text_search.sweep_comment_preview_matches", return_value=[]), \
         patch("plugin.writer.search_miss.build_search_not_found_response", return_value={"message": "not found"}), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"):
        oor = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content="NEW", occurrence=2, dry_run=True
        )
        ok_in_range = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content="NEW", occurrence=1, dry_run=True
        )
        ok_before = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content="NEW", position="before", occurrence=2, dry_run=True
        )

    assert oor["status"] == "error"
    assert oor["code"] == "OCCURRENCE_OUT_OF_RANGE"
    assert oor["details"]["count"] == 2
    assert oor["details"]["replaceable_count"] == 0
    assert ok_in_range["status"] == "ok"
    assert ok_before["status"] == "ok"


def test_shape_edit_occurrence_failure_names_targeted_shape():
    ctx = _edit_ctx()
    s1 = MagicMock()
    s1.Name = "Box1"
    s2 = MagicMock()
    s2.Name = "Box2"
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(s1, 2), (s2, 1)]), \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=MagicMock()), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape", return_value=0) as mock_replace:
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content="NEW", occurrence=2
        )

    assert res["status"] == "error"
    assert res["code"] == "SHAPE_TEXT_NEEDS_DELEGATION"
    assert "'Box2'" in res["message"]
    mock_replace.assert_called_once_with(
        s2, "dup", "NEW", case_sensitive=False, use_regex=False, all_matches=False, occurrence=0
    )


def test_shape_edit_all_matches_replaces_across_shapes_in_one_undo_context():
    ctx = _edit_ctx()
    mgr = ctx.doc.getUndoManager.return_value
    mgr.isLocked.return_value = False
    s1, b1 = _fake_writer_shape("Box1", "dup one dup")
    s2, b2 = _fake_writer_shape("Box2", "dup two")
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(s1, 2), (s2, 1)]), \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=MagicMock()), \
         patch("plugin.writer.apply_document_content.edit_text_with_undo", side_effect=lambda _d, _t, _r, fn: fn()), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"):
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content="NEW", all_matches=True
        )

    assert res["status"] == "ok"
    assert res["replaced_count"] == 3
    assert "Replaced 3 occurrences across 2 drawing shapes ('Box1', 'Box2')" in res["message"]
    assert b1() == "NEW one NEW"
    assert b2() == "NEW two"
    mgr.enterUndoContext.assert_called_once()
    mgr.leaveUndoContext.assert_called_once()


def test_shape_edit_all_matches_reports_skipped_shapes():
    ctx = _edit_ctx()
    s1, b1 = _fake_writer_shape("Box1", "dup one")
    s2, b2 = _fake_writer_shape("Box2", "dup two")

    def _replace_one_shape(shape, old, new, **kwargs):
        if shape is s2:
            return 0
        return replace_text_in_shape(shape, old, new, **kwargs)

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(s1, 1), (s2, 1)]), \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=MagicMock()), \
         patch("plugin.writer.apply_document_content.edit_text_with_undo", side_effect=lambda _d, _t, _r, fn: fn()), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.apply_document_content.replace_text_in_shape", side_effect=_replace_one_shape):
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content="NEW", all_matches=True
        )

    assert res["status"] == "ok"
    assert res["replaced_count"] == 1
    assert "inside drawing shape 'Box1'" in res["message"]
    assert "'Box2'" in res["message"]
    assert "could not be replaced" in res["message"]
    assert b1() == "NEW one"
    assert b2() == "dup two"


@pytest.mark.parametrize("position", ["before", "after"])
def test_insert_next_to_shape_only_match_leaves_shape_text_unchanged(position):
    ctx = _edit_ctx()
    shape, text = _fake_writer_shape("Box1", "one dup two")
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.shape_text_search.matching_draw_shapes", return_value=[(shape, 1)]), \
         patch("plugin.writer.apply_document_content._capture_writer_shape_ref", return_value=MagicMock()), \
         patch("plugin.writer.apply_document_content.edit_text_with_undo", side_effect=lambda _d, _t, _r, fn: fn()), \
         patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"):
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content="dup", content="NEW", position=position
        )
    assert res["status"] == "error"
    assert res["code"] == "SHAPE_TEXT_NEEDS_DELEGATION"
    assert text() == "one dup two"


def test_all_matches_failure_keeps_a_code_and_reraises_disposed():
    ctx = _edit_ctx()
    r1, r2 = MagicMock(), MagicMock()
    calls = {"n": 0}

    def replace_found(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return []
        raise RuntimeError("boom")

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", return_value=[]), \
         patch.object(ApplyDocumentContent, "_replace_found", side_effect=replace_found):
        res = ApplyDocumentContent().execute(
            ctx, content="x", target="search", old_content="old", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    assert res["partial_failure"] is True
    assert "rolled back" in res["message"]

    calls["n"] = 0

    def replace_coded(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return []
        raise ToolExecutionError("coded", code="HYPERLINK_UPDATE_FAILED")

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", return_value=[]), \
         patch.object(ApplyDocumentContent, "_replace_found", side_effect=replace_coded):
        res = ApplyDocumentContent().execute(
            ctx, content="x", target="search", old_content="old", all_matches=True)
    assert res["code"] == "HYPERLINK_UPDATE_FAILED"
    assert res["partial_failure"] is True

    calls["n"] = 0

    def replace_link(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return []
        raise ToolExecutionError(
            "hyperlink_url applies only when the match overlaps exactly one outline hyperlink (|outline).",
            code="INVALID_PARAM",
        )

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", return_value=[]), \
         patch.object(ApplyDocumentContent, "_replace_found", side_effect=replace_link):
        res = ApplyDocumentContent().execute(
            ctx, content="x", target="search", old_content="old", all_matches=True)
    assert res["code"] == "INVALID_PARAM"
    assert res["partial_failure"] is True

    def replace_disposed(*_args, **_kwargs):
        raise DisposedException("gone")

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", return_value=[]), \
         patch.object(ApplyDocumentContent, "_replace_found", side_effect=replace_disposed):
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(
                ctx, content="x", target="search", old_content="old", all_matches=True)


def test_all_matches_outline_update_failure_reports_hyperlink_code():
    from plugin.writer.hyperlink_fixup import OutlineLink, OutlineSnapshot

    ctx = _edit_ctx()
    r1 = MagicMock()
    r1.getString.return_value = "old"

    snapshot = OutlineSnapshot(
        links=[OutlineLink("#1.old|outline", "old", "old")],
        prefix="X",
        suffix="",
        matched="old",
        single_paragraph=True,
    )

    # Patch record_preserve_replace: this test covers outline-hyperlink rollback, not text replacement on a bare MagicMock range.
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", return_value=[]), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks", return_value=snapshot), \
         patch("plugin.writer.apply_document_content.record_preserve_replace", return_value=write_report.FORMATTING_KEPT), \
         patch("plugin.writer.html_replace.replace_single_range_with_content", return_value=write_report.WriteReport()), \
         patch("plugin.writer.apply_document_content.next_agent_edit_undo_title", return_value="Agent Edit"):
        um = ctx.doc.getUndoManager.return_value
        # The stack shows the outer "Agent Edit" group from the moment it is entered; the
        # per-match groups nest inside it.
        um.getAllUndoActionTitles.side_effect = lambda: ("Agent Edit",) if um.enterUndoContext.called else ()
        res = ApplyDocumentContent().execute(
            ctx, content="new", target="search", old_content="old", all_matches=True
        )

    assert res["status"] == "error"
    assert res["code"] == "HYPERLINK_UPDATE_FAILED"
    assert res["partial_failure"] is True
    assert "rolled back" in res["message"]
    assert "Could not locate the replaced text" in res["message"]


def test_position_after_cell_probe_reraises_disposed():

    found, cursor = _next_to_match_found(at_paragraph_edge=False)
    cursor.getPropertyValue.side_effect = DisposedException("gone")
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch.object(html_insert, "insert_html_at_cursor") as ins:
        with pytest.raises(Exception) as exc_info:
            ApplyDocumentContent().execute(
                _edit_ctx(), content=["<p>x</p>"], target="search", old_content="c", position="after")
    assert "DisposedException" in type(exc_info.value).__name__
    ins.assert_not_called()


def test_emptied_table_delete_reraises_disposed():
    ctx = _edit_ctx()
    found = MagicMock()
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", return_value=[(MagicMock(), "T1")]), \
         patch("plugin.writer.apply_document_content.record_table_deletions",
                      side_effect=DisposedException("gone")):
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(
                ctx, target="search", old_content="x", content="")


@pytest.mark.timeout(5)
def test_dry_run_outline_capture_failure_is_not_a_missing_link():
    ctx = _edit_ctx()
    found = MagicMock()
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.match_location.describe_match_location", return_value="body"), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks", side_effect=RuntimeError("boom")):
        res = ApplyDocumentContent().execute(
            ctx, content="bar", target="search", old_content="clause", dry_run=True)
        assert res["status"] == "error"
        assert res["code"] == "HYPERLINK_UPDATE_FAILED"
        assert "Could not read the outline hyperlink" in res["message"]
        assert res.get("dry_run") is not True

        res_override = ApplyDocumentContent().execute(
            ctx, content="bar", target="search", old_content="clause",
            hyperlink_url="#1.Title|outline", dry_run=True)
        assert res_override["status"] == "error"
        assert res_override["code"] == "HYPERLINK_UPDATE_FAILED"
        assert "Could not read the outline hyperlink" in res_override["message"]

    disposed_exc = DisposedException("gone")
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.match_location.describe_match_location", return_value="body"), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks", side_effect=disposed_exc):
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(
                ctx, content="bar", target="search", old_content="clause", dry_run=True)
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(
                ctx, content="bar", target="search", old_content="clause",
                hyperlink_url="#1.Title|outline", dry_run=True)


@pytest.mark.timeout(5)
@pytest.mark.parametrize("empty_content", ["", [], [""], ["", "   "]])
def test_dry_run_empty_replacement_omits_outline_rewrite_fields(empty_content):
    from plugin.writer.hyperlink_fixup import OutlineLink, OutlineSnapshot

    ctx = _edit_ctx()
    found = MagicMock()
    snapshot = OutlineSnapshot(
        links=[OutlineLink(url="#1.clause|outline", name="1.clause", target="")],
        prefix="",
        suffix="",
        matched="clause",
        single_paragraph=True,
    )
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.match_location.describe_match_location", return_value="body"), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks", return_value=snapshot) as mock_capture:
        res = ApplyDocumentContent().execute(
            ctx,
            content=empty_content,
            target="search",
            old_content="clause",
            occurrence=0,
            dry_run=True,
        )
    assert res["status"] == "ok"
    assert res["dry_run"] is True
    assert res["count"] == 1
    mock_capture.assert_not_called()
    assert len(res["replaceable"]) == 1
    for key in ("hyperlink_url", "hyperlink_url_after", "hyperlink_updated", "hyperlinks"):
        assert key not in res["replaceable"][0]
        assert key not in res["selected_match"]


def test_edit_outline_capture_failure_does_not_change_text():
    ctx = _edit_ctx()
    found = MagicMock()
    found.getString.return_value = "clause"
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks", side_effect=RuntimeError("boom")), \
         patch("plugin.writer.apply_document_content.record_preserve_replace") as preserve:
        res = ApplyDocumentContent().execute(
            ctx, content="bar", target="search", old_content="clause")
        assert res["status"] == "error"
        assert res["code"] == "HYPERLINK_UPDATE_FAILED"
        assert "Could not read the outline hyperlink" in res["message"]
        preserve.assert_not_called()

        res_override = ApplyDocumentContent().execute(
            ctx, content="bar", target="search", old_content="clause",
            hyperlink_url="#1.Title|outline")
        assert res_override["status"] == "error"
        assert res_override["code"] == "HYPERLINK_UPDATE_FAILED"
        assert "Could not read the outline hyperlink" in res_override["message"]
        preserve.assert_not_called()

    disposed_exc = DisposedException("gone")
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks", side_effect=disposed_exc), \
         patch("plugin.writer.apply_document_content.record_preserve_replace") as preserve:
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(
                ctx, content="bar", target="search", old_content="clause")
        preserve.assert_not_called()

        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(
                ctx, content="bar", target="search", old_content="clause",
                hyperlink_url="#1.Title|outline")
        preserve.assert_not_called()

    # all_matches: patch find_all_ranges to [found]
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks", side_effect=RuntimeError("boom")), \
         patch("plugin.writer.apply_document_content.record_preserve_replace") as preserve:
        res_all = ApplyDocumentContent().execute(
            ctx, all_matches=True, content="bar", target="search", old_content="clause")
        assert res_all["code"] == "HYPERLINK_UPDATE_FAILED"
        assert res_all["partial_failure"] is True
        assert res_all["replaced_count"] == 0
        assert "rolled back" in res_all["message"]
        preserve.assert_not_called()


# ---- undo entry, table verification, regex validation ----------------------

def test_outline_undo_disposed_undo_manager_reraises():
    doc = MagicMock()
    doc.getUndoManager.side_effect = DisposedException("gone")
    session = MagicMock()
    session.changes = []
    with pytest.raises(DocumentDisposedError):
        ApplyDocumentContent()._outline_undo(doc, session, lambda: [])


def test_all_matches_disposed_undo_manager_reraises():
    ctx = _edit_ctx()
    ctx.doc.getUndoManager.side_effect = DisposedException("gone")
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([MagicMock()], MatchMode(True, False))), \
         patch("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", return_value=[]):
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(ctx, content="x", target="search", old_content="old", all_matches=True)


@pytest.mark.parametrize(
    ("target", "extra_kwargs", "patches"),
    [
        pytest.param(
            "end",
            {},
            [
                ("plugin.writer.html_insert.insert_content_at_position", {"return_value": write_report.WriteReport(tables_added=0)}),
                ("plugin.writer.apply_document_content.collapsed_anchor", {"return_value": None}),
            ],
            id="end",
        ),
        pytest.param(
            "selection",
            {},
            [
                ("plugin.writer.apply_document_content.request_insert_range", {"return_value": (None, False)}),
                ("plugin.writer.html_insert.insert_content_at_position", {"return_value": write_report.WriteReport(tables_added=0)}),
            ],
            id="selection",
        ),
        pytest.param(
            "search",
            {"old_content": "old"},
            [
                ("plugin.writer.search_find.find_literal_ranges", {"return_value": ([MagicMock()], MatchMode(True, False))}),
                ("plugin.writer.apply_document_content.collapsed_anchor", {"return_value": None}),
                ("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", {"return_value": []}),
                ("plugin.writer.html_replace.replace_single_range_with_content", {"return_value": write_report.WriteReport(tables_added=0)}),
            ],
            id="search",
        ),
        pytest.param(
            "search",
            {"old_content": "old", "all_matches": True},
            [
                ("plugin.writer.search_find.find_literal_ranges", {"return_value": ([MagicMock()], MatchMode(True, False))}),
                ("plugin.writer.apply_document_content.collapsed_anchor", {"return_value": None}),
                ("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", {"return_value": []}),
                ("plugin.writer.html_replace.replace_single_range_with_content", {"return_value": write_report.WriteReport(tables_added=0)}),
            ],
            id="all_matches",
        ),
    ],
)
def test_table_insert_fails_when_the_doc_already_has_a_table(target, extra_kwargs, patches):
    ctx = _edit_ctx()
    ctx.doc.getTextTables.return_value.getCount.side_effect = [1, 1]
    with ExitStack() as stack:
        for p_target, p_kwargs in patches:
            stack.enter_context(patch(p_target, **p_kwargs))
        if target == "search":
            cap_links = stack.enter_context(patch("plugin.writer.apply_document_content.capture_outline_hyperlinks"))
            cap_links.return_value.links = []
            cap_links.return_value.preserve_url = None
        res = ApplyDocumentContent().execute(
            ctx, content="<table><tr><td>X</td></tr></table>", target=target, **extra_kwargs)
    assert res["status"] == "error"
    assert res["code"] == "TABLE_INSERT_FAILED"
    if extra_kwargs.get("all_matches"):
        assert "Table insert produced no table in document." in res["message"]
    else:
        assert res["message"] == "Table insert produced no table in document."


def _run_inside_outline_undo(
    content: str,
    replace_kwargs: dict[str, Any],
    *,
    restore_error: ToolExecutionError | None = None,
) -> dict[str, Any]:
    ctx = _edit_ctx()
    with ExitStack() as stack:
        stack.enter_context(patch("plugin.writer.search_find.find_literal_ranges", return_value=([MagicMock()], MatchMode(True, False))))
        stack.enter_context(patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None))
        stack.enter_context(patch("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", return_value=[]))
        stack.enter_context(patch("plugin.writer.html_replace.replace_single_range_with_content", **replace_kwargs))
        if restore_error is not None:
            stack.enter_context(patch("plugin.writer.apply_document_content.restore_links", side_effect=restore_error))
        cap_links = stack.enter_context(patch("plugin.writer.apply_document_content.capture_outline_hyperlinks"))
        cap_links.return_value.links = [MagicMock()]
        cap_links.return_value.preserve_url = None
        return ApplyDocumentContent().execute(ctx, content=content, target="search", old_content="old")


def test_table_insert_failed_inside_outline_undo_keeps_code():
    res = _run_inside_outline_undo(
        "<table><tr><td>X</td></tr></table>",
        {"return_value": write_report.WriteReport(tables_added=0)},
    )
    assert res["status"] == "error"
    assert res["code"] == "TABLE_INSERT_FAILED"


@pytest.mark.parametrize("err_code", ["HTML_IMPORT_FAILED", "FIELD_NOT_RESTORED"])
def test_html_import_failed_inside_outline_undo_keeps_code(err_code: str):
    res = _run_inside_outline_undo(
        "<b>x</b>",
        {"side_effect": ToolExecutionError("import failed", code=err_code)},
    )
    assert res["status"] == "error"
    assert res["code"] == err_code


def test_non_hyperlink_tool_error_inside_outline_undo_keeps_code():
    res = _run_inside_outline_undo(
        "<b>x</b>",
        {"side_effect": ToolExecutionError("pending change in cell", code="MATCH_IN_PENDING_INSERTION")},
    )
    assert res["status"] == "error"
    assert res["code"] == "MATCH_IN_PENDING_INSERTION"
    assert res["message"] == "pending change in cell"


def test_hyperlink_update_failed_inside_outline_undo_wraps_with_rollback_message():
    res = _run_inside_outline_undo(
        "<b>x</b>",
        {"return_value": write_report.WriteReport()},
        restore_error=ToolExecutionError("target missing", code="HYPERLINK_UPDATE_FAILED"),
    )
    assert res["status"] == "error"
    assert res["code"] == "HYPERLINK_UPDATE_FAILED"
    assert "was rolled back" in res["message"]
    assert "target missing" in res["message"]


@pytest.mark.parametrize("extra", [{}, {"all_matches": True}, {"occurrence": 0}])
def test_invalid_regex_is_invalid_regex_in_the_edit_path(extra):
    ctx = _icu_rejects(_edit_ctx())
    with patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.search_find.find_literal_ranges") as find_lit:
        res = ApplyDocumentContent().execute(
            ctx, content="x", target="search", old_content="([a-", regex=True, **extra)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_REGEX"
    assert res.get("count", res.get("details", {}).get("count")) == 0
    find_lit.assert_not_called()


def test_apply_document_content_selection_failure_not_silent():
    from plugin.framework.config import save
    save({'doc.agent_edit_review_mode': 'none'})

    ctx = MagicMock()
    ctx.doc.getUndoManager.return_value.isLocked.return_value = False
    ctx.services.get.return_value = MagicMock()
    with patch("plugin.writer.apply_document_content.request_insert_range", return_value=(MagicMock(), False)), \
         patch.object(html_insert, "insert_content_at_position",
                      side_effect=ToolExecutionError("Could not resolve the current selection")):
        # _execute maps ToolExecutionError to the standard tool error dict so chat/MCP
        # see status=error.
        result = ApplyDocumentContent().execute(ctx, content="x", target="selection")
    assert result["status"] == "error"
    assert "selection" in result.get("message", "")


def test_one_string_and_list_content_reach_import_the_same() -> None:

    ctx = _edit_ctx()
    with patch.object(html_insert, "insert_content_at_position",
        return_value=write_report.WriteReport(),
    ) as mock_insert, patch(
        "plugin.writer.apply_document_content.attach_edited_context",
        side_effect=lambda res, _d, _a: res,
    ):
        res_list = ApplyDocumentContent().execute(ctx, content=["<h1>A</h1>", "<p>B</p>"], target="end")
        res_str = ApplyDocumentContent().execute(ctx, content="<h1>A</h1>\n<p>B</p>", target="end")

    assert res_list["status"] == "ok"
    assert res_str["status"] == "ok"
    assert mock_insert.call_count == 2
    assert mock_insert.call_args_list[0] == mock_insert.call_args_list[1]
    assert mock_insert.call_args_list[0].args[2] == "<h1>A</h1>\n<p>B</p>"


def test_all_matches_table_insert_unchanged_count_returns_table_insert_failed() -> None:

    ctx = _edit_ctx()
    tables = MagicMock()
    tables.getCount.return_value = 0
    ctx.doc.getTextTables.return_value = tables

    found = MagicMock()
    found.getString.return_value = "HIT"
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.apply_document_content.writer_tables_emptied_by_matches", return_value=[]), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=MagicMock()), \
         patch.object(
             ApplyDocumentContent,
             "_replace_found",
             side_effect=ToolExecutionError("Table insert produced no table in document.", code="TABLE_INSERT_FAILED"),
         ), \
         patch("plugin.writer.apply_document_content.commit_or_rollback") as mock_cor:
        def run_mutate(_doc, _title, mutate, **_kw):
            from plugin.doc.compound_undo import UndoOutcome

            try:
                mutate()
                return UndoOutcome()
            except Exception as exc:
                return UndoOutcome(mutate_error=exc, rolled_back=True)

        mock_cor.side_effect = run_mutate
        res = ApplyDocumentContent().execute(
            ctx,
            target="search",
            old_content="HIT",
            content="<table><tr><td>x</td></tr></table>",
            all_matches=True,
        )

    assert res["status"] == "error"
    assert res["code"] == "TABLE_INSERT_FAILED"
    assert res["partial_failure"] is True


def test_dry_run_rejects_non_string_content_list_items() -> None:
    res = ApplyDocumentContent().execute(
        _edit_ctx(),
        target="search",
        old_content="HIT",
        content=[None],
        dry_run=True,
    )
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert res["message"] == "content list items must be strings."


def test_wait_mode_without_registered_change_reports_untagged_pending() -> None:
    ctx = _edit_ctx()
    session = MagicMock()
    session.changes = []
    session.left_tracked_changes.return_value = True
    with (
        patch("plugin.writer.apply_document_content.main.is_current", return_value=False),
        patch("plugin.writer.apply_document_content._run_on_main_thread", side_effect=lambda fn: fn()),
        patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="wait"),
        patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="wait"),
        patch("plugin.writer.apply_document_content.EditReviewSession", return_value=session),
        patch.object(
            ApplyDocumentContent,
            "_dispatch_edit",
            return_value={"status": "ok", "message": "Replaced 1 occurrence."},
        ),
    ):
        res = ApplyDocumentContent().execute(ctx, target="search", old_content="A", content="")

    assert res["status"] == "ok"
    assert res["pending_review"] is True
    assert res["review_mode"] == "wait"
    session.wait_for_review.assert_not_called()


def test_replacement_plain_preserves_tex_escapes() -> None:
    assert ApplyDocumentContent._replacement_plain(r"$\nu$") == r"$\nu$"
    assert ApplyDocumentContent._replacement_plain(r"Line\nTwo") == "Line\nTwo"


def test_dry_run_refuses_what_the_edit_refuses() -> None:
    kwargs: dict[str, Any] = {
        "target": "search",
        "old_content": "x",
        "content": "y",
        "position": "before",
        "all_matches": True,
    }
    res = ApplyDocumentContent().execute(_edit_ctx(), dry_run=True, **kwargs)
    expected = ApplyDocumentContent().execute(_edit_ctx(), **kwargs)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert res["code"] == expected["code"]
    assert res["message"] == expected["message"]


def test_full_document_refuses_when_undo_locked_before_pending_check() -> None:
    from plugin.doc.compound_undo import undo_unavailable_message
    from plugin.framework.errors import ToolExecutionError

    ctx = _edit_ctx()
    ctx.doc.getUndoManager.return_value.isLocked.return_value = True
    pending_err = ToolExecutionError("pending tracked changes", code="PENDING_TRACKED_CHANGES")
    with patch("plugin.writer.apply_document_content.review_recording_enabled", return_value=False), \
         patch("plugin.writer.edit_locks.raise_if_pending_changes_untracked", side_effect=pending_err) as mock_pending, \
         patch("plugin.writer.html_replace.replace_full_document") as mock_replace:
        res = ApplyDocumentContent().execute(
            ctx, target="full_document", content="<p>Replacement</p>",
        )
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    assert res["message"] == undo_unavailable_message("this content edit")
    mock_pending.assert_not_called()
    mock_replace.assert_not_called()


@pytest.mark.parametrize(
    "legacy_html",
    [
        '<p data-lo-fallback="1">Plain paragraph</p>',
        '<p class="clause-western">Clause 1</p>',
        '<h1 class="western">Heading</h1>',
        '<p>Page <sdfield type=PAGE subtype=RANDOM format=ARABIC>1</sdfield></p>',
        '<p>Note<a class="sdfootnoteanc" name="sdfootnote1anc" href="#sdfootnote1sym"><sup>1</sup></a></p>',
    ],
)
@pytest.mark.parametrize(
    ("target", "extra"),
    [
        ("full_document", {}),
        ("search", {"old_content": "Clause 1"}),
        ("search", {"start_anchor": "A", "end_anchor": "B"}),
        ("selection", {}),
        ("beginning", {}),
        ("end", {}),
    ],
)
def test_apply_content_refuses_legacy_fallback_html(
    legacy_html: str, target: str, extra: dict[str, Any],
) -> None:
    ctx = _edit_ctx()
    res = ApplyDocumentContent().execute(ctx, target=target, content=legacy_html, **extra)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"


def test_regex_preserves_edge_spaces_in_pattern() -> None:
    ctx = _edit_ctx()
    found = MagicMock()
    found.getString.return_value = " of "
    with patch("plugin.writer.search_options.validate_icu_regex", return_value=None) as mock_val, \
         patch("plugin.writer.search_find.find_ranges_regex_case", return_value=[found]) as mock_find, \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.capture_outline_hyperlinks") as cap_links, \
         patch("plugin.writer.apply_document_content.record_preserve_replace") as mock_preserve:
        cap_links.return_value.links = []
        cap_links.return_value.preserve_url = None
        res = ApplyDocumentContent().execute(
            ctx, target="search", old_content=" of ", content=" for ", regex=True,
        )
    assert res["status"] == "ok"
    mock_val.assert_called_once_with(ctx.ctx, " of ")
    assert mock_find.call_args[0][1] == " of "
    assert mock_preserve.call_args[0][3] == " for "
    assert mock_preserve.call_args.kwargs["old_text"] is None


def test_full_document_numbering_lost_compares_labels_not_only_counts() -> None:
    """HEADINGS-03 / LISTS-03: NUMBERING_LOST warns neutrally with the first differing label."""
    from types import SimpleNamespace

    def _fake_enum(labels: list[str]) -> MagicMock:
        paras = []
        for lbl in labels:
            p = MagicMock()
            p.supportsService.return_value = False
            p.getPropertyValue.side_effect = lambda k, v=lbl: v if k == "ListLabelString" else ""
            paras.append(p)
        it = iter(paras)
        nxt: list[Any] = []

        def _has_more() -> bool:
            if nxt:
                return True
            try:
                nxt.append(next(it))
                return True
            except StopIteration:
                return False

        enum = MagicMock()
        enum.hasMoreElements.side_effect = _has_more
        enum.nextElement.side_effect = lambda: nxt.pop(0)
        return enum

    for before_labels, after_labels, expected_diff in (
        (["1", "2", "3"], ["1", "2", "3", "4"], "first change at numbered item 4: '' before, '4' now"),
        (["(a)", "(b)"], ["1.", "2."], "first change at numbered item 1: '(a)' before, '1.' now"),
        (["1.", "2."], ["1.", "2."], None),
    ):
        ctx = _edit_ctx()
        enum_calls = iter([_fake_enum(before_labels), _fake_enum(after_labels)])
        ctx.doc.getText().createEnumeration.side_effect = lambda: next(enum_calls)
        with patch("plugin.writer.apply_document_content.document_headings", return_value=[]), \
             patch("plugin.writer.apply_document_content.covering_cursors", return_value=[]), \
             patch("plugin.writer.apply_document_content.leading_tables", return_value=[]), \
             patch("plugin.writer.edit_locks.range_replace_lock", return_value=None), \
             patch("plugin.writer.html_replace.replace_full_document", return_value=SimpleNamespace(tables_added=0, links_retargeted=0, stale_links=0)), \
             patch("plugin.writer.apply_document_content.delete_leading_tables", return_value=[]), \
             patch("plugin.writer.apply_document_content.retarget_renamed_links", return_value=(0, 0)), \
             patch("plugin.writer.html_import_styles.summarize_written_blocks", return_value={"paragraph_count": len(after_labels), "headings": []}), \
             patch("plugin.writer.write_report.attach_write_report", side_effect=lambda res, _rep: res):
            res = ApplyDocumentContent().execute(ctx, target="full_document", content="<p>A</p>")
        assert res["status"] == "ok", res
        warnings = [w for w in (res.get("warnings") or []) if w.get("code") == "NUMBERING_LOST"]
        if expected_diff is None:
            assert warnings == [], res
        else:
            assert len(warnings) == 1, res
            assert expected_diff in warnings[0]["message"], warnings[0]["message"]


def test_punctuation_only_needle_never_folds():
    doc = SampleFakeDoc("e-mail")
    res = sample_apply_replace(doc, "\u2013", " to ", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_NOT_FOUND"
    assert doc.text == "e-mail"


def test_straight_quote_replace_leaves_curly_quotes():
    doc = SampleFakeDoc("It's and it\u2019s.")
    res = sample_apply_replace(doc, "It's", "That's", all_matches=True)
    assert res["status"] == "ok"
    assert res["replaced_count"] == 1
    assert res["matched_folded"] is False
    assert doc.text == "That's and it\u2019s."


def test_folded_pass_when_typed_form_absent():
    doc = SampleFakeDoc("It\u2019s ready.")
    res = sample_apply_replace(doc, "It's", "That's")
    assert res["status"] == "ok"
    assert res["replaced_count"] == 1
    assert res["matched_case_sensitive"] is True
    assert res["matched_folded"] is True
    assert doc.text == "That\u2019s ready."


@pytest.mark.timeout(5)
def test_dry_run_search_reraises_disposal():
    ctx = _edit_ctx()
    with patch("plugin.writer.search_find.find_replaceable_ranges", side_effect=DisposedException("gone")), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(
                ctx, content="bar", target="search", old_content="clause", dry_run=True
            )


@pytest.mark.timeout(5)
def test_dry_run_match_location_reraises_disposal():
    ctx = _edit_ctx()
    found = MagicMock()
    with patch("plugin.writer.search_find.find_replaceable_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.match_location.LocationLabeler.describe", side_effect=DisposedException("gone")):
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(
                ctx, content="bar", target="search", old_content="clause", dry_run=True
            )


@pytest.mark.timeout(5)
def test_dry_run_match_text_reraises_disposal():
    ctx = _edit_ctx()
    found = MagicMock()
    with patch("plugin.writer.search_find.find_replaceable_ranges", return_value=([found], MatchMode(True, False))), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.match_location.LocationLabeler.describe", return_value="body"), \
         patch("plugin.writer.apply_document_content.TrackedDeletions.text_of", side_effect=DisposedException("gone")):
        with pytest.raises(DocumentDisposedError):
            ApplyDocumentContent().execute(
                ctx, content="bar", target="search", old_content="clause", dry_run=True
            )


@pytest.mark.parametrize("content,expected_trim", [("<p>New</p>", True), ("New", False)])
def test_edit_selection_trims_boundary_breaks_and_checks_trimmed_headings(content, expected_trim):
    ctx = _edit_ctx()
    rng = MagicMock()
    rng.getText.return_value.compareRegionStarts.return_value = 1
    trimmed = MagicMock()

    with patch("plugin.writer.apply_document_content.request_insert_range", return_value=(rng, False)), \
         patch.object(html_insert, "without_trailing_break", return_value=trimmed) as mock_trim, \
         patch("plugin.writer.apply_document_content.edit_lock", return_value=None) as mock_lock, \
         patch("plugin.writer.replace_refusals.replace_refusal", return_value=(None, False)), \
         patch("plugin.writer.edit_locks.range_replace_lock", return_value=None), \
         patch("plugin.writer.edit_locks.note_labels_in", return_value=[]), \
         patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None), \
         patch("plugin.writer.apply_document_content.headings_if_touched", return_value=None) as mock_headings, \
         patch.object(html_insert, "insert_content_at_position", return_value=write_report.WriteReport()):
        res = ApplyDocumentContent().execute(ctx, content=content, target="selection")

    assert res["status"] == "ok", res
    mock_trim.assert_called_once_with(rng, trim_boundary_breaks=expected_trim)
    assert mock_lock.call_args.args[1] is trimmed
    mock_headings.assert_called_once_with(ctx.doc, [trimmed])


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('["$465,000"]', "$465,000"),
        (["$465,000"], "$465,000"),
        ("$465,000", "$465,000"),
        ('["Line one", "Line two"]', "Line one\nLine two"),
        ('["<p>a</p>", "<p>b</p>"]', "<p>a</p>\n<p>b</p>"),
        (r'["\u003cp\u003ea\u003c/p\u003e"]', "<p>a</p>"),
        ("[TODO] fix this", "[TODO] fix this"),
        ("[1, 2]", "[1, 2]"),
        ('Items: ["a", "b"]', 'Items: ["a", "b"]'),
    ],
)
def test_apply_content_text_unwraps_serialized_plain_list(content: Any, expected: str) -> None:
    assert ApplyDocumentContent._content_text(content) == (expected, None)


def test_apply_content_text_keeps_plain_list_literal_when_asked() -> None:
    content_text = ApplyDocumentContent._content_text
    assert content_text('["a", "b"]', keep_plain_list_literal=True) == ('["a", "b"]', None)
    assert content_text('["<p>a</p>"]', keep_plain_list_literal=True) == ("<p>a</p>", None)


@pytest.mark.parametrize(
    ("old_content", "regex", "content", "expected"),
    [
        ("$420,000", False, '["$465,000"]', "$465,000"),
        ("[$420,000]", False, '["$465,000"]', "$465,000"),
        ("[TBD]", False, '["$465,000"]', "$465,000"),
        (' ["a"] ', False, '["a", "b"]', '["a", "b"]'),
        ("[1] note", False, '["a"]', "a"),
        ("see [1]", False, '["a"]', "a"),
        ('["$"]', True, '["$465,000"]', "$465,000"),
    ],
)
def test_search_replace_keeps_list_literal_only_for_json_list_old_content(
    old_content: str, regex: bool, content: str, expected: str
) -> None:
    params = ApplyDocumentContent()._parse_edit_params(
        _edit_ctx(), {"content": content, "target": "search", "old_content": old_content, "regex": regex}
    )
    assert not isinstance(params, dict), params
    assert params.content == expected


@pytest.mark.parametrize("position", ["before", "after"])
@pytest.mark.parametrize("content", ["", "<span></span>", "<!-- comment -->", "<p></p>", "<p>   </p>"])
def test_position_before_or_after_nothing_inserted_reports_false(position: str, content: str) -> None:
    found, cursor = _next_to_match_found(at_paragraph_edge=False)
    cursor.getText.return_value.getString.return_value = ""
    with (
        patch("plugin.writer.search_find.find_literal_ranges", return_value=([found], MatchMode(True, False))),
        patch("plugin.writer.apply_document_content.collapsed_anchor", return_value=None),
    ):
        res = ApplyDocumentContent().execute(
            _edit_ctx(),
            content=content,
            target="search",
            old_content="meio",
            position=position,
        )
    assert res["status"] == "ok"
    assert res["inserted"] is False
    assert res["position"] == position
    assert "snapped_to_paragraph" not in res
    assert "nothing was inserted" in res["message"].lower()


def test_multiline_plain_anchor_escapes_angle_brackets_but_keeps_entities() -> None:
    """Multi-line plain anchor text escapes literal < and > (including after expand_escapes) while preserving &copy;."""
    params = ApplyDocumentContent()._parse_edit_params(
        _edit_ctx(),
        {
            "target": "search",
            "start_anchor": "START",
            "end_anchor": "END",
            "content": r"a<b\tand c>d" + "\nR&D &copy; 2027",
        },
    )
    assert not isinstance(params, dict), params
    assert params.content == "<p>a&lt;b\tand c&gt;d</p>\n<p>R&D &copy; 2027</p>"
