# WriterAgent - tests for notebook Writer import helpers

from __future__ import annotations

import re
import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.doc.text_helpers import _STYLE_KEEPALIVE
from plugin.notebook.layout import (
    PARAGRAPH_BREAK,
    STYLE_MD_H1,
    STYLE_MD_H2,
    STYLE_NOTEBOOK_IN,
    STYLE_NOTEBOOK_OUT,
    cap_from_style,
    coerce_notebook_text,
    format_in_prompt,
    code_field_sizing,
    insert_code_input_in_flow,
    page_style,
    prepare_display_text,
    text_area_width_units,
    text_width_from_style,
)
from plugin.notebook.layout import (
    DEFAULT_WIDTH as _DEFAULT_WIDTH,
    FIELD_HEIGHT_PAD as _FIELD_HEIGHT_PAD,
    LINE_HEIGHT as _LINE_HEIGHT,
    MAX_FIELD_HEIGHT as _MAX_FIELD_HEIGHT,
    MIN_FIELD_HEIGHT as _MIN_FIELD_HEIGHT,
)
from plugin.notebook.writer_importer import (
    _append_body_paragraph,
    _append_paragraph_break_at_end,
    _apply_no_spellcheck_for_import,
    _create_import_para_style,
    _decode_notebook_image,
    _ensure_notebook_import_styles,
    _fetch_remote_image,
    output_para_style,
    _format_outputs_for_body,
    _inline_markdown_to_html,
    _iter_markdown_blocks,
    _looks_like_html,
    _image_mime_from_bytes,
    _notebook_image_payload,
    _gif_pixel_size,
    _png_pixel_size,
    resolve_para_style,
    _webp_pixel_size,
    _trim_trailing_empty_paragraph,
    _unglue_last_paragraph,
    format_output_text,
    import_ipynb_to_writer,
)


from plugin.notebook.cell_registry import NotebookDocState
from plugin.notebook.layout import _MAX_IMPORT_TEXT_CHARS, _TRUNCATION_SUFFIX
from plugin.tests.testing_utils import DisposedException

# Tests still refer to legacy private names for layout helpers re-exported publicly.
_coerce_notebook_text = coerce_notebook_text
_format_in_prompt = format_in_prompt
_prepare_display_text = prepare_display_text
_resolve_para_style = resolve_para_style
_insert_code_input_in_flow = insert_code_input_in_flow
_page_style = page_style
_text_area_width_units = text_area_width_units
_text_width_from_style = text_width_from_style
_cap_from_style = cap_from_style
_PARAGRAPH_BREAK = PARAGRAPH_BREAK
_STYLE_MD_H1 = STYLE_MD_H1
_STYLE_MD_H2 = STYLE_MD_H2
_STYLE_NOTEBOOK_IN = STYLE_NOTEBOOK_IN
_STYLE_NOTEBOOK_OUT = STYLE_NOTEBOOK_OUT


def test_format_stream_output():
    out = {"output_type": "stream", "name": "stdout", "text": "hello\n"}

    assert format_output_text(out) == "hello\n"


def test_format_execute_result_gets_out_prompt():
    out = {"output_type": "execute_result", "data": {"text/plain": "42"}}
    assert format_output_text(out, execution_count=3) == "Out [3]: 42"
    assert format_output_text(out) == "42"


def test_format_error_strips_ansi():
    out = {"output_type": "error", "traceback": "\x1b[31mValueError\x1b[0m: bad"}
    assert "ValueError" in format_output_text(out)
    assert "\x1b" not in format_output_text(out)


@pytest.mark.parametrize(
    "output_type, mime_type, payload, expected",
    [
        pytest.param("execute_result", "text/plain", "42", "42", id="execute_result_plain"),
        pytest.param("display_data", "image/png", "abc", "", id="image_empty_for_body"),
    ],
)
def test_format_output_text_body(output_type, mime_type, payload, expected):
    out = {"output_type": output_type, "data": {mime_type: payload}}
    assert format_output_text(out) == expected


def test_coerce_notebook_text_joins_list():
    assert _coerce_notebook_text(["a\n", "b\n"]) == "a\nb\n"


def test_prepare_display_text_truncates():
    long_text = "x" * (_MAX_IMPORT_TEXT_CHARS + 1000)
    display = _prepare_display_text(long_text)
    assert display.endswith(_TRUNCATION_SUFFIX)
    assert len(display) <= _MAX_IMPORT_TEXT_CHARS + 50

def test_notebook_image_payload():
    data = {"image/png": "abc", "text/plain": "hi"}
    assert _notebook_image_payload(data) == ("image/png", "abc")


def _webp_vp8x(width: int, height: int) -> bytes:
    canvas = bytes(4) + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    chunk = b"VP8X" + len(canvas).to_bytes(4, "little") + canvas
    body = b"WEBP" + chunk
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def test_image_mime_from_bytes_webp_is_not_png():
    raw = _webp_vp8x(32, 16)
    assert _image_mime_from_bytes(raw, "plot.png") == "image/webp"
    assert _image_mime_from_bytes(b"not-an-image", "badge.webp") == "image/webp"
    assert _webp_pixel_size(raw) == (32, 16)


@pytest.mark.parametrize(
    "mime_type, fallback_val",
    [
        pytest.param("image/webp", "webp", id="webp"),
        pytest.param("image/gif", "gif", id="gif"),
    ],
)
def test_notebook_image_payload_fallback_when_no_png(mime_type, fallback_val):
    data = {mime_type: "abc", "text/plain": "hi"}
    assert _notebook_image_payload(data) == (mime_type, "abc")
    both = {"image/png": "png", mime_type: fallback_val}
    assert _notebook_image_payload(both) == ("image/png", "png")


def test_image_mime_from_bytes_gif_is_not_png():
    raw = b"GIF89a" + (32).to_bytes(2, "little") + (16).to_bytes(2, "little")
    assert _image_mime_from_bytes(raw, "plot.png") == "image/gif"
    assert _image_mime_from_bytes(b"not-an-image", "badge.gif") == "image/gif"
    assert _gif_pixel_size(raw) == (32, 16)

def test_png_pixel_size_1x1():
    # 1x1 PNG IHDR
    raw = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
        b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    )
    assert _png_pixel_size(raw) == (1, 1)


def test_jpeg_pixel_size_reads_sof():
    from plugin.notebook.writer_importer import _jpeg_pixel_size

    # Minimal SOF0: FF C0, length, bits, height=10, width=20
    raw = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x0a\x00\x14\x03\x01\x22\x00"
    assert _jpeg_pixel_size(raw) == (20, 10)


def test_decode_notebook_image_caps_decoded_not_encoded_length(monkeypatch):
    import plugin.notebook.writer_importer as wi

    monkeypatch.setattr(wi, "_MAX_IMAGE_DECODE_BYTES", 6)
    assert _decode_notebook_image("AAAAAAAA") is not None
    assert _decode_notebook_image("AAAAAAAAAAAA") is None


def test_format_output_plain_mime():
    out = {"output_type": "display_data", "data": {"text/html": "<p>x</p>", "text/plain": "hi"}}
    assert format_output_text(out) == "hi"


def test_format_outputs_for_body_interleaves_image_then_stream():
    """Mixed [display image, print] must stay image-then-text, not text-then-images."""
    outputs = [
        {"output_type": "display_data", "data": {"image/png": "abc"}},
        {"output_type": "stream", "name": "stdout", "text": "hello printed\n"},
    ]
    segments = _format_outputs_for_body(outputs, 0)
    assert [kind for kind, _payload in segments] == ["image", "text"]
    assert segments[0][1] == ("image/png", "abc")
    assert segments[1][1] == "hello printed\n"


def test_trim_trailing_empty_paragraph_deletes_when_empty():
    doc, body_text, body_cursor = _writer_doc_mock()
    body_cursor.getString.return_value = "   "
    body_cursor.getPropertyValue.return_value = "Text Body"

    enum = MagicMock()
    enum.hasMoreElements.return_value = False

    para_rng = MagicMock()
    para_rng.getString.return_value = ""
    para_rng.createEnumeration.return_value = enum

    sel = MagicMock()
    sel.gotoPreviousParagraph.return_value = True

    body_text.createTextCursorByRange.side_effect = [para_rng, sel]

    _trim_trailing_empty_paragraph(doc)

    body_cursor.setString.assert_called_once_with("")


def test_trim_trailing_empty_paragraph_keeps_in_prompt():
    doc, body_text, body_cursor = _writer_doc_mock()
    body_cursor.getString.return_value = ""

    para_rng = MagicMock()
    para_rng.getString.return_value = "In [2]:"
    body_text.createTextCursorByRange.return_value = para_rng

    _trim_trailing_empty_paragraph(doc)

    body_cursor.setString.assert_not_called()


def test_trim_trailing_empty_paragraph_keeps_heading():
    doc, body_text, body_cursor = _writer_doc_mock()
    body_cursor.getString.return_value = ""
    body_cursor.getPropertyValue.return_value = "Heading 2"

    para_rng = MagicMock()
    para_rng.getString.return_value = ""
    body_text.createTextCursorByRange.return_value = para_rng

    _trim_trailing_empty_paragraph(doc)

    # Text cursor by range is only called once
    assert body_text.createTextCursorByRange.call_count == 1


def test_trim_trailing_empty_paragraph_keeps_frame():
    doc, body_text, body_cursor = _writer_doc_mock()
    body_cursor.getString.return_value = ""
    body_cursor.getPropertyValue.return_value = "Text Body"

    portion = MagicMock()
    portion.getPropertyValue.return_value = "Frame"
    portion_enum = MagicMock()
    portion_enum.hasMoreElements.side_effect = [True, False]
    portion_enum.nextElement.return_value = portion

    para = MagicMock()
    # SwXParagraph does not expose TextPortionType; only its enumerated portions do.
    para.getPropertyValue.side_effect = RuntimeError("UnknownPropertyException: TextPortionType")
    para.createEnumeration.return_value = portion_enum

    para_enum = MagicMock()
    para_enum.hasMoreElements.side_effect = [True, False]
    para_enum.nextElement.return_value = para

    para_rng = MagicMock()
    para_rng.getString.return_value = ""
    para_rng.createEnumeration.return_value = para_enum
    body_text.createTextCursorByRange.return_value = para_rng

    _trim_trailing_empty_paragraph(doc)

    body_cursor.setString.assert_not_called()
    # prev text.createTextCursorByRange shouldn't be called because it returns early
    assert body_text.createTextCursorByRange.call_count == 1


def test_insert_html_list_skips_pre_clear_numbering(monkeypatch):
    """List HTML must keep leftover NumberingRules on the insertion para.

    StarWriter merges the first <li> into that para. Clearing NumberingStyleName
    and NumberingRules first made a 1-item <ol start="3"> import as plain text
    (Ask for help lost its list style).
    """
    doc, _body_text, body_cursor = _writer_doc_mock()
    body_cursor.getString.return_value = ""
    target_cursor = MagicMock()
    events: list[tuple[Any, ...]] = []

    def fake_clear(cursor):
        events.append(("clear",))

    def fake_promote(cursor, *, start):
        events.append(("promote", cursor, start))
        return True

    def fake_insert(*args, **kwargs):
        events.append(("insert",))

    monkeypatch.setattr("plugin.notebook.writer_importer.clear_direct_numbering", fake_clear)
    monkeypatch.setattr("plugin.notebook.writer_importer._promote_para_to_outer_ol", fake_promote)
    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", fake_insert)
    monkeypatch.setattr("plugin.notebook.writer_importer._last_nonempty_para_cursor", lambda _t: target_cursor)
    monkeypatch.setattr("plugin.notebook.writer_importer._trim_trailing_empty_paragraph", lambda _doc: None)
    monkeypatch.setattr("plugin.notebook.writer_importer._cursor_para_is_empty", lambda _c: True)

    import plugin.notebook.writer_importer as wi

    wi._insert_html_at_body_end(
        doc, '<ol start="3"><li>Ask for help</li></ol>', lead_break=False, exit_list=True
    )
    assert events == [("promote", body_cursor, 3), ("insert",), ("promote", target_cursor, 3), ("clear",)]


def test_single_ol_start_only_one_item():
    from plugin.notebook.writer_importer import _single_ol_start

    assert _single_ol_start('<ol start="3"><li>Ask for help</li></ol>') == 3
    assert _single_ol_start("<ol><li>cheat</li><li>search</li></ol>") is None
    assert _single_ol_start('<ol start="3"><li>a</li><li>b</li></ol>') is None
    assert _single_ol_start("<blockquote><p>Note</p></blockquote>") is None


def test_promote_para_to_outer_ol_nested_level():
    from plugin.notebook.writer_importer import _promote_para_to_outer_ol

    cursor = MagicMock()
    props = {
        "NumberingStyleName": "1698400711",
        "NumberingLevel": 1,
        "NumberingRules": object(),
    }
    cursor.getPropertyValue.side_effect = lambda name: props[name]
    assert _promote_para_to_outer_ol(cursor, start=3) is True
    cursor.setPropertyValue.assert_any_call("NumberingLevel", 0)
    cursor.setPropertyValue.assert_any_call("NumberingStartValue", 3)
    cursor.setPropertyValue.assert_any_call("ParaIsNumberingRestart", True)


def test_insert_html_blockquote_still_pre_clears(monkeypatch):
    """Non-list HTML still pre-clears so a quote does not inherit leftover bullets."""
    doc, _body_text, body_cursor = _writer_doc_mock()
    body_cursor.getString.return_value = ""
    cleared: list[int] = []

    def fake_clear(cursor):
        cleared.append(1)

    monkeypatch.setattr("plugin.notebook.writer_importer.clear_direct_numbering", fake_clear)
    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", lambda *a, **k: None)
    monkeypatch.setattr("plugin.notebook.writer_importer._trim_trailing_empty_paragraph", lambda _doc: None)

    import plugin.notebook.writer_importer as wi

    wi._insert_html_at_body_end(doc, "<blockquote><p>Note</p></blockquote>", lead_break=False)
    assert len(cleared) == 1


def _writer_doc_mock(*, with_bookmarks: bool = False):
    body_cursor = MagicMock()
    body_text = MagicMock()
    body_text.createTextCursor.return_value = body_cursor
    doc = MagicMock()
    doc.getText.return_value = body_text
    if with_bookmarks:
        bookmarks = MagicMock()
        bookmarks.hasByName.return_value = False
        doc.getBookmarks.return_value = bookmarks
        doc.createInstance.side_effect = lambda service: MagicMock()
    return doc, body_text, body_cursor


def test_looks_like_html_detects_tags():
    # <a>/<img> stay on the markdown path so mixed cells keep headings and lists.
    assert _looks_like_html('<a href="https://example.com">x</a>') is False
    assert _looks_like_html('<img src="../images/foo.png" alt="x"/>') is False
    assert _looks_like_html("## Heading\n\n<img src=\"x.png\">\n") is False
    assert _looks_like_html("<div>raw</div>") is True
    assert _looks_like_html("## Plain markdown\n\nno tags") is False


def test_format_in_prompt_executed_and_unexecuted():
    assert _format_in_prompt(1) == "In [1]:"
    assert _format_in_prompt(None) == "In [ ]:"


def test_code_field_sizing_fits_last_line():
    """A 15-line source gets one extra line of height so the last line is not clipped."""
    src = "\n".join(f"line{i}" for i in range(15))
    h = code_field_sizing(src)[0]
    assert h == 16 * _LINE_HEIGHT + _FIELD_HEIGHT_PAD


def test_code_field_sizing_includes_one_wrap_line():
    """Two source lines get a third visual line of pad (In[3] long print wraps)."""
    h = code_field_sizing("line1\nline2")[0]
    assert h == 3 * _LINE_HEIGHT + _FIELD_HEIGHT_PAD


def test_page_style_shared_by_width_and_height():
    assert _page_style(None) is None
    assert _text_area_width_units(None) == _DEFAULT_WIDTH

    style = MagicMock()
    style.getPropertyValue.side_effect = lambda name: {
        "Width": 21000,
        "LeftMargin": 2000,
        "RightMargin": 2000,
        "Height": 29700,
        "TopMargin": 2000,
        "BottomMargin": 2000,
    }[name]
    families = MagicMock()
    families.hasByName.side_effect = lambda name: name == "Standard"
    families.getByName.return_value = style
    cursor = MagicMock()
    cursor.getPropertyValue.side_effect = lambda name: "" if name == "PageDescName" else ""
    doc = MagicMock()
    doc.getStyleFamilies.return_value.getByName.return_value = families
    doc.getText.return_value.createTextCursor.return_value = cursor
    doc.getPropertyValue.side_effect = AssertionError("PageDescName is not a document property")

    assert _page_style(doc) is style
    assert _text_area_width_units(doc) == 17000
    assert _cap_from_style(_page_style(doc)) == max(_MIN_FIELD_HEIGHT, 29700 - 2000 - 2000 - 1500)
    assert _cap_from_style(None) == _MAX_FIELD_HEIGHT


def test_page_style_reads_page_desc_name_from_first_paragraph():
    """Custom body page style wins. The document model has no PageDescName."""
    landscape = MagicMock(name="landscape")
    landscape.getPropertyValue.side_effect = lambda name: {
        "Width": 29700,
        "LeftMargin": 1000,
        "RightMargin": 1000,
        "Height": 21000,
        "TopMargin": 1000,
        "BottomMargin": 1000,
    }[name]
    standard = MagicMock(name="standard")
    families = MagicMock()

    def _has(name: str) -> bool:
        return name in ("Landscape", "Standard")

    def _get(name: str):
        if name == "Landscape":
            return landscape
        if name == "Standard":
            return standard
        raise KeyError(name)

    families.hasByName.side_effect = _has
    families.getByName.side_effect = _get
    cursor = MagicMock()
    cursor.getPropertyValue.side_effect = lambda name: "Landscape" if name == "PageDescName" else ""
    doc = MagicMock()
    doc.getStyleFamilies.return_value.getByName.return_value = families
    doc.getText.return_value.createTextCursor.return_value = cursor
    doc.getPropertyValue.side_effect = RuntimeError("PageDescName is not a document property")

    assert _page_style(doc) is landscape
    cursor.gotoStart.assert_called_once_with(False)
    assert _text_area_width_units(doc) == 27700
    assert _cap_from_style(_page_style(doc)) == max(_MIN_FIELD_HEIGHT, 21000 - 1000 - 1000 - 1500)


def test_code_field_sizing_narrow_and_wide_field_w():
    line100 = "a" * 100
    h_default = code_field_sizing(line100)[0]
    # Narrow field_w: char_width is ~211, narrow width e.g. 5000 units -> cols ~23
    h_narrow = code_field_sizing(line100, field_w=5000)[0]
    assert h_narrow > h_default

    # Wide field_w: e.g. 30000 units -> cols ~142 -> 1 wrapped line
    h_wide = code_field_sizing(line100, field_w=30000)[0]
    assert h_wide <= h_default
    assert h_wide == 2 * _LINE_HEIGHT + _FIELD_HEIGHT_PAD


def test_code_field_sizing_crlf_and_tabs():
    text_crlf = "line1\r\nline2\r\n"
    text_lf = "line1\nline2\n"
    assert code_field_sizing(text_crlf)[0] == code_field_sizing(text_lf)[0]

    tab_line = "\t" * 20
    assert code_field_sizing(tab_line)[0] == 2 * _LINE_HEIGHT + _FIELD_HEIGHT_PAD
    tab_line_plus = "\t" * 21
    assert code_field_sizing(tab_line_plus)[0] == 3 * _LINE_HEIGHT + _FIELD_HEIGHT_PAD


def test_insert_code_input_vscroll_and_single_property_set_info():
    doc, _body_text, _cursor = _writer_doc_mock()

    def make_fake_model():
        props = {}
        info = MagicMock()
        info.hasPropertyByName.return_value = True
        model = MagicMock()
        model.getPropertySetInfo.return_value = info
        model.setPropertyValue.side_effect = lambda k, v: props.update({k: v})
        model.props = props
        return model, info

    short_model, short_info = make_fake_model()
    doc.createInstance.side_effect = [short_model, MagicMock()]
    _insert_code_input_in_flow(doc, name="short_cell", source="x = 1", controls_before=0, cap=15000)
    assert short_model.props.get("VScroll") is False
    assert short_info.hasPropertyByName.call_count > 0
    short_model.getPropertySetInfo.assert_called_once()

    tall_model, tall_info = make_fake_model()
    tall_source = "\n".join(f"line_{i} = {i}" for i in range(100))
    doc.createInstance.side_effect = [tall_model, MagicMock()]
    _insert_code_input_in_flow(doc, name="tall_cell", source=tall_source, controls_before=1, cap=5000)
    assert tall_model.props.get("VScroll") is True
    tall_model.getPropertySetInfo.assert_called_once()


def test_insert_code_input_stores_full_source_without_truncation():
    doc, _body_text, _cursor = _writer_doc_mock()
    model = MagicMock()
    props = {}
    info = MagicMock()
    info.hasPropertyByName.return_value = True
    model.getPropertySetInfo.return_value = info
    model.setPropertyValue.side_effect = lambda k, v: props.update({k: v})
    shape = MagicMock()
    doc.createInstance.side_effect = [model, shape]

    long_source = "x = 1\n" * ((_MAX_IMPORT_TEXT_CHARS + 1000) // 6 + 1)
    assert len(long_source) > _MAX_IMPORT_TEXT_CHARS + 1000
    cap = 5000
    _insert_code_input_in_flow(doc, name="long_cell", source=long_source, controls_before=0, cap=cap)

    assert model.Text == long_source
    assert _TRUNCATION_SUFFIX not in model.Text
    assert props.get("VScroll") is True
    shape.setSize.assert_called_once()
    assert shape.setSize.call_args.args[0].Height == cap


def test_page_style_width_throws_falls_back_to_default_width():
    style = MagicMock()
    style.getPropertyValue.side_effect = RuntimeError("Width throws")
    assert _text_width_from_style(style) == _DEFAULT_WIDTH

    doc, _body_text, _cursor = _writer_doc_mock()
    model = MagicMock()
    shape = MagicMock()
    doc.createInstance.side_effect = [model, shape]
    families = MagicMock()
    families.hasByName.return_value = True
    families.getByName.return_value = style
    doc.getStyleFamilies.return_value.getByName.return_value = families
    cursor = MagicMock()
    cursor.getPropertyValue.return_value = ""
    doc.getText.return_value.createTextCursor.return_value = cursor

    _insert_code_input_in_flow(doc, name="nb_cell_0_code", source="x = 1", controls_before=0)
    size_arg = shape.setSize.call_args.args[0]
    assert size_arg.Width == _DEFAULT_WIDTH


def test_import_resolves_page_style_once(tmp_path, monkeypatch):
    ipynb = tmp_path / "multi.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"code","metadata":{},"source":"x=1","outputs":[]},'
        '{"cell_type":"code","metadata":{},"source":"y=2","outputs":[]},'
        '{"cell_type":"markdown","metadata":{},"source":"![img](x.png)"}'
        ']}',
        encoding="utf-8",
    )
    doc, _body_text, _cursor = _writer_doc_mock()
    page_style_calls = []
    real_page_style = _page_style

    def counting_page_style(d):
        page_style_calls.append(1)
        return real_page_style(d)

    monkeypatch.setattr("plugin.notebook.writer_importer.page_style", counting_page_style)
    monkeypatch.setattr("plugin.notebook.writer_importer._embed_markdown_image", lambda *_a, **_k: True)
    monkeypatch.setattr("plugin.notebook.layout.Size", lambda w, h: None)
    monkeypatch.setattr("plugin.notebook.writer_importer.insert_output_start_bookmark", lambda _d, _n: True)

    import_ipynb_to_writer(doc, str(ipynb))
    assert len(page_style_calls) == 1


def test_unglue_last_paragraph_clears_keep_with_next():
    """Keep-with-next is ParaKeepTogether in UNO; ParaKeepWithNext does not exist."""
    doc, _body_text, body_cursor = _writer_doc_mock()
    _unglue_last_paragraph(doc)
    body_cursor.setPropertyValue.assert_any_call("ParaKeepTogether", False)
    assert all(call.args[0] != "ParaKeepWithNext" for call in body_cursor.setPropertyValue.call_args_list)


def test_create_import_para_style_skips_existing():
    doc = MagicMock()
    para_styles = MagicMock()
    para_styles.hasByName.return_value = True
    assert _create_import_para_style(doc, para_styles, "WriterAgent Notebook In", parent_style="Text Body", property_updates={}) is True
    doc.createInstance.assert_not_called()


def test_create_import_para_style_keeps_style_alive_without_style_copy(monkeypatch):
    monkeypatch.setitem(sys.modules, "plugin.writer.style_copy", None)
    doc = MagicMock()
    para_styles = MagicMock()
    para_styles.hasByName.return_value = False
    new_style = MagicMock()
    doc.createInstance.return_value = new_style

    assert (
        _create_import_para_style(
            doc,
            para_styles,
            "WriterAgent Notebook In",
            parent_style="Text Body",
            property_updates={},
        )
        is True
    )
    para_styles.insertByName.assert_called_once_with("WriterAgent Notebook In", new_style)
    assert _STYLE_KEEPALIVE[-1] is new_style


def test_ensure_notebook_import_styles_creates_and_resolves():
    doc = MagicMock()
    para_styles = MagicMock()
    para_styles.hasByName.return_value = False
    para_styles.getElementNames.return_value = ["Text Body", _STYLE_NOTEBOOK_IN]
    families = MagicMock()
    families.getByName.return_value = para_styles
    doc.getStyleFamilies.return_value = families
    new_style = MagicMock()
    doc.createInstance.return_value = new_style

    in_style = _ensure_notebook_import_styles(doc)

    assert doc.createInstance.call_count == 1
    assert para_styles.insertByName.call_count == 1
    assert in_style == _STYLE_NOTEBOOK_IN
    new_style.setPropertyValue.assert_any_call("ParaKeepTogether", False)
    assert all(call.args[0] != "ParaKeepWithNext" for call in new_style.setPropertyValue.call_args_list)


def test_output_para_style_uses_own_style_when_preformatted_exists():
    """Own output style so FollowStyle can be Text Body without changing Preformatted Text."""
    doc = MagicMock()
    names = ["Text Body", "Preformatted Text"]
    styles = {"Preformatted Text": MagicMock(), "Text Body": MagicMock()}

    para_styles = MagicMock()
    para_styles.hasByName.side_effect = lambda name: name in names
    para_styles.getElementNames.side_effect = lambda: list(names)
    para_styles.getByName.side_effect = lambda name: styles[name]

    def _insert(name, style):
        names.append(name)
        styles[name] = style

    para_styles.insertByName.side_effect = _insert
    families = MagicMock()
    families.getByName.return_value = para_styles
    doc.getStyleFamilies.return_value = families
    created = MagicMock()
    doc.createInstance.return_value = created

    assert output_para_style(doc) == _STYLE_NOTEBOOK_OUT
    created.setParentStyle.assert_called_with("Preformatted Text")
    styles[_STYLE_NOTEBOOK_OUT].setPropertyValue.assert_any_call("FollowStyle", "Text Body")
    assert all(call.args[0] != "FollowStyle" for call in styles["Preformatted Text"].setPropertyValue.call_args_list)


def test_output_para_style_parents_on_text_body_when_preformatted_missing():
    """Without Preformatted Text, the notebook output style parents on Text Body."""
    doc = MagicMock()
    names = ["Text Body"]
    created = MagicMock()

    para_styles = MagicMock()
    para_styles.hasByName.side_effect = lambda name: name in names
    para_styles.getElementNames.side_effect = lambda: list(names)

    def _insert(name, _style):
        names.append(name)

    para_styles.insertByName.side_effect = _insert
    families = MagicMock()
    families.getByName.return_value = para_styles
    doc.getStyleFamilies.return_value = families
    doc.createInstance.return_value = created

    assert output_para_style(doc) == _STYLE_NOTEBOOK_OUT
    assert names[-1] == _STYLE_NOTEBOOK_OUT
    doc.createInstance.assert_called_once()
    created.setParentStyle.assert_called_with("Text Body")
    created.setPropertyValue.assert_any_call("FollowStyle", "Text Body")
    # Second call finds the style that was just inserted.
    assert output_para_style(doc) == _STYLE_NOTEBOOK_OUT
    doc.createInstance.assert_called_once()


def test_apply_no_spellcheck_for_import_sets_zxx():
    doc = MagicMock()
    para_styles = MagicMock()
    para_styles.hasByName.return_value = True
    style = MagicMock()
    para_styles.getByName.return_value = style
    families = MagicMock()
    families.getByName.return_value = para_styles
    doc.getStyleFamilies.return_value = families

    loc = MagicMock()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("plugin.notebook.writer_importer._no_spellcheck_locale", lambda: loc)
        _apply_no_spellcheck_for_import(doc)

    doc.setPropertyValue.assert_any_call("CharLocale", loc)
    style.setPropertyValue.assert_any_call("CharLocale", loc)


def test_no_spellcheck_locale_uses_zxx():
    from plugin.notebook.writer_importer import _no_spellcheck_locale

    loc = _no_spellcheck_locale()
    assert loc.Language == "zxx"
    assert loc.Country == ""


def test_resolve_para_style_case_insensitive():
    doc = MagicMock()
    para_styles = MagicMock()
    para_styles.hasByName.side_effect = lambda n: n == "Text Body"
    para_styles.getElementNames.return_value = ["Text Body", "Heading 2"]
    families = MagicMock()
    families.getByName.return_value = para_styles
    doc.getStyleFamilies.return_value = families
    assert _resolve_para_style(doc, "text body") == "Text Body"


def test_append_body_paragraph_applies_resolved_style():
    doc, body_text, body_cursor = _writer_doc_mock()
    body_cursor.getString.return_value = ""
    para_styles = MagicMock()
    para_styles.hasByName.return_value = True
    families = MagicMock()
    families.getByName.return_value = para_styles
    doc.getStyleFamilies.return_value = families
    _append_body_paragraph(doc, "hello", "Text Body", lead_break=False)
    body_cursor.setPropertyValue.assert_called_with("ParaStyleName", "Text Body")


def test_append_body_text_block_single_paragraph():
    doc, body_text, body_cursor = _writer_doc_mock()
    body_cursor.getString.return_value = ""
    _append_body_paragraph(doc, "line1\nline2\nline3", "Preformatted Text", lead_break=False)
    assert body_text.insertString.call_count == 1
    body_text.insertControlCharacter.assert_not_called()


def test_import_ipynb_to_writer_markdown_cell_stats(tmp_path, monkeypatch):
    ipynb = tmp_path / "tiny.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":[{"cell_type":"markdown","metadata":{},"source":"hi"}]}',
        encoding="utf-8",
    )

    doc, body_text, _ = _writer_doc_mock()

    class FakeSize:
        def __init__(self, w, h):
            self.Width = w
            self.Height = h

    doc.createInstance.side_effect = lambda service: MagicMock()
    monkeypatch.setattr("plugin.notebook.layout.Size", FakeSize)

    stats = import_ipynb_to_writer(doc, str(ipynb))

    assert stats["cells"] == 1
    assert stats["markdown"] == 1
    body_text.insertTextContent.assert_not_called()


def test_import_ipynb_to_writer_does_not_pump_vcl_idle(tmp_path, monkeypatch):
    """Bulk import must not call ProcessEventsToIdle (LayoutIdle livelock)."""
    ipynb = tmp_path / "md.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"markdown","metadata":{},"source":"hi"},'
        '{"cell_type":"code","metadata":{},"source":"x=1","outputs":[]}'
        "]}",
        encoding="utf-8",
    )
    doc, _body, _cur = _writer_doc_mock()
    doc.createInstance.side_effect = lambda service: MagicMock()

    class FakeSize:
        def __init__(self, w, h):
            self.Width = w
            self.Height = h

    flush = MagicMock()
    monkeypatch.setattr("plugin.notebook.layout.Size", FakeSize)
    monkeypatch.setattr("plugin.notebook.notebook_runner.flush_ui_idle", flush)
    monkeypatch.setattr(
        "plugin.notebook.notebook_controls.wire_all_notebook_run_buttons",
        MagicMock(return_value=1),
    )
    order: list[str] = []
    doc.lockControllers.side_effect = lambda: order.append("lock")
    doc.unlockControllers.side_effect = lambda: order.append("unlock")
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange.side_effect = lambda *args, **kwargs: order.append("view_start")
    import_ipynb_to_writer(doc, str(ipynb), ctx=MagicMock())
    flush.assert_not_called()
    assert order[0] == "lock"
    assert order[-1] == "unlock"
    assert "view_start" in order
    assert order.index("view_start") < order.index("unlock")
    vc.gotoRange.assert_called()


def test_import_ipynb_code_cells_use_insert_text_content(tmp_path, monkeypatch):
    ipynb = tmp_path / "mixed.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"markdown","metadata":{},"source":"# Title"},'
        '{"cell_type":"code","metadata":{},"source":"x=1","execution_count":1,"outputs":[]},'
        '{"cell_type":"markdown","metadata":{},"source":"more"},'
        '{"cell_type":"code","metadata":{},"source":"y=2","execution_count":2,"outputs":[]}'
        "]}",
        encoding="utf-8",
    )

    doc, body_text, body_cursor = _writer_doc_mock()
    para_styles = MagicMock()
    para_styles.hasByName.return_value = False
    para_styles.getElementNames.return_value = ["Text Body", _STYLE_NOTEBOOK_IN, "Heading 1", "Heading 2", "Heading 3"]
    families = MagicMock()
    families.getByName.return_value = para_styles
    doc.getStyleFamilies.return_value = families

    class FakeSize:
        def __init__(self, w, h):
            self.Width = w
            self.Height = h

    style_instance = MagicMock()

    def create_instance(service):
        if service == "com.sun.star.style.ParagraphStyle":
            return style_instance
        return MagicMock()

    doc.createInstance.side_effect = create_instance
    monkeypatch.setattr("plugin.notebook.layout.Size", FakeSize)

    stats = import_ipynb_to_writer(doc, str(ipynb))

    assert stats["cells"] == 4
    assert stats["code"] == 2
    assert stats["shapes"] == 4
    assert "controls" not in stats
    assert body_text.insertTextContent.call_count == 4
    inserted = [call.args[1] for call in body_text.insertString.call_args_list]
    assert "In [1]:" in inserted
    assert "In [2]:" in inserted
    assert not any("Cell " in str(t) and ": Code" in str(t) for t in inserted)
    assert not any(str(t).strip() == "Output" for t in inserted)
    style_names = [call.args[1] for call in body_cursor.setPropertyValue.call_args_list if call.args[0] == "ParaStyleName"]
    assert _STYLE_NOTEBOOK_IN in style_names
    assert "Heading 1" in style_names


def test_import_ipynb_markdown_html_uses_insert_html(tmp_path, monkeypatch):
    ipynb = tmp_path / "html_md.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"markdown","metadata":{},"source":'
        '"<a href=\\"https://colab.research.google.com/\\">Open</a>"}'
        "]}",
        encoding="utf-8",
    )

    doc, body_text, _ = _writer_doc_mock()
    html_calls: list[str] = []

    class FakeSize:
        def __init__(self, w, h):
            self.Width = w
            self.Height = h

    doc.createInstance.side_effect = lambda service: MagicMock()
    monkeypatch.setattr("plugin.notebook.layout.Size", FakeSize)

    def fake_insert_html(cursor, html, **kwargs):
        html_calls.append(html)
        return True

    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", fake_insert_html)

    stats = import_ipynb_to_writer(doc, str(ipynb))

    assert stats["markdown"] == 1
    assert len(html_calls) == 1
    assert "<a href=" in html_calls[0]
    inserted_text = [args[0][1] for args in body_text.insertString.call_args_list]
    assert not any("<a href=" in t for t in inserted_text)


def test_import_ipynb_inserts_image_output(tmp_path, monkeypatch):
    # Minimal valid 1x1 PNG base64
    png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    ipynb = tmp_path / "img.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"code","metadata":{},"source":"plot()","outputs":['
        '{"output_type":"display_data","data":{"image/png":"' + png_b64 + '"}}'
        "]}]}",
        encoding="utf-8",
    )

    doc, body_text, _ = _writer_doc_mock()
    insert_calls: list[Any] = []

    class FakeSize:
        def __init__(self, w, h):
            self.Width = w
            self.Height = h

    doc.createInstance.side_effect = lambda service: MagicMock()
    body_text.insertTextContent.side_effect = lambda cursor, content, absorb: insert_calls.append(content)
    monkeypatch.setattr("plugin.notebook.layout.Size", FakeSize)
    monkeypatch.setattr(
        "plugin.notebook.writer_importer.insert_image_at_locator",
        lambda ctx, model, path, **kw: MagicMock(),
    )

    ctx = MagicMock()
    stats = import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)

    assert stats["code"] == 1
    assert stats["images"] == 1
    assert stats["shapes"] == 2
    assert len(insert_calls) == 2  # run button + code field; image via insert_image_at_locator


def test_import_image_then_stream_keeps_notebook_order(tmp_path, monkeypatch):
    png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    ipynb = tmp_path / "mixed.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"code","metadata":{},"source":"plot(); print(1)","outputs":['
        '{"output_type":"display_data","data":{"image/png":"' + png_b64 + '"}},'
        '{"output_type":"stream","name":"stdout","text":"hello printed\\n"}'
        "]}]}",
        encoding="utf-8",
    )

    doc, body_text, _ = _writer_doc_mock()
    order: list[str] = []

    class FakeSize:
        def __init__(self, w, h):
            self.Width = w
            self.Height = h

    def tracking_insert_string(_cursor, content, _absorb=False):
        if content == "hello printed\n":
            order.append("text")

    def tracking_insert_image(*_args, **_kwargs):
        order.append("image")
        return MagicMock()

    body_text.insertString.side_effect = tracking_insert_string
    doc.createInstance.side_effect = lambda service: MagicMock()
    monkeypatch.setattr("plugin.notebook.layout.Size", FakeSize)
    monkeypatch.setattr(
        "plugin.notebook.writer_importer.insert_image_at_locator",
        tracking_insert_image,
    )

    stats = import_ipynb_to_writer(doc, str(ipynb), ctx=MagicMock())

    assert order == ["image", "text"]
    assert stats["images"] == 1


def test_import_code_cell_without_outputs_has_no_output_heading(tmp_path, monkeypatch):
    ipynb = tmp_path / "code_only.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"code","metadata":{},"source":"x=1","outputs":[]}'
        "]}",
        encoding="utf-8",
    )

    doc, body_text, _ = _writer_doc_mock(with_bookmarks=True)

    class FakeSize:
        def __init__(self, w, h):
            self.Width = w
            self.Height = h

    monkeypatch.setattr("plugin.notebook.layout.Size", FakeSize)
    monkeypatch.setattr("plugin.notebook.writer_importer.insert_output_start_bookmark", lambda _d, _n: True)

    import_ipynb_to_writer(doc, str(ipynb))

    inserted = [call.args[1] for call in body_text.insertString.call_args_list]
    assert "Output" not in inserted
    assert "In [ ]:" in inserted
    assert not any("Cell " in str(t) for t in inserted)
    # Gutter/control split (first cell has no extra Output heading break).
    breaks = [call.args[1] for call in body_text.insertControlCharacter.call_args_list]
    assert breaks.count(_PARAGRAPH_BREAK) >= 1


@pytest.mark.parametrize(
    "image_format, data, expected_mime",
    [
        pytest.param("svg", b"<svg></svg>", "image/svg+xml", id="svg"),
        pytest.param("webp", b"RIFF", "image/webp", id="webp"),
        pytest.param("gif", b"GIF89a", "image/gif", id="gif"),
    ],
)
def test_insert_run_image_mime(image_format, data, expected_mime):
    from plugin.notebook.writer_importer import insert_run_image

    doc = MagicMock()
    payload = {"__wa_payload__": "image", "format": image_format, "data": data}
    with patch("plugin.notebook.writer_importer._insert_image_in_flow", return_value=True) as insert_flow:
        assert insert_run_image(doc, payload, ctx=MagicMock(), images_before=0) is True
    insert_flow.assert_called_once()
    assert insert_flow.call_args.kwargs["mime"] == expected_mime


def test_append_paragraph_break_at_end_inserts_break():
    doc, body_text, body_cursor = _writer_doc_mock()
    _append_paragraph_break_at_end(doc)
    body_text.insertControlCharacter.assert_called_once_with(
        body_cursor, _PARAGRAPH_BREAK, False
    )


def test_import_ipynb_saves_registry_with_two_code_cells(tmp_path, monkeypatch):
    ipynb = tmp_path / "two_code.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"code","metadata":{},"source":"a=1","execution_count":1,"outputs":[]},'
        '{"cell_type":"code","metadata":{},"source":"b=2","execution_count":2,"outputs":[]}'
        "]}",
        encoding="utf-8",
    )

    doc, _, _ = _writer_doc_mock(with_bookmarks=True)

    class FakeSize:
        def __init__(self, w, h):
            self.Width = w
            self.Height = h

    monkeypatch.setattr("plugin.notebook.layout.Size", FakeSize)
    monkeypatch.setattr("plugin.notebook.writer_importer.insert_output_start_bookmark", lambda _d, _n: True)

    saved: list = []

    def capture_save(d, state):
        saved.append(state)

    monkeypatch.setattr("plugin.notebook.writer_importer.save_registry", capture_save)
    monkeypatch.setattr("plugin.notebook.writer_importer.save_notebook_source_path", MagicMock())

    import_ipynb_to_writer(doc, str(ipynb))

    assert len(saved) == 1
    state = saved[0]
    assert state.source_path == str(ipynb)
    assert len(state.code_cells) == 2
    assert state.code_cells[0].code_field_name == "nb_cell_0_code"
    assert state.code_cells[1].code_field_name == "nb_cell_1_code"
    assert state.code_cells[0].execution_count == 1
    assert state.code_cells[1].execution_count == 2
    assert state.code_cells[0].output_start_bookmark.startswith("nb_out_")


def test_import_drops_bookmark_name_when_insert_fails(tmp_path, monkeypatch):
    ipynb = tmp_path / "one_code.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"code","metadata":{},"source":"a=1","execution_count":1,"outputs":[]}'
        "]}",
        encoding="utf-8",
    )
    doc, _, _ = _writer_doc_mock(with_bookmarks=True)

    class FakeSize:
        def __init__(self, w, h):
            self.Width = w
            self.Height = h

    monkeypatch.setattr("plugin.notebook.layout.Size", FakeSize)
    monkeypatch.setattr("plugin.notebook.writer_importer.insert_output_start_bookmark", lambda _d, _n: False)
    saved: list = []
    monkeypatch.setattr("plugin.notebook.writer_importer.save_registry", lambda _d, state: saved.append(state))
    monkeypatch.setattr("plugin.notebook.writer_importer.save_notebook_source_path", MagicMock())

    import_ipynb_to_writer(doc, str(ipynb))

    assert len(saved) == 1
    cell = saved[0].code_cells[0]
    assert cell.code_field_name == "nb_cell_0_code"
    assert cell.output_start_bookmark == ""


def test_iter_markdown_blocks_atx_and_paragraphs():
    blocks = _iter_markdown_blocks(
        "# A Small Introduction to NumPy\n\n"
        "This is a compact version.\n\n"
        "## 1. Creating Arrays\n\n"
        "The primary data structure is the `ndarray`.\n"
    )
    assert blocks[0] == ("h1", "A Small Introduction to NumPy")
    assert blocks[1] == ("p", "This is a compact version.")
    assert blocks[2] == ("h2", "1. Creating Arrays")
    assert blocks[3] == ("p", "The primary data structure is the `ndarray`.")
    assert not any(kind.startswith("#") or text.lstrip().startswith("#") for kind, text in blocks)


def test_iter_markdown_blocks_deeper_atx_maps_to_h2():
    blocks = _iter_markdown_blocks("### Deep\n\nbody")
    assert blocks[0] == ("h2", "Deep")


def test_inline_backticks_to_html_wraps_code():
    html = _inline_markdown_to_html("The primary data structure in NumPy is the `ndarray`.")
    assert "<code>ndarray</code>" in html
    assert "`ndarray`" not in html
    assert "NumPy" in html


class FakeSize:
    def __init__(self, w, h):
        self.Width = w
        self.Height = h


def test_import_small_numpy_notebook_fixture(monkeypatch):
    ipynb = Path(__file__).resolve().parents[1] / "fixtures" / "introduction-to-numpy-small.ipynb"
    assert ipynb.is_file()

    doc, body_text, body_cursor = _writer_doc_mock(with_bookmarks=True)
    para_styles = MagicMock()
    para_styles.hasByName.return_value = False
    para_styles.getElementNames.return_value = [
        "Text Body",
        "Heading 1",
        "Heading 2",
        "Heading 3",
        "Heading 4",
        "Preformatted Text",
        _STYLE_NOTEBOOK_IN,
    ]
    families = MagicMock()
    families.getByName.return_value = para_styles
    doc.getStyleFamilies.return_value = families

    text_fields: list[Any] = []
    style_instance = MagicMock()

    def create_instance(service):
        if service == "com.sun.star.style.ParagraphStyle":
            return style_instance
        model = MagicMock()
        if service == "com.sun.star.form.component.TextField":
            text_fields.append(model)
        return model

    doc.createInstance.side_effect = create_instance
    monkeypatch.setattr("plugin.notebook.layout.Size", FakeSize)
    monkeypatch.setattr("plugin.notebook.writer_importer.insert_output_start_bookmark", lambda _d, _n: True)

    html_calls: list[str] = []

    def fake_insert_html(cursor, html, **kwargs):
        html_calls.append(html)
        return True

    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", fake_insert_html)

    stats = import_ipynb_to_writer(doc, str(ipynb))

    assert stats["cells"] == 6
    assert stats["markdown"] == 3
    assert stats["code"] == 3
    assert stats["shapes"] == 6
    assert [f.Name for f in text_fields] == ["nb_cell_1_code", "nb_cell_3_code", "nb_cell_5_code"]

    inserted = [call.args[1] for call in body_text.insertString.call_args_list]
    assert "A Small Introduction to NumPy" in inserted
    assert "1. Creating Arrays" in inserted
    assert "2. Array Operations" in inserted
    assert not any(str(t).lstrip().startswith("#") for t in inserted)

    style_names = [
        call.args[1] for call in body_cursor.setPropertyValue.call_args_list if call.args[0] == "ParaStyleName"
    ]
    assert _STYLE_MD_H1 in style_names
    assert _STYLE_MD_H2 in style_names

    assert any("<code>ndarray</code>" in h for h in html_calls)
    assert not any("# A Small" in h or "## 1." in h for h in html_calls)
    assert not any("Cell " in str(t) and "Markdown" in str(t) for t in inserted)
    assert not any(str(t).strip() == "Output" for t in inserted)
    assert "In [1]:" in inserted
    assert "In [2]:" in inserted
    assert "In [3]:" in inserted


def _list_item_texts(payload):
    texts = []
    for item in payload:
        if isinstance(item, tuple) and len(item) >= 4:
            texts.append(item[3])
        else:
            texts.append(str(item))
    return texts


def test_iter_markdown_blocks_lists():
    blocks = _iter_markdown_blocks(
        "Key terms:\n"
        "* **Array** - A list of numbers.\n"
        "* **Scalar** - A single number.\n"
        "\n"
        "* `np.array()`\n"
        "* `np.ones()`\n"
    )
    assert blocks[0] == ("p", "Key terms:")
    assert blocks[1][0] == "ul"
    assert _list_item_texts(blocks[1][1])[0].startswith("**Array**")
    assert blocks[2][0] == "ul"
    assert _list_item_texts(blocks[2][1]) == ["`np.array()`", "`np.ones()`"]


def test_iter_markdown_blocks_nested_lists_ol_start_and_blockquote():
    from plugin.notebook.writer_importer import _iter_markdown_blocks, _list_block_to_html

    source = (
        "2. **Search for it** - try these:\n"
        "    * [NumPy documentation](https://numpy.org/doc/stable/index.html) - official\n"
        "    * [Stack Overflow](https://stackoverflow.com/) - questions\n"
        "\n"
        "3. **Ask for help** - after searching.\n"
        "\n"
        "> **Note:** Important to remember `ndarray`\n"
        "\n"
        '> "how to find unique elements in a numpy array"\n'
    )
    blocks = _iter_markdown_blocks(source)
    kinds = [k for k, _p in blocks]
    assert kinds[0] == "ol"
    nested_html = _list_block_to_html(blocks[0][1])
    assert "<ul>" in nested_html
    assert "<li>" in nested_html
    assert "NumPy documentation" in nested_html
    assert "https://numpy.org/doc/stable/index.html" in nested_html
    assert "*" not in nested_html.replace("**", "")
    assert kinds[1] == "ol"
    resume_html = _list_block_to_html(blocks[1][1])
    assert 'start="3"' in resume_html
    assert "Ask for help" in resume_html
    assert kinds[2] == "blockquote"
    assert blocks[2][1].startswith("**Note:**")
    assert not blocks[2][1].lstrip().startswith(">")
    assert kinds[3] == "blockquote"
    assert "how to find unique elements" in blocks[3][1]
    assert ">" not in blocks[3][1]


def test_import_nested_lists_and_blockquotes_fixture(monkeypatch):
    ipynb = Path(__file__).resolve().parents[1] / "fixtures" / "markdown-lists-quotes.ipynb"
    assert ipynb.is_file()
    doc, body_text, _ = _writer_doc_mock()
    html_calls: list[str] = []

    def fake_insert_html(cursor, html, **kwargs):
        html_calls.append(html)
        return True

    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", fake_insert_html)
    stats = import_ipynb_to_writer(doc, str(ipynb))
    assert stats["markdown"] == 4
    joined = "\n".join(html_calls)
    assert "<ul>" in joined
    assert "<li>" in joined
    assert 'start="3"' in joined
    assert "Ask for help" in joined
    assert "<blockquote>" in joined
    assert "<strong>Note:</strong>" in joined
    assert "ndarray" in joined
    assert "how to find unique elements" in joined
    assert "https://numpy.org/doc/stable/index.html" in joined
    assert not re.search(r">\s*\*\s", joined)
    inserted = [str(call.args[1]) for call in body_text.insertString.call_args_list]
    assert not any(t.lstrip().startswith("* ") for t in inserted)
    assert not any(t.lstrip().startswith(">") for t in inserted)
    for html in html_calls:
        assert "> **Note" not in html
        assert ">*" not in html.replace("</", "")


def test_bourke_cells_5_and_8_direct():
    import json
    from plugin.notebook.writer_importer import (
        _iter_markdown_blocks,
        _list_block_to_html,
        _inline_markdown_to_html,
    )

    ipynb_path = Path(__file__).resolve().parents[1] / "fixtures" / "introduction-to-numpy.ipynb"
    assert ipynb_path.is_file()
    with open(ipynb_path, encoding="utf-8") as fh:
        nb = json.load(fh)

    # Bourke Cell 5: "Where can I get help?"
    c5_source = "".join(nb["cells"][5]["source"])
    c5_blocks = _iter_markdown_blocks(c5_source)
    c5_kinds = [k for k, _ in c5_blocks]
    assert c5_kinds[0] == "h2"
    assert c5_blocks[0][1] == "Where can I get help?"

    # First ordered list in cell 5 has nested unordered items under item 2
    ol_block = [b for b in c5_blocks if b[0] == "ol"][0]
    ol_items = ol_block[1]
    assert len(ol_items) == 5
    assert ol_items[0][1] == "ol" and ol_items[0][2] == 1  # 1. Try it
    assert ol_items[1][1] == "ol" and ol_items[1][2] == 2  # 2. Search for it
    assert ol_items[2][1] == "ul" and ol_items[2][0] == 4  # nested ul indent 4
    ol_html = _list_block_to_html(ol_items)
    assert "<ol>" in ol_html and "<ul>" in ol_html
    assert "https://numpy.org/doc/stable/index.html" in ol_html
    assert "https://stackoverflow.com/" in ol_html
    assert "https://chat.openai.com/" in ol_html

    # Blockquote in cell 5
    bq_block = [b for b in c5_blocks if b[0] == "blockquote"][0]
    assert "how to find unique elements" in bq_block[1]
    assert not bq_block[1].lstrip().startswith(">")

    # Resumed ordered list with start=3
    ol_resumed = [b for b in c5_blocks if b[0] == "ol"][1]
    assert ol_resumed[1][0][2] == 3
    resumed_html = _list_block_to_html(ol_resumed[1])
    assert 'start="3"' in resumed_html
    assert "Ask for help" in resumed_html

    # Bourke Cell 8: "1. DataTypes and attributes"
    c8_source = "".join(nb["cells"][8]["source"])
    c8_blocks = _iter_markdown_blocks(c8_source)
    assert c8_blocks[0] == ("h2", "1. DataTypes and attributes")
    assert c8_blocks[1][0] == "blockquote"
    assert "Note:" in c8_blocks[1][1]
    assert "`ndarray`" in c8_blocks[1][1]
    c8_html = _inline_markdown_to_html(c8_blocks[1][1])
    assert "<code>ndarray</code>" in c8_html
    assert "<strong>Note:</strong>" in c8_html


def test_iter_markdown_blocks_list_continuation():
    source = (
        "* First line of item\n"
        "  continuation line for item\n"
        "* Second item\n"
    )
    blocks = _iter_markdown_blocks(source)
    assert len(blocks) == 1
    assert blocks[0][0] == "ul"
    items = blocks[0][1]
    assert len(items) == 2
    assert "First line of item continuation line for item" in items[0][3]
    assert items[1][3] == "Second item"


def test_append_markdown_cell_multi_paragraph_blockquote(monkeypatch):
    from plugin.notebook.writer_importer import _RemoteImageBudget, _append_markdown_cell

    doc, body_text, _ = _writer_doc_mock()
    html_calls: list[str] = []

    def fake_insert_html(cursor, html, **kwargs):
        html_calls.append(html)
        return True

    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", fake_insert_html)

    source = (
        "> First paragraph in blockquote.\n"
        ">\n"
        "> Second paragraph in same blockquote.\n"
    )
    _append_markdown_cell(doc, source, lead_break=False, budget=_RemoteImageBudget())
    assert len(html_calls) == 1
    html = html_calls[0]
    assert "<blockquote><p>First paragraph" in html
    assert "</p><p>Second paragraph" in html
    assert "</blockquote>" in html


def test_inline_markdown_bold_italic_code():
    from plugin.notebook.writer_importer import _inline_markdown_to_html, _paragraph_needs_html

    html = _inline_markdown_to_html("**Array** - A list of `ndarray`s and *italic*.")
    assert "<strong>Array</strong>" in html
    assert "<code>ndarray</code>" in html
    assert "<em>italic</em>" in html
    assert "**" not in html
    assert _paragraph_needs_html("use **bold** here") is True
    assert _paragraph_needs_html("plain text") is False
    link_html = _inline_markdown_to_html("See the [NumPy docs](https://numpy.org/).")
    assert '<a href="https://numpy.org/">NumPy docs</a>' in link_html
    assert "[NumPy docs]" not in link_html
    assert _paragraph_needs_html("See the [NumPy docs](https://numpy.org/).") is True
    code_link = _inline_markdown_to_html("use [`np.sort()`](https://numpy.org/sort).")
    assert "<code>np.sort()</code>" in code_link
    assert 'href="https://numpy.org/sort"' in code_link


def test_import_markdown_lists_and_bold_use_html(tmp_path, monkeypatch):
    ipynb = tmp_path / "lists.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"markdown","metadata":{},"source":'
        '"Key terms:\\n* **Array** - A list.\\n* `np.array()`"}'
        "]}",
        encoding="utf-8",
    )
    doc, body_text, _ = _writer_doc_mock()
    html_calls: list[str] = []

    def fake_insert_html(cursor, html, **kwargs):
        html_calls.append(html)
        return True

    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", fake_insert_html)
    stats = import_ipynb_to_writer(doc, str(ipynb))
    assert stats["markdown"] == 1
    joined = "\n".join(html_calls)
    assert "<ul>" in joined and "<li>" in joined
    assert "<strong>Array</strong>" in joined
    assert "<code>np.array()</code>" in joined
    inserted = [call.args[1] for call in body_text.insertString.call_args_list]
    assert not any("Cell " in str(t) for t in inserted)


def test_inline_markdown_nested_code_in_bold():
    html = _inline_markdown_to_html("**`code` in bold**")
    assert html == "<strong><code>code</code> in bold</strong>"

    html_italic = _inline_markdown_to_html("*`code` in italic*")
    assert html_italic == "<em><code>code</code> in italic</em>"


def test_inline_markdown_nul_sentinel_inputs():
    assert _inline_markdown_to_html("\x00Hello <world>") == "Hello &lt;world&gt;"
    assert _inline_markdown_to_html("`\x00H0\x00`") == "<code>H0</code>"
    assert _inline_markdown_to_html("\x00H99\x00 & more") == "H99 &amp; more"
    assert _inline_markdown_to_html("**`code` in bold**") == "<strong><code>code</code> in bold</strong>"
    assert _inline_markdown_to_html("*`code` in italic*") == "<em><code>code</code> in italic</em>"
    assert (
        _inline_markdown_to_html("use [`np.sort()`](https://numpy.org/sort).")
        == 'use <a href="https://numpy.org/sort"><code>np.sort()</code></a>.'
    )


def test_code_field_sizing_accounts_for_long_wrapped_lines():
    from plugin.notebook.layout import code_field_sizing

    short_lines = "a = 1\nb = 2"
    long_wrapped_line = "a = [" + "1, " * 100 + "]"
    h_short = code_field_sizing(short_lines)[0]
    h_long = code_field_sizing(long_wrapped_line)[0]
    assert h_long > h_short


_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
    b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
)


def test_html_img_and_a_to_markdown_extracts_tags():
    from plugin.notebook.writer_importer import _html_img_and_a_to_markdown, _iter_markdown_blocks

    src = (
        '<a target="_blank" href="https://colab.research.google.com/">\n'
        '  <img src="https://colab.research.google.com/assets/colab-badge.svg" '
        'alt="Open In Colab"/>\n'
        "</a>\n"
        "\n"
        "[View source](https://github.com/example/nb)\n"
        "\n"
        "## What is NumPy?\n"
        "\n"
        '<img src="../images/numpy-anatomy-of-an-array-updated.png" '
        'alt="anatomy of a numpy array"/>\n'
        "\n"
        "### Anatomy of an array\n"
        "\n"
        "* **Array** - A list of numbers.\n"
    )
    converted = _html_img_and_a_to_markdown(src)
    assert "<img" not in converted.lower()
    assert "<a " not in converted.lower()
    assert "![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)" in converted
    assert "![anatomy of a numpy array](../images/numpy-anatomy-of-an-array-updated.png)" in converted
    assert "## What is NumPy?" in converted
    blocks = _iter_markdown_blocks(converted)
    kinds = [k for k, _p in blocks]
    assert "h2" in kinds
    assert "img" in kinds
    assert "ul" in kinds
    assert any(k == "h2" and p == "Anatomy of an array" for k, p in blocks)
    assert any(k == "img" and p[1].endswith("numpy-anatomy-of-an-array-updated.png") for k, p in blocks)


def test_resolve_markdown_image_path_relative_to_notebook_dir(tmp_path):
    from plugin.notebook.writer_importer import _RemoteImageBudget, _resolve_markdown_image

    nb_dir = tmp_path / "fixtures"
    img_dir = tmp_path / "images"
    nb_dir.mkdir()
    img_dir.mkdir()
    img = img_dir / "foo.png"
    img.write_bytes(_TINY_PNG)
    budget = _RemoteImageBudget()
    resolved = _resolve_markdown_image("../images/foo.png", str(nb_dir), budget=budget)
    assert resolved is not None
    raw, hint = resolved
    assert Path(hint).resolve() == img.resolve()
    assert raw == _TINY_PNG
    assert _resolve_markdown_image("../images/missing.png", str(nb_dir), budget=budget) is None


def test_resolve_bourke_images_from_fixture_notebook_dir():
    from plugin.notebook.writer_importer import _RemoteImageBudget, _resolve_markdown_image

    fixtures = Path(__file__).resolve().parents[1] / "fixtures"
    budget = _RemoteImageBudget()
    name = "numpy-6-step-ml-framework-tools-numpy-highlight.png"
    resolved = _resolve_markdown_image(f"../images/{name}", str(fixtures), budget=budget)
    assert resolved is not None, name
    raw, hint = resolved
    assert Path(hint).is_file(), name
    assert raw == Path(hint).read_bytes(), name


def test_svg_pixel_size_reads_comma_viewbox():
    from plugin.notebook.writer_importer import _svg_pixel_size

    svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 117 20"></svg>'
    assert _svg_pixel_size(svg) == (117, 20)
    svg_comma = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0,0,117,20"></svg>'
    assert _svg_pixel_size(svg_comma) == (117, 20)
    sized = b'<svg width="80" height="20"></svg>'
    assert _svg_pixel_size(sized) == (80, 20)


def test_import_mixed_html_img_cell_renders_markdown_and_image(tmp_path, monkeypatch):
    """HTML <img> + markdown in one cell: heading/list/link, relative image embed."""

    nb_dir = tmp_path / "fixtures"
    img_dir = tmp_path / "images"
    nb_dir.mkdir()
    img_dir.mkdir()
    (img_dir / "tiny.png").write_bytes(_TINY_PNG)
    ipynb = nb_dir / "mixed.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"markdown","metadata":{},"source":'
        '"## What is NumPy?\\n\\n'
        '[NumPy](https://numpy.org/doc/stable/index.html) stands for numerical Python.\\n\\n'
        '<img src=\\"../images/tiny.png\\" alt=\\"tiny test image\\"/>\\n\\n'
        '### Anatomy of an array\\n\\n'
        '* **Array** - A list of numbers."}'
        "]}",
        encoding="utf-8",
    )

    doc, body_text, body_cursor = _writer_doc_mock()
    para_styles = MagicMock()
    para_styles.hasByName.return_value = True
    families = MagicMock()
    families.getByName.return_value = para_styles
    doc.getStyleFamilies.return_value = families
    html_calls: list[str] = []
    embed_calls: list[str] = []

    def fake_insert_html(cursor, html, **kwargs):
        html_calls.append(html)
        return True

    def fake_embed(d, src, notebook_dir, *, ctx=None, **kwargs):
        embed_calls.append(src)
        return True

    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", fake_insert_html)
    monkeypatch.setattr("plugin.notebook.writer_importer._embed_markdown_image", fake_embed)

    stats = import_ipynb_to_writer(doc, str(ipynb))
    assert stats["markdown"] == 1
    inserted = [call.args[1] for call in body_text.insertString.call_args_list]
    assert "What is NumPy?" in inserted
    assert "Anatomy of an array" in inserted
    assert not any(str(t).lstrip().startswith("#") for t in inserted)
    assert not any("[NumPy]" in str(t) for t in inserted)
    assert not any("**Array**" in str(t) for t in inserted)
    joined_html = "\n".join(html_calls)
    assert 'href="https://numpy.org/doc/stable/index.html"' in joined_html
    assert "<strong>Array</strong>" in joined_html
    assert embed_calls == ["../images/tiny.png"]
    style_names = [
        call.args[1] for call in body_cursor.setPropertyValue.call_args_list if call.args[0] == "ParaStyleName"
    ]
    assert _STYLE_MD_H2 in style_names


def test_import_html_img_fixture_notebook(monkeypatch):
    ipynb = Path(__file__).resolve().parents[1] / "fixtures" / "html-img-and-md-link.ipynb"
    assert ipynb.is_file()
    img = Path(__file__).resolve().parents[1] / "images" / "numpy-anatomy-of-an-array-updated.png"
    assert img.is_file()

    doc, body_text, body_cursor = _writer_doc_mock()
    para_styles = MagicMock()
    para_styles.hasByName.return_value = True
    families = MagicMock()
    families.getByName.return_value = para_styles
    doc.getStyleFamilies.return_value = families
    html_calls: list[str] = []
    embed_srcs: list[str] = []
    locator_calls: list[str] = []

    def fake_insert_html(cursor, html, **kwargs):
        html_calls.append(html)
        return True

    def fake_locator(ctx, model, path, **kw):
        locator_calls.append(str(path))
        return MagicMock()

    import plugin.notebook.writer_importer as wi

    real_embed = wi._embed_markdown_image

    def tracking_embed(d, src, notebook_dir, *, ctx=None, **kwargs):
        embed_srcs.append(src)
        return real_embed(d, src, notebook_dir, ctx=ctx, **kwargs)

    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", fake_insert_html)
    monkeypatch.setattr("plugin.notebook.writer_importer.insert_image_at_locator", fake_locator)
    monkeypatch.setattr("plugin.notebook.writer_importer._embed_markdown_image", tracking_embed)

    ctx = MagicMock()
    stats = import_ipynb_to_writer(doc, str(ipynb), ctx=ctx)
    assert stats["markdown"] == 1
    inserted = [call.args[1] for call in body_text.insertString.call_args_list]
    assert "What is NumPy?" in inserted
    assert "Anatomy of an array" in inserted
    assert not any("[NumPy]" in str(t) for t in inserted)
    joined_html = "\n".join(html_calls)
    assert "numpy.org" in joined_html
    assert "<strong>Array</strong>" in joined_html
    assert embed_srcs == ["../images/numpy-anatomy-of-an-array-updated.png"]
    assert locator_calls, "relative HTML <img> was not embedded"


def test_iter_markdown_blocks_fenced_code():
    src1 = "# Title\n```python\n# comment\n- not a list\n```\nAfter"
    assert _iter_markdown_blocks(src1) == [
        ("h1", "Title"),
        ("pre", "# comment\n- not a list"),
        ("p", "After"),
    ]

    src2 = "# Title\n~~~\n# comment\n- not a list\n~~~\nAfter"
    assert _iter_markdown_blocks(src2) == [
        ("h1", "Title"),
        ("pre", "# comment\n- not a list"),
        ("p", "After"),
    ]

    src_unclosed = "# Title\n```\n# comment\n- not a list"
    assert _iter_markdown_blocks(src_unclosed) == [
        ("h1", "Title"),
        ("pre", "# comment\n- not a list"),
    ]

    src_empty = "```\n\n```"
    assert _iter_markdown_blocks(src_empty) == []

    src_4spaces = "    ```python\n    code\n    ```"
    blocks = _iter_markdown_blocks(src_4spaces)
    assert not any(k == "pre" for k, _p in blocks)
    assert any(k == "p" for k, _p in blocks)

    assert _iter_markdown_blocks("```\ncode\n  ```\nafter text\n") == [
        ("pre", "code"),
        ("p", "after text"),
    ]
    assert _iter_markdown_blocks("```\ncode\n    ```\nafter\n") == [
        ("pre", "code\n    ```\nafter"),
    ]
    assert _iter_markdown_blocks("```code```\nafter text\n") == [
        ("p", "```code```\nafter text"),
    ]
    assert _iter_markdown_blocks("~~~ `lang` ~~~\ncode\n~~~\nafter\n") == [
        ("pre", "code"),
        ("p", "after"),
    ]


def test_iter_markdown_blocks_atx_keeps_hash_in_word():
    assert _iter_markdown_blocks("## Learning C#") == [("h2", "Learning C#")]
    assert _iter_markdown_blocks("## Learning C# #") == [("h2", "Learning C#")]
    assert _iter_markdown_blocks("## foo # bar") == [("h2", "foo # bar")]


def test_inline_markdown_does_not_eat_intraword_or_spaced_stars():
    from plugin.notebook.writer_importer import _inline_markdown_to_html, _paragraph_needs_html

    assert not _paragraph_needs_html("snake_case_name")
    assert _inline_markdown_to_html("snake_case_name") == "snake_case_name"
    assert _inline_markdown_to_html("2 * 3 * 4") == "2 * 3 * 4"
    assert "<em>italic</em>" in _inline_markdown_to_html("*italic*")
    assert "<strong>bold</strong>" in _inline_markdown_to_html("**bold**")
    link_html = _inline_markdown_to_html("[**x**](http://example.com)")
    assert '<a href="http://example.com"><strong>x</strong></a>' in link_html


def test_inline_markdown_link_allows_one_paren_level():
    wiki = "[Python](https://en.wikipedia.org/wiki/Python_(programming_language))"
    wiki_html = _inline_markdown_to_html(wiki)
    assert 'href="https://en.wikipedia.org/wiki/Python_(programming_language)"' in wiki_html

    title_link = '[a](http://x.com "title")'
    title_html = _inline_markdown_to_html(title_link)
    assert 'href="http://x.com"' in title_html
    assert "title" not in title_html.split('href="')[1].split('"')[0]


def test_iter_markdown_blocks_inline_and_linked_images(monkeypatch):
    from plugin.notebook.writer_importer import _RemoteImageBudget, _append_markdown_cell, _iter_markdown_blocks

    blocks = _iter_markdown_blocks("See ![alt](pic.png) now")
    assert len(blocks) == 1
    assert blocks[0][0] == "p"
    assert "![alt](pic.png)" in blocks[0][1]

    linked_blocks = _iter_markdown_blocks("[![badge](b.png)](http://example.com)")
    assert linked_blocks == [("img", ("badge", "b.png"))]

    embed_calls = []

    def fake_embed(doc, src, notebook_dir, *, ctx=None, budget=None, field_w=None):
        embed_calls.append(src)
        return True

    monkeypatch.setattr("plugin.notebook.writer_importer._embed_markdown_image", fake_embed)
    doc, body_text, _cursor = _writer_doc_mock()
    _append_markdown_cell(doc, "See ![alt](pic.png) now", lead_break=False, budget=_RemoteImageBudget())
    assert embed_calls == ["pic.png"]
    inserted = [call.args[1] for call in body_text.insertString.call_args_list]
    assert any("See" in s for s in inserted)
    assert any("now" in s for s in inserted)


def test_split_markdown_image_src_quotes_angles():
    from plugin.notebook.writer_importer import _split_markdown_image_src

    assert _split_markdown_image_src("<my pic.png>") == "my pic.png"
    assert _split_markdown_image_src('"my pic.png"') == "my pic.png"
    assert _split_markdown_image_src('my%20pic.png "title"') == "my%20pic.png"


def test_resolve_markdown_image_path_unquotes_and_angles(tmp_path):
    from plugin.notebook.writer_importer import _RemoteImageBudget, _resolve_markdown_image

    pic = tmp_path / "my pic.png"
    pic.write_bytes(_TINY_PNG)
    budget = _RemoteImageBudget()
    res1 = _resolve_markdown_image("my%20pic.png", str(tmp_path), budget=budget)
    assert res1 is not None
    raw1, hint1 = res1
    assert Path(hint1).resolve() == pic.resolve()
    assert raw1 == _TINY_PNG

    res2 = _resolve_markdown_image("<my pic.png>", str(tmp_path), budget=budget)
    assert res2 is not None
    raw2, hint2 = res2
    assert Path(hint2).resolve() == pic.resolve()
    assert raw2 == _TINY_PNG


def test_file_url_to_local_path_unquotes(monkeypatch):
    from urllib.parse import unquote, urlparse
    from urllib.request import url2pathname
    from plugin.notebook.writer_importer import _file_url_to_local_path

    fake_uno = MagicMock()
    # Never import the real pyuno here: in a venv CPython on macOS it segfaults.
    fake_uno.fileUrlToSystemPath.side_effect = lambda u: url2pathname(unquote(urlparse(u).path))
    monkeypatch.setattr("plugin.notebook.writer_importer.uno", fake_uno)

    res = _file_url_to_local_path("file:///tmp/my%20pic.png")
    assert res.replace("\\", "/").endswith("/tmp/my pic.png")

    fake_uno.fileUrlToSystemPath.side_effect = RuntimeError("no uno")
    res_fallback = _file_url_to_local_path("file:///tmp/my%20pic.png")
    assert res_fallback.replace("\\", "/").endswith("/tmp/my pic.png")


def test_remote_image_budget_stops_fetches(monkeypatch):
    import urllib.request
    from plugin.notebook.writer_importer import _RemoteImageBudget, _resolve_markdown_image

    def fail_urlopen(*args, **kwargs):
        pytest.fail("urlopen should not be called when budget exhausted")

    monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)

    budget1 = _RemoteImageBudget(max_images=0)
    assert _resolve_markdown_image("https://example.com/a.png", None, budget=budget1) is None

    budget2 = _RemoteImageBudget(budget_sec=-1.0)
    assert _resolve_markdown_image("https://example.com/a.png", None, budget=budget2) is None


def test_format_stream_strips_ansi_and_collapses_cr():
    out1 = {"output_type": "stream", "text": "\x1b[31mred\x1b[0m\rdone\n"}
    assert format_output_text(out1) == "done\n"

    out2 = {"output_type": "stream", "text": "0%\r50%\r100%"}
    assert format_output_text(out2) == "100%"


def test_format_error_uses_ename_when_traceback_empty():
    out = {"output_type": "error", "ename": "ValueError", "evalue": "bad", "traceback": []}
    assert format_output_text(out) == "ValueError: bad"


def test_format_html_only_is_not_dumped():
    out_html = {"output_type": "display_data", "data": {"text/html": "<p>x</p>"}}
    assert format_output_text(out_html) == "[non-text output: text/html]"

    out_md = {"output_type": "display_data", "data": {"text/html": "<p>x</p>", "text/markdown": "# heading"}}
    assert format_output_text(out_md) == "# heading"


def test_doc_body_nonempty_uses_region_compare():
    from plugin.notebook.writer_importer import _doc_body_nonempty

    mock_text = MagicMock()
    mock_text.compareRegionStarts.return_value = 0
    mock_doc = MagicMock()
    mock_doc.getText.return_value = mock_text

    assert _doc_body_nonempty(mock_doc) is False
    mock_text.getString.assert_not_called()

    mock_text.compareRegionStarts.return_value = 1
    assert _doc_body_nonempty(mock_doc) is True


def test_fetch_remote_image_timeout_returns_none(monkeypatch):
    import urllib.request
    from plugin.notebook.writer_importer import _fetch_remote_image

    def raise_timeout(*_args, **_kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", raise_timeout)
    assert _fetch_remote_image("https://example.com/a.png", timeout=1.0) is None


def test_fetch_remote_image_log_hides_url_secrets(monkeypatch, caplog):
    import http.client
    import logging
    import urllib.request
    from plugin.notebook.writer_importer import _fetch_remote_image

    caplog.set_level(logging.DEBUG)

    def raise_invalid(*_args, **_kwargs):
        raise http.client.InvalidURL("URL can't contain control characters. '/a b?sig=hunter2'")

    monkeypatch.setattr(urllib.request, "urlopen", raise_invalid)
    assert _fetch_remote_image("https://u:hunter2@example.com/a b?sig=hunter2", timeout=1.0) is None
    assert "hunter2" not in caplog.text


@pytest.mark.parametrize("whole", [False, True], ids=["cut", "whole"])
def test_fetch_remote_image_checks_content_length(whole: bool):
    payload = b"0123456789" * 500
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve() -> None:
        conn, _ = srv.accept()
        with conn:
            conn.recv(4096)
            headers = (
                f"HTTP/1.1 200 OK\r\n"
                f"Content-Type: image/png\r\n"
                f"Content-Length: {len(payload)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            conn.sendall(headers + (payload if whole else payload[:6]))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        got = _fetch_remote_image(f"http://127.0.0.1:{port}/img.png", timeout=2.0)
        assert got == (payload if whole else None)
    finally:
        thread.join(timeout=5)
        srv.close()


def test_import_cells_keeps_later_cell_when_one_cell_fails(tmp_path, monkeypatch):
    ipynb = tmp_path / "two.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"markdown","metadata":{},"source":"kept"},'
        '{"cell_type":"code","metadata":{},"source":"boom","outputs":[]}'
        "]}",
        encoding="utf-8",
    )
    doc, body_text, _cursor = _writer_doc_mock(with_bookmarks=True)

    def fail_field(*_args, **_kwargs):
        raise RuntimeError("field failed")

    monkeypatch.setattr(
        "plugin.notebook.writer_importer.insert_code_input_in_flow", fail_field)
    monkeypatch.setattr(
        "plugin.notebook.writer_importer.save_registry", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "plugin.notebook.writer_importer.save_notebook_source_path", lambda *_a, **_k: None)

    stats = import_ipynb_to_writer(doc, str(ipynb))
    inserted = [call.args[1] for call in body_text.insertString.call_args_list]
    assert stats["markdown"] == 1
    assert stats["cells"] == 2
    assert any(text == "[Notebook cell 1 could not be imported]" for text in inserted)


def test_import_failed_output_image_writes_placeholder(tmp_path, monkeypatch):
    png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    ipynb = tmp_path / "img.ipynb"
    ipynb.write_text(
        '{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":['
        '{"cell_type":"code","metadata":{},"source":"plot()","outputs":['
        '{"output_type":"display_data","data":{"image/png":"' + png_b64 + '"}}'
        "]}]}",
        encoding="utf-8",
    )
    doc, body_text, _cursor = _writer_doc_mock()
    monkeypatch.setattr(
        "plugin.notebook.writer_importer._insert_image_in_flow", lambda *_args, **_kwargs: False)
    monkeypatch.setattr("plugin.notebook.layout.Size", lambda w, h: None)

    stats = import_ipynb_to_writer(doc, str(ipynb))
    inserted = [call.args[1] for call in body_text.insertString.call_args_list]
    assert stats["images"] == 0
    assert "[image output omitted]" in inserted


def test_import_cells_closed_document_aborts(monkeypatch):
    from plugin.framework.errors import DocumentDisposedError
    from plugin.notebook.writer_importer import _RemoteImageBudget, _import_cells

    class _Cell:
        cell_type = "raw"
        source = "x"
        outputs = []

    class _Nb:
        cells = [_Cell(), _Cell()]

    def fail_append(*_args, **_kwargs):
        raise DisposedException("closed")

    monkeypatch.setattr(
        "plugin.notebook.writer_importer._append_body_paragraph", fail_append)
    doc = MagicMock()
    stats = {"cells": 0, "markdown": 0, "code": 0, "raw": 0, "shapes": 0, "images": 0, "outputs": 0, "controls": 0}
    with pytest.raises(DocumentDisposedError):
        _import_cells(doc, _Nb(), stats, registry_state=NotebookDocState(), budget=_RemoteImageBudget())
    # Counted before the try. The second cell must not run.
    assert stats["cells"] == 1


def test_uno_read_probes_raise_on_disposal_and_default_otherwise():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.notebook.writer_importer import _cursor_para_is_empty, _doc_body_nonempty

    class RuntimeException(Exception):
        pass

    closed = MagicMock()
    closed.getText.side_effect = DisposedException("closed")
    with pytest.raises(DocumentDisposedError):
        _doc_body_nonempty(closed)

    odd = MagicMock()
    odd.getText.side_effect = RuntimeException("uno")
    assert _doc_body_nonempty(odd) is True
    assert _cursor_para_is_empty(odd) is False

    cursor = MagicMock()
    rng = cursor.getText.return_value.createTextCursorByRange.return_value
    for raw, expected in ((None, True), ("  ", True), ("x", False), (5, False)):
        rng.getString.return_value = raw
        assert _cursor_para_is_empty(cursor) is expected


def test_line_display_cols():
    from plugin.notebook.layout import _line_display_cols

    # Plain ASCII
    assert _line_display_cols("hello") == 5
    assert _line_display_cols("") == 0
    assert _line_display_cols("abc def 123") == 11

    # East Asian width W (wide) and F (fullwidth) count as two columns
    assert _line_display_cols("全") == 2
    assert _line_display_cols("漢字") == 4
    assert _line_display_cols("Ａ") == 2
    assert _line_display_cols("！") == 2
    assert _line_display_cols("Hi 世界！") == 9

    # Tab expands to 4
    assert _line_display_cols("\t") == 4
    assert _line_display_cols("a\t") == 4
    assert _line_display_cols("abcd\t") == 8

    # Trailing \r does not add a column
    assert _line_display_cols("hello\r") == 5


def test_insert_image_in_flow_propagates_disposed_document(monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.framework.errors import DocumentDisposedError
    from plugin.notebook import writer_importer
    from plugin.notebook.layout import OUTPUT_IMAGE_TITLE

    def _disposed(*_args: Any, **_kwargs: Any) -> Any:
        raise DisposedException("gone")

    monkeypatch.setattr(writer_importer, "insert_image_at_locator", _disposed)
    monkeypatch.setattr(writer_importer, "_display_size_units", lambda *_a, **_k: (1000, 1000))
    with pytest.raises(DocumentDisposedError):
        writer_importer._insert_image_in_flow(MagicMock(), raw=b"\x89PNG", mime="image/png", images_before=0, title=OUTPUT_IMAGE_TITLE, ctx=MagicMock(), field_w=10000)


def test_svg_pixel_size_root_tag_units_and_invalid_numbers():
    from plugin.notebook.writer_importer import _svg_pixel_size

    assert _svg_pixel_size(b'<svg width="." height="10"></svg>') is None
    assert _svg_pixel_size(b'<svg viewBox="0 0 . 10"></svg>') is None
    assert _svg_pixel_size(b'<svg viewBox="x"><rect stroke-width="3"/><g width="9" height="9"/></svg>') is None
    assert _svg_pixel_size(b'<svg data-width="7" height="10"></svg>') is None
    assert _svg_pixel_size(b'<svg width="100%" height="50%"></svg>') is None
    assert _svg_pixel_size(b'<svg width="10em" height="20pt"></svg>') is None
    assert _svg_pixel_size(b'<svg width="100%" height="50%" viewBox="0 0 40 20"></svg>') == (40, 20)
    assert _svg_pixel_size(b'<svg width="80px" height="20PX"></svg>') == (80, 20)
    assert _svg_pixel_size(b'<svg width=".5" height="10"></svg>') is None
    assert _svg_pixel_size(b'<svg width="12.5px" height="10.2"></svg>') == (12, 10)
    assert _svg_pixel_size(b'<svg aria-label="a > b" width="80" height="20"></svg>') == (80, 20)
    assert _svg_pixel_size(b"<svg title='x>y' viewBox='0 0 40 20'></svg>") == (40, 20)


def test_jpeg_pixel_size_fill_bytes_nolength_and_all_sof():
    from plugin.notebook.writer_importer import _jpeg_pixel_size

    sof_tail = b"\x00\x0b\x08\x00\x0a\x00\x14\x03\x01\x22\x00"
    # 0xFF fill bytes before SOF0.
    assert _jpeg_pixel_size(b"\xff\xd8\xff\xff\xff\xc0" + sof_tail) == (20, 10)

    # No-length markers (0x01 and 0xD0..0xD7) before SOF0.
    for marker in (0x01, *range(0xD0, 0xD8)):
        raw = b"\xff\xd8\xff" + bytes([marker]) + b"\xff\xc0" + sof_tail
        assert _jpeg_pixel_size(raw) == (20, 10), f"failed for marker 0x{marker:02x}"

    # Every SOF marker 0xC0..0xCF except 0xC4 (DHT), 0xC8 (JPG), 0xCC (DAC).
    sof_markers = [m for m in range(0xC0, 0xD0) if m not in (0xC4, 0xC8, 0xCC)]
    for marker in sof_markers:
        raw = b"\xff\xd8\xff" + bytes([marker]) + sof_tail
        assert _jpeg_pixel_size(raw) == (20, 10), f"failed for SOF 0x{marker:02x}"

    # 0xC4, 0xC8, 0xCC are skipped as length-prefixed segments, not read as SOF.
    for non_sof in (0xC4, 0xC8, 0xCC):
        seg = b"\xff" + bytes([non_sof]) + b"\x00\x08\x08\x00\x63\x00\x63\x00"
        raw = b"\xff\xd8" + seg + b"\xff\xc0" + sof_tail
        assert _jpeg_pixel_size(raw) == (20, 10), f"failed skipping 0x{non_sof:02x}"


def test_resolve_markdown_image_prefers_notebook_dir_and_case_insensitive_schemes(tmp_path, monkeypatch):
    from plugin.notebook import writer_importer
    from plugin.notebook.writer_importer import _RemoteImageBudget, _resolve_markdown_image

    cwd_dir = tmp_path / "cwd"
    nb_dir = tmp_path / "nb"
    cwd_dir.mkdir()
    nb_dir.mkdir()
    cwd_bytes = _TINY_PNG + b"CWD"
    nb_bytes = _TINY_PNG + b"NB"
    (cwd_dir / "p.png").write_bytes(cwd_bytes)
    (nb_dir / "p.png").write_bytes(nb_bytes)
    abs_img = tmp_path / "abs.png"
    abs_img.write_bytes(_TINY_PNG)

    monkeypatch.chdir(cwd_dir)
    budget = _RemoteImageBudget()

    resolved_nb = _resolve_markdown_image("p.png", str(nb_dir), budget=budget)
    assert resolved_nb is not None
    assert resolved_nb[0] == nb_bytes

    resolved_cwd = _resolve_markdown_image("p.png", None, budget=budget)
    assert resolved_cwd is not None
    assert resolved_cwd[0] == cwd_bytes

    resolved_abs = _resolve_markdown_image(str(abs_img), str(nb_dir), budget=budget)
    assert resolved_abs is not None
    assert resolved_abs[0] == _TINY_PNG

    fake_uno = MagicMock()
    fake_uno.fileUrlToSystemPath.return_value = str(abs_img)
    monkeypatch.setattr(writer_importer, "uno", fake_uno)
    resolved_file = _resolve_markdown_image(f"FILE://{abs_img}", str(nb_dir), budget=budget)
    assert resolved_file is not None
    assert resolved_file[0] == _TINY_PNG

    fetched: list[str] = []

    def _fake_fetch(url: str, *, timeout: float) -> bytes:
        fetched.append(url)
        return _TINY_PNG

    monkeypatch.setattr(writer_importer, "_fetch_remote_image", _fake_fetch)
    resolved_http = _resolve_markdown_image("HTTP://host/p.png", str(nb_dir), budget=budget)
    assert resolved_http == (_TINY_PNG, "HTTP://host/p.png")
    resolved_https = _resolve_markdown_image("HTTPS://host/p.png?x=1", str(nb_dir), budget=budget)
    assert resolved_https == (_TINY_PNG, "HTTPS://host/p.png")
    assert fetched == ["HTTP://host/p.png", "HTTPS://host/p.png?x=1"]


def test_import_cells_omits_registry_entry_when_control_insert_fails(monkeypatch):
    from types import SimpleNamespace
    from plugin.notebook import writer_importer

    cells = [
        SimpleNamespace(cell_type="code", source="a = 1", outputs=[], execution_count=1),
        SimpleNamespace(cell_type="code", source="b = 2", outputs=[], execution_count=2),
        SimpleNamespace(cell_type="code", source="c = 3", outputs=[], execution_count=3),
    ]
    nb = SimpleNamespace(cells=cells)
    doc, _body_text, _body_cursor = _writer_doc_mock()
    stats = {"cells": 0, "markdown": 0, "code": 0, "shapes": 0, "images": 0}
    state = NotebookDocState(source_path="/tmp/test.ipynb")

    run_calls = 0

    def fake_run_button(*_args, **_kwargs):
        nonlocal run_calls
        run_calls += 1
        if run_calls == 1:
            raise RuntimeError("run button failed on cell 0")

    code_calls = 0

    def fake_code_input(*_args, **_kwargs):
        nonlocal code_calls
        code_calls += 1
        if code_calls == 1:
            raise RuntimeError("code field failed on cell 1")

    monkeypatch.setattr(writer_importer, "insert_run_button_in_flow", fake_run_button)
    monkeypatch.setattr(writer_importer, "insert_code_input_in_flow", fake_code_input)
    monkeypatch.setattr(writer_importer, "insert_output_start_bookmark", lambda *_a, **_k: True)

    writer_importer._import_cells(
        doc,
        nb,
        stats,
        registry_state=state,
        budget=writer_importer._RemoteImageBudget(),
    )

    assert [c.index for c in state.code_cells] == [2]
    assert [c.code_field_name for c in state.code_cells] == ["nb_cell_2_code"]
    assert stats["cells"] == 3


def test_insert_html_at_body_end_propagates_disposed_document(monkeypatch):
    from plugin.framework.errors import DocumentDisposedError
    from plugin.notebook import writer_importer

    doc, _body_text, _body_cursor = _writer_doc_mock()

    def _disposed(*_args: Any, **_kwargs: Any) -> Any:
        raise DisposedException("gone")

    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", _disposed)
    with pytest.raises(DocumentDisposedError):
        writer_importer._insert_html_at_body_end(doc, "<p>hi</p>", lead_break=False)


def test_markdown_html_fallback_reuses_lead_break_for_lists_and_blockquotes(monkeypatch):
    from plugin.notebook.writer_importer import _RemoteImageBudget, _append_markdown_cell

    doc, body_text, _body_cursor = _writer_doc_mock()
    # Non-empty document so _cursor_for_append inserts PARAGRAPH_BREAK whenever lead_break=True.
    body_text.compareRegionStarts.return_value = 1

    def _fail_html(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("simulated HTML failure")

    monkeypatch.setattr("plugin.writer.html_import.insert_html_fragment_at_cursor", _fail_html)

    events: list[str] = []
    body_text.insertControlCharacter.side_effect = lambda *_a, **_k: events.append("BREAK")
    body_text.insertString.side_effect = lambda _cur, text, *_a: events.append(f"TEXT:{text}")

    _append_markdown_cell(doc, "- alpha\n- beta", lead_break=True, budget=_RemoteImageBudget())
    assert events == ["BREAK", "TEXT:• alpha", "BREAK", "TEXT:• beta"]

    events.clear()
    _append_markdown_cell(doc, "> first\n>\n> second", lead_break=True, budget=_RemoteImageBudget())
    assert events == ["BREAK", "TEXT:first", "BREAK", "TEXT:second"]


def test_collapse_cr_preserves_crlf_and_trailing_cr():
    from plugin.notebook.writer_importer import collapse_cr

    assert collapse_cr("hello\r\nworld\r\n") == "hello\nworld\n"
    assert collapse_cr("a\r\nb\r\nc") == "a\nb\nc"
    assert collapse_cr("progress 50%\rprogress 100%\n") == "progress 100%\n"
    assert collapse_cr("done\r") == "done"
    assert collapse_cr("old\rnew\r\nnext") == "new\nnext"
    assert collapse_cr("\r") == ""


def test_list_block_to_html_keeps_items_after_uneven_outdent():
    from plugin.notebook.writer_importer import _list_block_to_html

    blocks = _iter_markdown_blocks("- A\n    - B\n  - C\n- D\n")
    assert len(blocks) == 1
    html = _list_block_to_html(blocks[0][1])
    assert html == "<ul><li>A<ul><li>B</li></ul><ul><li>C</li></ul></li><li>D</li></ul>"

    top_outdent = _iter_markdown_blocks("  - A\n- B\n")
    assert _list_block_to_html(top_outdent[0][1]) == "<ul><li>A</li></ul><ul><li>B</li></ul>"


def test_looks_like_html_and_tag_conversion_skip_code_and_comparisons():
    from plugin.notebook.writer_importer import _html_img_and_a_to_markdown

    assert _looks_like_html("## Filtering\n\nSelect rows where `x < y` and use **bold**.") is False
    assert _looks_like_html("## Filtering\n\nSelect rows where x < y and use **bold**.") is False
    assert _looks_like_html("if x<y and a>b: print(x)") is False
    assert _looks_like_html("## HTML demo\n\n```html\n<div class='x'>hi</div>\n```") is False
    assert _looks_like_html("Inline `<b>bold</b>` example") is False
    assert _looks_like_html("Inline `<br>` example") is False
    assert _looks_like_html("Line 1<br/>Line 2") is True
    assert _looks_like_html("<div>\n```python\nx = 1\n```\n</div>") is True
    assert _looks_like_html("`<div>`\n\n</div>") is False

    fenced_img = (
        "## Image code\n\n"
        "```html\n"
        '<img src="a.png" alt="demo">\n'
        '<a href="https://example.com">link</a>\n'
        "```\n\n"
        'Inline `<img src="b.png" alt="inline">` and real <img src="c.png" alt="real">.'
    )
    converted = _html_img_and_a_to_markdown(fenced_img)
    assert '<img src="a.png" alt="demo">' in converted
    assert '<a href="https://example.com">link</a>' in converted
    assert '`<img src="b.png" alt="inline">`' in converted
    assert "![real](c.png)" in converted


def test_inline_markdown_preserves_emphasis_chars_in_link_urls():
    assert (
        _inline_markdown_to_html("[foo](https://example.com/a/_b_/c)")
        == '<a href="https://example.com/a/_b_/c">foo</a>'
    )
    assert (
        _inline_markdown_to_html("[foo](https://example.com/a/__b__/c)")
        == '<a href="https://example.com/a/__b__/c">foo</a>'
    )
    assert (
        _inline_markdown_to_html("[foo](https://example.com/a*b*c)")
        == '<a href="https://example.com/a*b*c">foo</a>'
    )
    assert (
        _inline_markdown_to_html("[a](https://example.com/_x) and [b](https://example.com/y_)")
        == '<a href="https://example.com/_x">a</a> and <a href="https://example.com/y_">b</a>'
    )
    assert (
        _inline_markdown_to_html("[**bold** _em_](https://example.com/a_b/_c_)")
        == '<a href="https://example.com/a_b/_c_"><strong>bold</strong> <em>em</em></a>'
    )


def test_embed_markdown_image_clears_inherited_direct_numbering(monkeypatch):
    from plugin.notebook import writer_importer

    doc, body_text, body_cursor = _writer_doc_mock()
    body_text.compareRegionStarts.return_value = 1
    state = {"numbering": ""}

    def fake_insert_control(*_args: Any, **_kwargs: Any) -> None:
        # Simulate Writer inheriting direct list numbering on PARAGRAPH_BREAK.
        state["numbering"] = "14338478871"

    para = MagicMock()
    para.getPropertyState.side_effect = lambda name: SimpleNamespace(
        value="DIRECT_VALUE" if name == "NumberingStyleName" and state["numbering"] else "DEFAULT_VALUE"
    )
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = para
    body_cursor.createEnumeration.return_value = enum

    def fake_set_prop(name: str, value: Any) -> None:
        if name == "NumberingRules" and value is None:
            state["numbering"] = ""

    body_cursor.setPropertyValue.side_effect = fake_set_prop
    body_text.insertControlCharacter.side_effect = fake_insert_control

    seen_numbering: list[str] = []

    def fake_insert_image(*_args: Any, **_kwargs: Any) -> bool:
        seen_numbering.append(state["numbering"])
        return True

    monkeypatch.setattr(writer_importer, "_resolve_markdown_image", lambda *_a, **_k: (_TINY_PNG, "plot.png"))
    monkeypatch.setattr(writer_importer, "_insert_image_in_flow", fake_insert_image)

    ok = writer_importer._embed_markdown_image(
        doc,
        "plot.png",
        None,
        budget=writer_importer._RemoteImageBudget(),
    )
    assert ok is True
    assert seen_numbering == [""]
