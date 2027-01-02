# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Tests for plugin.writer.html_import_styles."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from plugin.writer import html_import_styles, write_report
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum
from tests.uno_fakes import FakeLineSpacing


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


class _Body:
    """Minimal UNO text body fake for testing same-style run batching."""

    def __init__(self, items: list[str], *, omit_last_after_table: bool = False) -> None:
        self.items = items
        self.omit_last_after_table = omit_last_after_table

    def createTextCursorByRange(self, pos: int) -> _Cur:
        return _Cur(self, pos)

    def compareRegionStarts(self, a: int, b: int) -> int:
        return (a < b) - (a > b)


class _BodyElem:
    def __init__(self, idx: int, is_para: bool) -> None:
        self._idx = idx
        self._is_para = is_para

    def supportsService(self, svc: str) -> bool:
        return self._is_para and svc == "com.sun.star.text.Paragraph"

    def getStart(self) -> int:
        return self._idx

    def getEnd(self) -> int:
        return self._idx


class _Cur:
    def __init__(self, body: _Body, pos: int) -> None:
        self.body = body
        self.anchor = pos
        self.pos = pos

    def getStart(self) -> int:
        return min(self.anchor, self.pos)

    def getEnd(self) -> int:
        return max(self.anchor, self.pos)

    def gotoStartOfParagraph(self, _expand: bool) -> bool:
        return True

    def gotoEndOfParagraph(self, _expand: bool) -> bool:
        return True

    def gotoRange(self, pos: int, expand: bool) -> None:
        self.pos = pos
        if not expand:
            self.anchor = pos

    def gotoNextParagraph(self, _expand: bool) -> bool:
        idx = self.pos + 1
        while idx < len(self.body.items) and self.body.items[idx] == "TABLE":
            idx += 1
        if idx >= len(self.body.items):
            return False
        self.anchor = idx
        self.pos = idx
        return True

    def getPropertyValue(self, name: str) -> str:
        return self.body.items[self.pos] if name == "ParaStyleName" else ""

    def createEnumeration(self) -> FakeUnoEnum:
        start, stop = self.getStart(), self.getEnd()
        elems: list[_BodyElem] = []
        for idx in range(start, stop + 1):
            is_para = self.body.items[idx] != "TABLE"
            if (
                self.body.omit_last_after_table
                and is_para
                and idx == stop
                and idx > 0
                and self.body.items[idx - 1] == "TABLE"
            ):
                continue
            elems.append(_BodyElem(idx, is_para))
        return FakeUnoEnum(elems)


def _run_apply_with_fake_body(
    items: list[str],
    records: list[html_import_styles.BlockRecord],
    *,
    end: int | None = None,
    omit_last_after_table: bool = False,
) -> tuple[list[tuple[int, int]], list[write_report.StyleTokenMiss]]:
    body = _Body(items, omit_last_after_table=omit_last_after_table)
    model = MagicMock()
    fam = MagicMock()
    style_names = ["Standard", "Text body", "Heading 1"]
    fam.getElementNames.return_value = style_names
    fam.hasByName.side_effect = lambda name: name in style_names
    model.getStyleFamilies.return_value.getByName.return_value = fam
    spans: list[tuple[int, int]] = []
    misses: list[write_report.StyleTokenMiss] = []

    def _record_apply(_model: Any, cur: Any, _style: str, **_kw: Any) -> None:
        spans.append((cur.getStart(), cur.getEnd()))

    with patch(
        "plugin.writer.paragraph_style_apply.apply_paragraph_style_preserving_direct_char",
        side_effect=_record_apply,
    ):
        html_import_styles.apply_block_lo_styles(
            model,
            body,
            MagicMock(getStart=lambda: 0),
            records,
            end=end,
            misses_out=misses,
        )
    return spans, misses


def test_block_styles_stop_at_the_end_of_the_import():
    """More styles than imported paragraphs must not style the text after the import (the old
    text a full_document had just deleted: its Delete turned into a Format change)."""
    spans, _misses = _run_apply_with_fake_body(
        ["Text body"] * 4,
        [html_import_styles.BlockRecord(style="Standard") for _idx in range(4)],
        end=2,
    )
    assert spans == [(0, 1)]


@pytest.mark.parametrize(
    ("items", "records", "omit_last", "expected_spans", "expected_miss_count"),
    [
        (
            ["Text body"] * 3,
            [html_import_styles.BlockRecord(style="Nope") for _idx in range(3)],
            False,
            [(0, 2)],
            3,
        ),
        (
            ["Text body", "Standard", "Text body", "Text body", "Text body", "Text body"],
            [
                html_import_styles.BlockRecord(style="Standard"),
                html_import_styles.BlockRecord(style="Standard"),
                html_import_styles.BlockRecord(style="Standard"),
                html_import_styles.BlockRecord(style="Standard", list_level=1, in_list=True),
                html_import_styles.BlockRecord(style="Heading1"),
                html_import_styles.BlockRecord(style="Standard"),
            ],
            False,
            [(0, 0), (2, 2), (3, 3), (4, 4), (5, 5)],
            0,
        ),
        (
            ["Text body", "Text body", "TABLE", "Text body", "Text body"],
            [html_import_styles.BlockRecord(style="Standard") for _idx in range(4)],
            False,
            [(0, 1), (3, 4)],
            0,
        ),
        (
            ["Text body", "TABLE", "Text body"],
            [html_import_styles.BlockRecord(style="Standard") for _idx in range(2)],
            True,
            [(0, 0), (2, 2)],
            0,
        ),
    ],
    ids=["plain_run", "breaks", "table", "enumeration_mismatch"],
)
def test_apply_block_lo_styles_restyles_same_style_runs_once(
    items: list[str],
    records: list[html_import_styles.BlockRecord],
    omit_last: bool,
    expected_spans: list[tuple[int, int]],
    expected_miss_count: int,
) -> None:
    spans, misses = _run_apply_with_fake_body(
        items, records, omit_last_after_table=omit_last
    )
    assert spans == expected_spans
    assert len(misses) == expected_miss_count
    assert [m.code for m in misses] == ["STYLE_NOT_FOUND"] * expected_miss_count


def test_apply_block_lo_styles_caps_run_at_capture_limit() -> None:
    with patch("plugin.writer.paragraph_style_apply.CAPTURE_PARA_LIMIT", 2):
        spans, _misses = _run_apply_with_fake_body(
            ["Text body"] * 3,
            [html_import_styles.BlockRecord(style="Standard") for _idx in range(3)],
        )
    assert spans == [(0, 1), (2, 2)]


def test_same_style_run_does_not_slice_records() -> None:
    class _NoSliceList(list):
        def __getitem__(self, item: Any) -> Any:
            if isinstance(item, slice):
                raise AssertionError("records must not be sliced")
            return super().__getitem__(item)

    records = _NoSliceList(
        [html_import_styles.BlockRecord(style="Standard") for _idx in range(3)]
    )
    spans, _misses = _run_apply_with_fake_body(["Text body"] * 3, records)
    assert spans == [(0, 2)]


def test_apply_block_lo_styles_resolves_each_token_once() -> None:
    with patch.object(
        html_import_styles,
        "resolve_paragraph_style_token",
        wraps=html_import_styles.resolve_paragraph_style_token,
    ) as resolve_mock:
        spans, misses = _run_apply_with_fake_body(
            ["Text body"] * 3,
            [html_import_styles.BlockRecord(style="Nope") for _idx in range(3)],
        )
    assert resolve_mock.call_count == 1
    assert spans == [(0, 2)]
    assert len(misses) == 3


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
        misses: list[write_report.StyleTokenMiss] = []
        with patch("plugin.writer.paragraph_style_apply.apply_paragraph_style_preserving_direct_char") as apply:
            html_import_styles.apply_block_lo_styles(
                model, text, MagicMock(), [html_import_styles.BlockRecord(style=token)], misses_out=misses
            )
        assert apply.call_args.args[2] == want, (token, apply.call_args.args[2])
        if token == "AB":
            assert misses == [
                write_report.StyleTokenMiss("data-lo-style", "AB", "AMBIGUOUS_NAME", ("A B", "A  B"))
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

    misses: list[write_report.StyleTokenMiss] = []
    with patch("plugin.writer.paragraph_style_apply.apply_paragraph_style_preserving_direct_char") as apply:
        html_import_styles.apply_block_lo_styles(
            model, text, MagicMock(), [html_import_styles.BlockRecord(style="Nope")], misses_out=misses,
        )
    assert apply.call_args.args[2] == "Standard"
    assert misses == [
        write_report.StyleTokenMiss("data-lo-style", "Nope", "STYLE_NOT_FOUND", ())
    ]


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
            html_import_styles.BlockRecord(para="margin-left:2cm; text-shadow:none"),
            html_import_styles.BlockRecord(para="text-align:right"),
        ],
    )
    # text-shadow dropped by parser, margin-left failed at runtime, text-align unreached
    assert failed == ["text-shadow", "margin-left", "text-align"]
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
    from plugin.writer import style_values
    from plugin.writer.html_import_styles import parse_data_lo_para

    # setitem on __dict__ (not setattr) so undo removes the attribute instead of leaving a
    # materialised MagicMock child; other tests check that createUnoStruct is absent.
    monkeypatch.setitem(style_values.uno.__dict__, "createUnoStruct", lambda _name: FakeLineSpacing())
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


def test_every_read_para_name_has_a_writer_or_is_imported_inline():
    """Every CSS name the read side emits in data-lo-para has a writer or is imported as inline CSS.

    A property added to the read table without a writer would otherwise only show up as
    one more warning; this makes it a test failure that forces a decision.
    """
    from plugin.writer import xhtml_style_postprocess

    read_names = xhtml_style_postprocess.READ_PARA_NAMES
    writers = set(html_import_styles._para_writers())
    inline = xhtml_style_postprocess.PARA_TEXT_NAMES
    assert not writers & inline
    assert read_names - writers - inline == set()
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
        ["background-color:#ff0000; color:#ff0000"],
    ) == ["margin-left", "text-align", "background-color"]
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
        True,  # para 1 NumberingIsNumber (already counted)
        "888888",  # para 2 current NumberingStyleName (fresh auto id)
        True,  # para 2 NumberingIsNumber (already counted)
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

    with patch("plugin.writer.paragraph_style_apply.apply_paragraph_style_preserving_direct_char"):
        html_import_styles.apply_block_lo_styles(
            model,
            text,
            MagicMock(),
            [html_import_styles.BlockRecord(style="Numbered Clause", list_unnumbered=True, in_list=False)],
        )

    calls = [c.args for c in walk_cur.setPropertyValue.call_args_list]
    assert ("NumberingStyleName", "") in calls
    assert not any(c[0] == "NumberingIsNumber" for c in calls)


def test_apply_block_lo_styles_non_list_unnumbered_clears_outline_numbering():
    model = MagicMock()
    para_fam = MagicMock()
    para_fam.getElementNames.return_value = ["Heading 1"]
    model.getStyleFamilies.return_value.getByName.return_value = para_fam

    text = MagicMock()
    walk_cur = MagicMock()
    walk_cur.getPropertyValue.side_effect = ["Heading 1", "Outline"]
    walk_cur.gotoNextParagraph.return_value = False
    text.createTextCursorByRange.return_value = walk_cur

    with patch("plugin.writer.paragraph_style_apply.apply_paragraph_style_preserving_direct_char"):
        html_import_styles.apply_block_lo_styles(
            model,
            text,
            MagicMock(),
            [html_import_styles.BlockRecord(style="Heading 1", list_unnumbered=True, in_list=False)],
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


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("", False),
        (None, False),
        ("hello world", False),
        ("<b>bold</b> text", False),
        ('<span style="background: transparent">Title</span>', False),
        ("<span>", False),
        ("<param>", False),
        ("List<String>", False),
        ("<span>a<br>b</span>", False),
        ("<p>a paragraph</p>", True),
        ("<h1>title</h1>", True),
        ("<h3>x</h3>", True),
        ("<ul><li>x</li></ul>", True),
        ("<P>X</P>", True),
        ("<p\n style=a>", True),
        ("<p\tx>", True),
        ("<dl><dt>x</dt></dl>", True),
        ("<figure></figure>", True),
        ("<header>h</header>", True),
        ("Hello <!-- <p>x</p> --> world", False),
        ("<script><p>x</p></script>Hello", False),
    ],
)
def test_content_has_block_markup(html, expected):
    """R3: pins the block-vs-inline classification that gates the clear 'rich HTML in a table cell' error in replace_single_range_with_content; inline tags go through the in-cell path."""
    from plugin.writer.html_import_styles import content_has_block_markup

    assert content_has_block_markup(html) is expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("$$\nx\n$$", False),
        (r"a" + "\n" + r"\(x\)", True),
        (r"a\n\nb \(x\)", True),
        (r"\(\nabla\)", False),
        ("Hello <!-- \n<br>\n --> world", False),
        ("Hello <!-- <p>x</p> --> world", False),
        ("<script>\nconst x = 1;\n</script>Hello", False),
    ],
)
def test_content_is_block_math_cases(content, expected):
    from plugin.writer.html_import_styles import content_is_block

    assert content_is_block(content) is expected


def test_block_slot_insert_offsets():
    """block_slot_insert_offsets shares _BlockLoStyleExtractor's slot walk and skips tables and text-box divs."""
    block_slot_insert_offsets = html_import_styles.block_slot_insert_offsets

    # Table before a framed paragraph must not consume a paragraph slot.
    table_html = "<p>Intro</p>\n<table><tr><td><p>Cell</p></td></tr></table>\n<p>Framed</p><p>Tail</p>"
    offsets, saw_table = block_slot_insert_offsets(table_html)
    assert saw_table is True
    assert [table_html[pos : pos + 4] if pos is not None else None for pos in offsets] == [
        "Intr",
        "Fram",
        "Tail",
    ]

    # Shared <li><p>, bare <li>, draw:text-box div skipped, <hr/> keeps alignment with None.
    mixed = (
        '<ul><li><p data-lo-style="Standard">One<span class="odfLiEnd"/></p></li>'
        "<li>Two</li></ul>\n"
        "<!--Next 'div' was a 'draw:text-box'.--><div><p>Edited frame</p></div>"
        "<hr/>"
        "<h2>Heading</h2>"
    )
    mixed_offsets, mixed_table = block_slot_insert_offsets(mixed)
    assert mixed_table is False
    assert [mixed[pos : pos + 3] if pos is not None else None for pos in mixed_offsets] == [
        "One",
        "Two",
        None,
        "Hea",
    ]

    only_table, only_table_flag = block_slot_insert_offsets("<table><tr><td><p>X</p></td></tr></table>")
    assert only_table == []
    assert only_table_flag is True

    # CRLF line breaks: HTMLParser increments lineno strictly on "\n".
    crlf_html = "<p>Alpha</p>\r\n<p>Beta</p>\r\n<h3>Gamma</h3>"
    crlf_offsets, crlf_table = block_slot_insert_offsets(crlf_html)
    assert crlf_table is False
    assert [crlf_html[pos : pos + 4] if pos is not None else None for pos in crlf_offsets] == [
        "Alph",
        "Beta",
        "Gamm",
    ]

    # Extra lines in a <pre> take None offsets so the following block stays aligned.
    for pre_html in (
        "<pre>l1\nl2</pre><p>c</p>",
        "<pre><code>l1\nl2\n</code></pre><p>c</p>",
        r"<pre>l1\nl2</pre><p>c</p>",
        "<pre>for (int i=0; i<n; ++i)\n    sum += i;</pre><p>c</p>",
        "<pre>Usage:\n<file></pre><p>c</p>",
    ):
        pre_offsets, pre_table = block_slot_insert_offsets(pre_html)
        assert pre_table is False, pre_html
        assert len(pre_offsets) == 3, (pre_html, pre_offsets)
        assert pre_offsets[1] is None, (pre_html, pre_offsets)
        assert pre_offsets[2] is not None and pre_html[pre_offsets[2] : pre_offsets[2] + 1] == "c", (
            pre_html,
            pre_offsets,
        )

    # Unspaced prose < inside <pre> must not swallow </pre> into a following transparent <div>.
    pre_div_html = "<pre>if (x<y) return;</pre><div>a\nb\nc</div><p>d</p>"
    pre_div_offsets, pre_div_table = block_slot_insert_offsets(pre_div_html)
    assert pre_div_table is False
    assert [pre_div_html[pos : pos + 1] if pos is not None else None for pos in pre_div_offsets] == ["i", "a", "d"]


def test_fill_host_styles_names_only_plain_blocks() -> None:
    """A block that names no style takes the replaced paragraph's; one with its own tag or style does not."""
    html = '<p>a</p><h2>b</h2><p data-lo-style="Caption">c</p><ul><li>d</li></ul><blockquote><p>e</p></blockquote><p>f</p>'
    records = html_import_styles.extract_block_lo_styles(html, track_lists=True).records
    body = html_import_styles.HostStyle("Standard", in_list=False)
    in_list = html_import_styles.HostStyle("List Paragraph", in_list=True)
    fill = html_import_styles.fill_host_styles
    assert [r.style for r in fill(records, [body])] == ["Standard", None, "Caption", None, None, "Standard"]
    assert [r.style for r in fill(records, [None, body, body, in_list, body, body])] == [
        None, None, "Caption", "List Paragraph", None, "Standard",
    ]


def test_text_directly_in_a_div_takes_its_own_slot():
    """StarWriter makes a paragraph of it, so the blocks after it stay in step."""
    from plugin.writer.html_import_styles import block_slot_insert_offsets, extract_block_lo_styles

    html = '<div>Intro <b>now</b><p data-lo-style="Quotations">Said</p>After</div><div><p data-lo-style="Caption">Last</p></div>'
    records = extract_block_lo_styles(html).records
    assert [record.style for record in records] == [None, "Quotations", None, "Caption"]
    offsets, _saw_table = block_slot_insert_offsets(html)
    assert [html[at : at + 5] for at in offsets if at is not None] == ["Intro", "Said<", "After", "Last<"]


def test_first_block_layout_requires_single_list() -> None:
    """Multiple top-level lists reset layout even when styled; a single same-kind list keeps and rejoins it."""
    plan = html_import_styles.first_block_layout
    assert plan("<ol><li>A</li><li>B</li></ol>", "Standard", "ol", True)[:2] == (True, True)
    assert plan("<ol><li><p>A</p></li><li><p>B</p></li></ol>", "Standard", "ol", True)[:2] == (True, True)
    assert plan("<ol><li>A<ul><li>B</li></ul></li><li>C</li></ol>", "Standard", "ol", True)[:2] == (True, True)
    assert plan("<ol><li>A</li><li>B</li><li>C</li></ol>", "Standard", "ol", True)[:2] == (True, True)
    assert plan("<ol><li>A</li></ol>", "Standard", "ol", True)[:2] == (True, True)
    assert plan("<ol><li>A</li></ol><ol><li>B</li></ol>", "Standard", "ol", True)[:2] == (False, False)
    assert plan("<ol><li>A</li></ol><ul><li>B</li></ul>", "Standard", "ol", True)[:2] == (False, False)
    assert (
        plan(
            '<ol><li data-lo-style="Text body">A</li></ol><ol><li data-lo-style="Text body">B</li></ol>',
            "Text body",
            "ol",
            True,
        )[:2]
        == (False, False)
    )
    assert (
        plan(
            '<ol><li data-lo-style="Text body">A</li><li data-lo-style="Text body">B</li><li data-lo-style="Text body">C</li></ol>',
            "Text body",
            "ol",
            True,
        )[:2]
        == (True, True)
    )
    # A heading or mixed range does not keep a multi-item list's layout; one item still does.
    assert plan("<ol><li>A</li><li>B</li><li>C</li></ol>", "Standard", "ol", False)[:2] == (False, False)
    assert plan("<ol><li>A</li></ol>", "Standard", "ol", False)[:2] == (True, True)


def test_extract_block_lo_styles_records_block_alignment() -> None:
    """Own block alignment follows LibreOffice's rules and yields to data-lo-para and bare text."""
    extract = html_import_styles.extract_block_lo_styles

    # align= beats CSS text-align; <li>, <hr>, and hyphenated unknown CSS values record nothing.
    html = (
        '<p align="right" style="text-align:center">One</p>'
        '<ul><li align="center">Item</li></ul>'
        '<hr align="center"/>'
        '<p style="text-align:left; text-align:justify">Two</p>'
        '<p style="text-align:justify-all">Three</p>'
    )
    recs = extract(html).records
    assert [r.align for r in recs] == ["right", None, None, "justify", None]
    assert [r.has_attrs() for r in recs] == [True, False, False, True, False]

    # Child <p align="center"> merges into parent blockquote's slot while keeping parent's data-lo-para margin.
    quoted = '<blockquote data-lo-para="margin-left:1cm"><p align="center">Q</p></blockquote>'
    q_recs = extract(quoted).records
    assert len(q_recs) == 1
    assert q_recs[0].align == "center"
    assert q_recs[0].para == "margin-left:1cm"
    assert q_recs[0].para_css() == "margin-left:1cm; text-align:center"

    # A text-align in data-lo-para stays first in para_css(), so parse_data_lo_para keeps it.
    explicit = '<p data-lo-para="text-align:right" align="center">E</p>'
    e_rec = extract(explicit).records[0]
    assert e_rec.align == "center"
    assert e_rec.para_css() == "text-align:right; text-align:center"

    # Bare text before a block creates a paragraph with no slot, so later blocks record no alignment.
    loose = 'Intro<h1 align="center">T</h1>'
    assert [r.align for r in extract(loose).records] == [None]

    # Each line of a <pre> gets its own slot so the following block's alignment stays aligned.
    pre_cases: tuple[tuple[str, list[str | None]], ...] = (
        ('<pre>l1\nl2</pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre>\nx\n</pre><p align="center">c</p>', [None, "center"]),
        ('<pre>\r\nx\r\n</pre><p align="center">c</p>', [None, "center"]),
        ('<pre>l1\r\nl2</pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre>l1<br><br>l2</pre><p align="center">c</p>', [None, None, None, "center"]),
        ('<pre>l1\n<br>l2</pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre><code>l1\nl2\n</code></pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre><code>\nl1\nl2\n</code></pre><p align="center">c</p>', [None, None, None, "center"]),
        ('<pre>\n<code>l1\nl2\n</code>\n</pre><p align="center">c</p>', [None, None, None, "center"]),
        ('<pre><br>l1</pre><p align="center">c</p>', [None, "center"]),
        ('<pre><br><br>l1</pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre><br> l1</pre><p align="center">c</p>', [None, "center"]),
        ('<pre>l1\n<br><br>l2</pre><p align="center">c</p>', [None, None, None, "center"]),
        ('<pre>l1\n<br></pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre>l1<br></pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre><span\nclass="k">l1</span>\nl2</pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre><!-- a\nb -->l1\nl2</pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre><!-- a -->\nl1</pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre>   </pre><p align="center">c</p>', [None, "center"]),
        ('<pre>l1\n   </pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre></pre><p align="center">c</p>', ["center"]),
        ('<pre>\n</pre><p align="center">c</p>', ["center"]),
        ('<pre>\n\n</pre><p align="center">c</p>', [None, "center"]),
        ('<pre>l1\nl2<p align="center">c</p>', [None, None, "center"]),
        ('<ul><li><pre>l1\nl2</li><li><p align="center">c</p></li></ul>', [None, None, "center"]),
        (r'<pre>l1\nl2</pre><p align="center">c</p>', [None, None, "center"]),
        (r'<pre>l1&#92;nl2</pre><p align="center">c</p>', [None, "center"]),
        ('<pre>for (int i=0; i<n; ++i)\n    sum += i;</pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre>if (x<y)\n    return;</pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre>Map<String,\nInteger> m;</pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre>Usage:\n<file></pre><p align="center">c</p>', [None, None, "center"]),
        ('<pre>if (x<y) return;</pre><div>a\nb\nc</div><p align="center">d</p>', [None, None, "center"]),
    )
    for sample, expected_align in pre_cases:
        assert [r.align for r in extract(sample).records] == expected_align, sample

    # Unclosed <pre> at EOF still records its continuation line.
    eof_recs = extract('<pre data-lo-style="PreformattedText">l1\nl2').records
    assert [r.style for r in eof_recs] == ["PreformattedText", "PreformattedText"]


def test_extract_block_lo_styles_pre_in_list_keeps_list_attrs_on_first_line() -> None:
    """Continuation lines of a <pre> inside an <li> keep in_list without duplicating list_* attributes."""
    recs = html_import_styles.extract_block_lo_styles(
        '<ol><li data-lo-list-level="0"><pre>l1\nl2</pre></li></ol>'
    ).records
    assert len(recs) == 2
    assert [r.in_list for r in recs] == [True, True]
    assert [r.list_level for r in recs] == [0, None]


def test_extract_block_lo_styles_records_inline_para_props() -> None:
    """Inline paragraph CSS properties are recorded per block slot and merged across shared wrappers."""
    extract = html_import_styles.extract_block_lo_styles

    html = (
        '<p style="margin-left:2cm; margin-top:1cm; text-indent:1cm; line-height:200%; '
        'border:1pt solid #000000; break-before:page">One</p>'
        '<blockquote style="margin-right:1cm"><p style="break-after:page">Two</p></blockquote>'
        '<p style="font-weight:bold">Three</p>'
    )
    recs = extract(html).records
    assert len(recs) == 3
    assert {
        "ParaLeftMargin",
        "ParaTopMargin",
        "ParaFirstLineIndent",
        "ParaLineSpacing",
        "TopBorder",
        "BottomBorder",
        "LeftBorder",
        "RightBorder",
        "BreakType",
    } <= recs[0].inline_para_props
    assert {"ParaRightMargin", "BreakType"} <= recs[1].inline_para_props
    assert recs[2].inline_para_props == frozenset()
    # Of the inline CSS, only a top or bottom margin is written after the import.
    assert [r.has_attrs() for r in recs] == [True, False, False]

    # Alignment stays owned by BlockRecord.align; modern break-* counts only for value "page";
    # legacy page-break-after distinguishes avoid (keep-with-next) from always (break).
    props_of = html_import_styles.inline_style_para_props
    assert props_of("text-align: center") == frozenset()
    assert props_of("break-before: page") == frozenset({"BreakType"})
    assert props_of("break-after: page") == frozenset({"BreakType"})
    assert props_of("break-before: avoid; break-after: avoid") == frozenset()
    assert props_of("page-break-after: avoid") == frozenset({"ParaKeepTogether"})
    assert props_of("page-break-after: always") == frozenset({"BreakType"})
    # Lengths and line heights LibreOffice's CSS1 parser ignores do not count, while
    # supported lengths, shorthands, unitless line-height, and trailing !important do.
    for ignored in ("margin-left:2em", "text-indent:10%", "margin:auto", "padding:1em", "line-height:1.5em"):
        assert props_of(ignored) == frozenset(), ignored
    assert props_of("margin:1em 0") == frozenset({"ParaLeftMargin", "ParaRightMargin"})
    assert props_of("margin:1cm") == frozenset(
        {"ParaTopMargin", "ParaBottomMargin", "ParaLeftMargin", "ParaRightMargin"}
    )
    assert props_of("margin-left:0") == frozenset({"ParaLeftMargin"})
    assert props_of("margin-left:2cm !important") == frozenset({"ParaLeftMargin"})
    assert props_of("line-height:1.5") == frozenset({"ParaLineSpacing"})
    assert props_of("page-break-after: always !important") == frozenset({"BreakType"})
    assert props_of("break-before:page!important") == frozenset({"BreakType"})

    # LibreOffice draws no border line without both a style and a width, and gives a side with
    # no line no spacing, so these declarations alone leave the replaced paragraph's box alone.
    for ignored in (
        "padding:3mm", "padding-left:3mm", "border-color:red", "border-width:2pt",
        "border-style:dashed", "border-left-width:2pt",
    ):
        assert props_of(ignored) == frozenset(), ignored
    all_borders = frozenset(
        f"{side}{kind}" for side in ("Left", "Right", "Top", "Bottom") for kind in ("Border", "BorderDistance")
    )
    assert props_of("border:none") == all_borders
    assert props_of("border-width:2pt; border-style:solid") == all_borders
    assert props_of("border:1pt solid #000; padding:3mm") == all_borders
    left = frozenset({"LeftBorder", "LeftBorderDistance"})
    assert props_of("border-left-width:2pt; border-style:solid") == left
    assert props_of("border-left:1pt solid #000; padding:3mm") == left

@pytest.mark.parametrize(
    "css,expected",
    [
        ("margin:0", {"margin-top": 0, "margin-bottom": 0}),
        ("margin:12pt 0 0", {"margin-top": 423, "margin-bottom": 0}),
        ("margin:0 auto", {"margin-top": 0, "margin-bottom": 0}),
        ("margin-bottom:0.5cm !important", {"margin-bottom": 500}),
        ("margin:0; margin-top:-6pt", {"margin-top": 0, "margin-bottom": 0}),
        ("margin-top:1em; margin-left:2cm; color:red", {}),
    ],
)
def test_inline_vertical_margins(css: str, expected: dict[str, int]) -> None:
    assert html_import_styles.inline_vertical_margins(css) == expected


def test_block_records_hold_margins_headings_and_asked_sizes() -> None:
    html = (
        '<h1>Plain</h1><h2 style="margin:0; font-size:1.5em">Em</h2>'
        '<h3><span style="font-size:12pt">Run</span></h3><ul><li><h4 data-lo-para="font-size:9pt">Nested</h4></li></ul>'
        '<h5><font size="3">Font</font></h5><p style="margin-bottom:6pt">Body</p>'
    )
    extracted = html_import_styles.extract_block_lo_styles(html)
    assert [(r.heading, r.sized, r.sized_inside) for r in extracted.records] == [
        (True, False, False), (True, False, False), (True, False, True),
        (True, True, False), (True, False, True), (False, False, False),
    ]
    assert [r.margins for r in extracted.records] == [
        {}, {"margin-top": 0, "margin-bottom": 0}, {}, {}, {}, {"margin-bottom": 212},
    ]
    assert extracted.has_block_attrs()
    # Headings alone are no block attributes, but their records are kept.
    plain = html_import_styles.extract_block_lo_styles("<h2>Head</h2><p>Body</p>")
    assert [r.heading for r in plain.records] == [True, False]
    assert not plain.has_block_attrs()
    # After text outside a block, the heading's record meets another paragraph.
    assert not html_import_styles.extract_block_lo_styles("Intro<h2>Head</h2>").records[0].heading


@pytest.mark.parametrize(
    ("style", "sized"),
    [
        ("font:14pt Arial", True),
        ("font: italic bold 14px/1.2 Arial", True),
        ("font:1.5em/14pt Arial", False),
        ("font-family: Arial 12pt", False),
        ("mso-bidi-font-size:12pt", False),
        ("font-size:larger", False),
        ("font-size:inherit", False),
        ("font-size:12", False),
        ("font-size:x-large", True),
    ],
)
def test_block_records_read_the_size_of_the_font_shorthand(style: str, sized: bool) -> None:
    extracted = html_import_styles.extract_block_lo_styles(f'<h2 style="{style}">Head</h2>')
    assert extracted.records[0].sized is sized
