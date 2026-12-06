# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.send_cancellation import SendCancellation
from plugin.framework.tool import prepare_tool_call
from plugin.tests.testing_utils import DisposedException, TestingFactory
from plugin.writer import style_apply
from plugin.writer.search_normalize import MatchMode
from plugin.writer.style_apply import ApplyStyle, StyleFormatText
from tests.writer.test_styles import _ctx_with_families, _style_family


@pytest.fixture(autouse=True)
def _fill_style_tool_defaults(monkeypatch):
    """Inject schema defaults for direct tool.execute() calls in unit tests."""
    for cls in (ApplyStyle, StyleFormatText):
        orig = cls.execute
        props = (cls.parameters or {}).get("properties", {})
        defaults = {k: v["default"] for k, v in props.items() if "default" in v}

        def _wrapped(self, ctx, _orig=orig, _defaults=defaults, **kwargs):
            return _orig(self, ctx, **{**_defaults, **kwargs})

        monkeypatch.setattr(cls, "execute", _wrapped)
    monkeypatch.setattr(style_apply, "edit_lock", lambda _doc, _range: None)


@pytest.fixture
def mock_ctx():
    ctx = TestingFactory.create_context(doc_type="writer")
    ctx.doc.getUndoManager = MagicMock()
    return ctx


def test_apply_style_clear_direct_schema_default_matches_runtime():
    """Small models read the schema; schema default must match the ParagraphStyles runtime default."""
    default = ApplyStyle.parameters["properties"]["clear_direct"]["default"]
    assert ApplyStyle._resolve_clear_direct("ParagraphStyles", default) == "style_props"



def test_resolve_clear_direct_defaults():
    assert ApplyStyle._resolve_clear_direct("ParagraphStyles", "style_props") == "style_props"
    assert ApplyStyle._resolve_clear_direct("ParagraphStyles", "none") == "none"
    assert ApplyStyle._resolve_clear_direct("ParagraphStyles", "all") == "all"
    assert ApplyStyle._resolve_clear_direct("CharacterStyles", "style_props") == "none"
    assert ApplyStyle._resolve_clear_direct("CharacterStyles", "none") == "none"
    assert ApplyStyle._resolve_clear_direct("CharacterStyles", "all") == "all"



@patch("plugin.writer.style_apply.apply_paragraph_style_preserving_direct_char")
@patch("plugin.writer.style_apply.resolve_target_cursor")
def test_apply_style_forwards_walk_cap_warning(mock_resolve, mock_preserve, mock_ctx):
    """Portion-capture truncate must reach the tool result, not stay a silent log line."""
    mock_resolve.return_value = MagicMock()
    mock_preserve.return_value = {
        "direct_formatting": "preserved",
        "clear_direct": "none",
        "warning": "Walk stopped after 50000 text portions (cap 50000). Later content was not read, so formatting may be incomplete.",
    }

    res = ApplyStyle().execute(mock_ctx, style="Standard", target="selection")

    assert "incomplete" in res["warning"]



@patch("plugin.writer.style_apply.apply_paragraph_style_preserving_direct_char")
@patch("plugin.writer.style_apply.resolve_target_cursor")
def test_apply_style_clear_direct_all_rejected_on_full_document(mock_resolve, mock_preserve, mock_ctx):
    """Ctrl+M on the whole document would wipe emphasis; force the per-range path."""
    mock_resolve.return_value = MagicMock()

    res = ApplyStyle().execute(mock_ctx, style="Standard", target="full_document", clear_direct="all")

    assert res["status"] == "error"
    assert "full_document" in res["message"]
    mock_preserve.assert_not_called()



@patch("plugin.writer.style_apply.resolve_target_cursor")
def test_apply_style_clear_direct_rejected_for_character_styles(mock_resolve, mock_ctx):
    """Character styles do not go through the paragraph apply path, so the flag would be a no-op."""
    mock_resolve.return_value = MagicMock()

    res = ApplyStyle().execute(mock_ctx, style="Source Text", family="CharacterStyles",
                               target="selection", clear_direct="all")

    assert res["status"] == "error"
    assert "ParagraphStyles" in res["message"]



def test_apply_style_rejects_unknown_clear_direct(mock_ctx):
    from types import SimpleNamespace
    from plugin.framework.tool import prepare_tool_call

    prep = prepare_tool_call(
        ApplyStyle(), SimpleNamespace(doc_type="writer", caller="test"), "apply_style",
        {"style": "Standard", "target": "selection", "clear_direct": "yes"},
    )
    assert prep.error is not None
    assert "clear_direct" in prep.error["message"]



def test_apply_style_selection_failure_at_tool_layer(mock_ctx):
    with patch("plugin.writer.style_apply.resolve_target_cursor",
               side_effect=ValueError("Could not resolve the current selection")):
        res = ApplyStyle().execute(mock_ctx, style="Heading 1", target="selection")
    assert res["status"] == "error"
    assert "selection" in res["message"].lower()



def _style_ctx(send_cancellation=None):
    ctx = MagicMock()
    fam = MagicMock()
    fam.hasByName.return_value = True
    ctx.doc.getStyleFamilies.return_value.getByName.return_value = fam
    ctx.doc.getDrawPage.return_value.getCount.return_value = 0
    if send_cancellation is not None:
        ctx.send_cancellation = send_cancellation
    return ctx



def test_apply_style_all_matches_does_not_abort_on_stop_checker():
    from plugin.writer.style_apply import ApplyStyle

    ranges = [MagicMock(), MagicMock(), MagicMock()]
    stop_scope = SendCancellation()
    stop_scope.cancel()
    ctx = _style_ctx(send_cancellation=stop_scope)
    ctx.doc.getPropertyValue.return_value = False

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=(ranges, MatchMode(True, False))), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.style_apply.apply_paragraph_style_preserving_direct_char", return_value={}) as ap, \
         patch("plugin.writer.recorded_edit.review_recording_enabled", return_value=False):
        res = ApplyStyle().execute(ctx, style="Heading 1", target="search",
                                   old_content="Title", all_matches=True)
    assert res["status"] == "ok"
    assert res["applied_count"] == 3
    assert "Tool stopped early" not in res["message"]
    assert ap.call_count == 3  # All matches were applied (mutations are not aborted on stop)



def test_apply_style_occurrence_out_of_range():
    from plugin.writer.style_apply import ApplyStyle

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([MagicMock()], MatchMode(True, False))), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyStyle().execute(_style_ctx(), style="Heading 1", target="search",
                                   old_content="Title", occurrence=5)
    assert res["status"] == "error" and "out of range" in res["message"]
    assert res["normalized_old_content"] == "Title"



def test_apply_style_search_miss_reports_normalized_and_closest():
    from plugin.writer.style_apply import ApplyStyle

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.search_miss.search_closest_mismatch", return_value={"message": "closest match starts 'Title…', differs at character 4: e vs x", "closest_match": "Title…", "diff_at": 4}), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyStyle().execute(_style_ctx(), style="Heading 1", target="search",
                                   old_content="Title", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_NOT_FOUND"
    assert res["normalized_old_content"] == "Title"
    assert "closest match starts 'Title…', differs at character 4: e vs x" in res["message"]
    assert res["closest_match"] == "Title…"
    assert res["diff_at"] == 4



def test_apply_style_search_oversized_refused():
    from plugin.writer.style_apply import ApplyStyle

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.search_miss.old_content_covers_most", return_value=True), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyStyle().execute(_style_ctx(), style="Heading 1", target="search",
                                   old_content="Title", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_TOO_LARGE"
    assert res["normalized_old_content"] == "Title"
    assert "target='full_document'" in res["message"]



def test_apply_style_search_single_match_oversized_refused():
    from plugin.writer.style_apply import ApplyStyle

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.search_miss.old_content_covers_most", return_value=True), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyStyle().execute(_style_ctx(), style="Heading 1", target="search",
                                   old_content="Title")
    assert res["status"] == "error"
    assert res["code"] == "OLD_CONTENT_TOO_LARGE"
    assert res["target"] == "search"
    assert res["applied"] is False
    assert res["matched"] is False
    assert res["oversized"] is True
    assert "target='full_document'" in res["message"]



def test_apply_style_search_single_match_shape_only_miss():
    from plugin.writer.style_apply import ApplyStyle

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(False, False))), \
         patch("plugin.writer.search_miss.drawing_shape_containing", return_value="Banner"), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False):
        res = ApplyStyle().execute(_style_ctx(), style="Heading 1", target="search",
                                   old_content="Banner text")
    assert res["status"] == "error"
    assert res["code"] == "SHAPE_TEXT_NEEDS_DELEGATION"
    assert res["target"] == "search"
    assert res["applied"] is False
    assert res["matched"] is False
    assert "Banner" in res["message"]
    assert "shapes toolset" in res["message"]



def test_apply_style_unknown_style_lists_names_and_suggests():
    from plugin.writer.style_apply import ApplyStyle

    fam = MagicMock()
    fam.hasByName.return_value = False
    fam.getElementNames.return_value = ["Heading 1", "Heading 2", "Text body", "Quotations"]
    ctx = MagicMock()
    ctx.doc.getStyleFamilies.return_value.getByName.return_value = fam
    res = ApplyStyle().execute(ctx, style="heading 1", family="ParagraphStyles")
    assert res["status"] == "error"
    assert "Did you mean 'Heading 1'" in res["message"]
    assert "Text body" in res["message"]



def test_apply_style_existence_check_reraises_disposed():
    from plugin.framework.errors import DocumentDisposedError

    ctx = MagicMock()
    ctx.doc.getStyleFamilies.side_effect = DisposedException("gone")

    with pytest.raises(DocumentDisposedError):
        ApplyStyle().execute(ctx, style="Standard", family="ParagraphStyles")



def test_apply_style_all_matches_refuses_without_undo_manager():
    tool = ApplyStyle()
    doc = MagicMock()
    doc.getUndoManager.side_effect = RuntimeError("no undo manager")
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")

    r1, r2 = MagicMock(), MagicMock()
    mock_apply_one = MagicMock()
    tool._apply_one = mock_apply_one

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)
        assert res["status"] == "error"
        assert "Nothing was changed" in res["message"]
        mock_apply_one.assert_not_called()



def test_apply_style_unknown_family_is_validation_error():
    ok, err = ApplyStyle().validate(style="Heading 1", family="PageStyles")
    assert ok is False
    assert err is not None and "Invalid value for family" in err



def test_apply_style_occurrence_type_via_prepare_tool_call():
    ctx = TestingFactory.create_context(doc_type="writer")
    tool = ApplyStyle()
    prep = prepare_tool_call(
        tool,
        ctx,
        "apply_style",
        {"style": "Heading 1", "target": "search", "old_content": "a", "occurrence": "1"},
    )
    assert prep.error is None
    assert prep.kwargs["occurrence"] == 1
    assert type(prep.kwargs["occurrence"]) is int

    for bad in ("abc", True):
        bad_prep = prepare_tool_call(
            tool,
            ctx,
            "apply_style",
            {"style": "Heading 1", "target": "search", "old_content": "a", "occurrence": bad},
        )
        assert bad_prep.error is not None
        assert bad_prep.error["code"] == "VALIDATION_ERROR"
        assert "occurrence" in bad_prep.error["message"]



def test_apply_style_single_target_reraises_disposed():
    from plugin.framework.errors import DocumentDisposedError

    cursor = MagicMock()
    cursor.setPropertyValue.side_effect = DisposedException("gone")
    ctx = _style_ctx()
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor):
        with pytest.raises(DocumentDisposedError):
            ApplyStyle().execute(
                ctx, style="Source Text", family="CharacterStyles", target="selection")



def test_apply_style_all_matches_leave_failure_is_not_ok():
    r1, r2 = MagicMock(), MagicMock()
    for found in (r1, r2):
        text = MagicMock()
        text.createTextCursorByRange.return_value = MagicMock()
        found.getText.return_value = text
    tool = ApplyStyle()
    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    mgr.leaveUndoContext.side_effect = [None, RuntimeError("leave failed")]
    doc.getUndoManager.return_value = mgr
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    tool._apply_one = MagicMock(return_value=None)
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.style_apply.next_agent_edit_undo_title", return_value="Agent Edit"):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "UNDO_CONTEXT_LEAK"
    assert "could not be closed" in res["message"]
    assert "leave failed" in res["message"]



def test_apply_style_all_matches_leave_disposed_reraises():
    from plugin.framework.errors import DocumentDisposedError

    r1, r2 = MagicMock(), MagicMock()
    tool = ApplyStyle()
    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    mgr.leaveUndoContext.side_effect = DisposedException("gone")
    doc.getUndoManager.return_value = mgr
    ctx = TestingFactory.create_context(doc=doc, doc_type="writer")
    tool._apply_one = MagicMock(return_value=None)
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.writer.style_apply.next_agent_edit_undo_title", return_value="Agent Edit"):
        with pytest.raises(DocumentDisposedError):
            tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)



def test_apply_style_merge_reports_ors_capture_incomplete():
    from plugin.writer.style_apply import ApplyStyle

    rep1 = {"direct_formatting": "preserved", "preserved_char_overrides": {"CharWeight": 150}}
    rep2 = {"direct_formatting": "preserved", "capture_incomplete": True, "warning": "walk warning"}
    merged = ApplyStyle._merge_reports([rep1, rep2])
    assert merged.get("capture_incomplete") is True
    assert merged.get("warning") == "walk warning"
    assert merged.get("preserved_char_overrides") == {"CharWeight": 150}

    # Only first range sets it
    merged_first = ApplyStyle._merge_reports([rep2, rep1])
    assert merged_first.get("capture_incomplete") is True

    # Neither sets it
    merged_clean = ApplyStyle._merge_reports([rep1, {}])
    assert "capture_incomplete" not in merged_clean



def test_apply_style_suggests_call_when_single_close_match():
    style = MagicMock()
    family = _style_family({"Heading 1": style, "Text body": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    res = ApplyStyle().execute(mock_ctx, style="heading 1", target="search", old_content="Introduction")
    assert res["status"] == "error"
    assert res["code"] == "STYLE_NOT_FOUND"
    assert res.get("suggested_call") == {
        "tool": "apply_style",
        "arguments": {
            "style": "Heading 1",
            "family": "ParagraphStyles",
            "target": "search",
            "old_content": "Introduction",
            "all_matches": False,
            "clear_direct": "style_props",
        },
    }



def test_apply_style_omits_suggestion_when_old_content_exceeds_bound():
    style = MagicMock()
    family = _style_family({"Heading 1": style, "Text body": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    long_needle = "A" * 150
    res = ApplyStyle().execute(mock_ctx, style="heading 1", target="search", old_content=long_needle)
    assert res["status"] == "error"
    assert res["code"] == "STYLE_NOT_FOUND"
    assert "suggested_call" not in res



def test_apply_style_no_suggestion_when_multiple_or_no_close_matches():
    style = MagicMock()
    family = _style_family({"Heading 1": style, "Heading 2": style, "Text body": style})
    mock_ctx = _ctx_with_families(ParagraphStyles=family)

    # Multiple matches ("heading" matches Heading 1 and Heading 2)
    res = ApplyStyle().execute(mock_ctx, style="heading", target="search", old_content="Introduction")
    assert res["status"] == "error"
    assert res["code"] == "STYLE_NOT_FOUND"
    assert "suggested_call" not in res



def test_apply_style_parameter_validations():
    ctx = _style_ctx()
    tool = ApplyStyle()

    # Empty style name
    res = tool.execute(ctx, style="   ")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"

    # Invalid clear_direct value
    from types import SimpleNamespace
    from plugin.framework.tool import prepare_tool_call

    prep = prepare_tool_call(
        tool, SimpleNamespace(doc_type="writer", caller="test"), "apply_style",
        {"style": "Heading 1", "clear_direct": "invalid"},
    )
    assert prep.error is not None
    assert prep.error["code"] == "VALIDATION_ERROR"

    # clear_direct on CharacterStyles
    res = tool.execute(ctx, style="Emphasis", family="CharacterStyles", clear_direct="all")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"

    # clear_direct='all' with target='full_document'
    res = tool.execute(ctx, style="Heading 1", target="full_document", clear_direct="all")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"

    # target='search' without old_content
    res = tool.execute(ctx, style="Heading 1", target="search", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"

    # occurrence out of range
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([MagicMock()], MatchMode(True, False))):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", occurrence=5)
        assert res["status"] == "error"
        assert res["code"] == "OCCURRENCE_OUT_OF_RANGE"



def test_apply_style_undo_unavailable_and_rollback_failed():
    from plugin.doc.compound_undo import RollbackFailedError, UndoOutcome, undo_unavailable_error
    from plugin.framework.errors import format_error_payload

    r1, r2 = MagicMock(), MagicMock()
    for found in (r1, r2):
        text = MagicMock()
        text.createTextCursorByRange.return_value = MagicMock()
        found.getText.return_value = text
    tool = ApplyStyle()
    ctx = _style_ctx()
    ctx.doc.getPropertyValue.return_value = False

    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.doc.undo.commit_or_rollback", side_effect=undo_unavailable_error("style 'Heading 1'")):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)
        assert res["status"] == "error"
        assert res["code"] == "UNDO_UNAVAILABLE"

    rb = RollbackFailedError("cannot rollback", RuntimeError("boom"))
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([r1, r2], MatchMode(True, False))), \
         patch("plugin.doc.undo.commit_or_rollback", return_value=UndoOutcome(
             error=format_error_payload(rb), rollback_failure=rb
         )):
        res = tool.execute(ctx, style="Heading 1", target="search", old_content="foo", all_matches=True)
        assert res["status"] == "error"
        assert res["code"] == "ROLLBACK_FAILED"



def _font_ctx(recording=False):
    ctx = _style_ctx()
    ctx.doc.getPropertyValue.side_effect = lambda name: recording if name == "RecordChanges" else None
    return ctx



def _noncollapsed_cursor():
    cursor = MagicMock()
    cursor.isCollapsed.return_value = False
    info = cursor.getPropertySetInfo.return_value
    info.hasPropertyByName.return_value = True
    info.getPropertyByName.return_value.Attributes = 1
    return cursor



def test_style_format_text_para_back_color_rolls_back_on_unreadable_table_cell():
    cursor = _noncollapsed_cursor()
    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table.getCellNames.return_value = ["A1"]
    table.getCellByName.side_effect = RuntimeError("unreadable cell")

    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = table
    span = MagicMock()
    span.createEnumeration.return_value = enum
    cursor.getText.return_value.createTextCursorByRange.return_value = span

    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"):
        res = StyleFormatText().execute(_font_ctx(), properties={"ParaBackColor": "#FFE4C4"})
    assert res["status"] == "error"
    assert "the change was rolled back" in res["message"]



def test_style_format_text_unknown_name_changes_nothing():
    cursor = _noncollapsed_cursor()
    info = cursor.getPropertySetInfo.return_value
    info.hasPropertyByName.side_effect = lambda n: n != "CharFontSize"
    p1, p2 = MagicMock(), MagicMock()
    p1.Name = "CharHeight"
    p2.Name = "CharFontName"
    info.getProperties.return_value = [p1, p2]
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor):
        res = StyleFormatText().execute(_font_ctx(), properties={"CharWeight": 150, "CharFontSize": 12})
    assert res["status"] == "error"
    assert res["code"] == "UNKNOWN_PROPERTY"
    assert "CharFontSize" in res["message"]
    assert "Did you mean" in res["message"]
    assert "CharFontName" in res["message"]
    cursor.setPropertyValues.assert_not_called()



def test_style_format_text_read_only_name_refused():
    cursor = _noncollapsed_cursor()
    info = cursor.getPropertySetInfo.return_value
    info.getPropertyByName.return_value.Attributes = 17
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor):
        res = StyleFormatText().execute(_font_ctx(), properties={"TextTable": None})
    assert res["status"] == "error"
    assert res["code"] == "READ_ONLY_PROPERTY"
    cursor.setPropertyValues.assert_not_called()



def test_style_format_text_requires_properties_or_reset_and_no_overlap():
    res_empty = StyleFormatText().execute(_font_ctx())
    assert res_empty["status"] == "error"
    assert res_empty["code"] == "INVALID_PARAM"

    res_overlap = StyleFormatText().execute(
        _font_ctx(), properties={"CharWeight": 150}, reset=["CharWeight"]
    )
    assert res_overlap["status"] == "error"
    assert res_overlap["code"] == "INVALID_PARAM"



def test_style_format_text_invalid_color_and_para_adjust_int_are_invalid_param():
    with patch("plugin.writer.style_apply.resolve_target_cursor") as resolve:
        res_color = StyleFormatText().execute(_font_ctx(), properties={"CharColor": "reddish"})
        res_adjust = StyleFormatText().execute(_font_ctx(), properties={"ParaAdjust": 3})
    assert res_color["status"] == "error" and res_color["code"] == "INVALID_PARAM"
    assert res_adjust["status"] == "error" and res_adjust["code"] == "INVALID_PARAM"
    resolve.assert_not_called()



@pytest.mark.parametrize(("word", "expected_word", "expected_int"), [("start", "left", 0), ("end", "right", 1)])
def test_style_format_text_maps_para_adjust_start_end_to_left_right_when_enum_missing(
    word, expected_word, expected_int
):
    import sys

    runtime_exc = sys.modules["com.sun.star.uno"].RuntimeException
    cursor = _noncollapsed_cursor()
    written = {}

    def _set_values(names, values):
        for n, v in zip(names, values):
            written[n] = v

    cursor.setPropertyValues.side_effect = _set_values
    cursor.getPropertyValue.side_effect = lambda n: written.get(n)
    with (
        patch.object(sys.modules["uno"], "Enum", side_effect=runtime_exc("unknown", None)),
        patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor),
        patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"),
    ):
        res = StyleFormatText().execute(_font_ctx(), properties={"ParaAdjust": word})
    assert res["status"] == "ok"
    assert res["after"] == {"ParaAdjust": expected_word}
    cursor.setPropertyValues.assert_called_once_with(("ParaAdjust",), (expected_int,))



def test_style_format_text_collapsed_selection_refused():
    cursor = MagicMock()
    cursor.isCollapsed.return_value = True
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor):
        res = StyleFormatText().execute(_font_ctx(), properties={"CharFontName": "Arial"}, target="selection")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "select text first" in res["message"]
    cursor.setPropertyValues.assert_not_called()



def test_style_format_text_search_miss_reports_not_matched():
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=([], MatchMode(True, False))), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.writer.search_miss.build_search_not_found_response", return_value={"status": "error", "message": "not found"}):
        res = StyleFormatText().execute(
            _font_ctx(), properties={"CharFontName": "Arial"}, target="search", old_content="Missing"
        )
    assert res["status"] == "error"
    assert res["matched"] is False
    assert res["applied"] is False



def test_style_format_text_unrecorded_para_props_are_flagged():
    cursor = _noncollapsed_cursor()
    ctx = _style_ctx()
    # False initially, then True after setPropertyValue("RecordChanges", True), then False on restore.
    rec_state = [False]
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="record"):
        res = StyleFormatText().execute(ctx, properties={"CharWeight": 150, "ParaAdjust": "center"})
    assert res["status"] == "ok"
    assert res["tracked"] is True
    assert res["style_unreviewed"] is True
    assert res["pending_review"] is True
    assert res["review_mode"] == "record"
    assert "ParaAdjust" in res["warning"]
    rec_calls = [c.args for c in ctx.doc.setPropertyValue.call_args_list if c.args[0] == "RecordChanges"]
    assert rec_calls == [("RecordChanges", True), ("RecordChanges", False)]



def test_recordable_reset_values():
    from plugin.writer.style_apply import _recordable_reset_values

    cursor = MagicMock()
    defaults = {
        "CharFontName": "Liberation Serif",
        "CharStyleName": "Default Character Style",
        "CharTopBorderComplexColor": None,
        "ParaLeftMargin": 0,
    }
    cursor.getPropertyDefault.side_effect = defaults.get
    got = _recordable_reset_values(
        cursor,
        ["ParaLeftMargin", "CharStyleName", "CharTopBorderComplexColor", "CharFontName"],
    )
    assert got == {"CharStyleName": "Standard", "CharFontName": "Liberation Serif"}



def test_style_format_text_warns_when_font_not_installed():
    cursor = _noncollapsed_cursor()
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.writer.styles._installed_font_names", return_value={"liberation sans"}):
        res = StyleFormatText().execute(_font_ctx(), properties={"CharFontName": "NoSuchFontXYZ"})
        res_asian = StyleFormatText().execute(_font_ctx(), properties={"CharFontNameAsian": "NoSuchAsianXYZ"})
    assert res["status"] == "ok"
    assert "NoSuchFontXYZ" in res["warning"]
    assert res_asian["status"] == "ok"
    assert "NoSuchAsianXYZ" in res_asian["warning"]



def test_style_format_text_reset_fallback_partial_clear():
    from plugin.doc.compound_undo import UndoOutcome

    cursor = _noncollapsed_cursor()
    cursor.setPropertiesToDefault.side_effect = Exception("no XMultiPropertyStates")
    cursor.setPropertyToDefault.side_effect = [None, Exception("cannot reset")]

    def run_bracket(doc, title, mutate, **_kw):
        mutate()
        return UndoOutcome()

    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.doc.undo.commit_or_rollback", side_effect=run_bracket):
        res = StyleFormatText().execute(_font_ctx(), reset=["CharFontName", "ParaAdjust"])
    assert res["status"] == "ok"
    assert res["reset"] == ["CharFontName"]
    assert res["not_reset"] == ["ParaAdjust"]
    assert "ParaAdjust" in res["warning"]



def test_style_format_text_reset_skips_direct_value_leftovers():
    from plugin.doc.compound_undo import UndoOutcome

    cursor = _noncollapsed_cursor()
    direct_state = MagicMock()
    direct_state.value = "DIRECT_VALUE"
    cursor.getPropertyState.return_value = direct_state

    def run_bracket(doc, title, mutate, **_kw):
        mutate()
        return UndoOutcome()

    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"), \
         patch("plugin.doc.undo.commit_or_rollback", side_effect=run_bracket):
        res = StyleFormatText().execute(_font_ctx(), reset=["ParaStyleName"])
    assert res["status"] == "ok"
    assert res["applied"] is False
    assert res["reset"] == []
    assert res["not_reset"] == ["ParaStyleName"]
    assert "ParaStyleName" in res["warning"]



def test_style_format_text_warns_for_non_para_prefix_paragraph_props():
    cursor = _noncollapsed_cursor()
    ctx = _style_ctx()
    rec_state = [False]
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="record"):
        res = StyleFormatText().execute(ctx, properties={"BreakType": 4})
    assert res["status"] == "ok"
    assert res["tracked"] is False
    assert res["style_unreviewed"] is True
    assert "BreakType" in res["warning"]



def test_apply_style_character_records_in_review_mode_and_skips_collapsed():
    cursor = _noncollapsed_cursor()
    ctx = _style_ctx()
    rec_state = [False]
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor), \
         patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="record"):
        res = ApplyStyle().execute(ctx, style="Source Text", family="CharacterStyles")
    assert res["status"] == "ok"
    assert res["tracked"] is True
    assert "style_unreviewed" not in res
    assert res["pending_review"] is True
    rec_calls = [c.args for c in ctx.doc.setPropertyValue.call_args_list if c.args[0] == "RecordChanges"]
    assert rec_calls == [("RecordChanges", True), ("RecordChanges", False)]

    collapsed = MagicMock()
    collapsed.isCollapsed.return_value = True
    ctx_collapsed = _style_ctx()
    rec_collapsed = [False]
    ctx_collapsed.doc.getPropertyValue.side_effect = lambda name: rec_collapsed[0] if name == "RecordChanges" else None
    ctx_collapsed.doc.setPropertyValue.side_effect = lambda name, val: rec_collapsed.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=collapsed), \
         patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="record"):
        res_collapsed = ApplyStyle().execute(ctx_collapsed, style="Source Text", family="CharacterStyles")
    assert res_collapsed["status"] == "ok"
    assert "tracked" not in res_collapsed
    assert res_collapsed["style_unreviewed"] is True



def test_apply_style_undo_unavailable_names_the_style():
    ctx = _style_ctx()
    ctx.doc.getPropertyValue.return_value = False
    ranges = [MagicMock(), MagicMock()]
    with patch("plugin.writer.search_find.find_literal_ranges", return_value=(ranges, MatchMode(True, False))), \
         patch("plugin.writer.search_normalize.normalize_search_string_for_find", side_effect=lambda s: s), \
         patch("plugin.writer.html_import.content_has_markup", return_value=False), \
         patch("plugin.doc.compound_undo.WriterCompoundUndo.try_enter", return_value=None):
        res = ApplyStyle().execute(ctx, style="Heading 1", target="search",
                                   old_content="Title", all_matches=True)
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    assert res["message"].startswith("Cannot apply style 'Heading 1'")



def test_apply_style_merge_reports_tracked_unreviewed_and_distinct_warnings():
    merged = ApplyStyle._merge_reports([
        {"tracked": False, "warning": "First warning."},
        {"tracked": True, "style_unreviewed": True, "warning": "Second warning."},
        {"tracked": False, "warning": "First warning."},
    ])
    assert merged["tracked"] is True
    assert merged["style_unreviewed"] is True
    assert merged["warning"] == "First warning. Second warning."



def test_record_paragraph_formats_failure_and_disposal():
    from plugin.framework.errors import DocumentDisposedError

    def _empty_enum():
        e = MagicMock()
        e.hasMoreElements.return_value = False
        return e

    def _make_ctx_and_para(make_redline_exc):
        ctx = _style_ctx()
        rec = [True]
        ctx.doc.getPropertyValue.side_effect = lambda name: rec[0] if name == "RecordChanges" else None
        ctx.doc.setPropertyValue.side_effect = (
            lambda name, val: rec.__setitem__(0, val) if name == "RecordChanges" else None
        )
        para = MagicMock()
        para.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
        para.getPropertyValue.side_effect = lambda name: "Standard" if name == "ParaStyleName" else None
        para.createEnumeration.side_effect = _empty_enum

        def _para_enum():
            e = MagicMock()
            e.hasMoreElements.side_effect = [True, False]
            e.nextElement.return_value = para
            return e

        cursor = MagicMock()
        cursor.getText.return_value.createTextCursorByRange.return_value = cursor
        cursor.createEnumeration.side_effect = _para_enum

        redline_cursor = MagicMock()
        redline_cursor.isCollapsed.return_value = False
        redline_cursor.makeRedline.side_effect = make_redline_exc
        return ctx, cursor, redline_cursor

    ctx_fail, cursor_fail, redline_fail = _make_ctx_and_para(RuntimeError("refused"))
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor_fail), \
         patch("plugin.writer.style_apply.paragraph_redline_author", return_value="Alice Smith"), \
         patch("plugin.writer.paragraph_style_apply.cursor_spanning_range", return_value=redline_fail):
        res = ApplyStyle().execute(ctx_fail, style="Heading 1", target="selection", clear_direct="none")
    assert res["status"] == "ok"
    assert res["tracked"] is False
    assert res["style_unreviewed"] is True
    assert "without a tracked change" in res["warning"]

    ctx_disp, cursor_disp, redline_disp = _make_ctx_and_para(DisposedException("disposed"))
    with patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor_disp), \
         patch("plugin.writer.style_apply.paragraph_redline_author", return_value="Alice Smith"), \
         patch("plugin.writer.paragraph_style_apply.cursor_spanning_range", return_value=redline_disp):
        with pytest.raises(DocumentDisposedError):
            ApplyStyle().execute(ctx_disp, style="Heading 1", target="selection", clear_direct="none")



def test_apply_to_cursors_rollback_failure_returns_owner_dict():
    from plugin.doc.compound_undo import RollbackFailedError, UndoOutcome
    from plugin.framework.errors import format_error_payload
    from plugin.writer.style_apply import apply_to_cursors

    ctx = _style_ctx()
    rb = RollbackFailedError("undo failed", ValueError("x"))
    rb_outcome = UndoOutcome(error=format_error_payload(rb), rollback_failure=rb)
    with patch("plugin.doc.undo.commit_or_rollback", return_value=rb_outcome):
        reports, err = apply_to_cursors(ctx, MagicMock(), [MagicMock()], lambda _c: None, "style 'Heading 1'")

    assert reports == []
    assert err is not None
    assert err["code"] == "ROLLBACK_FAILED"
    assert "rolled back" not in err["message"]
    assert "undo failed" in err["message"]



@pytest.mark.parametrize(
    "kwargs",
    [
        {"properties": {"CharWeight": 150}},
        {"reset": ["CharWeight"]},
    ],
)
def test_style_format_text_caret_is_not_tracked(kwargs):
    cursor = _noncollapsed_cursor()
    cursor.isCollapsed.return_value = True
    cursor.getPropertyValue.return_value = 100
    rec_state = [False]
    ctx = _style_ctx()
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = (
        lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    )
    with (
        patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor),
        patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="record"),
    ):
        res = StyleFormatText().execute(ctx, target="beginning", **kwargs)
    assert res["status"] == "ok"
    assert res["tracked"] is False
    assert "pending_review" not in res
    assert res["style_unreviewed"] is True
    if "reset" in kwargs:
        cursor.setPropertyValues.assert_not_called()



def test_style_format_text_mixed_caret_flags_untracked_char_property():
    cursor = _noncollapsed_cursor()
    cursor.isCollapsed.return_value = True
    cursor.getPropertyValue.return_value = 100
    para = MagicMock()
    para.getPropertyValue.return_value = 0
    para.getPropertyState.return_value = MagicMock(value="DEFAULT_VALUE")
    rec_state = [False]
    ctx = _style_ctx()
    ctx.doc.getPropertyValue.side_effect = lambda name: rec_state[0] if name == "RecordChanges" else None
    ctx.doc.setPropertyValue.side_effect = (
        lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None
    )
    with (
        patch("plugin.writer.style_apply.resolve_target_cursor", return_value=cursor),
        patch("plugin.writer.style_apply.expand_to_full_paragraphs", return_value=cursor),
        patch(
            "plugin.writer.style_apply.paragraph_revert_states",
            return_value=([MagicMock(recorded=True, numbered=False)], False),
        ),
        patch("plugin.writer.style_apply.record_paragraph_formats", return_value=(1, False, [])),
        patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="record"),
    ):
        res = StyleFormatText().execute(
            ctx, target="beginning", properties={"CharWeight": 150, "ParaAdjust": "center"}
        )
    assert res["status"] == "ok"
    assert res["tracked"] is True
    assert res["pending_review"] is True
    assert res["style_unreviewed"] is True
    assert "CharWeight" in res["warning"]



def test_target_cursors_splits_locked_ranges_and_refuses_when_all_locked(monkeypatch, mock_ctx):
    from plugin.writer.html_import import EditLock

    r1, r2, c1 = MagicMock(), MagicMock(), MagicMock()
    lock = EditLock("PROTECTED_SECTION", "Locked", "locked msg")
    monkeypatch.setattr(
        style_apply.search_find,
        "find_literal_ranges",
        lambda *_a, **_kw: ([r1, r2], MatchMode(True, False)),
    )
    monkeypatch.setattr(style_apply, "cursor_spanning_range", lambda _r: c1)
    monkeypatch.setattr(style_apply, "edit_lock", lambda _doc, rng: lock if rng is r2 else None)

    cursors, err, mode, skipped, locks = style_apply.target_cursors(
        mock_ctx, {"target": "search", "old_content": "x", "all_matches": True}
    )
    assert cursors == [c1]
    assert err is None
    assert skipped == 0
    assert len(locks) == 1
    assert locks[0] == lock
    assert mode == MatchMode(True, False)

    monkeypatch.setattr(style_apply, "edit_lock", lambda _doc, _rng: lock)
    cursors_all, err_all, mode_all, skipped_all, locks_all = style_apply.target_cursors(
        mock_ctx, {"target": "search", "old_content": "x", "all_matches": True}
    )
    assert cursors_all == []
    assert locks_all == []
    assert skipped_all == 0
    assert mode_all == MatchMode(True, False)
    assert err_all == {
        "status": "error",
        "code": "PROTECTED_SECTION",
        "message": "locked msg",
        "applied": False,
        "matched": True,
        "matched_case_sensitive": True,
        "matched_folded": False,
    }
