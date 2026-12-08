# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.writer.html_block_replace."""

from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest

from plugin.tests.testing_utils import FakeUnoEnum


def make_paragraph_edge_range(is_start: bool, is_end: bool) -> MagicMock:
    """Mock an XTextRange whose start and end cursors report paragraph boundary status."""
    start_cur = MagicMock()
    start_cur.isStartOfParagraph.return_value = is_start
    end_cur = MagicMock()
    end_cur.isEndOfParagraph.return_value = is_end
    text = MagicMock()
    text.createTextCursorByRange.side_effect = lambda pos: start_cur if pos == "start" else end_cur
    rng = MagicMock()
    rng.getText.return_value = text
    rng.getStart.return_value = "start"
    rng.getEnd.return_value = "end"
    rng.insertDocumentFromURL = MagicMock()
    return rng


@pytest.mark.parametrize(
    ("content", "start_edge", "end_edge", "expected_apply", "expected_note"),
    [
        ('<p data-lo-style="Heading2">content</p>', True, True, True, None),
        ('<p data-lo-style="Heading2">content</p>', True, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<p data-lo-style="Heading2">content</p>', False, True, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<p data-lo-style="Heading2">content</p>', False, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<p data-lo-para="text-align:center">content</p>', True, True, True, None),
        ('<p data-lo-para="text-align:center">content</p>', True, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<p data-lo-para="text-align:center">content</p>', False, True, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<p data-lo-para="text-align:center">content</p>', False, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<ol><li data-lo-list="Numbering 123">content</li></ol>', True, True, True, None),
        ('<ol><li data-lo-list="Numbering 123">content</li></ol>', False, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<ol><li data-lo-list-id="listAuto1">content</li></ol>', True, True, True, None),
        ('<ol><li data-lo-list-id="listAuto1">content</li></ol>', False, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<ol><li data-lo-list-level="1">content</li></ol>', True, True, True, None),
        ('<ol><li data-lo-list-level="0">content</li></ol>', True, True, True, None),
        ('<ol><li data-lo-list-unnumbered="true">content</li></ol>', True, True, True, None),
    ],
)
def test_lo_style_for_replaced_range(content, start_edge, end_edge, expected_apply, expected_note):
    from plugin.writer.html_block_replace import lo_style_for_replaced_range

    apply, note = lo_style_for_replaced_range(
        content, make_paragraph_edge_range(start_edge, end_edge)
    )
    assert apply is expected_apply
    assert note == expected_note


def test_lo_style_for_replaced_range_non_block_tokens():
    from plugin.writer.html_block_replace import lo_style_for_replaced_range

    rng = MagicMock()

    # Span token -> (False, None), range cursor methods not probed
    apply, note = lo_style_for_replaced_range('<span data-lo-style="Heading2">x</span>', rng)
    assert apply is False
    assert note is None
    rng.getText.assert_not_called()

    # Body-text mention -> (False, None)
    apply, note = lo_style_for_replaced_range('<p>The attribute data-lo-style is cool</p>', rng)
    assert apply is False
    assert note is None
    rng.getText.assert_not_called()

    # Table-only token -> (False, None)
    apply, note = lo_style_for_replaced_range(
        '<table><tr><td data-lo-style="Heading2">cell</td></tr></table>', rng
    )
    assert apply is False
    assert note is None
    rng.getText.assert_not_called()

    # Span para -> (False, None), range cursor methods not probed
    rng.reset_mock()
    apply, note = lo_style_for_replaced_range('<span data-lo-para="text-align:center">x</span>', rng)
    assert apply is False
    assert note is None
    rng.getText.assert_not_called()

    # Table-only para -> (False, None)
    rng.reset_mock()
    apply, note = lo_style_for_replaced_range(
        '<table><tr><td data-lo-para="text-align:center">cell</td></tr></table>', rng
    )
    assert apply is False
    assert note is None
    rng.getText.assert_not_called()


def test_lo_style_for_replaced_range_multiblock_partial():
    from plugin.writer.html_block_replace import lo_style_for_replaced_range

    def make_range(is_start: bool, is_end: bool, *, same_para: bool) -> MagicMock:
        rng = make_paragraph_edge_range(is_start, is_end)
        rng.getText.return_value.compareRegionStarts.return_value = 0 if same_para else 1
        return rng

    # Multi-paragraph partial: middle-only attrs apply cleanly without warning.
    assert lo_style_for_replaced_range(
        '<p>a</p><p data-lo-style="Heading2">b</p><p>c</p>',
        make_range(False, False, same_para=False),
    ) == (True, None)

    # Multi-paragraph partial: styled edge + styled middle applies middle and warns.
    assert lo_style_for_replaced_range(
        '<p data-lo-style="Standard">a</p><p data-lo-style="Heading2">b</p><p data-lo-style="Standard">c</p>',
        make_range(False, False, same_para=False),
    ) == (True, "STYLE_IGNORED_PARTIAL_MATCH")

    # Multi-paragraph partial: styled edges only skips all and warns.
    assert lo_style_for_replaced_range(
        '<p data-lo-style="Standard">a</p><p>b</p><p data-lo-style="Standard">c</p>',
        make_range(False, False, same_para=False),
    ) == (False, "STYLE_IGNORED_PARTIAL_MATCH")

    # Multi-paragraph whole-start + partial-end: styled first block applies without warning.
    assert lo_style_for_replaced_range(
        '<p data-lo-style="Heading1">a</p><p>b</p>',
        make_range(True, False, same_para=False),
    ) == (True, None)

    # Single-paragraph partial: even multi-block HTML skips all block styles and warns.
    assert lo_style_for_replaced_range(
        '<p data-lo-style="Caption">CAPX</p><p data-lo-style="Heading2">HEADX</p>',
        make_range(True, False, same_para=True),
    ) == (False, "STYLE_IGNORED_PARTIAL_MATCH")


@pytest.mark.parametrize("recording", [False, True])
def test_replace_whole_paragraphs_works_without_styles_module(recording):
    import sys
    from plugin.writer import html_block_replace, html_import, record_changes

    model = MagicMock()
    rng = MagicMock()
    text_obj = rng.getText.return_value
    cursor = MagicMock()
    cursor.goLeft.return_value = False
    second = MagicMock()
    second.goRight.return_value = False
    text_obj.createTextCursorByRange.side_effect = lambda r: second if r is rng.getEnd.return_value else cursor
    cursor.getPropertySetInfo.return_value = None
    second.getPropertySetInfo.return_value = None

    with (
        patch.dict(sys.modules, {"plugin.writer.paragraph_style_apply": None, "plugin.writer.style_values": None}),
        patch.object(record_changes, "is_recording_changes", return_value=recording),
        patch.object(record_changes, "record_changes", return_value=MagicMock()),
        patch.object(record_changes, "redline_spans", return_value=[]),
        patch.object(html_import, "import_and_drop_leftover", return_value=MagicMock()) as imp,
    ):
        html_block_replace._replace_whole_paragraphs(
            model, MagicMock(), rng, "<p>new</p>", apply_styles=True, hosts=(None,)
        )

    imp.assert_called_once()


def test_restore_struck_paragraphs_leaves_complex_colors_off_portions():
    from plugin.writer import html_block_replace, html_import

    cur_cc = MagicMock(name="cur_cc")
    para_props = {"CharWeight": 100.0, "CharComplexColor": cur_cc}
    portion = MagicMock()
    portion.getString.return_value = "text"
    portion.getPropertyValue.side_effect = para_props.__getitem__

    para = MagicMock()
    para.hasElements.return_value = True
    para.getString.return_value = "text"
    para.getPropertyValue.side_effect = para_props.__getitem__
    para.createEnumeration.return_value = FakeUnoEnum([portion])

    text_obj = MagicMock()
    text_obj.compareRegionStarts.return_value = 0

    snapshot = {"CharWeight": 150.0, "CharComplexColor": MagicMock(name="snap_cc")}

    with (
        patch.object(html_block_replace, "_range_paragraphs", return_value=[para]),
        patch.object(html_block_replace.record_changes, "record_changes", return_value=nullcontext()),
        patch.object(html_import, "restore_paragraph_format"),
        patch.object(html_block_replace, "_apply_char_items") as apply_char_items,
    ):
        html_block_replace._restore_struck_paragraphs(
            MagicMock(),
            text_obj,
            MagicMock(),
            [(para, snapshot)],
        )

    apply_char_items.assert_called_once()
    assert apply_char_items.call_args.args[1] == [("CharWeight", 150.0)]


@pytest.mark.parametrize(
    ("anchored", "has_following", "expected_shape"),
    [
        ([], True, "previous"),
        ([MagicMock()], True, "following"),
        ([MagicMock()], False, "text"),
    ],
)
def test_deletion_shape_skips_previous_when_predecessor_anchors_object(
    anchored, has_following, expected_shape
):
    from plugin.writer import html_block_replace

    model = MagicMock()
    rng = MagicMock()
    rng.getStart.return_value = "rng_start"
    rng.getEnd.return_value = "rng_end"

    prev_para = MagicMock()
    prev_para.createContentEnumeration.side_effect = lambda _svc: FakeUnoEnum(anchored)

    prev_cur = MagicMock()
    prev_cur.goLeft.return_value = True
    prev_cur.getString.return_value = "\n"
    prev_cur.getStart.return_value = "prev_start"

    prev_start_cur = MagicMock()
    prev_start_cur.createEnumeration.side_effect = lambda: FakeUnoEnum([prev_para])

    follow_cur = MagicMock()
    follow_cur.goRight.return_value = has_following
    follow_cur.getString.return_value = "\n"
    follow_cur.getEnd.return_value = "follow_end"

    follow_end_cur = MagicMock()
    doomed_cur = MagicMock()

    cursors = {
        "rng_start": [prev_cur, doomed_cur],
        "prev_start": [prev_start_cur, doomed_cur],
        "rng_end": [follow_cur],
        "follow_end": [follow_end_cur],
    }

    text_obj = MagicMock()
    text_obj.createTextCursorByRange.side_effect = lambda pos: cursors[pos].pop(0)

    with (
        patch.object(html_block_replace, "sections_at", return_value=[]),
        patch.object(html_block_replace.record_changes, "has_redline_covering", return_value=False),
        patch.object(html_block_replace.record_changes, "has_redline_overlapping", return_value=False),
        patch.object(html_block_replace.html_import, "starts_new_page", return_value=False),
    ):
        shape, _doomed = html_block_replace._deletion_shape(model, text_obj, rng)

    assert shape == expected_shape
