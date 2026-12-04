# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Tests for plugin.writer.html_import_styles."""

from __future__ import annotations

from unittest.mock import MagicMock, call, patch

import pytest

from plugin.writer import html_import_styles
from plugin.tests.testing_utils import DisposedException


def test_written_heading_texts_extraction() -> None:
    """Extract untruncated, whitespace-collapsed headings with entity decoding."""
    long_title = "A" * 130
    html = f"""
    <h2>First &amp; Second</h2>
    <p data-lo-style="Heading2">Second   Paragraph   Heading</p>
    <h1>{long_title}</h1>
    <p>Body paragraph not a heading.</p>
    """
    headings = html_import_styles.written_heading_texts(html)
    assert headings == [
        "First & Second",
        "Second Paragraph Heading",
        long_title,
    ]


def test_written_heading_texts_empty_or_non_markup() -> None:
    """Plain text or empty content returns no written headings."""
    assert html_import_styles.written_heading_texts("") == []
    assert html_import_styles.written_heading_texts("plain text without tags") == []


def test_resolve_heading_links_exact_match_and_quote_preservation() -> None:
    """Exact heading matches rewrite to |outline with the original quote character and HTML escape."""
    content = '<p><a href="#Section &amp; Notes">Link 1</a> <a href=\'#Section &amp; Notes\'>Link 2</a></p>'
    headings = ["Section & Notes"]
    rewritten, diags = html_import_styles.resolve_heading_links(
        content,
        headings,
        is_bookmark=lambda _name: False,
    )
    assert diags == []
    assert rewritten == (
        '<p><a href="#Section &amp; Notes|outline">Link 1</a> '
        '<a href=\'#Section &amp; Notes|outline\'>Link 2</a></p>'
    )


def test_resolve_heading_links_leaves_suffixed_and_empty_untouched() -> None:
    """Fragments that already have a pipe suffix or are empty are left untouched without warnings."""
    content = '<p><a href="#">Empty</a> <a href="#Heading|outline">Outline</a> <a href="#Tbl|table">Table</a></p>'
    rewritten, diags = html_import_styles.resolve_heading_links(
        content,
        ["Heading", "Tbl"],
        is_bookmark=lambda _name: False,
    )
    assert diags == []
    assert rewritten == content


def test_resolve_heading_links_id_and_bookmark_exemptions() -> None:
    """Matching id/name attribute in written content or an existing bookmark prevents rewrite and warning."""
    content = (
        '<h2 id="existing-id">Title</h2>'
        '<a name="anchor-name"></a>'
        '<p><a href="#existing-id">ID link</a>'
        '<a href="#anchor-name">Name link</a>'
        '<a href="#existing-bookmark">Bookmark link</a></p>'
    )
    # Even if "existing-id" were also in headings, id takes precedence and stays unmodified
    headings = ["existing-id"]
    rewritten, diags = html_import_styles.resolve_heading_links(
        content,
        headings,
        is_bookmark=lambda name: name == "existing-bookmark",
    )
    assert diags == []
    assert rewritten == content


def test_resolve_heading_links_percent_and_entity_decoding() -> None:
    """Percent-encoded and entity-encoded href fragments match the decoded heading text."""
    content = '<p><a href="#Getting%20Started">Link 1</a> <a href="#Intro%20%26%20More">Link 2</a></p>'
    headings = ["Getting Started", "Intro & More"]
    rewritten, diags = html_import_styles.resolve_heading_links(
        content,
        headings,
        is_bookmark=lambda _name: False,
    )
    assert diags == []
    assert rewritten == (
        '<p><a href="#Getting Started|outline">Link 1</a> '
        '<a href="#Intro &amp; More|outline">Link 2</a></p>'
    )


def test_resolve_heading_links_matches_document_headings() -> None:
    """Headings existing in the document are resolved when not present in written HTML."""
    content = '<p><a href="#Existing Document Heading">Link</a></p>'
    doc_headings = ["Existing Document Heading"]
    rewritten, diags = html_import_styles.resolve_heading_links(
        content,
        doc_headings,
        is_bookmark=lambda _name: False,
    )
    assert diags == []
    assert rewritten == '<p><a href="#Existing Document Heading|outline">Link</a></p>'


def test_resolve_heading_links_miss_and_deduplication() -> None:
    """Missing link target fails to match and produces a deduplicated LINK_TARGET_NOT_FOUND diagnostic."""
    content = '<p><a href="#missing">Link 1</a> and <a href="#missing">Link 2</a></p>'
    headings = ["Overview"]
    rewritten, diags = html_import_styles.resolve_heading_links(
        content,
        headings,
        is_bookmark=lambda _name: False,
    )
    assert rewritten == content
    assert len(diags) == 1
    assert diags[0]["code"] == html_import_styles.LINK_TARGET_NOT_FOUND
    assert diags[0]["link_target"] == "#missing"


def test_resolve_heading_links_entity_in_id_exempted() -> None:
    """id attribute containing entities matches decoded fragment without warning."""
    content = '<h2 id="a&amp;b">Title</h2><p><a href="#a&amp;b">Link</a></p>'
    rewritten, diags = html_import_styles.resolve_heading_links(
        content,
        [],
        is_bookmark=lambda _name: False,
    )
    assert diags == []
    assert rewritten == content


def test_resolve_heading_links_data_id_not_matched_as_id() -> None:
    """data-id or data-name attributes are not mistaken for target id/name."""
    content = '<p data-id="target" data-name="target"><a href="#target">Link</a></p>'
    rewritten, diags = html_import_styles.resolve_heading_links(
        content,
        [],
        is_bookmark=lambda _name: False,
    )
    assert rewritten == content
    assert len(diags) == 1
    assert diags[0]["code"] == html_import_styles.LINK_TARGET_NOT_FOUND
    assert diags[0]["link_target"] == "#target"


def test_resolve_heading_links_deduplicates_encoded_and_plain_fragment() -> None:
    """Distinct encoded representations of the same target fragment deduplicate to one warning."""
    content = '<p><a href="#My%20Heading">Link 1</a> and <a href="#My Heading">Link 2</a></p>'
    rewritten, diags = html_import_styles.resolve_heading_links(
        content,
        [],
        is_bookmark=lambda _name: False,
    )
    assert rewritten == content
    assert len(diags) == 1
    assert diags[0]["link_target"] == "#My Heading"


def test_attach_math_objects_all_ok_attaches_list() -> None:
    ok_res = {"status": "ok", "message": "Done"}
    entries = [
        {"kind": "tex", "display_block": False, "snippet": "a", "ok": True},
        {"kind": "mml", "display_block": True, "snippet": "<math></math>", "ok": True},
    ]
    res = html_import_styles.attach_write_report(ok_res, html_import_styles.WriteReport(math=entries))
    assert res["status"] == "ok"
    assert res["math_objects"] == entries
    assert "warnings" not in res


def test_attach_math_objects_any_failure_is_math_import_failed_warning() -> None:
    entries = [
        {"kind": "tex", "display_block": False, "snippet": "a", "ok": True},
        {
            "kind": "tex",
            "display_block": True,
            "snippet": r"\sqrt{",
            "ok": False,
            "error": "NoAvailableTokensError",
        },
    ]
    ok_res = {"status": "ok", "message": "Done", "paragraph_count": 2}
    res = html_import_styles.attach_write_report(ok_res, html_import_styles.WriteReport(math=entries))
    assert res["status"] == "ok"
    assert res["paragraph_count"] == 2
    assert res["math_objects"] == entries
    assert "warnings" in res
    assert len(res["warnings"]) == 1
    diag = res["warnings"][0]
    assert diag["code"] == html_import_styles.MATH_IMPORT_FAILED
    assert r"\sqrt{" in diag["message"]
    assert "NoAvailableTokensError" in diag["message"]

    err_res = {"status": "error", "message": "Failed"}
    assert html_import_styles.attach_write_report(err_res, html_import_styles.WriteReport(math=entries)) == err_res


def test_attach_math_objects_distinguishes_lost_position_from_conversion_failure() -> None:
    lost_entry = {
        "kind": "tex",
        "display_block": True,
        "snippet": "x^2",
        "ok": False,
        "error": html_import_styles.MATH_POSITION_LOST,
    }
    res_lost = html_import_styles.attach_write_report(
        {"status": "ok", "message": "Done"},
        html_import_styles.WriteReport(math=[lost_entry]),
    )
    assert len(res_lost["warnings"]) == 1
    diag_lost = res_lost["warnings"][0]
    assert diag_lost["code"] == html_import_styles.MATH_IMPORT_FAILED
    assert "x^2" in diag_lost["message"]
    assert "[Math import failed]" not in diag_lost["message"]

    mixed_entries = [
        {"kind": "tex", "display_block": False, "snippet": "a", "ok": True},
        {
            "kind": "tex",
            "display_block": True,
            "snippet": r"\sqrt{",
            "ok": False,
            "error": "NoAvailableTokensError",
        },
        lost_entry,
    ]
    res_mixed = html_import_styles.attach_write_report(
        {"status": "ok", "message": "Done"},
        html_import_styles.WriteReport(math=mixed_entries),
    )
    assert res_mixed["math_objects"] == mixed_entries
    assert len(res_mixed["warnings"]) == 1
    diag_mixed = res_mixed["warnings"][0]
    assert diag_mixed["code"] == html_import_styles.MATH_IMPORT_FAILED
    assert r"\sqrt{" in diag_mixed["message"]
    assert "NoAvailableTokensError" in diag_mixed["message"]
    assert "x^2" in diag_mixed["message"]
    assert "[Math import failed]" in diag_mixed["message"]


def test_attach_write_report_style_skip_builds_diagnostic_and_message() -> None:
    """A partial-match style skip with a token builds a diagnostic, suggested call, and updates message."""
    from plugin.framework.errors import suggest_call

    cb_calls: list[tuple[str, int]] = []

    def fake_suggest(token: str, total_matches: int):
        cb_calls.append((token, total_matches))
        return suggest_call("apply_style", style=token, all_matches=True)

    report = html_import_styles.WriteReport(
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
        style_tokens=["Heading2"],
    )
    res = {"status": "ok", "message": "Replaced 2 occurrence(s)."}
    out = html_import_styles.attach_write_report(
        res,
        report,
        total_matches=2,
        suggest_style_fix=fake_suggest,
    )
    assert cb_calls == [("Heading2", 2)]
    assert "warnings" in out
    assert len(out["warnings"]) == 1
    diag = out["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert diag["matches_skipped"] == 1
    assert diag["matches_total"] == 2
    assert diag["suggested_call"] == suggest_call("apply_style", style="Heading2", all_matches=True)
    assert out["message"] == f"Replaced 2 occurrence(s). {diag['message']}"


def test_attach_write_report_skip_without_style_token_only_explains_para() -> None:
    """When content declares no data-lo-style token, a style skip only explains data-lo-para."""
    cb_called = False

    def fake_suggest(_token: str, _total: int):
        nonlocal cb_called
        cb_called = True
        return None

    report = html_import_styles.WriteReport(
        unapplied_para=["margin-left"],
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
    )
    res = {"status": "ok", "message": "Inserted content."}
    out = html_import_styles.attach_write_report(
        res,
        report,
        total_matches=1,
        suggest_style_fix=fake_suggest,
    )
    assert not cb_called
    assert "warnings" in out
    assert len(out["warnings"]) == 1
    diag = out["warnings"][0]
    assert diag["code"] == "PARA_IGNORED_PARTIAL_MATCH"
    assert out["message"] == "Inserted content."


@pytest.mark.parametrize(
    ("list_tokens", "expected_subject"),
    [
        (["Numbering 123"], "data-lo-list='Numbering 123' was not applied"),
        (["Numbering 123", "Bullet 1"], "data-lo-list was not applied"),
    ],
)
def test_attach_write_report_style_skip_with_list_style_only(
    list_tokens: list[str], expected_subject: str
) -> None:
    """A partial-match skip with only data-lo-list emits STYLE_IGNORED_PARTIAL_MATCH for style_format_text."""
    cb_called = False

    def fake_suggest(_token: str, _total: int):
        nonlocal cb_called
        cb_called = True
        return None

    report = html_import_styles.WriteReport(
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
        list_style_tokens=list_tokens,
    )
    out = html_import_styles.attach_write_report(
        {"status": "ok", "message": "Replaced 1 occurrence(s)."},
        report,
        total_matches=1,
        suggest_style_fix=fake_suggest,
    )
    assert not cb_called
    assert len(out["warnings"]) == 1
    diag = out["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert expected_subject in diag["message"]
    assert "style_format_text" in diag["message"]
    assert "NumberingStyleName" in diag["message"]
    assert "apply_style" not in diag["message"]
    assert "suggested_call" not in diag
    assert out["message"] == f"Replaced 1 occurrence(s). {diag['message']}"


def test_attach_write_report_style_skip_with_both_style_and_list_tokens() -> None:
    """When both data-lo-style and data-lo-list are dropped, both attributes are named."""
    from plugin.framework.errors import suggest_call

    report = html_import_styles.WriteReport(
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
        style_tokens=["Heading2"],
        list_style_tokens=["Numbering 123"],
    )
    out = html_import_styles.attach_write_report(
        {"status": "ok", "message": "Replaced 1 occurrence(s)."},
        report,
        total_matches=1,
        suggest_style_fix=lambda token, _total: suggest_call("apply_style", style=token),
    )
    diag = out["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert "data-lo-style='Heading2' and data-lo-list='Numbering 123' were not applied" in diag["message"]
    assert diag["suggested_call"] == suggest_call("apply_style", style="Heading2")


def test_attach_write_report_links_retargeted_and_stale_links() -> None:
    report = html_import_styles.WriteReport(
        links_retargeted=3,
        stale_links={"#Old|outline": "field", "#Gone|outline": "no_heading"},
    )
    out = html_import_styles.attach_write_report({"status": "ok", "message": "Done."}, report)
    assert out["links_retargeted"] == 3
    warnings = out["warnings"]
    assert [(w["code"], w["link_target"]) for w in warnings] == [
        ("LINK_TARGET_STALE", "#Old|outline"),
        ("LINK_TARGET_STALE", "#Gone|outline"),
    ]
    assert "field" in warnings[0]["message"]
    assert "field" not in warnings[1]["message"]


def test_write_report_extend_preserves_order_and_unions_tokens() -> None:
    """extend concatenates unapplied_para, style_skips, math and unions style_tokens preserving order."""
    r1 = html_import_styles.WriteReport(
        unapplied_para=["color", "margin-top"],
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
        style_tokens=["Heading1", "Heading2"],
        list_style_tokens=["Numbering 123"],
        math=[{"snippet": "a", "ok": True}],
        formatting=html_import_styles.FORMATTING_FLATTENED,
    )
    r2 = html_import_styles.WriteReport(
        unapplied_para=["margin-bottom", "color"],
        style_skips=["STYLE_IGNORED_PARTIAL_MATCH"],
        style_tokens=["Heading2", "Heading3", "Heading1"],
        list_style_tokens=["Numbering 123", "Bullet 1"],
        math=[{"snippet": "b", "ok": False}],
        formatting=html_import_styles.FORMATTING_KEPT,
    )
    r1.extend(r2)
    assert r1.unapplied_para == ["color", "margin-top", "margin-bottom", "color"]
    assert r1.style_skips == ["STYLE_IGNORED_PARTIAL_MATCH", "STYLE_IGNORED_PARTIAL_MATCH"]
    assert r1.style_tokens == ["Heading1", "Heading2", "Heading3"]
    assert r1.list_style_tokens == ["Numbering 123", "Bullet 1"]
    assert r1.math == [{"snippet": "a", "ok": True}, {"snippet": "b", "ok": False}]
    assert r1.formatting == html_import_styles.FORMATTING_FLATTENED

    kept = html_import_styles.WriteReport()
    kept.extend(html_import_styles.WriteReport(formatting=html_import_styles.FORMATTING_REMAPPED))
    assert kept.formatting == html_import_styles.FORMATTING_REMAPPED


@pytest.mark.parametrize(
    ("initial", "sequence", "expected"),
    [
        (
            html_import_styles.FORMATTING_UNCHANGED,
            (html_import_styles.FORMATTING_UNCHANGED, html_import_styles.FORMATTING_KEPT),
            html_import_styles.FORMATTING_KEPT,
        ),
        (
            html_import_styles.FORMATTING_UNCHANGED,
            (html_import_styles.FORMATTING_KEPT, html_import_styles.FORMATTING_UNCHANGED),
            html_import_styles.FORMATTING_KEPT,
        ),
        (
            html_import_styles.FORMATTING_UNCHANGED,
            (html_import_styles.FORMATTING_UNCHANGED, html_import_styles.FORMATTING_FLATTENED),
            html_import_styles.FORMATTING_FLATTENED,
        ),
        (
            html_import_styles.FORMATTING_UNCHANGED,
            (html_import_styles.FORMATTING_FLATTENED, html_import_styles.FORMATTING_KEPT),
            html_import_styles.FORMATTING_FLATTENED,
        ),
    ],
)
def test_write_report_note_formatting_precedence(
    initial: html_import_styles.FormattingOutcome,
    sequence: tuple[html_import_styles.FormattingOutcome, ...],
    expected: html_import_styles.FormattingOutcome,
) -> None:
    report = html_import_styles.WriteReport(formatting=initial)
    for outcome in sequence:
        report.note_formatting(outcome)
    assert report.formatting == expected


def test_formatting_outcome_policy_owner() -> None:
    from plugin.framework.errors import ToolExecutionError

    # raise_if_formatting_remapped raises only on FORMATTING_REMAPPED.
    for other in (
        html_import_styles.FORMATTING_KEPT,
        html_import_styles.FORMATTING_FLATTENED,
        html_import_styles.FORMATTING_RESET,
        html_import_styles.FORMATTING_UNCHANGED,
    ):
        html_import_styles.raise_if_formatting_remapped(
            other, subject="footnote at index 0", tool_name="footnote_edit", keep_hint="Keep words,"
        )
    with pytest.raises(ToolExecutionError) as exc_info:
        html_import_styles.raise_if_formatting_remapped(
            html_import_styles.FORMATTING_REMAPPED,
            subject="footnote at index 0",
            tool_name="footnote_edit",
            keep_hint="Keep words,",
        )
    assert exc_info.value.code == "RICH_CONTENT_NOT_SUPPORTED"

    # apply_formatting_outcome: message-based tools (apply_content / footnote_edit).
    kept_msg: dict[str, object] = {"status": "ok", "message": "Done."}
    html_import_styles.apply_formatting_outcome(
        kept_msg, html_import_styles.FORMATTING_KEPT, claim_preserved=True
    )
    assert kept_msg["message"] == "Done. (formatting preserved)"

    remapped_msg: dict[str, object] = {"status": "ok", "message": "Done."}
    html_import_styles.apply_formatting_outcome(
        remapped_msg, html_import_styles.FORMATTING_REMAPPED, claim_preserved=True
    )
    assert remapped_msg["message"] == "Done." + html_import_styles.REMAPPED_WARNING

    reset_msg: dict[str, object] = {"status": "ok", "message": "Done."}
    html_import_styles.apply_formatting_outcome(
        reset_msg, html_import_styles.FORMATTING_RESET, claim_preserved=True
    )
    assert reset_msg["message"] == "Done." + html_import_styles.CELL_RESET_WARNING

    flat_msg: dict[str, object] = {"status": "ok", "message": "Done."}
    html_import_styles.apply_formatting_outcome(flat_msg, html_import_styles.FORMATTING_FLATTENED)
    assert flat_msg["message"] == "Done." + html_import_styles.FLATTENED_WARNING

    # apply_formatting_outcome: structured tools without message (table_set_cell).
    remapped_cell: dict[str, object] = {"status": "ok", "cell": "A1"}
    html_import_styles.apply_formatting_outcome(remapped_cell, html_import_styles.FORMATTING_REMAPPED)
    assert remapped_cell["warnings"] == [html_import_styles.REMAPPED_WARNING.strip()]

    flat_cell: dict[str, object] = {"status": "ok", "cell": "A1"}
    html_import_styles.apply_formatting_outcome(flat_cell, html_import_styles.FORMATTING_FLATTENED)
    assert flat_cell["warnings"] == [html_import_styles.FLATTENED_WARNING.strip()]

    reset_cell: dict[str, object] = {"status": "ok", "cell": "A1"}
    html_import_styles.apply_formatting_outcome(reset_cell, html_import_styles.FORMATTING_RESET)
    assert reset_cell["warnings"] == [html_import_styles.CELL_RESET_WARNING.strip()]

    kept_cell: dict[str, object] = {"status": "ok", "cell": "A1"}
    html_import_styles.apply_formatting_outcome(kept_cell, html_import_styles.FORMATTING_KEPT)
    assert "warnings" not in kept_cell

    # WriteReport.note_formatting treats FORMATTING_RESET as stronger than KEPT.
    rep = html_import_styles.WriteReport(formatting=html_import_styles.FORMATTING_KEPT)
    rep.note_formatting(html_import_styles.FORMATTING_RESET)
    assert rep.formatting == html_import_styles.FORMATTING_RESET

    # Error payloads are left untouched.
    err: dict[str, object] = {"status": "error", "message": "Failed."}
    html_import_styles.apply_formatting_outcome(err, html_import_styles.FORMATTING_FLATTENED)
    assert err == {"status": "error", "message": "Failed."}


def test_decode_complete_character_references_only_decodes_with_semicolon() -> None:
    decode = html_import_styles.decode_complete_character_references
    assert decode("&sect 2o &amp;lt;") == "&sect 2o &lt;"
    assert decode("&amp; &quot; &#36; &#x24;") == '& " $ $'
    assert decode("&not covered") == "&not covered"


def test_nested_blocks_share_one_style_slot():
    """<blockquote><p> and <li><p> are ONE Writer paragraph: two slots shifted every later style
    ("2. DO DIREITO" lost its heading) and the leftover ones hit old text (relatos #35/#40)."""
    from plugin.writer.html_import_styles import extract_block_lo_styles

    html = ('<h1 data-lo-style="Heading1">T</h1>'
            '<blockquote><p data-lo-style="Quotations">q</p></blockquote>'
            '<ul><li><p data-lo-style="Standard">a</p></li><li><p data-lo-style="Standard">b</p></li></ul>'
            '<h2 data-lo-style="Heading2">D</h2>')
    res = extract_block_lo_styles(html)
    assert [r.style for r in res.records] == ["Heading1", "Quotations", "Standard", "Standard", "Heading2"]
    assert "data-lo-style" not in res.html


def test_second_block_inside_a_block_gets_its_own_slot():
    from plugin.writer.html_import_styles import extract_block_lo_styles

    res = extract_block_lo_styles(
        '<li data-lo-style="List"><p>a</p><p data-lo-style="Standard">b</p></li><p data-lo-style="Standard">c</p>')
    assert [r.style for r in res.records] == ["List", "Standard", "Standard"]


def test_block_styles_stop_at_the_end_of_the_import():
    """More styles than imported paragraphs must not style the text after the import (the old
    text a full_document had just deleted: its Delete turned into a Format change)."""

    text = MagicMock()
    walk_cur = MagicMock()
    starts = [0, 1, 2, 3]
    pos = [0]

    def get_start():
        return starts[min(pos[0], len(starts) - 1)]

    def goto_next(expand):
        pos[0] += 1
        return pos[0] < len(starts)

    walk_cur.getStart.side_effect = get_start
    walk_cur.gotoNextParagraph.side_effect = goto_next
    text.createTextCursorByRange.return_value = walk_cur

    end = 2  # the parked cursor sits where paragraph 2 starts
    text.compareRegionStarts.side_effect = lambda a, b: 1 if a < b else (0 if a == b else -1)
    start_cursor = MagicMock()
    with patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char") as apply:
        html_import_styles.apply_block_lo_styles(
            MagicMock(),
            text,
            start_cursor,
            [html_import_styles.BlockRecord(style=s) for s in ("Heading1", "Standard", "Standard", "Heading2")],
            end=end,
        )
    assert apply.call_count == 2


def test_apply_block_lo_styles_token_cache_reads_element_names_once():
    model = MagicMock()
    fam = MagicMock()
    fam.getElementNames.return_value = ["Heading 1", "Standard"]
    fam.hasByName.return_value = True
    model.getStyleFamilies.return_value.getByName.return_value = fam

    text = MagicMock()
    walk_cur = MagicMock()
    walk_cur.gotoNextParagraph.side_effect = [True, False]
    text.createTextCursorByRange.return_value = walk_cur

    with patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char") as apply:
        html_import_styles.apply_block_lo_styles(
            model,
            text,
            MagicMock(),
            [html_import_styles.BlockRecord(style="Heading1"), html_import_styles.BlockRecord(style="Heading1")],
        )
    fam.getElementNames.assert_called_once()
    assert apply.call_count == 2
    assert apply.call_args_list[0].args[2] == "Heading 1"
    assert apply.call_args_list[1].args[2] == "Heading 1"


def test_apply_block_lo_styles_exact_wins_and_ambiguous_compact_resolves_to_standard():
    model = MagicMock()
    fam = MagicMock()
    # Exact name wins before compact matching so colliding pairs ("Heading 1" + "Heading1")
    # both round-trip, while an ambiguous compact token with no exact match ("AB" for "A B"
    # and "A  B") still falls back to "Standard".
    fam.getElementNames.return_value = ["Heading1", "Heading 1", "A B", "A  B", "Standard"]
    fam.hasByName.return_value = True
    model.getStyleFamilies.return_value.getByName.return_value = fam

    for token, want in (("Heading1", "Heading1"), ("Heading 1", "Heading 1"), ("A B", "A B"), ("A  B", "A  B"), ("AB", "Standard")):
        text = MagicMock()
        walk_cur = MagicMock()
        walk_cur.gotoNextParagraph.return_value = False
        text.createTextCursorByRange.return_value = walk_cur
        misses: list[html_import_styles.StyleTokenMiss] = []
        with patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char") as apply:
            html_import_styles.apply_block_lo_styles(
                model, text, MagicMock(), [html_import_styles.BlockRecord(style=token)], misses_out=misses
            )
        assert apply.call_args.args[2] == want, (token, apply.call_args.args[2])
        if token == "AB":
            assert misses == [
                html_import_styles.StyleTokenMiss("data-lo-style", "AB", "AMBIGUOUS_NAME", ("A B", "A  B"))
            ]
        else:
            assert misses == [], (token, misses)


def test_apply_block_lo_styles_unknown_token_resolves_to_standard():
    model = MagicMock()
    fam = MagicMock()
    fam.getElementNames.return_value = ["Standard"]
    fam.hasByName.return_value = False
    model.getStyleFamilies.return_value.getByName.return_value = fam

    text = MagicMock()
    walk_cur = MagicMock()
    walk_cur.getPropertyValue.return_value = None
    walk_cur.gotoNextParagraph.return_value = False
    text.createTextCursorByRange.return_value = walk_cur

    misses: list[html_import_styles.StyleTokenMiss] = []
    with patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char") as apply:
        html_import_styles.apply_block_lo_styles(
            model, text, MagicMock(), [html_import_styles.BlockRecord(style="Nope")], misses_out=misses,
        )
    assert apply.call_args.args[2] == "Standard"
    assert misses == [
        html_import_styles.StyleTokenMiss("data-lo-style", "Nope", "STYLE_NOT_FOUND", ())
    ]


def test_apply_block_lo_styles_skips_when_style_already_matches():
    model = MagicMock()
    fam = MagicMock()
    fam.getElementNames.return_value = ["Heading 1", "Standard"]
    fam.hasByName.return_value = True
    model.getStyleFamilies.return_value.getByName.return_value = fam

    text = MagicMock()
    walk_cur = MagicMock()
    walk_cur.getPropertyValue.return_value = "Heading 1"
    walk_cur.gotoNextParagraph.return_value = False
    text.createTextCursorByRange.return_value = walk_cur

    with patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char") as apply:
        res = html_import_styles.apply_block_lo_styles(
            model, text, MagicMock(), [html_import_styles.BlockRecord(style="Heading1")],
        )
    apply.assert_not_called()
    assert res == []


@pytest.mark.parametrize(
    "value, value_2",
    [
        pytest.param('<div data-lo-style="Standard">Pelotas.</div><div><p data-lo-style="Standard">Adv</p></div>', "Standard", id="test_styled_div_is_a_slot_and_plain_div_is_not"),
        pytest.param('<p data-lo-style="Standard">a<p data-lo-style="Heading2">b</p>', "Heading2", id="test_omitted_paragraph_end_tag_does_not_nest_the_next_block"),
    ],
)
def test_styled_div_is_a_slot_and_plain_div_is_not(value, value_2):
    from plugin.writer.html_import_styles import extract_block_lo_styles

    res = extract_block_lo_styles(value)
    assert [r.style for r in res.records] == ["Standard", value_2]


def test_parse_data_lo_para_text_align_center():
    from plugin.writer.html_import_styles import parse_data_lo_para

    props, dropped = parse_data_lo_para("text-align:center")
    assert props == {"text-align": ("ParaAdjust", 3)}
    assert dropped == []


def test_apply_block_lo_styles_returns_failures():
    """apply_block_lo_styles returns property names for dropped, failed, or unreached slots."""
    model = MagicMock()
    model.getStyleFamilies.return_value.getByName.return_value = None

    text = MagicMock()
    walk_cur = MagicMock()
    # Fails on the first paragraph advance so the second slot is unreached
    walk_cur.gotoNextParagraph.return_value = False

    para_cur = MagicMock()
    para_el = MagicMock()
    # Raises on setPropertyValue so the applied property fails
    para_el.setPropertyValue.side_effect = RuntimeError("locked")
    para_cur.createEnumeration.return_value.hasMoreElements.return_value = True
    para_cur.createEnumeration.return_value.nextElement.return_value = para_el
    text.createTextCursorByRange.side_effect = [walk_cur, para_cur]

    failed = html_import_styles.apply_block_lo_styles(
        model,
        text,
        MagicMock(),
        [
            html_import_styles.BlockRecord(para="margin-left:2cm; font-size:12pt"),
            html_import_styles.BlockRecord(para="text-align:right"),
        ],
    )
    # font-size dropped by parser, margin-left failed at runtime, text-align unreached
    assert failed == ["font-size", "margin-left", "text-align"]
    para_el.setPropertyValue.assert_called()


def test_parse_data_lo_para_margins():
    from plugin.writer.html_import_styles import parse_data_lo_para

    props_left, dropped_left = parse_data_lo_para("margin-left:3.25cm")
    assert props_left == {"margin-left": ("ParaLeftMargin", 3250)}
    assert dropped_left == []

    props_right, dropped_right = parse_data_lo_para("margin-right:1in")
    assert props_right == {"margin-right": ("ParaRightMargin", 2540)}
    assert dropped_right == []


def test_parse_data_lo_para_background_color():
    from plugin.writer.html_import_styles import parse_data_lo_para

    props_hex, dropped_hex = parse_data_lo_para("background-color:#ffe4c4")
    assert props_hex == {"background-color": ("ParaBackColor", 0xFFE4C4)}
    assert dropped_hex == []

    props_trans, dropped_trans = parse_data_lo_para("background-color:transparent")
    assert props_trans == {"background-color": ("ParaBackColor", -1)}
    assert dropped_trans == []


def test_parse_data_lo_para_vertical_margins_and_indent():
    from plugin.writer.html_import_styles import parse_data_lo_para

    props, dropped = parse_data_lo_para("margin-top:0.5cm; margin-bottom:12pt; text-indent:-0.5cm")
    assert props == {
        "margin-top": ("ParaTopMargin", 500),
        "margin-bottom": ("ParaBottomMargin", 423),
        "text-indent": ("ParaFirstLineIndent", -500),
    }
    assert dropped == []


class _FakeLineSpacing:
    """Stands in for com.sun.star.style.LineSpacing (pytest has no real UNO structs)."""

    def __init__(self) -> None:
        self.Mode = 0
        self.Height = 0


@pytest.mark.parametrize(
    ("css", "mode", "height"),
    [
        pytest.param("line-height:150%", 0, 150, id="percent_is_proportional"),
        pytest.param("line-height:115.4%", 0, 115, id="percent_rounds"),
        pytest.param("line-height:normal", 0, 100, id="normal_is_single"),
        pytest.param("line-height:0.5cm", 3, 500, id="length_is_fixed"),
    ],
)
def test_parse_data_lo_para_line_height(monkeypatch, css, mode, height):
    from plugin.writer import styles
    from plugin.writer.html_import_styles import parse_data_lo_para

    # setitem on __dict__ (not setattr) so undo removes the attribute instead of leaving a
    # materialised MagicMock child; other tests check that createUnoStruct is absent.
    monkeypatch.setitem(styles.uno.__dict__, "createUnoStruct", lambda _name: _FakeLineSpacing())
    props, dropped = parse_data_lo_para(css)
    assert dropped == []
    uno_prop, spacing = props["line-height"]
    assert uno_prop == "ParaLineSpacing"
    assert (spacing.Mode, spacing.Height) == (mode, height)


@pytest.mark.parametrize("value", ["tall", "0cm", "-1cm", "%", "0%", "0.0%"])
def test_parse_data_lo_para_bad_line_height_is_dropped(value):
    from plugin.writer.html_import_styles import parse_data_lo_para

    props, dropped = parse_data_lo_para("line-height:%s" % value)
    assert props == {}
    assert dropped == ["line-height"]


def test_every_read_para_name_has_a_writer_or_is_listed_read_only():
    """Every CSS name the read side emits in data-lo-para is either written or listed.

    A property added to the read table without a writer would otherwise only show up as
    one more warning; this makes it a test failure that forces a decision.
    """
    from plugin.writer import xhtml_style_postprocess

    read_names = xhtml_style_postprocess.READ_PARA_NAMES
    writers = set(html_import_styles._para_writers())
    read_only = html_import_styles._READ_ONLY_PARA_NAMES
    assert not writers & read_only
    assert read_names - writers - read_only == set()
    assert writers <= read_names, "a writer for a name reads never emit cannot round-trip"


def test_round_trip_read_fodt_autostyle_value():
    from plugin.writer import html_import_styles
    from plugin.writer.xhtml_style_postprocess import parse_fodt_autostyles

    fodt = """<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0">
 <office:automatic-styles>
  <style:style style:name="P2" style:family="paragraph" style:parent-style-name="Standard">
   <style:paragraph-properties fo:margin-left="3.25cm" fo:text-indent="0cm" fo:text-align="start"/>
  </style:style>
 </office:automatic-styles>
</office:document>"""
    emitted = parse_fodt_autostyles(fodt)[1]["P2"]
    assert emitted == "margin-left:3.25cm; text-indent:0cm; text-align:left"

    props, dropped = html_import_styles.parse_data_lo_para(emitted)
    assert props == {
        "margin-left": ("ParaLeftMargin", 3250),
        "text-indent": ("ParaFirstLineIndent", 0),
        "text-align": ("ParaAdjust", 0),
    }
    assert dropped == []

    html = f'<p data-lo-para="{emitted}">Clause text</p>'
    extracted = html_import_styles.extract_block_lo_styles(html)
    assert extracted.html == "<p>Clause text</p>"
    assert [r.para for r in extracted.records] == [emitted]

    model = MagicMock()
    fam = MagicMock()
    fam.getElementNames.return_value = ["Standard"]
    model.getStyleFamilies.return_value.getByName.return_value = fam

    text = MagicMock()
    walk_cur = MagicMock()
    walk_cur.getPropertyValue.return_value = "Standard"
    walk_cur.gotoNextParagraph.return_value = False

    para_cur = MagicMock()
    para_cur.createEnumeration.return_value.hasMoreElements.return_value = True
    text.createTextCursorByRange.side_effect = [walk_cur, para_cur]

    failed = html_import_styles.apply_block_lo_styles(
        model, text, MagicMock(), extracted.records
    )
    assert failed == []
    para_el = para_cur.createEnumeration.return_value.nextElement.return_value
    para_el.setPropertyValue.assert_has_calls([
        call("ParaLeftMargin", 3250),
        call("ParaFirstLineIndent", 0),
        call("ParaAdjust", 0),
    ], any_order=True)


@pytest.mark.parametrize(
    "para_decl, has_para_el, expected_failed, expected_para_calls_fn",
    [
        pytest.param(
            "background-color:#ffe4c4",
            True,
            [],
            lambda solid, _none: [call("FillColor", 0xFFE4C4), call("FillStyle", solid)],
            id="solid_color",
        ),
        pytest.param(
            "text-align:justify; background-color:#ffe4c4",
            True,
            [],
            lambda solid, _none: [call("ParaAdjust", 2), call("FillColor", 0xFFE4C4), call("FillStyle", solid)],
            id="solid_and_align",
        ),
        pytest.param(
            "background-color:transparent",
            True,
            [],
            lambda _solid, none: [call("FillStyle", none)],
            id="transparent",
        ),
        pytest.param(
            "background-color:#ffe4c4",
            False,
            ["background-color"],
            lambda _solid, _none: [],
            id="missing_para_obj",
        ),
    ],
)
def test_apply_block_lo_styles_background_color(para_decl, has_para_el, expected_failed, expected_para_calls_fn):
    model = MagicMock()
    fam = MagicMock()
    fam.getElementNames.return_value = ["Standard"]
    model.getStyleFamilies.return_value.getByName.return_value = fam

    text = MagicMock()
    walk_cur = MagicMock()
    walk_cur.getPropertyValue.return_value = "Standard"
    walk_cur.gotoNextParagraph.return_value = False

    para_cur = MagicMock()
    text.createTextCursorByRange.side_effect = [walk_cur, para_cur]

    para_el = MagicMock()
    if has_para_el:
        penum = MagicMock()
        penum.hasMoreElements.side_effect = [True, False]
        penum.nextElement.return_value = para_el
        para_cur.createEnumeration.return_value = penum
    else:
        # The paragraph cursor enumerates nothing, so there is no paragraph to format.
        para_cur.createEnumeration.return_value.hasMoreElements.return_value = False

    import uno

    solid_style = uno.Enum("com.sun.star.drawing.FillStyle", "SOLID")
    none_style = uno.Enum("com.sun.star.drawing.FillStyle", "NONE")

    failed = html_import_styles.apply_block_lo_styles(
        model, text, MagicMock(), [html_import_styles.BlockRecord(para=para_decl)]
    )
    assert failed == expected_failed

    expected_calls = expected_para_calls_fn(solid_style, none_style)
    para_el.setPropertyValue.assert_has_calls(expected_calls, any_order=True)
    # Paragraph formatting and fill properties belong on the paragraph element, never on the cursor.
    cursor_set_props = {c.args[0] for c in para_cur.setPropertyValue.call_args_list}
    assert cursor_set_props.isdisjoint({"FillStyle", "ParaBackColor", "ParaAdjust"})


def test_declared_para_names_flattens_lists_in_order_and_skips_none():
    """Unapplied declarations are reported in document order across all lists; blocks
    without data-lo-para (None) and empty strings contribute nothing."""
    from plugin.writer.html_import_styles import declared_para_names

    assert declared_para_names(
        ["margin-left:1cm; text-align:center", None, ""],
        ["color:#ff0000"],
    ) == ["margin-left", "text-align", "color"]
    assert declared_para_names([]) == []


def test_parse_data_lo_para_duplicate_properties_keeps_first():
    from plugin.writer.html_import_styles import parse_data_lo_para

    props, dropped = parse_data_lo_para("margin-left:1cm; margin-left:2cm; text-align:center; text-align:right")
    assert props == {
        "margin-left": ("ParaLeftMargin", 1000),
        "text-align": ("ParaAdjust", 3),
    }
    assert dropped == []


def test_extractor_handles_data_lo_para():
    from plugin.writer.html_import_styles import extract_block_lo_styles

    html = ('<blockquote data-lo-style="Quotations">'
            '<p data-lo-para="margin-left:1cm">Indented quote</p>'
            '</blockquote>'
            '<p data-lo-para="text-align:right">Only para</p>')
    res = extract_block_lo_styles(html)
    assert "data-lo-para" not in res.html
    assert "data-lo-style" not in res.html
    assert [r.style for r in res.records] == ["Quotations", None]
    assert [r.para for r in res.records] == ["margin-left:1cm", "text-align:right"]
    assert res.skipped_para == []


def test_apply_block_lo_styles_cursor_walk_no_prefix_enumeration():
    text = MagicMock()
    next_calls = []
    text.createEnumeration.return_value.hasMoreElements.side_effect = lambda: True
    text.createEnumeration.return_value.nextElement.side_effect = lambda: next_calls.append(1) or MagicMock()

    cur = MagicMock()
    walk_cur = MagicMock()
    text.createTextCursorByRange.return_value = walk_cur
    walk_cur.gotoNextParagraph.return_value = False

    html_import_styles.apply_block_lo_styles(
        MagicMock(), text, cur, [html_import_styles.BlockRecord(style="Heading1")]
    )

    assert len(next_calls) == 0, "createEnumeration should not be called when cursor is provided"
    walk_cur.gotoStartOfParagraph.assert_called_once_with(False)


def test_resolve_paragraph_style_token_fallback_and_disposal():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.html_import_styles import resolve_paragraph_style_token

    # (i) Case-insensitive fallback
    fam = MagicMock()
    names = ("Heading 1", "Standard")
    fam.getElementNames.return_value = names
    fam.hasByName.return_value = True
    assert resolve_paragraph_style_token(fam, "heading 1", element_names=names) == ("Heading 1", None)

    # (ii) Unknown fallback
    fam.hasByName.return_value = False
    resolved, miss = resolve_paragraph_style_token(fam, "heading 1", element_names=names)
    assert resolved == "Standard"
    assert miss is not None and miss.code == "STYLE_NOT_FOUND" and miss.attr == "data-lo-style"

    # (iii) DisposedException on hasByName
    fam.getElementNames.return_value = []
    fam.hasByName.side_effect = DisposedException("closed")
    with pytest.raises(DocumentDisposedError):
        resolve_paragraph_style_token(fam, "heading 1", element_names=[])


def test_resolve_heading_links_case_insensitive_unique_match():
    from plugin.writer.html_import_styles import resolve_heading_links

    out, diags = resolve_heading_links(
        '<p><a href="#getting started">go</a></p>',
        ["Getting Started"],
        is_bookmark=lambda _name: False,
    )
    assert out == '<p><a href="#Getting Started|outline">go</a></p>'
    assert diags == []


def test_resolve_heading_links_export_anchor_id():
    from plugin.writer.html_import_styles import resolve_heading_links

    out_accent, diags_accent = resolve_heading_links(
        '<p><a href="#a__Caf___R_sum____More">go</a></p>',
        ["Café: Résumé & More"],
        is_bookmark=lambda _name: False,
    )
    assert out_accent == '<p><a href="#Café: Résumé &amp; More|outline">go</a></p>'
    assert diags_accent == []

    out_num, diags_num = resolve_heading_links(
        '<p><a href="#a_1__Getting_Started">go</a></p>',
        ["Getting Started"],
        is_bookmark=lambda _name: False,
    )
    assert out_num == '<p><a href="#Getting Started|outline">go</a></p>'
    assert diags_num == []

    out_miss, diags_miss = resolve_heading_links(
        '<p><a href="#a__2024_Review">go</a></p>',
        ["Review"],
        is_bookmark=lambda _name: False,
    )
    assert out_miss == '<p><a href="#a__2024_Review">go</a></p>'
    assert len(diags_miss) == 1
    assert diags_miss[0]["code"] == "LINK_TARGET_NOT_FOUND"

    out_cyr, diags_cyr = resolve_heading_links(
        '<p><a href="#a__Обзор">go</a></p>',
        ["Итоги"],
        is_bookmark=lambda _name: False,
    )
    assert out_cyr == '<p><a href="#a__Обзор">go</a></p>'
    assert len(diags_cyr) == 1
    assert diags_cyr[0]["code"] == "LINK_TARGET_NOT_FOUND"


def test_resolve_heading_links_non_digit_label_prefixes():
    from plugin.writer.html_import_styles import resolve_heading_links

    for frag in (
        "a_A__Definitions",
        "a_A_Definitions",
        "a__a__Definitions",
        "a__i__Definitions",
        "a__a___Definitions",
        "a_I_1_Definitions",
        "a_Article_II__Definitions",
        "a_Section__a__Definitions",
        "a___1__Definitions",
    ):
        out, diags = resolve_heading_links(
            f'<p><a href="#{frag}">go</a></p>',
            ["Definitions"],
            is_bookmark=lambda _name: False,
        )
        assert out == '<p><a href="#Definitions|outline">go</a></p>', (frag, out, diags)
        assert diags == [], (frag, diags)

    # Unnumbered "2024 Review" still resolves uniquely when both headings exist.
    out_unnum, diags_unnum = resolve_heading_links(
        '<p><a href="#a__2024_Review">go</a></p>',
        ["2024 Review", "Review"],
        is_bookmark=lambda _name: False,
    )
    assert out_unnum == '<p><a href="#2024 Review|outline">go</a></p>'
    assert diags_unnum == []

    # When several headings fit a copied id, the longest heading wins; alphabetic labels still match.
    for frag, headings, expected in (
        ("a__Part__Review", ["Part: Review", "Review"], "Part: Review"),
        ("a_1_Part__Review", ["Part: Review", "Review"], "Part: Review"),
        ("a_3_Project_Overview", ["Project Overview", "Overview"], "Project Overview"),
        ("a_Article_II__Review", ["Part: Review", "Review"], "Review"),
    ):
        out_long_match, diags_long_match = resolve_heading_links(
            f'<p><a href="#{frag}">go</a></p>',
            headings,
            is_bookmark=lambda _name: False,
        )
        assert out_long_match == f'<p><a href="#{expected}|outline">go</a></p>', (frag, out_long_match, diags_long_match)
        assert diags_long_match == [], (frag, diags_long_match)

    # Long alternating non-digit / underscore prefixes do not trigger catastrophic backtracking.
    long_html = '<a href="#a_' + "a_" * 40 + 'x">'
    out_long, diags_long = resolve_heading_links(
        long_html,
        ["a " * 40],
        is_bookmark=lambda _name: False,
    )
    assert out_long == long_html
    assert len(diags_long) == 1
    assert diags_long[0]["code"] == "LINK_TARGET_NOT_FOUND"


def test_resolve_heading_links_long_digit_export_id_does_not_hang():
    from plugin.writer.html_import_styles import resolve_heading_links

    html = '<a href="#a_' + "1" * 40 + 'x">'
    out, diags = resolve_heading_links(
        html,
        ["Intro"],
        is_bookmark=lambda _name: False,
    )
    assert out == html
    assert len(diags) == 1
    assert diags[0]["code"] == "LINK_TARGET_NOT_FOUND"


def test_resolve_heading_links_long_underscore_heading_does_not_hang():
    from plugin.writer.html_import_styles import resolve_heading_links

    heading = "_" * 40
    html = f'<a href="#a__{"_" * 40}x">'
    out, diags = resolve_heading_links(
        html,
        [heading],
        is_bookmark=lambda _name: False,
    )
    assert out == html
    assert len(diags) == 1
    assert diags[0]["code"] == "LINK_TARGET_NOT_FOUND"


def test_resolve_heading_links_ambiguous_case_match_warns():
    from plugin.writer.html_import_styles import resolve_heading_links

    html = '<p><a href="#intro">go</a></p>'
    out, diags = resolve_heading_links(
        html,
        ["Intro", "INTRO"],
        is_bookmark=lambda _name: False,
    )
    assert out == html
    assert len(diags) == 1
    assert diags[0]["code"] == "LINK_TARGET_NOT_FOUND"
    assert "matches several headings" in diags[0]["message"]
    assert '"Intro"' in diags[0]["message"]
    assert '"INTRO"' in diags[0]["message"]


def test_resolve_heading_links_miss_lists_closest_heading():
    from plugin.writer.html_import_styles import resolve_heading_links

    _out, diags = resolve_heading_links(
        '<p><a href="#Getting Startd">go</a></p>',
        ["Getting Started"],
        is_bookmark=lambda _name: False,
    )
    assert len(diags) == 1
    assert 'Closest headings: "Getting Started"' in diags[0]["message"]


def test_resolve_heading_links_caps_closest_heading_suggestions():
    from plugin.writer.html_import_styles import resolve_heading_links

    links = " ".join(
        f'<a href="#Getting Startd {idx}">miss {idx}</a>'
        for idx in range(12)
    )
    out, diags = resolve_heading_links(
        f"<p>{links}</p>",
        ["Getting Started"],
        is_bookmark=lambda _name: False,
    )
    assert out == f"<p>{links}</p>"
    assert len(diags) == 12
    for idx in range(10):
        assert 'Closest headings: "Getting Started"' in diags[idx]["message"]
    for idx in range(10, 12):
        assert "Closest headings:" not in diags[idx]["message"]


def test_resolve_heading_links_compiles_each_heading_once_across_many_links():
    from plugin.writer.html_import_styles import resolve_heading_links

    headings = [f"Section {idx}" for idx in range(600)]
    links = (
        ['<a href="#a__Section_599">last</a>'] * 10
        + ['<a href="#a__Section_0">first</a>'] * 10
        + ['<a href="#a__No_Such_Section">miss</a>'] * 10
    )
    out, diags = resolve_heading_links(
        "<p>" + " ".join(links) + "</p>",
        headings,
        is_bookmark=lambda _name: False,
    )
    assert out.count('href="#Section 599|outline"') == 10
    assert out.count('href="#Section 0|outline"') == 10
    assert out.count('href="#a__No_Such_Section"') == 10
    assert len(diags) == 1
    assert diags[0]["code"] == "LINK_TARGET_NOT_FOUND"
    assert diags[0]["link_target"] == "#a__No_Such_Section"


def test_parse_data_lo_para_start_maps_to_para_adjust_5():
    from plugin.writer.html_import_styles import parse_data_lo_para

    props, unsupported = parse_data_lo_para("text-align:start")
    assert props == {"text-align": ("ParaAdjust", 5)}
    assert unsupported == []


def test_parse_data_lo_para_start_and_end_fallback_when_enum_missing():
    import sys
    from unittest.mock import patch
    from plugin.writer.html_import_styles import parse_data_lo_para

    runtime_exc = sys.modules["com.sun.star.uno"].RuntimeException
    with patch.object(sys.modules["uno"], "Enum", side_effect=runtime_exc("unknown", None)):
        props_start, unsupported_start = parse_data_lo_para("text-align:start")
        props_end, unsupported_end = parse_data_lo_para("text-align:end")
    assert props_start == {"text-align": ("ParaAdjust", 0)}
    assert unsupported_start == []
    assert props_end == {"text-align": ("ParaAdjust", 1)}
    assert unsupported_end == []


@pytest.mark.parametrize(
    "empty_block",
    [
        '<p data-lo-style="Textbody"></p>',
        '<p data-lo-style="Textbody">   \n\t </p>',
        '<p data-lo-style="Textbody"/>',
        '<p data-lo-style="Textbody"><span></span></p>',
        '<ul><li data-lo-style="Textbody"></li></ul>',
    ],
)
def test_extract_block_lo_styles_drops_empty_block_before_content(empty_block: str):
    from plugin.writer.html_import_styles import extract_block_lo_styles

    html = f'<p data-lo-style="Standard">A</p>{empty_block}<h1 data-lo-style="Heading1">B</h1>'
    styles = [r.style for r in extract_block_lo_styles(html).records]
    assert styles[0] == "Standard"
    assert styles[-1] == "Heading1"
    assert "Textbody" not in styles


def test_extract_block_lo_styles_keeps_alignment_after_empty_first_blockquote_para():
    from plugin.writer.html_import_styles import extract_block_lo_styles

    html = (
        '<p data-lo-style="Standard">A</p>'
        '<blockquote data-lo-style="Textbody"><p></p><p>Inner</p></blockquote>'
        '<h1 data-lo-style="Heading1">B</h1>'
    )
    styles = [r.style for r in extract_block_lo_styles(html).records]
    assert len(styles) == 3
    assert styles[0] == "Standard"
    assert styles[-1] == "Heading1"


@pytest.mark.parametrize(
    "kept_block,expected_style",
    [
        ('<p data-lo-style="Textbody">&nbsp;</p>', "Textbody"),
        ('<p data-lo-style="Textbody"><br/></p>', "Textbody"),
        ('<p data-lo-style="Textbody"><img src="x.png"/></p>', "Textbody"),
    ],
)
def test_extract_block_lo_styles_keeps_non_empty_blocks(kept_block: str, expected_style: str):
    from plugin.writer.html_import_styles import extract_block_lo_styles

    html = f'<p data-lo-style="Standard">A</p>{kept_block}<h1 data-lo-style="Heading1">B</h1>'
    assert [r.style for r in extract_block_lo_styles(html).records] == ["Standard", expected_style, "Heading1"]


def test_extract_block_lo_styles_keeps_trailing_empty_block_and_reports_dropped_para():
    from plugin.writer.html_import_styles import extract_block_lo_styles

    html = (
        '<p data-lo-style="Standard">A</p>'
        '<p data-lo-style="Textbody" data-lo-para="margin-left:1cm"></p>'
        '<p data-lo-style="Heading1">B</p>'
        '<p data-lo-style="Quotations"></p>'
    )
    res = extract_block_lo_styles(html)
    assert [r.style for r in res.records] == ["Standard", "Heading1", "Quotations"]
    assert [r.para for r in res.records] == [None, None, None]
    assert res.skipped_para == ["margin-left:1cm"]


@pytest.mark.parametrize("hr_tag", ["<hr>", "<hr/>"])
def test_extract_block_lo_styles_allocates_slot_for_hr(hr_tag: str):
    from plugin.writer.html_import_styles import extract_block_lo_styles

    html = f'<p data-lo-style="Heading1">A</p>{hr_tag}<p data-lo-style="Quotations">B</p>'
    assert [r.style for r in extract_block_lo_styles(html).records] == ["Heading1", None, "Quotations"]


def test_extract_block_lo_styles_nested_list_does_not_share_outer_li_slot():
    from plugin.writer.html_import_styles import extract_block_lo_styles

    html = (
        '<ul><li data-lo-style="List1">Outer'
        '<ul><li data-lo-style="List2">Inner</li></ul>'
        '</li></ul>'
        '<p data-lo-style="Quotations">After</p>'
    )
    assert [r.style for r in extract_block_lo_styles(html).records] == ["List1", "List2", "Quotations"]

    exported_nested = (
        '<ul><li><ul><li><p data-lo-style="Heading2">InnerOnly</p></li></ul></li></ul>'
        '<p data-lo-style="Quotations">After</p>'
    )
    assert [r.style for r in extract_block_lo_styles(exported_nested).records] == ["Heading2", "Quotations"]


def test_block_summarizer_marks_filled_on_text_and_hr():
    from plugin.writer.html_import_styles import _BlockSummarizer

    parser = _BlockSummarizer()
    parser.feed("<h1>Title</h1><hr><p>Body</p><script>ignored</script><p></p>")
    parser.close()
    assert [r.filled for r in parser.records] == [True, True, True, False]
    assert len(parser.slots) == 4


@pytest.mark.parametrize(
    "html,expected",
    [
        (
            '<blockquote data-lo-style="Quotations">t<p data-lo-style="Standard">x</p></blockquote>',
            ["Quotations", "Standard"],
        ),
        (
            '<p><hr></p><h1 data-lo-style="Heading1">A</h1><p data-lo-style="Quotations">B</p>',
            [None, "Heading1", "Quotations"],
        ),
        (
            '<blockquote><hr><p data-lo-style="Quotations">q</p></blockquote>'
            '<h1 data-lo-style="Heading1">After</h1>',
            [None, "Quotations", "Heading1"],
        ),
        (
            '<ul><li><ul><li data-lo-style="List2">A</li></ul>'
            '<p data-lo-style="Quotations">tail</p></li></ul>'
            '<h1 data-lo-style="Heading1">After</h1>',
            ["List2", "Quotations", "Heading1"],
        ),
        (
            '<blockquote><table><tr><td>c</td></tr></table>'
            '<p data-lo-style="Quotations">x</p></blockquote>'
            '<h1 data-lo-style="Heading1">After</h1>',
            ["Quotations", "Heading1"],
        ),
        (
            '<p data-lo-style="Standard">A<hr><p data-lo-style="Heading1">B</p>',
            ["Standard", None, "Heading1"],
        ),
        (
            '<p data-lo-style="Standard">A<p/><h1 data-lo-style="Heading1">B</h1>',
            ["Standard", "Heading1"],
        ),
        (
            '<blockquote><div><p data-lo-style="Standard">a</p></div>'
            '<p data-lo-style="Quotations">b</p></blockquote>',
            ["Standard", "Quotations"],
        ),
        (
            '<blockquote><div><hr></div><p data-lo-style="Quotations">q</p></blockquote>',
            [None, "Quotations"],
        ),
    ],
)
def test_extract_block_lo_styles_nested_and_void_shapes(html: str, expected: list[str | None]):
    from plugin.writer.html_import_styles import extract_block_lo_styles

    assert [r.style for r in extract_block_lo_styles(html).records] == expected


def test_strip_export_heading_numbers():
    from plugin.writer.html_import_styles import strip_export_heading_numbers

    stripped_cases = [
        ('<h1 data-lo-style="Heading1"><a id="a_1__Definitions"><span class="heading_numbering">1.</span></a>Definitions</h1>',
         '<h1 data-lo-style="Heading1">Definitions</h1>'),
        ('<h2><a id="a_1_1__Section_Alpha"><span>1.1.</span></a>Section Alpha</h2>',
         '<h2>Section Alpha</h2>'),
        ('<h1><a id="a__Plain_Heading"><span/></a>Plain Heading</h1>',
         '<h1>Plain Heading</h1>'),
        ('<h1><a id="a__0123abcd"><span/></a>Long Heading</h1>',
         '<h1>Long Heading</h1>'),
        ('<h1><a id="a_Article_I__Title"><span class="heading_numbering">Article I.</span></a>Title</h1>',
         '<h1>Title</h1>'),
        ('<h2><a id="a_1_1_Section"><span>1.1</span></a>Section</h2>',
         '<h2>Section</h2>'),
    ]
    for raw, expected in stripped_cases:
        assert strip_export_heading_numbers(raw) == expected

    kept_cases = [
        '<h1><a id="a_1__X"><span>2.</span></a>X</h1>',
        '<h1><a id="intro">Intro</a></h1>',
        '<p><a id="a_1__X"><span>1.</span></a>text</p>',
        '<h1>lead <a id="a_1__X"><span>1.</span></a>text</h1>',
    ]
    for raw in kept_cases:
        assert strip_export_heading_numbers(raw) == raw


def test_strip_export_list_labels():
    from plugin.writer.html_import_styles import strip_export_list_labels

    stripped_cases = [
        (
            '<ol><li><p><span class="Numbering_20_Symbols" style="display:block;float:left;min-width:0.7cm;">1.</span>'
            'Item one<span class="odfLiEnd"/>\xa0</p></li></ol>',
            "<ol><li><p>Item one</p></li></ol>",
        ),
        (
            '<ol><li><p><b>Item</b><span class="odfLiEnd"></span>&#160;</p></li></ol>',
            "<ol><li><p><b>Item</b></p></li></ol>",
        ),
        (
            '<ol><li><p>Item\xa0<span class="odfLiEnd"/>\xa0</p></li></ol>',
            "<ol><li><p>Item\xa0</p></li></ol>",
        ),
        (
            '<ol><li><p class="P2"><span class="Numbering_20_Symbols" style="display:block;float:left;min-width:0.7cm;">2.</span>'
            '<span class="odfLiEnd"/>\xa0</p></li></ol>',
            '<ol><li><p class="P2">\xa0</p></li></ol>',
        ),
        (
            '<ul><li><p><span class="Bullet_20_Symbols" style="display:block;float:left;min-width:0.7cm;">•</span>'
            'Bullet one<span class="odfLiEnd"></span></p></li></ul>',
            "<ul><li><p>Bullet one</p></li></ul>",
        ),
        (
            '<ol><li><p><span class="ListLabel_20_1" style="display:block;float:left;min-width:0.7cm;">1.</span>'
            "Contract clause</p></li></ol>",
            "<ol><li><p>Contract clause</p></li></ol>",
        ),
        (
            '<ol><li><p><span style="display:block;float:right;min-width:0cm;">a)</span>Alpha</p></li></ol>',
            "<ol><li><p>Alpha</p></li></ol>",
        ),
        (
            '<ol><li><p><span style="display:block;float:left;min-width:0cm;"><!-- \xa0 --></span>Empty</p></li></ol>',
            "<ol><li><p>Empty</p></li></ol>",
        ),
        (
            '<ol><li><p><span style="font-weight:bold">Item one<span class="odfLiEnd"/> keep me</span></p></li></ol>',
            '<ol><li><p><span style="font-weight:bold">Item one keep me</span></p></li></ol>',
        ),
    ]
    for raw, expected in stripped_cases:
        assert strip_export_list_labels(raw) == expected

    kept_cases = [
        '<p><span style="display:block;float:right;color:red">Sidebar note</span>Body</p>',
        '<ol><li><p><span style="font-weight:bold;">Important</span> point</p></li></ol>',
    ]
    for raw in kept_cases:
        assert strip_export_list_labels(raw) == raw


def test_mark_empty_paragraphs():
    from plugin.writer.html_import_styles import empty_paragraph_token, mark_empty_paragraphs

    tok = empty_paragraph_token("n1")
    out, marked = mark_empty_paragraphs(
        '<p data-lo-style="Standard">\xa0</p>'
        '<h1 data-lo-style="Heading1">\xa0</h1>'
        '<h3>\xa0</h3>'
        '<ul><li>\xa0</li><li class="x">\xa0</li></ul>'
        '<table><tr><td><p>\xa0</p></td></tr></table>',
        "n1",
    )
    assert marked is True
    assert out == (
        f'<p data-lo-style="Standard">{tok}</p>'
        f'<h1 data-lo-style="Heading1">{tok}</h1>'
        f'<h3>{tok}</h3>'
        f'<ul><li>{tok}</li><li class="x">{tok}</li></ul>'
        f'<table><tr><td><p>{tok}</p></td></tr></table>'
    )

    for raw in (
        '<p>Keep\xa0nbsp</p>',
        '<p>\xa0Lead</p>',
        '<h1>\xa0Lead</h1>',
        '<li>\xa0Lead</li>',
        '<p>\xa0\xa0</p>',
        '<li>\xa0\xa0</li>',
        '<pre>\xa0</pre>',
        '<p>\xa0</h1>',
    ):
        unchanged, any_marked = mark_empty_paragraphs(raw, "n1")
        assert any_marked is False
        assert unchanged == raw


def test_extract_block_lo_styles_collects_and_strips_data_lo_list():
    from plugin.writer.html_import_styles import extract_block_lo_styles

    html = (
        '<ol><li><p data-lo-list="WWNum1" data-lo-list-id="listB" data-lo-list-level="1">Alpha</p></li>'
        '<li data-lo-list-restart="1"><p data-lo-list="WWNum1" data-lo-list-unnumbered="true">Beta</p></li>'
        '<li><p data-lo-list-id="listAuto" data-lo-list-level="0">Zero</p></li>'
        '<li><p data-lo-list-level="10">BadHigh</p></li>'
        '<li><p data-lo-list-level="-1">BadLow</p></li></ol>'
        '<p data-lo-style="Standard">Body</p>'
        '<table><tr><td><ol><li data-lo-list-restart="1"><p data-lo-list="WWNum2" data-lo-list-id="listCell" data-lo-list-level="2">Cell</p></li></ol></td></tr></table>'
    )
    extracted = extract_block_lo_styles(html)
    assert "data-lo-list" not in extracted.html
    assert [r.list_style for r in extracted.records] == ["WWNum1", "WWNum1", None, None, None, None]
    assert [r.list_restart for r in extracted.records] == [None, 1, None, None, None, None]
    assert [r.list_id for r in extracted.records] == ["listB", None, "listAuto", None, None, None]
    assert [r.list_level for r in extracted.records] == [1, None, 0, None, None, None]
    assert [r.list_unnumbered for r in extracted.records] == [False, True, False, False, False, False]
    assert [r.in_list for r in extracted.records] == [True, True, True, True, True, False]
    assert [r.style for r in extracted.records] == [None, None, None, None, None, "Standard"]
    assert extracted.has_block_attrs() is True


def test_extract_block_lo_styles_track_lists_and_zero_level_has_block_attrs():
    from plugin.writer.html_import_styles import extract_block_lo_styles

    no_attrs = "<p>Lead</p><ol><li>One</li><li>Two</li></ol><h2>Tail</h2>"
    tracked = extract_block_lo_styles(no_attrs, track_lists=True)
    assert [r.in_list for r in tracked.records] == [False, True, True, False]
    assert tracked.has_block_attrs() is False

    zero_lvl = extract_block_lo_styles('<ol><li data-lo-list-level="0">Top</li></ol>')
    assert [r.list_level for r in zero_lvl.records] == [0]
    assert zero_lvl.has_block_attrs() is True


def test_extracted_block_styles_masking_and_block_has_attrs():
    from plugin.writer.html_import_styles import BlockRecord, ExtractedBlockStyles

    zero_restart = ExtractedBlockStyles(
        html="<p>a</p>",
        records=[BlockRecord(list_restart=0)],
        skipped_para=[],
    )
    assert zero_restart.block_has_attrs(0) is True
    assert zero_restart.has_block_attrs() is True

    empty = zero_restart._replace(html="", records=[])
    assert empty.edge_indices(skip_first=True, skip_last=True) == frozenset()
    assert empty.masked([]) is empty
    assert empty.masked([0]) is empty

    one_block = zero_restart._replace(records=[BlockRecord(style="Heading1")])
    assert one_block.edge_indices(skip_first=True, skip_last=False) == frozenset({0})
    assert one_block.edge_indices(skip_first=False, skip_last=True) == frozenset({0})
    assert one_block.edge_indices(skip_first=False, skip_last=False) == frozenset()

    three_blocks = ExtractedBlockStyles(
        html="<p>a</p><p>b</p><p>c</p>",
        records=[
            BlockRecord(
                style="Heading1",
                para="text-align:left",
                list_style="List 1",
                list_restart=1,
                list_id="id1",
                list_level=0,
                list_unnumbered=True,
                in_list=False,
            ),
            BlockRecord(
                style="Heading2",
                para="text-align:center",
                list_style="List 2",
                list_restart=2,
                list_id="id2",
                list_level=1,
                list_unnumbered=True,
                in_list=True,
            ),
            BlockRecord(
                style="Quotations",
                para="text-align:right",
                list_style="List 3",
                list_restart=3,
                list_id="id3",
                list_level=2,
                list_unnumbered=True,
                in_list=False,
            ),
        ],
        skipped_para=[],
    )
    edges = three_blocks.edge_indices(skip_first=True, skip_last=True)
    assert edges == frozenset({0, 2})
    masked = three_blocks.masked(edges)
    assert [r.style for r in masked.records] == [None, "Heading2", None]
    assert [r.para for r in masked.records] == [None, "text-align:center", None]
    assert [r.list_style for r in masked.records] == [None, "List 2", None]
    assert [r.list_restart for r in masked.records] == [None, 2, None]
    assert [r.list_id for r in masked.records] == [None, "id2", None]
    assert [r.list_level for r in masked.records] == [None, 1, None]
    assert [r.list_unnumbered for r in masked.records] == [False, True, False]
    assert [r.in_list for r in masked.records] == [True, True, True]
    assert masked.block_has_attrs(0) is False
    assert masked.block_has_attrs(1) is True
    assert masked.block_has_attrs(2) is False
    assert masked.has_block_attrs() is True


def test_collect_auto_list_rules_maps_only_automatic_lists():
    from plugin.writer.html_import_styles import collect_auto_list_rules
    from tests.testing_utils import FakeUnoEnum

    def _para(num_style, list_id):
        p = MagicMock()
        p.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.Paragraph"
        p.getPropertyValues.return_value = (num_style, list_id)
        return p

    table = MagicMock()
    table.supportsService.return_value = False

    num_fam = MagicMock()
    num_fam.getElementNames.return_value = ("Numbering 123",)
    model = MagicMock()
    model.getStyleFamilies.return_value.getByName.return_value = num_fam
    text_obj = MagicMock()
    text_obj.createEnumeration.return_value = FakeUnoEnum([
        _para("", ""),
        _para("Outline", "outlineId"),
        table,
        _para("Numbering 123", "namedListId"),
        _para("5012235381", "autoList1"),
        _para("5012235381", "autoList1"),
        _para("9090909091", "autoList2"),
    ])

    assert collect_auto_list_rules(model, text_obj, "<ol><li>Plain</li></ol>") == {}
    # Named-style lists carrying data-lo-list-id do not trigger a document walk.
    assert (
        collect_auto_list_rules(
            model,
            text_obj,
            '<ol><li><p data-lo-list="Numbering 123" data-lo-list-id="namedListId">Named</p></li></ol>',
        )
        == {}
    )
    text_obj.createEnumeration.assert_not_called()
    assert collect_auto_list_rules(
        model, text_obj, '<ol><li><p data-lo-list-id="autoList1">One</p></li></ol>'
    ) == {"autoList1": "5012235381", "autoList2": "9090909091"}


def test_apply_block_lo_styles_list_level_auto_id_unnumbered_and_exit_list():
    from plugin.writer import html_import_styles
    from tests.testing_utils import FakeUnoEnum

    model = MagicMock()
    num_fam = MagicMock()
    num_fam.hasByName.side_effect = lambda name: name == "Clauses"
    para_fam = MagicMock()
    para_fam.getElementNames.return_value = ["Standard"]
    model.getStyleFamilies.return_value.getByName.side_effect = (
        lambda name: num_fam if name == "NumberingStyles" else para_fam
    )

    text = MagicMock()
    walk_cur = MagicMock()
    direct_para = MagicMock()
    direct_para.getPropertyState.return_value = MagicMock(value="DIRECT_VALUE")
    style_para = MagicMock()
    style_para.getPropertyState.return_value = MagicMock(value="DEFAULT_VALUE")
    # 5 paragraphs:
    # 0: named style + level 1 + unnumbered
    # 1: automatic list id from auto_list_rules + level 2 + restart 5
    # 2: fresh unknown automatic list id (no rule in auto_list_rules)
    # 3: non-list block with exit_list=True and direct inherited numbering -> cleared
    # 4: non-list block with exit_list=True and style-inherited numbering -> kept
    walk_cur.getPropertyValues.side_effect = [
        ("otherList", "999999"),  # para 1 current (ListId, NumberingStyleName)
    ]
    walk_cur.getPropertyValue.side_effect = [
        "888888",  # para 2 current NumberingStyleName (fresh auto id)
        "Clauses",  # para 3 inherited direct NumberingStyleName (exit_list)
        "",  # para 3 NumberingStyleName after clear_direct_numbering
        "Clauses",  # para 4 style-linked NumberingStyleName (DEFAULT_VALUE -> untouched)
        "Clauses",  # para 4 NumberingStyleName after clear_direct_numbering no-op
    ]
    walk_cur.createEnumeration.side_effect = [
        FakeUnoEnum([direct_para]),
        FakeUnoEnum([style_para]),
    ]
    walk_cur.gotoNextParagraph.side_effect = [True, True, True, True, False]
    text.createTextCursorByRange.return_value = walk_cur

    html_import_styles.apply_block_lo_styles(
        model,
        text,
        MagicMock(),
        [
            html_import_styles.BlockRecord(list_style="Clauses", list_level=1, list_unnumbered=True, in_list=True),
            html_import_styles.BlockRecord(list_id="autoList1", list_level=2, list_restart=5, in_list=True),
            html_import_styles.BlockRecord(list_id="freshAuto", in_list=True),
            html_import_styles.BlockRecord(in_list=False),
            html_import_styles.BlockRecord(in_list=False),
        ],
        auto_list_rules={"autoList1": "5012235381"},
        exit_list=True,
    )

    walk_cur.setPropertyValues.assert_any_call(("ListId", "NumberingStyleName"), ("autoList1", "5012235381"))
    calls = [c.args for c in walk_cur.setPropertyValue.call_args_list]
    assert ("NumberingStyleName", "Clauses") in calls
    assert ("NumberingLevel", 1) in calls
    assert ("NumberingIsNumber", False) in calls
    assert ("NumberingLevel", 2) in calls
    assert ("ParaIsNumberingRestart", True) in calls
    assert ("NumberingStartValue", 5) in calls
    assert ("ListId", "freshAuto") in calls
    assert calls.count(("NumberingRules", None)) == 1
    assert ("NumberingStyleName", "") not in calls


def test_apply_block_lo_styles_restart_at_one_sets_start_value_only_for_auto_list():
    from plugin.writer import html_import_styles

    def _run(*, list_style: str | None, list_id: str | None, auto_rules: dict[str, str]):
        model = MagicMock()
        num_fam = MagicMock()
        num_fam.hasByName.side_effect = lambda name: name == "Clauses"
        para_fam = MagicMock()
        para_fam.getElementNames.return_value = ["Standard"]
        model.getStyleFamilies.return_value.getByName.side_effect = (
            lambda name: num_fam if name == "NumberingStyles" else para_fam
        )

        text = MagicMock()
        walk_cur = MagicMock()
        walk_cur.getPropertyValues.return_value = ("otherList", "999999")
        walk_cur.gotoNextParagraph.return_value = False
        text.createTextCursorByRange.return_value = walk_cur

        html_import_styles.apply_block_lo_styles(
            model,
            text,
            MagicMock(),
            [html_import_styles.BlockRecord(list_style=list_style, list_id=list_id, list_restart=1)],
            auto_list_rules=auto_rules,
        )
        return [c.args for c in walk_cur.setPropertyValue.call_args_list]

    auto_calls = _run(
        list_style=None,
        list_id="autoList1",
        auto_rules={"autoList1": "5012235381"},
    )
    assert ("ParaIsNumberingRestart", True) in auto_calls
    assert ("NumberingStartValue", 1) in auto_calls

    named_calls = _run(
        list_style="Clauses",
        list_id=None,
        auto_rules={},
    )
    assert ("ParaIsNumberingRestart", True) in named_calls
    assert not any(c[0] == "NumberingStartValue" for c in named_calls)


def test_apply_block_lo_styles_non_list_unnumbered_suppresses_style_numbering():
    from plugin.writer import html_import_styles

    model = MagicMock()
    para_fam = MagicMock()
    para_fam.getElementNames.return_value = ["Numbered Clause"]
    model.getStyleFamilies.return_value.getByName.return_value = para_fam

    text = MagicMock()
    walk_cur = MagicMock()
    walk_cur.getPropertyValue.side_effect = ["Numbered Clause", "Numbering 123"]
    walk_cur.gotoNextParagraph.return_value = False
    text.createTextCursorByRange.return_value = walk_cur

    with patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char"):
        html_import_styles.apply_block_lo_styles(
            model,
            text,
            MagicMock(),
            [html_import_styles.BlockRecord(style="Numbered Clause", list_unnumbered=True, in_list=False)],
        )

    calls = [c.args for c in walk_cur.setPropertyValue.call_args_list]
    assert ("NumberingStyleName", "") in calls
    assert not any(c[0] == "NumberingIsNumber" for c in calls)


def test_apply_block_lo_styles_exit_list_bounds_by_end_and_keeps_outline():
    from plugin.writer import html_import_styles
    from tests.testing_utils import FakeUnoEnum

    model = MagicMock()
    model.getStyleFamilies.return_value.getByName.return_value = None
    text = MagicMock()
    walk_cur = MagicMock()
    pos = [0]
    walk_cur.getStart.side_effect = lambda: pos[0]

    def _next(_expand):
        pos[0] += 1
        return pos[0] < 5

    direct_para = MagicMock()
    direct_para.getPropertyState.return_value = MagicMock(value="DIRECT_VALUE")

    walk_cur.gotoNextParagraph.side_effect = _next
    # 1 block slot expanded into 3 paragraphs before end: para 0 (in slot), para 1 (Outline,
    # kept), para 2 (beyond slot_count, still cleared because exit_list is bounded by end);
    # para 3 at end=3 is beyond the end bound and must not be reached or cleared.
    walk_cur.getPropertyValue.side_effect = [
        "Steps",  # para 0 before clear
        "",  # para 0 after clear
        "Outline",  # para 1 (Outline -> untouched)
        "Steps",  # para 2 (extra trailing paragraph beyond slot_count) before clear
        "",  # para 2 after clear
        "Steps",  # para 3 (beyond end; only read if end bound is ignored)
        "",  # para 3 after clear
    ]
    walk_cur.createEnumeration.side_effect = [
        FakeUnoEnum([direct_para]),
        FakeUnoEnum([direct_para]),
        FakeUnoEnum([direct_para]),
    ]
    text.createTextCursorByRange.return_value = walk_cur
    text.compareRegionStarts.side_effect = lambda a, b: 1 if a < b else 0

    html_import_styles.apply_block_lo_styles(
        model,
        text,
        MagicMock(),
        [html_import_styles.BlockRecord(in_list=False)],
        end=3,
        exit_list=True,
    )
    assert walk_cur.setPropertyValue.call_args_list == [
        (("NumberingRules", None),),
        (("NumberingRules", None),),
    ]


def test_apply_block_lo_styles_exit_list_outline_reset_preserves_direct_para_props():
    from plugin.writer import html_import_styles
    from tests.testing_utils import FakeUnoEnum

    model = MagicMock()
    model.getStyleFamilies.return_value.getByName.return_value = None
    text = MagicMock()
    walk_cur = MagicMock()
    reset_cur = MagicMock()
    direct_para = MagicMock()
    direct_para.getPropertyState.return_value.value = "DIRECT_VALUE"

    heading_para = MagicMock()
    heading_para.getPropertyState.side_effect = lambda name: MagicMock(
        value="DIRECT_VALUE" if name in ("ParaAdjust", "ParaLeftMargin") else "DEFAULT_VALUE"
    )
    heading_para.getPropertyValue.side_effect = lambda name: 3 if name == "ParaAdjust" else 500
    reset_cur.createEnumeration.return_value = FakeUnoEnum([heading_para])

    walk_cur.getPropertyValue.side_effect = [
        "Numbering 123",  # initial cur_num (inherited list)
        "Outline",  # NumberingStyleName after clear_direct_numbering
        False,  # NumberingIsNumber after DelNumRules
        "Heading 1",  # prev_style
    ]
    walk_cur.createEnumeration.return_value = FakeUnoEnum([direct_para])
    walk_cur.gotoNextParagraph.return_value = False
    text.createTextCursorByRange.side_effect = [walk_cur, reset_cur]

    with patch("plugin.writer.styles.apply_paragraph_style_preserving_direct_char") as reapply:
        html_import_styles.apply_block_lo_styles(
            model,
            text,
            MagicMock(),
            [html_import_styles.BlockRecord(in_list=False)],
            exit_list=True,
        )

    assert [c.args[2] for c in reapply.call_args_list] == ["Standard", "Heading 1"]
    assert reset_cur.setPropertyValue.call_args_list == [
        (("ParaAdjust", 3),),
        (("ParaLeftMargin", 500),),
    ]


def test_mark_inline_tabs_marks_text_tabs_and_skips_html_indentation():
    from plugin.writer.html_import_styles import mark_inline_tabs, tab_token

    tok = tab_token("t1")
    marked, any_marked = mark_inline_tabs(
        '<p>Name:\tAlice</p><p>Two\t\ttabs</p><p>\tLead</p>'
        '<p><span>A</span>\t<span>B</span></p>',
        "t1",
    )
    assert any_marked is True
    assert marked == (
        f'<p>Name:{tok}Alice</p><p>Two{tok}{tok}tabs</p><p>{tok}Lead</p>'
        f'<p><span>A</span>{tok}<span>B</span></p>'
    )
    bare_marked, bare_hit = mark_inline_tabs("Name:\tAlice", "t1")
    assert bare_hit is True
    assert bare_marked == f"Name:{tok}Alice"

    for raw in (
        "<ul>\n\t<li>Indented</li>\n</ul>",
        "<ul>\t<li>Between tags</li></ul>",
        "<p>a</p>\t<p>b</p>",
        "<body><p>a</p>\t<p>b</p></body>",
        "<p>   \n\t </p>",
        "<p>line1\t\nline2</p>",
        '<p\tclass="x">Attr tab</p>',
        "<pre>keep\ttab</pre>",
        "<style>.a {\tcolor:red;}</style>",
    ):
        unchanged, hit = mark_inline_tabs(raw, "t1")
        assert hit is False, (raw, unchanged)
        assert unchanged == raw


def test_strip_export_heading_numbers_unwraps_list_numbered_headings():
    from plugin.writer.html_import_styles import strip_export_heading_numbers

    # HEADINGS-17: body.xsl:2636-2685 wraps list-numbered heading titles in <a id="a_<label>_<title>">.
    word_list_heading = (
        '<h1 class="P1" style="margin-left:0cm;" data-lo-style="Heading1" data-lo-list="WWNum1">'
        '<span class="ListLabel_20_1" style="display:block;float:left;min-width:0.762cm;">2.</span>'
        '<a id="a_2__Services">Services</a><span class="odfLiEnd"/>\xa0</h1>'
    )
    stripped = strip_export_heading_numbers(word_list_heading)
    assert 'id="a_' not in stripped
    assert ">2.</span>Services<span class=\"odfLiEnd\"/>" in stripped

    # Nested user bookmark and inline formatting inside the list-heading anchor survive unwrapping.
    with_bookmark = (
        '<h2 data-lo-style="Heading2" data-lo-list="WWNum1">'
        '<span style="display:block;float:left;min-width:0.762cm;">1.1</span>'
        '<a id="a_1_1_Meaning_of_terms"><a id="_Ref1"/><b>Meaning</b> of terms</a>'
        '<span data-lo-bookmark-end="_Ref1"/><span class="odfLiEnd"/>\xa0</h2>'
    )
    stripped_bm = strip_export_heading_numbers(with_bookmark)
    assert 'id="a_' not in stripped_bm
    assert '<a id="_Ref1"/><b>Meaning</b> of terms<span data-lo-bookmark-end="_Ref1"/>' in stripped_bm

    # Edited title or label-less list heading with data-lo-list still unwraps the export anchor.
    edited = '<h1 data-lo-style="Heading1" data-lo-list="WWNum1"><a id="a_2__Services">Deliverables</a></h1>'
    assert strip_export_heading_numbers(edited) == (
        '<h1 data-lo-style="Heading1" data-lo-list="WWNum1">Deliverables</h1>'
    )

    # Automatic list style (no data-lo-list) with list label span still unwraps.
    auto_list = (
        '<h1><span style="display:block;float:left;min-width:0.7cm;">1.</span>'
        '<a id="a_1__Chapter_One">Chapter One</a><span class="odfLiEnd"/>\xa0</h1>'
    )
    assert 'id="a_' not in strip_export_heading_numbers(auto_list)
    assert "Chapter One" in strip_export_heading_numbers(auto_list)

    # Real link or non-list heading anchor with mismatched label stays untouched.
    link_heading = '<h1 data-lo-list="WWNum1"><a id="a_2__Services" href="#other">Services</a></h1>'
    assert strip_export_heading_numbers(link_heading) == link_heading
    plain_custom = '<h1><a id="a_custom">Custom</a></h1>'
    assert strip_export_heading_numbers(plain_custom) == plain_custom

    mixed = '<h1><a id="a_custom">Custom</a></h1><h1 data-lo-list="WWNum1"><a id="a_2__Services">Services</a></h1>'
    assert strip_export_heading_numbers(mixed) == (
        '<h1><a id="a_custom">Custom</a></h1><h1 data-lo-list="WWNum1">Services</h1>'
    )


def test_prepare_bookmarks_for_import_ranges_and_duplicates():
    from plugin.writer.html_import_styles import (
        WriteReport,
        attach_write_report,
        bookmark_end_token,
        bookmark_start_token,
        prepare_bookmarks_for_import,
    )

    # Range bookmark pair (self-closing and open/close forms) becomes start/end tokens.
    html = (
        '<p><a id="_Ref500"/>Third paragraph here.<span data-lo-bookmark-end="_Ref500"/></p>'
        '<p><a id="OpenClose"></a>Text<span data-lo-bookmark-end="OpenClose"></span></p>'
        '<p><a id="PointOnly"/>Stay point.</p>'
        '<p>Orphan<span data-lo-bookmark-end="Missing"/> end.</p>'
    )
    prep = prepare_bookmarks_for_import(html, "n1")
    assert prep.html == (
        f"<p>{bookmark_start_token('n1', 0)}Third paragraph here.{bookmark_end_token('n1', 0)}</p>"
        f"<p>{bookmark_start_token('n1', 1)}Text{bookmark_end_token('n1', 1)}</p>"
        '<p><a id="PointOnly"/>Stay point.</p>'
        "<p>Orphan end.</p>"
    )
    assert [(r.idx, r.name) for r in prep.ranges] == [(0, "_Ref500"), (1, "OpenClose")]
    assert prep.dropped_duplicates == []

    # NOTES-16: bookmark ids already existing outside the replaced range are dropped with a warning.
    dup_html = (
        '<p>New <a id="Existing"/>text ends.</p>'
        '<p>Range <a id="ExistingRange"/>span<span data-lo-bookmark-end="ExistingRange"/>.</p>'
        '<p id="Existing">Para id.</p>'
        '<p><a id="Existing" href="https://example.com">Keep link</a></p>'
    )
    dup_prep = prepare_bookmarks_for_import(
        dup_html,
        "n2",
        is_existing_bookmark=lambda name: name in {"Existing", "ExistingRange"},
    )
    assert dup_prep.html == (
        "<p>New text ends.</p>"
        "<p>Range span.</p>"
        "<p>Para id.</p>"
        '<p><a href="https://example.com">Keep link</a></p>'
    )
    assert dup_prep.ranges == []
    assert dup_prep.dropped_duplicates == ["Existing", "ExistingRange"]

    res = attach_write_report({"status": "ok"}, WriteReport(duplicate_bookmarks=dup_prep.dropped_duplicates))
    assert any(w["code"] == "BOOKMARK_DUPLICATE_IGNORED" and "Existing" in w["message"] for w in res["warnings"])

    # Repeated bookmark id within a single write payload keeps the first and strips the second.
    repeat_html = (
        '<p><a id="SameRange"/>first<span data-lo-bookmark-end="SameRange"/></p>'
        '<p><a id="SameRange"/>second</p>'
        '<p><a id="SamePoint"/>one</p>'
        '<p><a id="SamePoint"/>two</p>'
    )
    repeat_prep = prepare_bookmarks_for_import(repeat_html, "n3")
    assert repeat_prep.html == (
        f"<p>{bookmark_start_token('n3', 0)}first{bookmark_end_token('n3', 0)}</p>"
        "<p>second</p>"
        '<p><a id="SamePoint"/>one</p>'
        "<p>two</p>"
    )
    assert [(r.idx, r.name) for r in repeat_prep.ranges] == [(0, "SameRange")]
    assert repeat_prep.dropped_duplicates == ["SameRange", "SamePoint"]

    # Track Changes on: bookmarks sitting on the struck text of the replaced block are stripped
    # silently without warning that they exist elsewhere in the document.
    struck_prep = prepare_bookmarks_for_import(
        '<p><a id="StruckRef"/>Clause<span data-lo-bookmark-end="StruckRef"/> and <a id="Elsewhere"/>x</p>',
        "n4",
        is_existing_bookmark=lambda name: name in {"StruckRef", "Elsewhere"},
        struck_bookmarks=frozenset({"StruckRef"}),
    )
    assert struck_prep.html == "<p>Clause and x</p>"
    assert struck_prep.ranges == []
    assert struck_prep.dropped_duplicates == ["Elsewhere"]

    # Struck bookmark whose original was already removed (e.g. pending agent insertion cleared) is imported.
    reimported_prep = prepare_bookmarks_for_import(
        '<p><a id="Gone"/>x<span data-lo-bookmark-end="Gone"/></p>',
        "n4a",
        is_existing_bookmark=lambda name: False,
        struck_bookmarks=frozenset({"Gone"}),
    )
    assert [r.name for r in reimported_prep.ranges] == ["Gone"]

    # Unplaced range bookmarks produce a BOOKMARK_RANGE_LOST diagnostic warning.
    lost_res = attach_write_report({"status": "ok"}, WriteReport(unplaced_bookmarks=["LostBm"]))
    assert any(w["code"] == "BOOKMARK_RANGE_LOST" and "LostBm" in w["message"] for w in lost_res["warnings"])

    # End-tag counting uses the HTML parser (spaces around '=', ignores comments) and fast-path catches 'id ='.
    spaced = prepare_bookmarks_for_import('<p><a id="R"/>text<span data-lo-bookmark-end = "R"/></p>', "n4b")
    assert [r.name for r in spaced.ranges] == ["R"]
    commented = prepare_bookmarks_for_import('<p><a id="R"/>t<!-- <span data-lo-bookmark-end="R"/> --></p>', "n5")
    assert commented.ranges == [] and '<a id="R"/>' in commented.html
    spaced_id = prepare_bookmarks_for_import(
        '<p>New <a id ="Existing"/>text</p>', "n6", is_existing_bookmark=lambda n: n == "Existing"
    )
    assert spaced_id.dropped_duplicates == ["Existing"]
    upper_end = prepare_bookmarks_for_import('<p><a id="R"/>x<span DATA-LO-BOOKMARK-END="R"/></p>', "n7")
    assert [r.name for r in upper_end.ranges] == ["R"]


def test_extract_block_lo_styles_skips_draw_textbox_blocks():
    from plugin.writer.html_import_styles import extract_block_lo_styles, summarize_written_blocks

    html = (
        '<div data-lo-style="Standard">\n'
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div style="width:1in; float:left" id="Box1">\n'
        '<!--Next \'div\' was a \'draw:text-box\'.-->\n'
        '<div><ol><li><p data-lo-style="Framecontents" data-lo-list="Steps">Item 1</p></li>'
        '<li><p data-lo-style="Framecontents" data-lo-list="Steps">Item 2</p></li></ol></div></div>'
        '<div style="clear:both;">&nbsp;</div>Host paragraph.</div>'
        '<p data-lo-style="Standard">Following body paragraph.</p>'
    )
    extracted = extract_block_lo_styles(html)
    assert "data-lo-style" not in extracted.html
    assert "data-lo-list" not in extracted.html
    assert [r.style for r in extracted.records] == ["Standard", "Standard"]
    assert [r.list_style for r in extracted.records] == [None, None]
    summary = summarize_written_blocks(html)
    assert summary["paragraph_count"] == 2

    # A nested draw:text-box inside an unswapped outer box must not leak _box_next to a later body <div>.
    nested_html = (
        '<div data-lo-style="Standard">'
        '<!--Next \'div\' was a \'draw:text-box\'.-->'
        '<div><p data-lo-style="Framecontents">Outer</p>'
        '<!--Next \'div\' was a \'draw:text-box\'.-->'
        '<div><p data-lo-style="Framecontents">Inner</p></div>'
        '</div>Host.</div>'
        '<div data-lo-style="Heading1">Next body block.</div>'
    )
    nested_extracted = extract_block_lo_styles(nested_html)
    assert [r.style for r in nested_extracted.records] == ["Standard", "Heading1"]


def test_normalize_character_references_preserves_backslash_entity():
    from plugin.writer.html_import_styles import (
        expand_prose_escapes,
        normalize_character_references,
    )
    from plugin.writer.math.html_math_segment import segment_html_with_mixed_math

    raw = "<p>C:&#92;new&#92;table.txt &#x5c;(x\\) &#36;y&#36; &check; &lt;b&gt;</p>"
    norm = normalize_character_references(raw)
    assert norm == "<p>C:&#92;new&#92;table.txt &#92;(x\\) $y$ \u2713 &lt;b&gt;</p>"
    # Escaped backslashes survive expand_prose_escapes and do not open TeX math.
    assert expand_prose_escapes(norm) == norm
    segs = segment_html_with_mixed_math(norm)
    assert [(s.kind, s.text) for s in segs] == [
        ("html", "<p>C:&#92;new&#92;table.txt &#92;(x\\) "),
        ("tex", "y"),
        ("html", " \u2713 &lt;b&gt;</p>"),
    ]


def test_protect_existing_escapes_protects_echoed_backslashes_only():
    from plugin.writer.html_import_styles import (
        decode_complete_character_references,
        expand_escapes,
        protect_existing_escapes,
    )

    # Echoed Windows path stays literal while newly typed \n expands.
    protected = protect_existing_escapes("C:\\new\\table.txt NEW\\nline", "C:\\new\\table.txt KEY")
    assert protected == "C:&#92;new&#92;table.txt NEW\\nline"
    assert decode_complete_character_references(expand_escapes(protected)) == "C:\\new\\table.txt NEW\nline"

    # Echoed \(x\) stays literal; newly typed \(y\) stays an opener.
    tex_protected = protect_existing_escapes("write \\(x\\) and \\(y\\)", "write \\(x\\) here")
    assert tex_protected == "write &#92;(x\\) and \\(y\\)"

    # A bare trailing backslash in old_content does not protect a newly appended 'n'.
    assert protect_existing_escapes("a\\n", "a\\") == "a\\n"

    # Encoded backslashes in old_content (from get_content) still protect echoed raw backslashes.
    protected = protect_existing_escapes("C:\\new\\table.txt NEW\\nx", "C:&#92;new&#92;table.txt KEY")
    assert protected == "C:&#92;new&#92;table.txt NEW\\nx"
    assert decode_complete_character_references(expand_escapes(protected)) == "C:\\new\\table.txt NEW\nx"

    # A shared prefix ending in '\' does not split an echoed escape across prefix/middle/suffix.
    assert protect_existing_escapes("C:\\temp or C:\\new", "C:\\new") == "C:\\temp or C:&#92;new"
    # A shared suffix starting after '\' in old_content does not split the echoed escape either.
    assert protect_existing_escapes("Before: Use \\n, then n", "Use \\n") == "Before: Use &#92;n, then n"


@pytest.mark.timeout(5)
def test_protect_existing_escapes_large_span_is_linear():
    from plugin.writer.html_import_styles import protect_existing_escapes

    old = "C:\\new " + "a" * 200_000
    new = old[:100_000] + "\\nZ" + old[100_000:]
    out = protect_existing_escapes(new, old)
    assert out.startswith("C:&#92;new ")
    assert "\\nZ" in out


def test_parse_data_lo_para_highlight():
    from plugin.writer.html_import_styles import parse_data_lo_para

    props, dropped = parse_data_lo_para("highlight:#ffff00; char-background:#d9d9d9")
    assert props == {
        "highlight": ("CharHighlight", 0xFFFF00),
        "char-background": ("CharBackColor", 0xD9D9D9),
    }
    assert dropped == []


def test_apply_para_props_skips_highlight_when_run_has_background():
    from plugin.writer.html_import_styles import _apply_para_props
    from tests.testing_utils import FakeUnoEnum

    class _State:
        def __init__(self, value: str) -> None:
            self.value = value

    def _make_para(
        run_bg: int,
        run_hl: int,
        *,
        para_bg: int = -1,
        para_hl: int = -1,
        para_bg_state: str = "DEFAULT_VALUE",
        para_hl_state: str = "DEFAULT_VALUE",
    ):
        portion = MagicMock()
        portion.getPropertyValue.side_effect = lambda p: "Text" if p == "TextPortionType" else None
        portion.getPropertyValues.return_value = (run_bg, run_hl)
        para = MagicMock()
        para.getPropertyValues.return_value = (para_bg, para_hl)
        para.getPropertyState.side_effect = lambda prop: _State(
            para_bg_state if prop == "CharBackColor" else para_hl_state
        )
        para.createEnumeration.return_value = FakeUnoEnum([portion])
        return para

    plain_para = _make_para(-1, -1)
    failed_plain = _apply_para_props(
        plain_para,
        {"margin-left": ("ParaLeftMargin", 500), "highlight": ("CharHighlight", 0xFFFF00)},
    )
    assert failed_plain == []
    plain_para.setPropertyValue.assert_any_call("ParaLeftMargin", 500)
    plain_para.setPropertyValue.assert_any_call("CharHighlight", 0xFFFF00)

    # A style-inherited paragraph background does not suppress paragraph highlight.
    style_bg_para = _make_para(
        0xF0F0F0,
        -1,
        para_bg=0xF0F0F0,
        para_bg_state="DEFAULT_VALUE",
    )
    failed_style_bg = _apply_para_props(
        style_bg_para,
        {"margin-left": ("ParaLeftMargin", 500), "highlight": ("CharHighlight", 0xFFFF00)},
    )
    assert failed_style_bg == []
    style_bg_para.setPropertyValue.assert_any_call("ParaLeftMargin", 500)
    style_bg_para.setPropertyValue.assert_any_call("CharHighlight", 0xFFFF00)

    span_para = _make_para(0x00FF00, -1)
    failed_span = _apply_para_props(
        span_para,
        {
            "margin-left": ("ParaLeftMargin", 500),
            "highlight": ("CharHighlight", 0xFFFF00),
            "char-background": ("CharBackColor", 0xD9D9D9),
        },
    )
    assert failed_span == ["highlight", "char-background"]
    span_para.setPropertyValue.assert_called_once_with("ParaLeftMargin", 500)

    hl_span_para = _make_para(-1, 0x00FF00)
    failed_hl_span = _apply_para_props(
        hl_span_para,
        {
            "margin-left": ("ParaLeftMargin", 500),
            "highlight": ("CharHighlight", 0xFFFF00),
            "char-background": ("CharBackColor", 0xD9D9D9),
        },
    )
    assert failed_hl_span == ["highlight", "char-background"]
    hl_span_para.setPropertyValue.assert_called_once_with("ParaLeftMargin", 500)


def test_ruby_placeholders_before_mark_astral_keeps_real_base():
    from plugin.writer.html_import_styles import astral_token_prefix, mark_astral_control_chars
    from plugin.writer.html_ruby import ImportRubySpan, ruby_placeholders, ruby_token_prefix

    html = "<p><ruby>\U0002000b<rt>じょう</rt></ruby></p>"
    after_ruby, spans = ruby_placeholders(html, "n1")
    after_astral, marked = mark_astral_control_chars(after_ruby, "n1")
    assert marked is True
    assert spans == [ImportRubySpan("\U0002000b", "じょう", 0)]
    assert after_astral == f"<p>{ruby_token_prefix('n1')}0]]{astral_token_prefix('n1')}2000b]]</p>"


def test_mark_astral_control_chars_preserves_low_control_planes_only():
    from plugin.writer.html_import_styles import astral_token_prefix, mark_astral_control_chars

    html = '<p data-lo-style="Standard">A\U0001f600B \U0002000b \U00010000</p><style>.x{content:"\U0002000b";}</style>'
    marked, changed = mark_astral_control_chars(html, "n1")
    assert changed is True
    pfx = astral_token_prefix("n1")
    assert f"<p data-lo-style=\"Standard\">A\U0001f600B {pfx}2000b]] {pfx}10000]]</p>" in marked
    assert '<style>.x{content:"\U0002000b";}</style>' in marked

    plain, plain_changed = mark_astral_control_chars("<p>A\U0001f600B</p>", "n1")
    assert plain_changed is False
    assert plain == "<p>A\U0001f600B</p>"


def test_hold_line_breaks_marks_breaks_starwriter_drops():
    from plugin.writer.html_import_styles import empty_paragraph_token, hold_line_breaks

    tok = empty_paragraph_token("n1")
    held_cases = [
        ("<p>Sig<br/></p>", f"<p>Sig<br/>{tok}</p>"),
        ("<p><br/></p>", f"<p><br/>{tok}</p>"),
        ("<p>one <br/> two</p>", f"<p>one <br/>{tok} two</p>"),
        ("<p>a<BR><br /></p>", f"<p>a<BR>{tok}<br />{tok}</p>"),
        ("<td>cell<br/></td>", f"<td>cell<br/>{tok}</td>"),
        ("x<br>", f"x<br>{tok}"),
        ("<p>AT&T<br/></p>", f"<p>AT&T<br/>{tok}</p>"),
    ]
    for raw, expected in held_cases:
        out, changed = hold_line_breaks(raw, "n1")
        assert changed is True, raw
        assert out == expected, raw

    unchanged_cases = [
        "<p>a<br/>b</p>",
        "<p>a<br>\nb</p>",
        "<p>a<br/>\n</p>",
        "<p>a<br/>&#160;b</p>",
        "<p>no breaks</p>",
    ]
    for raw in unchanged_cases:
        out, changed = hold_line_breaks(raw, "n1")
        assert changed is False, raw
        assert out == raw, raw


def test_attach_write_report_style_misses_dedupes_and_formats_messages():
    from plugin.writer.html_import_styles import StyleTokenMiss, WriteReport, attach_write_report

    ambig = StyleTokenMiss("data-lo-style", "AB", "AMBIGUOUS_NAME", ("A B", "A  B"))
    missing_style = StyleTokenMiss("data-lo-style", "Headng1", "STYLE_NOT_FOUND", ("Heading 1", "Heading 2"))
    missing_list = StyleTokenMiss("data-lo-list", "NoList", "STYLE_NOT_FOUND", ())
    report = WriteReport(style_misses=[ambig, missing_style, ambig, missing_list, missing_style])

    res = attach_write_report({"status": "ok"}, report)
    warnings = res["warnings"]
    assert len(warnings) == 3, warnings

    assert warnings[0] == {
        "code": "AMBIGUOUS_NAME",
        "message": (
            "data-lo-style='AB' matches several paragraph styles ('A B', 'A  B'), "
            "so it was not applied and the paragraph has 'Standard'. Use the exact style name."
        ),
    }
    assert warnings[1] == {
        "code": "STYLE_NOT_FOUND",
        "message": (
            "No paragraph style is named data-lo-style='Headng1', "
            "so it was not applied and the paragraph has 'Standard'. "
            "Close names: 'Heading 1', 'Heading 2'."
        ),
    }
    assert warnings[2] == {
        "code": "STYLE_NOT_FOUND",
        "message": "No numbering style is named data-lo-list='NoList', so it was not applied.",
    }
