# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.writer.html_replace."""

from unittest.mock import MagicMock, patch

import pytest

import plugin.writer.html_block_replace as html_block_replace
import plugin.writer.html_replace as html_replace


def test_replace_single_range_block_html_in_cell_raises_coded_error():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    model = MagicMock()
    text_range = MagicMock()
    cell_cursor = MagicMock()
    cell_cursor.getPropertyValue.return_value = MagicMock()  # TextTable is not None
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = cell_cursor
    text_range.getText.return_value = text_obj

    with patch.object(html_import, "insert_mixed_or_plain_html", side_effect=RuntimeError("nested xtext failure")), \
         patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"):
        with pytest.raises(ToolExecutionError) as exc_info:
            html_replace.replace_single_range_with_content(model, text_range, "<p>block</p>", MagicMock())
        assert exc_info.value.code == "TABLE_BLOCK_IN_CELL"
        assert "Rich/block HTML can't be inserted inside a table cell" in str(exc_info.value)


_FRAME = ('<div data-lo-style="Standard"><div style="float:left" class="graphic-fr1" id="Assinatura">'
          '<img style="height:1cm" alt="" src=""/></div><div style="clear:both; line-height:0;">&nbsp;</div>'
          'Pelotas.</div>')


def test_full_document_refuses_before_deleting_anything():
    from plugin.framework.errors import ToolExecutionError
    from tests.writer.test_image_placeholders import _graphics_doc

    model = _graphics_doc()
    with pytest.raises(ToolExecutionError):
        html_replace.replace_full_document(model, None, _FRAME)
    model.getText.assert_not_called()


def test_replace_single_range_returns_failures_and_inline_skipped():
    from plugin.writer import html_import, write_report

    model = MagicMock()
    ctx = MagicMock()
    text_range = MagicMock()
    text_obj = MagicMock()
    text_obj.getString.return_value = ""
    text_range.getText.return_value = text_obj
    cursor = MagicMock()
    text_obj.createTextCursorByRange.return_value = cursor

    # Block replacement returns failures from insert_mixed_or_plain_html
    fake_report = write_report.WriteReport(unapplied_para=["font-size"])
    with patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"), \
         patch.object(html_import, "insert_mixed_or_plain_html", return_value=fake_report) as mock_ins, \
         patch.object(html_block_replace, "lo_style_for_replaced_range", return_value=(True, None)):
        rep = html_replace.replace_single_range_with_content(
            model, text_range, '<p data-lo-para="font-size:12pt">text</p>', ctx
        )
    assert rep.unapplied_para == ["font-size"]
    assert rep.style_skips == []
    mock_ins.assert_called_once()

    # Inline replacement returns property names from skipped inline tags
    cursor.getPropertyValue.return_value = "Standard"
    with patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"), \
         patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch("plugin.writer.record_changes.is_recording_changes", return_value=False):
        rep_inline = html_replace.replace_single_range_with_content(
            model, text_range, '<span data-lo-para="text-align:center; font-size:10pt">inline</span>', ctx
        )
    assert rep_inline.unapplied_para == ["text-align", "font-size"]
    assert rep_inline.style_skips == []


def test_replace_single_range_in_cell_preserves_markup_in_control():
    from plugin.framework.errors import ToolExecutionError

    model = MagicMock()
    text_obj = MagicMock()
    start_cursor = MagicMock()
    start_cursor.getPropertyValue.return_value = MagicMock()  # TextTable is not None -> in_table_cell
    text_obj.createTextCursorByRange.return_value = start_cursor

    text_range = MagicMock()
    text_range.getText.return_value = text_obj
    text_range.getString.return_value = "old"

    with (
        patch("plugin.writer.html_import.image_placeholders.keep_placeholder_images") as keep_imgs,
        patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"),
        patch("plugin.writer.html_import.range_covers_whole_paragraphs", return_value=False),
        patch("plugin.writer.html_block_replace.lo_style_for_replaced_range", return_value=(False, None)),
        patch(
            "plugin.writer.html_import.insert_mixed_or_plain_html",
            side_effect=ToolExecutionError("cannot insert inside control", code="MARKUP_IN_CONTROL"),
        ),
    ):
        keep_imgs.return_value.__enter__.return_value = "<p>block</p>"
        with pytest.raises(ToolExecutionError) as exc_info:
            html_replace.replace_single_range_with_content(model, text_range, "<p>block</p>", MagicMock())
    assert exc_info.value.code == "MARKUP_IN_CONTROL"
