# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for plugin/writer/html_insert.py. No LibreOffice."""

from unittest.mock import MagicMock, patch

import pytest

from plugin.tests.testing_utils import FakeUnoEnum
from plugin.writer import html_insert
from plugin.writer.write_report import WriteReport


@pytest.mark.parametrize("fragment", ["<b>x</b>\n", "\r\n<b>x</b>"])
def test_insert_inline_at_cursor_drops_edge_newlines(fragment):
    from plugin.writer import html_import

    cursor = MagicMock()
    text = cursor.getText.return_value
    text.getString.return_value = ""
    with patch.object(html_import, "insert_html_fragment_at_cursor") as frag:
        html_insert.insert_inline_at_cursor(MagicMock(), MagicMock(), cursor, fragment)
    text.insertString.assert_not_called()
    frag.assert_called_once()
    assert frag.call_args.args[1] == "<body><b>x</b>"


def test_insert_inline_at_cursor_does_not_unescape_plain_text_again():
    """apply_document_content.py decodes only complete references; a second html.unescape turned "&sect 2o"
    into "§ 2o"."""

    from plugin.writer import html_import

    cursor = MagicMock()
    with patch.object(html_import, "insert_html_fragment_at_cursor"):
        html_insert.insert_inline_at_cursor(MagicMock(), MagicMock(), cursor, "&sect 2o ")
    cursor.getText.return_value.insertString.assert_called_once_with(cursor, "&sect 2o ", False)


def test_insert_inline_at_cursor_paints_ruby_instead_of_gluing_the_reading():
    import re
    from plugin.writer import field_restore, html_import

    cursor = MagicMock()
    cursor.getText.return_value.getString.return_value = ""
    hit_cur = MagicMock()
    hit_cur.goRight.return_value = True
    hit_cur.getString.return_value = "漢字"
    m = re.match(r"\[\[WA-RUBY:([a-zA-Z0-9]+):(\d+)\]\]", "[[WA-RUBY:abc123:0]]")
    assert m is not None
    with patch.object(html_import, "insert_html_fragment_at_cursor") as frag, \
         patch.object(
             field_restore,
             "find_tokens",
             side_effect=lambda _t, prefix, _re, **_kw: [(hit_cur, m)] if prefix.startswith("[[WA-RUBY:") else [],
         ):
        html_insert.insert_inline_at_cursor(MagicMock(), MagicMock(), cursor, "<ruby>漢字<rt>かんじ</rt></ruby>")
    imported = frag.call_args.args[1]
    assert imported.startswith("<body>[[WA-RUBY:") and imported.endswith(":0]]漢字")
    hit_cur.setString.assert_called_once_with("")
    hit_cur.setPropertyValue.assert_any_call("RubyText", "かんじ")


def test_insert_inline_at_cursor_reports_unapplied_para():
    from plugin.writer import field_restore, html_import

    cursor = MagicMock()
    cursor.getText.return_value.getString.return_value = ""
    with patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch.object(field_restore, "find_tokens", return_value=[]):
        report = html_insert.insert_inline_at_cursor(
            MagicMock(),
            MagicMock(),
            cursor,
            '<span data-lo-para="text-align:center">x</span>',
        )
    assert report.unapplied_para == ["text-align"]


def test_insert_content_at_position_two_ranges_clears_non_collapsed_range():
    from plugin.writer.html_insert import insert_content_at_position

    rng0 = MagicMock()
    rng0.getStart.return_value = MagicMock()
    rng0.getEnd.return_value = MagicMock()
    rng0.getText.return_value.compareRegionStarts.return_value = 0
    rng0.supportsService.return_value = False

    rng1 = MagicMock()
    rng1.getStart.return_value = MagicMock()
    rng1.getEnd.return_value = MagicMock()
    rng1.getText.return_value.compareRegionStarts.return_value = -1
    rng1.getText.return_value.createTextCursorByRange.return_value = MagicMock()
    rng1.supportsService.return_value = False

    sel = MagicMock()
    sel.getCount.return_value = 2
    sel.getByIndex.side_effect = lambda i: rng0 if i == 0 else rng1

    controller = MagicMock()
    controller.getSelection.return_value = sel

    model = MagicMock()
    model.getCurrentController.return_value = controller
    model.getText.return_value.createTextCursor.return_value = MagicMock()

    with patch(
        "plugin.writer.html_import.insert_mixed_or_plain_html"
    ), patch(
        "plugin.writer.html_insert.raise_if_range_hosts_nested_table",
    ), patch(
        # The mock text's canned comparisons cannot say where a cursor lands.
        "plugin.writer.html_block_replace.insert_start_anchor",
        return_value=None,
    ):
        insert_content_at_position(model, MagicMock(), "<p>hi</p>", "selection")

    rng0.setString.assert_not_called()
    rng1.setString.assert_called_once_with("")


def test_open_absorb_paragraph_at_end_inserts_break_when_end_para_has_text():
    cursor = MagicMock()
    text = MagicMock()
    # Simulate non-empty absorb paragraph
    para = MagicMock()
    para.getString.return_value = "Existing"
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = para
    cursor.getText.return_value = text_obj
    cursor.getStart.return_value = MagicMock()

    html_insert._open_absorb_paragraph_at_end(text, cursor, recording=False)
    text.insertControlCharacter.assert_called_once_with(cursor, 0, False)


def test_open_absorb_paragraph_at_end_inserts_break_for_image_only_paragraph():
    cursor = MagicMock()
    text = MagicMock()
    para = MagicMock()
    para.getString.return_value = ""

    portion = MagicMock()
    portion.getString.return_value = ""
    portion.getPropertyValue.return_value = "TextContent"
    inner_para = MagicMock()
    inner_para.createEnumeration.return_value = FakeUnoEnum([portion])
    para.createEnumeration.return_value = FakeUnoEnum([inner_para])
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = para
    cursor.getText.return_value = text_obj
    cursor.getStart.return_value = MagicMock()

    html_insert._open_absorb_paragraph_at_end(text, cursor, recording=False)
    text.insertControlCharacter.assert_called_once_with(cursor, 0, False)


def test_open_absorb_paragraph_at_end_skips_break_when_end_para_empty():
    cursor = MagicMock()
    text = MagicMock()
    para = MagicMock()
    para.getString.return_value = ""
    para.createEnumeration.return_value = FakeUnoEnum([])
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = para
    cursor.getText.return_value = text_obj
    cursor.getStart.return_value = MagicMock()

    html_insert._open_absorb_paragraph_at_end(text, cursor, recording=False)
    text.insertControlCharacter.assert_not_called()


def test_open_absorb_paragraph_at_end_opens_break_for_spaces_or_recording():
    cursor = MagicMock()
    text = MagicMock()
    para = MagicMock()
    para.getString.return_value = "   "
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = para
    cursor.getText.return_value = text_obj
    cursor.getStart.return_value = MagicMock()

    html_insert._open_absorb_paragraph_at_end(text, cursor, recording=False)
    text.insertControlCharacter.assert_called_once_with(cursor, 0, False)

    text.reset_mock()
    para.getString.return_value = ""
    para.createEnumeration.return_value = FakeUnoEnum([])
    html_insert._open_absorb_paragraph_at_end(text, cursor, recording=True)
    text.insertControlCharacter.assert_called_once_with(cursor, 0, False)


def test_insert_content_at_position_nested_table_is_not_appended_at_end():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.html_insert import insert_content_at_position

    text_rng = MagicMock()
    text_rng.getText.return_value.createTextCursorByRange.return_value = MagicMock()
    text_rng.supportsService.return_value = False
    sel = MagicMock()
    sel.getCount.return_value = 1
    sel.getByIndex.return_value = text_rng
    controller = MagicMock()
    controller.getSelection.return_value = sel
    body_cursor = MagicMock()
    model = MagicMock()
    model.getCurrentController.return_value = controller
    model.getText.return_value.createTextCursor.return_value = body_cursor

    with patch(
        "plugin.writer.html_import.insert_mixed_or_plain_html"
    ) as mock_insert, patch(
        "plugin.writer.html_insert.raise_if_range_hosts_nested_table",
        side_effect=ToolExecutionError("nested tables"),
    ):
        with pytest.raises(ToolExecutionError, match="nested tables"):
            insert_content_at_position(model, MagicMock(), "<p>hi</p>", "selection")
    mock_insert.assert_not_called()
    body_cursor.gotoEnd.assert_not_called()


def test_insert_content_at_position_clear_failure_is_not_moved_to_end():
    from plugin.writer.html_insert import insert_content_at_position

    text_rng = MagicMock()
    text_rng.getText.return_value.createTextCursorByRange.return_value = MagicMock()
    text_rng.supportsService.return_value = False
    text_rng.setString.side_effect = RuntimeError("clear failed")
    sel = MagicMock()
    sel.getCount.return_value = 1
    sel.getByIndex.return_value = text_rng
    controller = MagicMock()
    controller.getSelection.return_value = sel
    body_cursor = MagicMock()
    model = MagicMock()
    model.getCurrentController.return_value = controller
    model.getText.return_value.createTextCursor.return_value = body_cursor

    with patch(
        "plugin.writer.html_import.insert_mixed_or_plain_html"
    ) as mock_insert, patch(
        "plugin.writer.html_insert.raise_if_range_hosts_nested_table",
    ):
        with pytest.raises(RuntimeError, match="clear failed"):
            insert_content_at_position(model, MagicMock(), "<p>hi</p>", "selection")
    mock_insert.assert_not_called()
    body_cursor.gotoEnd.assert_not_called()


def test_open_absorb_paragraph_at_end_raises_when_break_fails():
    cursor = MagicMock()
    text = MagicMock()
    para = MagicMock()
    para.getString.return_value = "Existing"
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = para
    cursor.getText.return_value = text_obj
    cursor.getStart.return_value = MagicMock()
    text.insertControlCharacter.side_effect = RuntimeError("break failed")
    with pytest.raises(RuntimeError, match="break failed"):
        html_insert._open_absorb_paragraph_at_end(text, cursor, recording=False)


@pytest.mark.parametrize(
    "content,at_start,at_end,expected",
    [
        ("new ", False, False, "inline"),
        ("<b>x</b> ", True, False, "inline"),
        (r"\(x\)", False, False, "inline"),
        (r"<p>\(x\)</p>", False, False, "after"),
        ("<p>A</p>", False, False, "after"),
        ("<p>A</p>", False, True, "after"),
        ("A\nB", False, False, "after"),
        ("<p>A</p>", True, False, "import"),
        ("<p>A</p>", True, True, "import"),
        ("new ", True, True, "import"),
    ],
)
def test_insert_content_at_position_caret_routing(content, at_start, at_end, expected):
    from plugin.writer.html_insert import insert_content_at_position
    from plugin.writer.write_report import WriteReport

    rng = MagicMock()
    rng_text = MagicMock()
    rng_text.compareRegionStarts.return_value = 0
    cursor = MagicMock()
    cursor.isStartOfParagraph.return_value = at_start
    cursor.isEndOfParagraph.return_value = at_end
    rng_text.createTextCursorByRange.return_value = cursor
    rng.getText.return_value = rng_text

    model = MagicMock()
    model.getCurrentController.return_value = MagicMock()

    with (
        patch("plugin.writer.html_insert.live_insert_range", return_value=(rng, False)),
        patch("plugin.writer.html_insert.raise_if_range_hosts_nested_table"),
        patch("plugin.writer.html_insert.insert_inline_at_cursor") as mock_inline,
        patch("plugin.writer.html_insert.insert_html_after_paragraph", return_value=WriteReport()) as mock_after,
        patch("plugin.writer.html_import.insert_mixed_or_plain_html", return_value=WriteReport()) as mock_import,
    ):
        report = insert_content_at_position(model, MagicMock(), content, "selection")

    rng.setString.assert_called_once_with("")
    if expected == "inline":
        mock_inline.assert_called_once()
        mock_after.assert_not_called()
        mock_import.assert_not_called()
    elif expected == "after":
        mock_after.assert_called_once()
        mock_inline.assert_not_called()
        mock_import.assert_not_called()
        assert report.snapped_to_paragraph is (not at_end)
    else:
        mock_import.assert_called_once()
        mock_inline.assert_not_called()
        mock_after.assert_not_called()


def test_insert_inline_at_cursor_plain_decodes_complete_entities():

    model = MagicMock()
    cursor = MagicMock()
    text = cursor.getText.return_value
    text.getString.return_value = ""
    html_insert.insert_inline_at_cursor(model, MagicMock(), cursor, "R&#36;5 &sect 2o &lt;b&gt;")
    text.insertString.assert_called_once_with(cursor, "R$5 &sect 2o <b>", False)


@pytest.mark.parametrize(
    "at_start,at_end,expected_path",
    [
        (False, False, "after"),
        (False, True, "after"),
        (True, False, "import"),
    ],
)
def test_insert_content_at_position_caret_block_applies_styles(at_start, at_end, expected_path):
    rng = MagicMock()
    rng_text = MagicMock()
    rng_text.compareRegionStarts.return_value = 0
    cursor = MagicMock()
    cursor.isStartOfParagraph.return_value = at_start
    cursor.isEndOfParagraph.return_value = at_end
    rng_text.createTextCursorByRange.return_value = cursor
    rng.getText.return_value = rng_text

    model = MagicMock()
    model.getCurrentController.return_value = MagicMock()
    content = '<p data-lo-style="Heading2">Inserted</p>'

    with (
        patch("plugin.writer.html_insert.live_insert_range", return_value=(rng, False)),
        patch("plugin.writer.html_insert.raise_if_range_hosts_nested_table"),
        patch("plugin.writer.html_insert.insert_html_after_paragraph", return_value=WriteReport()) as mock_after,
        patch("plugin.writer.html_import.insert_mixed_or_plain_html", return_value=WriteReport()) as mock_import,
    ):
        report = html_insert.insert_content_at_position(model, MagicMock(), content, "selection")

    assert report.style_skips == []
    if expected_path == "after":
        mock_after.assert_called_once()
        assert mock_after.call_args.kwargs["apply_styles"] is True
        assert report.snapped_to_paragraph is (not at_end)
    else:
        mock_import.assert_called_once()
        assert mock_import.call_args.kwargs["apply_styles"] is True


def test_insert_block_at_cursor_isolates_styled_leadin():
    cursor = MagicMock()
    text_obj = cursor.getText.return_value
    leftover = MagicMock()
    text_obj.createTextCursorByRange.return_value = leftover
    model = MagicMock()
    ctx = MagicMock()

    with (
        patch("plugin.writer.html_import.starts_with_char_formatting", return_value=True),
        patch("plugin.writer.html_insert.reset_direct_char_formatting") as mock_reset,
        patch(
            "plugin.writer.html_import.insert_mixed_or_plain_html",
            return_value=WriteReport(added_content=True),
        ) as mock_import,
        patch("plugin.writer.html_import.drop_leftover_paragraph") as mock_drop,
    ):
        html_insert.insert_html_at_cursor(model, ctx, cursor, "<p>New one</p>")

    text_obj.insertControlCharacter.assert_called_once()
    cursor.gotoPreviousParagraph.assert_called_once_with(False)
    mock_reset.assert_called_once_with(cursor)
    mock_import.assert_called_once()
    mock_drop.assert_called_once_with(leftover, merge_forward_after_table=False, model=model)


def test_insert_block_at_cursor_skips_drop_when_nothing_added():
    cursor = MagicMock()
    model = MagicMock()
    ctx = MagicMock()

    with (
        patch("plugin.writer.html_import.starts_with_char_formatting", return_value=True),
        patch("plugin.writer.html_insert.reset_direct_char_formatting"),
        patch(
            "plugin.writer.html_import.insert_mixed_or_plain_html",
            return_value=WriteReport(added_content=False),
        ),
        patch("plugin.writer.html_import.drop_leftover_paragraph") as mock_drop,
    ):
        html_insert.insert_html_at_cursor(model, ctx, cursor, "<p></p>")

    mock_drop.assert_not_called()
