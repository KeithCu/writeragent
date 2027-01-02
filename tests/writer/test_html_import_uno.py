# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for HTML import ruby write (apply_content)."""

import base64
import http.server
import os
import re
import shutil
import tempfile
import zipfile
from functools import partial
from pathlib import Path
from typing import Any, Sequence

import uno  # noqa: F401

from plugin.doc.text_helpers import (
    clear_direct_numbering,
    iter_elements,
    keep_style_alive,
    normalize_linebreaks,
    set_para_props,
)
from plugin.testing_runner import native_test
from plugin.framework.uno_context import create_property_value, enum_has_more
from plugin.framework.worker_pool import run_in_background
from plugin.writer import html_insert, hyperlink_fixup
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.page import PageGetHeaderFooterText, PageSetHeaderFooterText
from plugin.tests.testing_utils import (
    TestingFactory,
    linked_logo_for_test,
    logo_32_path,
    native_writer_tool_context,
    with_native_doc,
    without_edit_review,
    writer_services_tool_context,
)
from tests.writer.chapter_numbering_fixtures import enable_chapter_numbering
from tests.writer.corpus_fixture import write_word_legal_headings
from tests.writer.doc_builders import (
    accept_all_changes,
    add_range_bookmark,
    body_paragraphs,
    body_shape,
    body_structure,
    body_texts,
    clear_bookmarks,
    insert_named_table,
    list_redline_types,
    numbering_style_name,
    reject_all_changes,
    reset_body,
    review_mode,
    seed_direct_margins,
    seed_styled_body,
    seed_three_paras,
)
from tests.writer.roundtrip import assert_roundtrip, roundtrip
from com.sun.star.awt import Size
from com.sun.star.awt.FontSlant import ITALIC, NONE as SLANT_NONE
from com.sun.star.awt.FontWeight import BOLD
from com.sun.star.style.CaseMap import SMALLCAPS, UPPERCASE
from com.sun.star.lang import Locale
from com.sun.star.style.BreakType import NONE as BREAK_NONE, PAGE_AFTER, PAGE_BEFORE, PAGE_BOTH
from com.sun.star.style.ParagraphAdjust import (
    BLOCK as PARA_ADJUST_BLOCK,
    CENTER as PARA_ADJUST_CENTER,
    RIGHT as PARA_ADJUST_RIGHT,
)
from com.sun.star.style.TabAlign import LEFT as TAB_ALIGN_LEFT, RIGHT as TAB_ALIGN_RIGHT
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AT_PARAGRAPH


def _ruby_portions(doc: Any) -> list[tuple[str, str, str | None]]:
    """Return ``(kind, text, RubyText)`` for the first body paragraph."""
    para = doc.getText().createEnumeration().nextElement()
    out = []
    enum = para.createEnumeration()
    while enum_has_more(enum):
        portion = enum.nextElement()
        kind = str(portion.getPropertyValue("TextPortionType") or "")
        text = portion.getString() or ""
        reading = None
        try:
            reading = portion.getPropertyValue("RubyText")
        except Exception:
            reading = None
        out.append((kind, text, reading))
    return out


@native_test
@with_native_doc("writer")
@roundtrip
def test_apply_ruby_html_creates_portions_and_round_trips_uno(ctx: Any, doc: Any) -> None:
    """StarWriter concatenates <rt>; apply must paint RubyText and get must emit <rt>."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    html = "<p>前<ruby>漢字<rt>かんじ</rt></ruby>後</p>"
    res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=html)
    assert res.get("status") == "ok", res
    assert normalize_linebreaks(doc.getText().getString()).split("\n")[0] == "前漢字後"
    assert "かんじ" not in doc.getText().getString()

    kinds = _ruby_portions(doc)
    assert any(kind == "Ruby" and reading == "かんじ" for kind, _text, reading in kinds), kinds
    assert any(kind == "Text" and text == "漢字" for kind, text, _reading in kinds), kinds

    got = GetDocumentContent().execute(tool_ctx, scope="full")
    assert got.get("status") == "ok", got
    content = got.get("content") or ""
    assert "漢字かんじ" not in content, content
    assert "<ruby>" in content and "<rt>かんじ</rt>" in content, content
    assert "前" in content and "後" in content, content


@native_test
@with_native_doc("writer")
@roundtrip
def test_preserve_format_replace_keeps_existing_ruby_uno(ctx: Any, doc: Any) -> None:
    """Plain-text (format-preserving) replace of the base must not drop Ruby marks."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "漢字です", False)
    cur.gotoStart(False)
    cur.goRight(2, True)
    cur.setPropertyValue("RubyText", "かんじ")
    cur.setPropertyValue("RubyIsAbove", True)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="漢字", content="漢字",
    )
    assert res.get("status") == "ok", res
    kinds = _ruby_portions(doc)
    assert any(kind == "Ruby" and reading == "かんじ" for kind, _text, reading in kinds), kinds
    got = GetDocumentContent().execute(tool_ctx, scope="full")
    assert "<rt>かんじ</rt>" in (got.get("content") or ""), got


@native_test
@with_native_doc("writer")
def test_apply_ruby_with_math_creates_ruby_on_both_bases_uno(ctx: Any, doc: Any) -> None:
    """A paragraph with a ruby, an inline formula, and a second ruby gets RubyText on both bases."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    html = "<p><ruby>東<rt>ひがし</rt></ruby> \\(x^2\\) <ruby>西<rt>にし</rt></ruby></p>"
    res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=html)
    assert res.get("status") == "ok", res

    kinds = _ruby_portions(doc)
    assert any(kind == "Ruby" and reading == "ひがし" for kind, _text, reading in kinds), kinds
    assert any(kind == "Ruby" and reading == "にし" for kind, _text, reading in kinds), kinds
    assert any(kind == "Text" and text == "東" for kind, text, _reading in kinds), kinds
    assert any(kind == "Text" and text == "西" for kind, text, _reading in kinds), kinds


@native_test
@with_native_doc("writer")
def test_html_to_search_text_oracle_uno(ctx: Any, doc: Any) -> None:
    """Compare scratch getString() with html_to_search_text after ruby strip."""
    from plugin.framework.html_stripper import html_to_search_text
    from plugin.writer.html_import import insert_html_fragment_at_cursor
    from plugin.writer.html_ruby import strip_ruby

    fixtures = [
        "<p>First paragraph</p><p>Second paragraph</p>",
        "<p>Line 1<br>Line 2</p>",
        "<h1>Heading</h1><p>Body paragraph with <b>bold</b> text.</p>",
        "<p><ruby>漢字<rt>かんじ</rt></ruby> text</p>",
        "<p>a</p><script>if (a < b) {}</script><p>hello</p>",
        "<p>a</p><style>" + "p{color:red}" * 30 + "</style><p>hello</p>",
        '<p>a</p><head><meta content="<body>"></head><p>visible</p>',
        '<p>a</p><head><script>x="</head>"</script></head><p>visible</p>',
        '<p>a</p><style>x<body title="a>b"><p>visible</p>',
    ]
    text = doc.getText()
    for html in fixtures:
        text.setString("")
        cur = text.createTextCursor()
        base_html = strip_ruby(html)
        insert_html_fragment_at_cursor(cur, base_html)
        scratch_text = text.getString().strip().replace("\r\n", "\n")
        search_text = html_to_search_text(base_html).strip()
        assert scratch_text == search_text


@native_test
@with_native_doc("writer")
def test_styled_insert_at_end_cursor_walk_uno(ctx: Any, doc: Any) -> None:
    """Twenty leading paragraphs, a one-paragraph data-lo-style insert at the end."""
    from plugin.writer.html_import import insert_mixed_or_plain_html

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for i in range(20):
        text.insertString(cur, f"Paragraph {i}", False)
        text.insertControlCharacter(cur, 0, False)

    insert_cur = text.createTextCursor()
    insert_cur.gotoEnd(False)
    insert_mixed_or_plain_html(
        doc, ctx, insert_cur,
        '<h1 data-lo-style="Heading1">New Heading</h1>',
        apply_styles=True,
    )

    enum = text.createEnumeration()
    paras = []
    while enum_has_more(enum):
        el = enum.nextElement()
        if hasattr(el, "supportsService") and el.supportsService("com.sun.star.text.Paragraph"):
            paras.append(el)

    assert len(paras) >= 21
    # Check that leading paragraphs did not receive Heading 1
    assert paras[0].getPropertyValue("ParaStyleName") != "Heading 1"
    # Check that the inserted heading paragraph did receive Heading 1
    assert paras[20].getPropertyValue("ParaStyleName") == "Heading 1"


def _find_field_by_service(doc: Any, service: str) -> Any | None:
    enum = doc.getTextFields().createEnumeration()
    while enum_has_more(enum):
        tf = enum.nextElement()
        if hasattr(tf, "supportsService") and tf.supportsService(service):
            return tf
    return None


@native_test
@with_native_doc("writer")
def test_restore_fields_on_writer_inserts_uno(ctx: Any, doc: Any) -> None:
    """replace_full_document, beginning/end insert, and search replace restore live fields."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    field_html = '<p>Page <span title="page-number" data-subtype="NEXT" data-offset="1"/></p>'

    # 1. replace_full_document
    res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=field_html)
    assert res.get("status") == "ok", res
    tf = _find_field_by_service(doc, "com.sun.star.text.textfield.PageNumber")
    assert tf is not None
    assert getattr(tf.getPropertyValue("SubType"), "value", str(tf.getPropertyValue("SubType"))) == "NEXT"
    assert tf.getPropertyValue("Offset") == 1

    # 2. insert at beginning
    doc.getText().setString("body")
    res = ApplyDocumentContent().execute(tool_ctx, target="beginning", content=field_html)
    assert res.get("status") == "ok", res
    tf = _find_field_by_service(doc, "com.sun.star.text.textfield.PageNumber")
    assert tf is not None
    assert getattr(tf.getPropertyValue("SubType"), "value", str(tf.getPropertyValue("SubType"))) == "NEXT"
    assert tf.getPropertyValue("Offset") == 1

    # 3. insert at end
    doc.getText().setString("body")
    res = ApplyDocumentContent().execute(tool_ctx, target="end", content=field_html)
    assert res.get("status") == "ok", res
    tf = _find_field_by_service(doc, "com.sun.star.text.textfield.PageNumber")
    assert tf is not None
    assert getattr(tf.getPropertyValue("SubType"), "value", str(tf.getPropertyValue("SubType"))) == "NEXT"
    assert tf.getPropertyValue("Offset") == 1

    # 4. search replace with block field html
    doc.getText().setString("target to replace")
    res = ApplyDocumentContent().execute(tool_ctx, target="search", old_content="target to replace", content=field_html)
    assert res.get("status") == "ok", res
    tf = _find_field_by_service(doc, "com.sun.star.text.textfield.PageNumber")
    assert tf is not None
    assert getattr(tf.getPropertyValue("SubType"), "value", str(tf.getPropertyValue("SubType"))) == "NEXT"
    assert tf.getPropertyValue("Offset") == 1

    # 5. inline search replace with <span title="date"/>
    doc.getText().setString("today is DATE here")
    res = ApplyDocumentContent().execute(tool_ctx, target="search", old_content="DATE", content='<span title="date"/>')
    assert res.get("status") == "ok", res
    date_tf = _find_field_by_service(doc, "com.sun.star.text.textfield.DateTime")
    assert date_tf is not None
    assert date_tf.getPropertyValue("IsDate") is True


@native_test
@with_native_doc("writer")
@roundtrip
def test_escape_prose_angle_brackets_survives_starwriter_filter_uno(ctx: Any, doc: Any) -> None:
    """Prose angle brackets survive without dropping text, while real HTML tags format."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content="<p>List<String> tail</p>")
    assert res.get("status") == "ok", res
    plain = doc.getText().getString().strip()
    assert plain == "List<String> tail"

    res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content="<p><b>bold</b></p>")
    assert res.get("status") == "ok", res
    para = doc.getText().createEnumeration().nextElement()
    portion = para.createEnumeration().nextElement()
    assert portion.getString() == "bold"
    assert portion.getPropertyValue("CharWeight") > 100


def _project_body_paragraphs(doc: Any) -> list[tuple[str, str, list[tuple[str, str]]]]:
    from plugin.writer.html_ruby import _iter_ruby_spans_in_paragraph

    enum = doc.getText().createEnumeration()
    paras = []
    while enum_has_more(enum):
        para = enum.nextElement()
        style = str(para.getPropertyValue("ParaStyleName") or "")
        text = str(para.getString() or "")
        rubies = [(s.base, s.reading) for s in _iter_ruby_spans_in_paragraph(para)]
        paras.append((style, text, rubies))
    if paras and not paras[-1][1]:
        paras.pop()
    return paras


def _norm_live_text(s: str) -> str:
    """Normalize LO live field/list quirks for round-trip compares.

    Replaces nbsp with space, collapses whitespace runs, strips edges and list bullets.
    """
    s = s.replace(" ", " ")
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip("• \t")


def _apply_and_read(ctx: Any, doc: Any, html: str) -> tuple[Any, str, str]:
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.getText().setString("")
    res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=html)
    assert res.get("status") == "ok", res
    plain = doc.getText().getString()
    assert "[[WA-FIELD:" not in plain
    assert not re.search(r"wa[0-9a-fA-F]+img\d+", plain)
    read = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read.get("status") == "ok", read
    read_html = read.get("content") or ""
    assert "[[WA-FIELD:" not in read_html
    return tool_ctx, plain, read_html


@native_test
@with_native_doc("writer")
def test_html_import_live_roundtrip_nested_blocks_uno(ctx: Any, doc: Any) -> None:
    """Live round-trip for nested blocks sharing one style slot and idempotence."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    nested_html = (
        '<h1 data-lo-style="Heading1">T</h1>'
        '<blockquote><p data-lo-style="Quotations">q</p></blockquote>'
        '<ul><li><p data-lo-style="Standard">a</p></li><li><p data-lo-style="Standard">b</p></li></ul>'
        '<h2 data-lo-style="Heading2">D</h2>'
    )
    tool_ctx, _plain1, read_html1 = _apply_and_read(ctx, doc, nested_html)
    assert "data-lo-style=" in read_html1
    proj1 = _project_body_paragraphs(doc)
    assert [(p[0], p[1]) for p in proj1] == [
        ("Heading 1", "T"),
        ("Quotations", "q"),
        ("Standard", "a"),
        ("Standard", "b"),
        ("Heading 2", "D"),
    ], proj1
    # Idempotence on nested-style fixture. Live LO XHTML re-import of <ul><li>
    # often lands as Text body with a bullet/nbsp prefix instead of Standard.
    res_re = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=read_html1)
    assert res_re.get("status") == "ok", res_re
    read1_re = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read1_re.get("status") == "ok", read1_re
    proj1_re = _project_body_paragraphs(doc)
    assert len(proj1_re) == len(proj1), f"proj1_re={proj1_re} != proj1={proj1}"
    assert [p[2] for p in proj1_re] == [p[2] for p in proj1], (
        f"proj1_re={proj1_re} != proj1={proj1}"
    )
    for ((s0, t0, _r0), (s1, t1, _r1)) in zip(proj1, proj1_re, strict=True):
        text0 = _norm_live_text(t0)
        text1 = _norm_live_text(t1)
        assert text0 == text1, f"proj1_re={proj1_re} != proj1={proj1}"
        if text0 in ("a", "b") and s0 == "Standard":
            assert s1 in ("Standard", "Text body"), f"list style {s1!r} for {text1!r}"
        else:
            assert s0 == s1, f"proj1_re={proj1_re} != proj1={proj1}"


@native_test
@with_native_doc("writer")
def test_html_import_live_roundtrip_unclosed_and_div_uno(ctx: Any, doc: Any) -> None:
    """Live round-trip for unclosed <p> tags and styled <div> wrappers."""
    _tc2, _p2, read_html2 = _apply_and_read(ctx, doc, '<p data-lo-style="Heading1">One<p data-lo-style="Caption">Two')
    assert "data-lo-style=" in read_html2
    proj2 = _project_body_paragraphs(doc)
    assert [p[0] for p in proj2] == ["Heading 1", "Caption"], proj2
    assert [_norm_live_text(p[1]) for p in proj2] == ["One", "Two"], proj2

    _tc3, _p3, read_html3 = _apply_and_read(ctx, doc, '<div data-lo-style="Caption">cap</div><p data-lo-style="Heading1">h</p>')
    assert "data-lo-style=" in read_html3
    proj3 = _project_body_paragraphs(doc)
    assert [(p[0], p[1]) for p in proj3] == [("Caption", "cap"), ("Heading 1", "h")], proj3


@native_test
@with_native_doc("writer")
@roundtrip
def test_html_import_live_roundtrip_ruby_and_prose_angles_uno(ctx: Any, doc: Any) -> None:
    """Live round-trip for repeated-base ruby and prose angle brackets."""
    from plugin.writer.get_document_content import GetDocumentContent
    from plugin.writer.html_ruby import _iter_ruby_spans_in_paragraph

    tool_ctx, plain4, _rh4 = _apply_and_read(ctx, doc, "<p>漢字\\n<ruby>漢字<rt>かんじ</rt></ruby></p>")
    # The decorator only sees the prose fixture loaded below, so the ruby fixture is
    # round-tripped here and the span checks then read the written-back paragraph.
    assert_roundtrip(ctx, doc)
    para4 = doc.getText().createEnumeration().nextElement()
    spans4 = list(_iter_ruby_spans_in_paragraph(para4))
    assert len(spans4) == 1, spans4
    assert spans4[0].base == "漢字" and spans4[0].reading == "かんじ"
    assert spans4[0].start > 0, f"ruby attached at start: {spans4}"
    range_res = GetDocumentContent().execute(tool_ctx, scope="range", start=0, end=len(plain4))
    assert range_res.get("status") == "ok", range_res
    assert "<rt>かんじ</rt>" in (range_res.get("content") or "")

    _apply_and_read(ctx, doc, "<p>List<String> and 2 < 3</p>")
    proj5 = _project_body_paragraphs(doc)
    assert proj5[0][1] == "List<String> and 2 < 3", proj5


@native_test
@with_native_doc("writer")
def test_html_import_live_roundtrip_fields_and_image_uno(ctx: Any, doc: Any) -> None:
    """Live round-trip for field spans (with idempotence) and linked image."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent
    from plugin.writer.images.image_tools import insert_image

    tool_ctx, _p6, read_html6 = _apply_and_read(
        ctx, doc, '<p>Page <span title="page-number"/> / <span title="date"/></p>'
    )
    tf_page = _find_field_by_service(doc, "com.sun.star.text.textfield.PageNumber")
    assert tf_page is not None
    tf_date = _find_field_by_service(doc, "com.sun.star.text.textfield.DateTime")
    assert tf_date is not None
    assert tf_date.getPropertyValue("IsDate") is True
    proj6 = _project_body_paragraphs(doc)
    res_re6 = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=read_html6)
    assert res_re6.get("status") == "ok", res_re6
    read6_re = GetDocumentContent().execute(tool_ctx, scope="full")
    assert read6_re.get("status") == "ok", read6_re
    proj6_re = _project_body_paragraphs(doc)
    assert len(proj6_re) == len(proj6), f"proj6_re={proj6_re} != proj6={proj6}"
    assert [p[0] for p in proj6_re] == [p[0] for p in proj6], (
        f"proj6_re={proj6_re} != proj6={proj6}"
    )
    assert [p[2] for p in proj6_re] == [p[2] for p in proj6], (
        f"proj6_re={proj6_re} != proj6={proj6}"
    )
    assert [_norm_live_text(p[1]) for p in proj6_re] == [_norm_live_text(p[1]) for p in proj6], (
        f"proj6_re={proj6_re} != proj6={proj6}"
    )

    linked_logo, cleanup_dir = linked_logo_for_test()
    try:
        doc.getText().setString("")
        insert_image(ctx, doc, linked_logo, 32, 32, add_to_gallery=False, add_frame=False)
        count_before = len(doc.getGraphicObjects().getElementNames())
        got_img = GetDocumentContent().execute(tool_ctx, scope="full", include_images=False)
        assert got_img.get("status") == "ok", got_img
        img_html = got_img.get("content") or ""
        # logo_32.png is linked (_should_link_image_path); default reads blank linked picture src so
        # the wrapper id carries the picture through write-back, while include_images=True keeps the URL.
        assert (
            "<img" in img_html.lower()
            and 'id="Image' in img_html
            and 'src=""' in img_html
            and "data:image" not in img_html
        ), img_html[:500]
        got_img_with_url = GetDocumentContent().execute(tool_ctx, scope="full", include_images=True)
        assert got_img_with_url.get("status") == "ok", got_img_with_url
        assert "logo_32.png" in (got_img_with_url.get("content") or ""), got_img_with_url
        res_img = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=img_html)
        assert res_img.get("status") == "ok", res_img
        count_after = len(doc.getGraphicObjects().getElementNames())
        assert count_after == count_before
    finally:
        if cleanup_dir:
            shutil.rmtree(cleanup_dir, ignore_errors=True)


def _assert_hanging_paragraph(para: Any) -> None:
    """The third paragraph of the round-trip test: space above, hanging indent, 1.5 lines.

    Writer stores these lengths in twips, so 0.5cm (500 in 1/100 mm) can read back as 499.
    """
    assert para.getString() == "Hanging"
    assert abs(para.getPropertyValue("ParaTopMargin") - 500) <= 1
    assert abs(para.getPropertyValue("ParaFirstLineIndent") + 500) <= 1
    spacing = para.getPropertyValue("ParaLineSpacing")
    assert (spacing.Mode, spacing.Height) == (0, 150), (spacing.Mode, spacing.Height)


@native_test
@with_native_doc("writer")
@roundtrip
def test_apply_data_lo_para_direct_formatting_and_round_trip_uno(ctx: Any, doc: Any) -> None:
    """Paragraph direct formatting (alignment, margins, background) survives named style application."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    html = (
        '<h1 data-lo-style="Heading1" data-lo-para="text-align:center; margin-left:2cm; background-color:#ffe4c4">Heading</h1>'
        '<blockquote><p data-lo-para="margin-left:1cm">Quoted text</p></blockquote>'
        '<p data-lo-para="margin-top:0.5cm; text-indent:-0.5cm; line-height:150%">Hanging</p>'
    )
    res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=html)
    assert res.get("status") == "ok", res
    assert "warnings" not in res, res

    enum = doc.getText().createEnumeration()
    p1 = enum.nextElement()
    p2 = enum.nextElement()
    p3 = enum.nextElement()

    solid_fill = uno.Enum("com.sun.star.drawing.FillStyle", "SOLID")
    assert p1.getPropertyValue("ParaAdjust") == 3
    assert p1.getPropertyValue("ParaLeftMargin") == 2000
    assert p1.getPropertyValue("FillStyle") == solid_fill
    assert p1.getPropertyValue("FillColor") == 0xFFE4C4
    got_p1_color = int(p1.getPropertyValue("ParaBackColor"))
    assert got_p1_color == 0xFFE4C4, (
        f"expected 0xFFE4C4, got {hex(got_p1_color)} (res={res})"
    )
    assert p2.getPropertyValue("ParaLeftMargin") == 1000
    _assert_hanging_paragraph(p3)

    got = GetDocumentContent().execute(tool_ctx, scope="full")
    assert got.get("status") == "ok", got
    content = got.get("content") or ""
    assert "data-lo-para" in content

    res2 = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=content)
    assert res2.get("status") == "ok", res2
    assert "warnings" not in res2, (res2, content)

    enum2 = doc.getText().createEnumeration()
    r1 = enum2.nextElement()
    r2 = enum2.nextElement()
    r3 = enum2.nextElement()

    assert r1.getPropertyValue("ParaAdjust") == 3
    assert r1.getPropertyValue("ParaLeftMargin") == 2000
    assert r1.getPropertyValue("FillStyle") == solid_fill
    assert r1.getPropertyValue("FillColor") == 0xFFE4C4
    got_r1_color = int(r1.getPropertyValue("ParaBackColor"))
    assert got_r1_color == 0xFFE4C4, (
        f"expected 0xFFE4C4, got {hex(got_r1_color)} (res2={res2})"
    )
    assert r2.getPropertyValue("ParaLeftMargin") == 1000
    _assert_hanging_paragraph(r3)


@native_test
@with_native_doc("writer")
@roundtrip
def test_apply_data_lo_para_insert_at_end_with_background_color_uno(ctx: Any, doc: Any) -> None:
    """data-lo-para background-color is applied to the newly inserted paragraph at 'end' of non-empty doc."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc.getText().setString("Initial paragraph")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    html = '<p data-lo-para="background-color:#ffe4c4">Appended paragraph</p>'
    res2 = ApplyDocumentContent().execute(tool_ctx, target="end", content=html)
    assert res2.get("status") == "ok", res2
    assert "warnings" not in res2, res2

    paras = []
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if hasattr(el, "supportsService") and el.supportsService("com.sun.star.text.Paragraph"):
            paras.append(el)

    p_initial = next((p for p in paras if "Initial paragraph" in p.getString()), None)
    assert p_initial is not None, [p.getString() for p in paras]
    assert int(p_initial.getPropertyValue("ParaBackColor")) != 0xFFE4C4

    p_appended = next((p for p in paras if "Appended paragraph" in p.getString()), None)
    assert p_appended is not None, [p.getString() for p in paras]
    solid_fill = uno.Enum("com.sun.star.drawing.FillStyle", "SOLID")
    assert p_appended.getPropertyValue("FillStyle") == solid_fill
    assert p_appended.getPropertyValue("FillColor") == 0xFFE4C4
    assert int(p_appended.getPropertyValue("ParaBackColor")) == 0xFFE4C4


@native_test
@with_native_doc("writer")
@roundtrip
def test_apply_data_lo_para_insert_at_beginning_with_margin_uno(ctx: Any, doc: Any) -> None:
    """data-lo-para on a 'beginning' insert formats only the new first paragraph.

    The beginning target prepares an empty absorb paragraph before the import, so this is
    the path where an off-by-one in the cursor walk would put the margin on the paragraph
    that was already in the document.
    """
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc.getText().setString("Existing paragraph")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    html = '<p data-lo-para="margin-left:1cm">Prepended paragraph</p>'
    res = ApplyDocumentContent().execute(tool_ctx, target="beginning", content=html)
    assert res.get("status") == "ok", res
    assert "warnings" not in res, res

    paras = []
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if el.supportsService("com.sun.star.text.Paragraph"):
            paras.append(el)

    p_new = next((p for p in paras if "Prepended paragraph" in p.getString()), None)
    assert p_new is not None, [p.getString() for p in paras]
    assert p_new.getPropertyValue("ParaLeftMargin") == 1000

    p_old = next((p for p in paras if "Existing paragraph" in p.getString()), None)
    assert p_old is not None, [p.getString() for p in paras]
    assert p_old.getPropertyValue("ParaLeftMargin") == 0


@native_test
@with_native_doc("writer")
@roundtrip
def test_full_document_drops_old_first_paragraph_direct_margins_uno(ctx: Any, doc: Any) -> None:
    """full_document must clear absorb paragraph direct formatting before HTML import."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    para_styles, *_ = seed_direct_margins(doc)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content="<p>a</p><p>b</p>")
    assert res.get("status") == "ok", res

    paras = body_paragraphs(doc.getText())
    non_empty = [p for p in paras if p.getString() != ""]
    empty_paras = [p for p in paras if p.getString() == ""]

    assert [p.getString() for p in non_empty] == ["a", "b"]
    assert empty_paras == [], f"Unexpected trailing empty paragraphs: {empty_paras}"

    for p in paras:
        p_style = para_styles.getByName(p.getPropertyValue("ParaStyleName"))
        assert p.getPropertyValue("ParaTopMargin") == p_style.getPropertyValue("ParaTopMargin")
        assert p.getPropertyValue("ParaLeftMargin") == p_style.getPropertyValue("ParaLeftMargin")

    border_names = ("LeftBorder", "RightBorder", "TopBorder", "BottomBorder")
    for p in non_empty:
        p_style = para_styles.getByName(p.getPropertyValue("ParaStyleName"))
        ls = p.getPropertyValue("ParaLineSpacing")
        style_ls = p_style.getPropertyValue("ParaLineSpacing")
        assert (int(ls.Mode), int(ls.Height)) == (int(style_ls.Mode), int(style_ls.Height))
        assert int(ls.Height) != 150

        for b_name in border_names:
            b = p.getPropertyValue(b_name)
            sb = p_style.getPropertyValue(b_name)
            assert int(b.OuterLineWidth) == int(sb.OuterLineWidth)
            assert int(b.Color) == int(sb.Color)

        assert numbering_style_name(p.getPropertyValue("NumberingStyleName")) != "Numbering 123"
        assert numbering_style_name(p.getPropertyValue("NumberingStyleName")) == numbering_style_name(
            p_style.getPropertyValue("NumberingStyleName")
        )


# 15 placement cases x 3 modes (off, record + accept-all, record + reject-all) = 45 HTML imports;
# exceeded the 60 s uno-probe floor on a loaded machine (whole file runs ~91 s median on Linux CI).
@native_test(nightly=True)
@with_native_doc("writer")
@roundtrip
def test_table_import_no_stray_empty_paragraphs_uno(ctx: Any, doc: Any) -> None:
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    def _seed_three() -> None:
        seed_styled_body(doc, [("Standard", "Intro"), ("Heading 2", "Body"), ("Standard", "Outro")])

    tbl = "<table><tr><td>A</td><td>B</td></tr></table>"
    lead_tbl = f"<p>Lead</p>{tbl}"
    trail_tbl = f"{tbl}<p>Trail</p>"

    cases: list[tuple[str, dict[str, Any], str, list[str]]] = [
        ("end+tbl", {"target": "end"}, tbl, ["Paragraph:Intro", "Paragraph:Body", "Paragraph:Outro", "TextTable", "Paragraph:"]),
        ("end+lead", {"target": "end"}, lead_tbl, ["Paragraph:Intro", "Paragraph:Body", "Paragraph:Outro", "Paragraph:Lead", "TextTable", "Paragraph:"]),
        ("end+trail", {"target": "end"}, trail_tbl, ["Paragraph:Intro", "Paragraph:Body", "Paragraph:Outro", "TextTable", "Paragraph:Trail"]),
        ("beginning+tbl", {"target": "beginning"}, tbl, ["TextTable", "Paragraph:Intro", "Paragraph:Body", "Paragraph:Outro"]),
        ("beginning+lead", {"target": "beginning"}, lead_tbl, ["Paragraph:Lead", "TextTable", "Paragraph:Intro", "Paragraph:Body", "Paragraph:Outro"]),
        ("full+tbl", {"target": "full_document"}, tbl, ["TextTable", "Paragraph:"]),
        ("full+lead", {"target": "full_document"}, lead_tbl, ["Paragraph:Lead", "TextTable", "Paragraph:"]),
        ("full+trail", {"target": "full_document"}, trail_tbl, ["TextTable", "Paragraph:Trail"]),
        ("after+tbl", {"target": "search", "old_content": "Body", "position": "after"}, tbl, ["Paragraph:Intro", "Paragraph:Body", "TextTable", "Paragraph:Outro"]),
        ("after+lead", {"target": "search", "old_content": "Body", "position": "after"}, lead_tbl, ["Paragraph:Intro", "Paragraph:Body", "Paragraph:Lead", "TextTable", "Paragraph:Outro"]),
        ("after+trail", {"target": "search", "old_content": "Body", "position": "after"}, trail_tbl, ["Paragraph:Intro", "Paragraph:Body", "TextTable", "Paragraph:Trail", "Paragraph:Outro"]),
        ("before+tbl", {"target": "search", "old_content": "Body", "position": "before"}, tbl, ["Paragraph:Intro", "TextTable", "Paragraph:Body", "Paragraph:Outro"]),
        ("replace+tbl", {"target": "search", "old_content": "Body"}, tbl, ["Paragraph:Intro", "TextTable", "Paragraph:Outro"]),
        ("replace_first+tbl", {"target": "search", "old_content": "Intro"}, tbl, ["TextTable", "Paragraph:Body", "Paragraph:Outro"]),
        ("anchors+tbl", {"target": "search", "start_anchor": "Bo", "end_anchor": "dy"}, tbl, ["Paragraph:Intro", "TextTable", "Paragraph:Outro"]),
    ]

    try:
        for label, kwargs, html, expected in cases:
            save({flag: "off"})
            _seed_three()
            res = ApplyDocumentContent().execute(tctx, content=[html], **kwargs)
            assert res.get("status") == "ok", (label, "off", res)
            actual_off = body_structure(text)
            assert actual_off == expected, (label, "off", actual_off, expected)

            save({flag: "record"})
            _seed_three()
            res = ApplyDocumentContent().execute(tctx, content=[html], **kwargs)
            assert res.get("status") == "ok", (label, "record-accept", res)
            accept_all_changes(doc, ctx)
            actual_accept = body_structure(text)
            expected_accept = ["TextTable", "Paragraph:Trail", "Paragraph:"] if label == "full+trail" else expected
            assert actual_accept == expected_accept, (label, "record-accept", actual_accept, expected_accept)

            _seed_three()
            res = ApplyDocumentContent().execute(tctx, content=[html], **kwargs)
            assert res.get("status") == "ok", (label, "record-reject", res)
            reject_all_changes(doc, ctx)
            actual_reject = body_structure(text)
            assert actual_reject == ["Paragraph:Intro", "Paragraph:Body", "Paragraph:Outro"], (
                label,
                "record-reject",
                actual_reject,
            )
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


# 10 sequential table/non-table import checks with document re-seeding and bookmark/graphic setup;
# needs headroom above the 30 s CI default on slower runners (whole file ~91 s median on Linux CI).
@native_test(timeout=120)
@with_native_doc("writer")
@roundtrip
def test_table_import_edge_cases_and_non_table_unchanged_uno(ctx: Any, doc: Any) -> None:
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    def _seed(paras: list[str]) -> None:
        doc.setPropertyValue("RecordChanges", False)
        while doc.getTextTables().getCount() > 0:
            doc.getTextTables().getByIndex(0).dispose()
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setString("")
        cur.gotoStart(False)
        cur.setPropertyValue("ParaStyleName", "Standard")
        for idx, p in enumerate(paras):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            if p:
                text.insertString(cur, p, False)

    tbl = "<table><tr><td>A</td></tr></table>"
    nested_tbl = "<table><tr><td><table><tr><td>In</td></tr></table></td></tr></table>"
    two_tbls = "<table><tr><td>1</td></tr></table><table><tr><td>2</td></tr></table>"

    try:
        save({flag: "off"})

        # Non-table content unchanged
        _seed(["Intro", "Outro"])
        res = ApplyDocumentContent().execute(tctx, content=["<p>One</p><p>Two</p>"], target="search", old_content="Intro", position="after")
        assert res.get("status") == "ok", res
        assert body_structure(text) == ["Paragraph:Intro", "Paragraph:One", "Paragraph:Two", "Paragraph:Outro"]

        _seed(["Intro", "Outro"])
        res = ApplyDocumentContent().execute(tctx, content=["<ul><li>i1</li><li>i2</li></ul>"], target="end")
        assert res.get("status") == "ok", res
        assert body_structure(text) == ["Paragraph:Intro", "Paragraph:Outro", "Paragraph:i1", "Paragraph:i2"], body_structure(text)

        # Nested table and adjacent tables
        _seed(["Intro", "Outro"])
        res = ApplyDocumentContent().execute(tctx, content=[nested_tbl], target="search", old_content="Intro", position="after")
        assert res.get("status") == "ok", res
        assert body_structure(text) == ["Paragraph:Intro", "TextTable", "Paragraph:Outro"]

        _seed(["Intro", "Outro"])
        res = ApplyDocumentContent().execute(tctx, content=[two_tbls], target="search", old_content="Intro", position="after")
        assert res.get("status") == "ok", res
        assert body_structure(text) == ["Paragraph:Intro", "TextTable", "Paragraph:", "TextTable", "Paragraph:Outro"]

        # Document already starting with a table: insert at beginning lands before the existing table.
        _seed([""])
        res = ApplyDocumentContent().execute(tctx, content=[f"{tbl}<p>After</p>"], target="full_document")
        assert res.get("status") == "ok", res
        res = ApplyDocumentContent().execute(tctx, content=["<table><tr><td>B</td></tr></table>"], target="beginning")
        assert res.get("status") == "ok", res
        assert body_structure(text) == ["TextTable", "Paragraph:", "TextTable", "Paragraph:After"], body_structure(text)
        tbl_cells = [
            el.getCellByName("A1").getString()
            for el in iter_elements(text.createEnumeration())
            if el.supportsService("com.sun.star.text.TextTable")
        ]
        assert tbl_cells == ["B", "A"], tbl_cells

        # Empty document + table at end: on a 1-paragraph blank doc, SwHTMLParser opens an
        # extra split node before the table; cleanup removes the split node and keeps the user's own.
        _seed([""])
        res = ApplyDocumentContent().execute(tctx, content=[tbl], target="end")
        assert res.get("status") == "ok", res
        assert body_structure(text) == ["TextTable", "Paragraph:"], body_structure(text)

        # Replacing with <p></p> keeps the emptied paragraph
        _seed(["Intro", "Body", "Outro"])
        res = ApplyDocumentContent().execute(tctx, content=["<p></p>"], target="search", old_content="Body")
        assert res.get("status") == "ok", res
        assert body_structure(text) == ["Paragraph:Intro", "Paragraph:", "Paragraph:Outro"], body_structure(text)

        # Styled leading table + styled trailing paragraph
        _seed(["Intro", "Outro"])
        res = ApplyDocumentContent().execute(
            tctx,
            content=[f'{tbl}<p data-lo-style="Heading 1">Head</p>'],
            target="search",
            old_content="Intro",
            position="after",
        )
        assert res.get("status") == "ok", res
        assert body_structure(text) == ["Paragraph:Intro", "TextTable", "Paragraph:Head", "Paragraph:Outro"], body_structure(text)

        # Import-start paragraph with a bookmark or anchored graphic is not disposed.
        # Call the private helper directly: public write paths put imported tables before
        # existing paragraphs, so they cannot land a pre-existing object in the split node.
        import uno
        from pathlib import Path
        from plugin.writer.html_import import drop_empty_paragraph_before_table

        logo_uri = (Path(__file__).resolve().parents[2] / "extension" / "assets" / "logo_32.png").as_uri()

        _seed(["", "Outro"])
        cur = text.createTextCursor()
        cur.gotoStart(False)
        bm = doc.createInstance("com.sun.star.text.Bookmark")
        bm.setName("kept_bm")
        text.insertTextContent(cur, bm, False)
        res = ApplyDocumentContent().execute(tctx, content=[tbl], target="search", old_content="Outro", position="before")
        assert res.get("status") == "ok", res
        assert body_structure(text) == ["Paragraph:", "TextTable", "Paragraph:Outro"]
        drop_empty_paragraph_before_table(text, text.getStart())
        assert doc.getBookmarks().getCount() == 1
        assert body_structure(text) == ["Paragraph:", "TextTable", "Paragraph:Outro"], body_structure(text)

        _seed(["", "Outro"])
        cur = text.createTextCursor()
        cur.gotoStart(False)
        graphic = doc.createInstance("com.sun.star.text.TextGraphicObject")
        graphic.setPropertyValue("AnchorType", uno.Enum("com.sun.star.text.TextContentAnchorType", "AS_CHARACTER"))
        graphic.setPropertyValue("GraphicURL", logo_uri)
        text.insertTextContent(cur, graphic, False)
        res = ApplyDocumentContent().execute(tctx, content=[tbl], target="search", old_content="Outro", position="before")
        assert res.get("status") == "ok", res
        assert body_structure(text) == ["Paragraph:", "TextTable", "Paragraph:Outro"]
        drop_empty_paragraph_before_table(text, text.getStart())
        assert doc.getGraphicObjects().getCount() == 1
        assert body_structure(text) == ["Paragraph:", "TextTable", "Paragraph:Outro"], body_structure(text)
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_full_document_does_not_inherit_old_character_formatting_uno(ctx: Any, doc: Any) -> None:
    """full_document drops old Char* formatting and character style while keeping language."""
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    def _seed_formatted(with_plain_prefix: bool) -> None:
        doc.setPropertyValue("RecordChanges", False)
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setString("")
        cur.gotoStart(False)
        cur.setPropertyValue("CharLocale", Locale("pt", "BR", ""))
        if with_plain_prefix:
            text.insertString(cur, "Plain ", False)
        cur.setPropertyValue("CharStyleName", "Emphasis")
        cur.setPropertyValue("CharWeight", 150.0)
        cur.setPropertyValue("CharColor", 0xFF0000)
        cur.setPropertyValue("CharHeight", 20.0)
        text.insertString(cur, "Old formatted text", False)

    def _assert_plain_words(paras: list[Any], *, allow_trailing_empty: bool) -> None:
        expected = ["plain words", ""] if allow_trailing_empty else ["plain words"]
        assert [p.getString() for p in paras] == expected, [p.getString() for p in paras]
        style_height = float(
            para_styles.getByName(paras[0].getPropertyValue("ParaStyleName")).getPropertyValue("CharHeight")
        )
        portions = paras[0].createEnumeration()
        while enum_has_more(portions):
            portion = portions.nextElement()
            if portion.getPropertyValue("TextPortionType") != "Text":
                continue
            assert portion.getPropertyValue("CharWeight") == 100.0
            assert int(portion.getPropertyValue("CharColor")) == -1
            assert float(portion.getPropertyValue("CharHeight")) == style_height
            assert portion.getPropertyValue("CharStyleName") in ("", "Default Character Style")
            assert portion.getPropertyValue("CharLocale").Language == "pt"

    try:
        for with_plain_prefix in (False, True):
            save({flag: "off"})
            _seed_formatted(with_plain_prefix)
            res = ApplyDocumentContent().execute(tctx, target="full_document", content=["<p>plain words</p>"])
            assert res.get("status") == "ok", (with_plain_prefix, res)
            _assert_plain_words(body_paragraphs(doc.getText()), allow_trailing_empty=False)

            save({flag: "record"})
            _seed_formatted(with_plain_prefix)
            res = ApplyDocumentContent().execute(tctx, target="full_document", content=["<p>plain words</p>"])
            assert res.get("status") == "ok", (with_plain_prefix, res)
            accept_all_changes(doc, ctx)
            _assert_plain_words(body_paragraphs(doc.getText()), allow_trailing_empty=True)

            _seed_formatted(with_plain_prefix)
            res = ApplyDocumentContent().execute(tctx, target="full_document", content=["<p>plain words</p>"])
            assert res.get("status") == "ok", (with_plain_prefix, res)
            reject_all_changes(doc, ctx)
            paras = body_paragraphs(doc.getText())
            expected_old = "Plain Old formatted text" if with_plain_prefix else "Old formatted text"
            assert [p.getString() for p in paras] == [expected_old]
            portions = list(iter_elements(paras[0].createEnumeration()))
            text_portions = [p for p in portions if p.getPropertyValue("TextPortionType") == "Text"]
            assert text_portions[-1].getPropertyValue("CharWeight") == 150.0

        # Empty <p></p> in record mode rejects cleanly back to the old text.
        save({flag: "record"})
        _seed_formatted(False)
        res = ApplyDocumentContent().execute(tctx, target="full_document", content=["<p></p>"])
        assert res.get("status") == "ok", res
        reject_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["Old formatted text"]
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
@with_native_doc("writer")
@roundtrip
def test_recorded_whole_paragraph_replace_matches_untracked_uno(ctx: Any, doc: Any) -> None:
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    seed = [("Standard", "First"), ("Heading 2", "Middle"), ("Standard", "Last")]

    def _seed() -> None:
        seed_styled_body(doc, seed)

    def _select_para(needle: str, *, shift_down: bool = False) -> None:
        vc = doc.getCurrentController().getViewCursor()
        e = text.createEnumeration()
        while enum_has_more(e):
            el = e.nextElement()
            if el.supportsService("com.sun.star.text.Paragraph") and el.getString() == needle:
                vc.gotoRange(el.getStart(), False)
                vc.gotoRange(el.getEnd(), True)
                if shift_down:
                    vc.goRight(1, True)
                return
        raise AssertionError(f"missing paragraph {needle!r}")

    tbl = "<table><tr><td>A</td></tr></table>"
    contents = [
        ("p", "<p>New</p>", False),
        ("tbl", tbl, True),
        ("div_tbl", f"<div>{tbl}</div>", True),
        ("p+tbl", f"<p>Lead</p>{tbl}", True),
        ("tbl+p", f"{tbl}<p>Tail</p>", False),
    ]

    try:
        for mode in ("search", "selection"):
            for pos, needle in (("middle", "Middle"), ("last", "Last")):
                for clabel, html, table_ending in contents:
                    label = f"{mode}/{pos}/{clabel}"
                    save({flag: "off"})
                    _seed()
                    if mode == "search":
                        res = ApplyDocumentContent().execute(tctx, target="search", old_content=needle, content=[html])
                    else:
                        _select_para(needle)
                        res = ApplyDocumentContent().execute(tctx, target="selection", content=[html])
                    assert res.get("status") == "ok", (label, "off", res)
                    untracked = body_shape(doc.getText())

                    save({flag: "record"})
                    _seed()
                    if mode == "search":
                        res = ApplyDocumentContent().execute(tctx, target="search", old_content=needle, content=[html])
                    else:
                        _select_para(needle)
                        res = ApplyDocumentContent().execute(tctx, target="selection", content=[html])
                    assert res.get("status") == "ok", (label, "accept", res)
                    accept_all_changes(doc, ctx)
                    actual_accept = body_shape(doc.getText())
                    if pos == "middle":
                        assert actual_accept == untracked, (label, "accept", actual_accept, untracked)
                    elif table_ending:
                        assert [t for _s, t in actual_accept] == [t for _s, t in untracked], (label, "accept", actual_accept, untracked)
                    else:
                        assert actual_accept == untracked, (label, "accept", actual_accept, untracked)

                    _seed()
                    if mode == "search":
                        res = ApplyDocumentContent().execute(tctx, target="search", old_content=needle, content=[html])
                    else:
                        _select_para(needle)
                        res = ApplyDocumentContent().execute(tctx, target="selection", content=[html])
                    assert res.get("status") == "ok", (label, "reject", res)
                    reject_all_changes(doc, ctx)
                    assert body_shape(doc.getText()) == seed, (label, "reject", body_shape(doc.getText()))

        # Shift+Down selection on middle paragraph trims trailing break and matches untracked.
        save({flag: "off"})
        _seed()
        _select_para("Middle", shift_down=True)
        res = ApplyDocumentContent().execute(tctx, target="selection", content=["<p>New</p>"])
        assert res.get("status") == "ok", res
        untracked_sd = body_shape(doc.getText())

        save({flag: "record"})
        _seed()
        _select_para("Middle", shift_down=True)
        res = ApplyDocumentContent().execute(tctx, target="selection", content=["<p>New</p>"])
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == untracked_sd

        _seed()
        _select_para("Middle", shift_down=True)
        res = ApplyDocumentContent().execute(tctx, target="selection", content=["<p>New</p>"])
        assert res.get("status") == "ok", res
        reject_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == seed

        # Empty follower paragraph: Accept still keeps the blank follower and Reject keeps both styles.
        seed_blank = [("Standard", "First"), ("Heading 2", "Middle"), ("Standard", ""), ("Standard", "Last")]

        def _seed_blank() -> None:
            seed_styled_body(doc, seed_blank)

        save({flag: "off"})
        _seed_blank()
        res = ApplyDocumentContent().execute(tctx, target="search", old_content="Middle", content=["<p>New</p>"])
        assert res.get("status") == "ok", res
        untracked_blank = body_shape(doc.getText())

        save({flag: "record"})
        _seed_blank()
        res = ApplyDocumentContent().execute(tctx, target="search", old_content="Middle", content=["<p>New</p>"])
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == untracked_blank

        _seed_blank()
        res = ApplyDocumentContent().execute(tctx, target="search", old_content="Middle", content=["<p>New</p>"])
        assert res.get("status") == "ok", res
        reject_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == seed_blank
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_full_document_keeps_trailing_inline_formula_paragraph_uno(ctx: Any, doc: Any) -> None:
    """drop_leftover_paragraph does not drop a trailing paragraph holding an inline formula."""
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    res = ApplyDocumentContent().execute(tctx, target="full_document", content=["<p>text</p>\\(x^2\\)"])
    assert res.get("status") == "ok", res
    paras = body_paragraphs(doc.getText())
    assert len(paras) == 2
    assert paras[0].getString() == "text"
    types = []
    portions = paras[1].createEnumeration()
    while enum_has_more(portions):
        types.append(portions.nextElement().getPropertyValue("TextPortionType"))
    assert "Frame" in types, types


@native_test
@with_native_doc("writer")
@roundtrip
def test_search_replace_cross_referenced_heading_drops_leftover_paragraph_uno(ctx: Any, doc: Any) -> None:
    """Replacing a cross-referenced heading (__RefHeading__) works untracked without a leftover paragraph; a plain range bookmark refuses."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        save({flag: "off"})
        doc.setPropertyValue("RecordChanges", False)
        text.setString("")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        text.insertString(cur, "Target Heading", False)
        bm_cur = text.createTextCursor()
        bm_cur.gotoStart(False)
        bm_cur.gotoEndOfParagraph(True)
        bm = doc.createInstance("com.sun.star.text.Bookmark")
        bm.setName("__RefHeading___1")
        text.insertTextContent(bm_cur, bm, True)
        assert doc.getBookmarks().hasByName("__RefHeading___1")
        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(cur, "Body text", False)

        def _crossref_para_text(bm_name: str) -> str:
            # CrossRefBookmark::IsExpanded() is always false (crossrefbookmark.hxx:49), so
            # getAnchor() is collapsed at offset 0 of its heading paragraph.
            anchor = doc.getBookmarks().getByName(bm_name).getAnchor()
            assert anchor.getString() == ""
            pcur = anchor.getText().createTextCursorByRange(anchor.getStart())
            assert pcur.isStartOfParagraph()
            pcur.gotoEndOfParagraph(True)
            return str(pcur.getString())

        # Single-paragraph HTML replace keeps CrossRefHeadingBookmark on the renamed heading
        # and drops the leftover empty paragraph cleanly.
        res = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="Target Heading",
            content=['<h1 data-lo-style="Heading 1">Renamed Heading</h1>'],
        )
        assert res.get("status") == "ok", res
        assert body_texts(doc.getText()) == ["Renamed Heading", "Body text"]
        assert doc.getBookmarks().hasByName("__RefHeading___1")
        assert _crossref_para_text("__RefHeading___1") == "Renamed Heading"

        # Two-block HTML replace re-anchors CrossRefHeadingBookmark on the first imported block
        # (the heading), not on the trailing body paragraph.
        res_two = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="Renamed Heading",
            content=['<h1 data-lo-style="Heading 1">Fees</h1>', "<p>All fees are net 30.</p>"],
        )
        assert res_two.get("status") == "ok", res_two
        assert body_texts(doc.getText()) == ["Fees", "All fees are net 30.", "Body text"]
        assert doc.getBookmarks().hasByName("__RefHeading___1")
        assert _crossref_para_text("__RefHeading___1") == "Fees"

        # By contrast, a plain user range bookmark on a heading IS deleted/collapsed by HTML replace,
        # so untracked HTML replace refuses naming it.
        doc.getBookmarks().getByName("__RefHeading___1").dispose()
        u_cur = text.createTextCursor()
        u_cur.gotoStart(False)
        u_cur.gotoEndOfParagraph(True)
        u_bm = doc.createInstance("com.sun.star.text.Bookmark")
        u_bm.setName("UserHeadingMark")
        text.insertTextContent(u_cur, u_bm, True)

        res_refused = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="Fees",
            content=['<h1 data-lo-style="Heading 1">Other Heading</h1>'],
        )
        assert res_refused.get("status") == "error", res_refused
        assert res_refused.get("code") == "OBJECT_IN_REPLACE_RANGE", res_refused
        assert "UserHeadingMark" in res_refused.get("message", ""), res_refused
        assert doc.getBookmarks().hasByName("UserHeadingMark")
        assert body_texts(doc.getText()) == ["Fees", "All fees are net 30.", "Body text"]
        # Remove the range bookmark before @roundtrip's full_document write-back.
        doc.getBookmarks().getByName("UserHeadingMark").dispose()
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
@with_native_doc("writer")
def test_recorded_consecutive_paragraph_replaces_uno(ctx: Any, doc: Any) -> None:
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    seed = [("Standard", "P1"), ("Heading 2", "P2"), ("Heading 3", "P3"), ("Standard", "P4")]

    def _seed() -> None:
        doc.setPropertyValue("RecordChanges", False)
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setString("")
        cur.gotoStart(False)
        for idx, (style, body) in enumerate(seed):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            cur.setPropertyValue("ParaStyleName", style)
            text.insertString(cur, body, False)

    try:
        save({flag: "record"})
        for order in (("P2", "P3"), ("P3", "P2")):
            _seed()
            for target_p in order:
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content=target_p, content=[f"<p>{target_p} new</p>"]
                )
                assert res.get("status") == "ok", (order, target_p, res)
            accept_all_changes(doc, ctx)
            assert body_shape(doc.getText()) == [
                ("Standard", "P1"),
                ("Text body", "P2 new"),
                ("Text body", "P3 new"),
                ("Standard", "P4"),
            ], order

            _seed()
            for target_p in order:
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content=target_p, content=[f"<p>{target_p} new</p>"]
                )
                assert res.get("status") == "ok", (order, target_p, res)
            reject_all_changes(doc, ctx)
            assert body_shape(doc.getText()) == seed, order

            _seed()
            doc.getUndoManager().reset()
            for target_p in order:
                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content=target_p, content=[f"<p>{target_p} new</p>"]
                )
                assert res.get("status") == "ok", (order, target_p, res)
            um = doc.getUndoManager()
            while um.isUndoPossible():
                um.undo()
            assert body_shape(doc.getText()) == seed, order
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_recorded_replace_empty_content_rejects_cleanly_uno(ctx: Any, doc: Any) -> None:
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        save({flag: "record"})
        doc.setPropertyValue("RecordChanges", False)
        text.setString("")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(cur, "one", False)
        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Heading 2")
        text.insertString(cur, "two", False)

        res = ApplyDocumentContent().execute(tctx, target="search", old_content="two", content=["<p></p>"])
        assert res.get("status") == "ok", res
        reject_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == [("Standard", "one"), ("Heading 2", "two")]
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_recorded_selection_plain_text_keeps_bold_uno(ctx: Any, doc: Any) -> None:
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    def _seed_bold(word: str = "Replace", *, line_break: bool = False) -> Any:
        doc.setPropertyValue("RecordChanges", False)
        text.setString("")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        text.insertString(cur, "aaa ", False)
        start = cur.getEnd()
        cur.setPropertyValue("CharWeight", 150.0)
        if line_break:
            text.insertString(cur, "Re", False)
            text.insertControlCharacter(cur, 1, False)  # LINE_BREAK (Shift+Enter)
            text.insertString(cur, "place", False)
        else:
            text.insertString(cur, word, False)
        end = cur.getEnd()
        cur.setPropertyValue("CharWeight", 100.0)
        text.insertString(cur, " bbb", False)
        sel = text.createTextCursorByRange(start)
        sel.gotoRange(end, True)
        doc.getCurrentController().select(sel)
        return sel

    def _weight_of(word: str) -> float:
        e = text.createEnumeration()
        p = e.nextElement()
        pe = p.createEnumeration()
        while enum_has_more(pe):
            portion = pe.nextElement()
            if portion.getPropertyValue("TextPortionType") == "Text" and word in portion.getString():
                return float(portion.getPropertyValue("CharWeight"))
        raise AssertionError(f"missing run {word!r}")

    try:
        save({flag: "record"})
        for line_break in (False, True):
            _seed_bold(line_break=line_break)
            res = ApplyDocumentContent().execute(tctx, target="selection", content=["Swap"])
            assert res.get("status") == "ok", res
            accept_all_changes(doc, ctx)
            assert text.getString() == "aaa Swap bbb"
            assert _weight_of("Swap") == 150.0

            _seed_bold(line_break=line_break)
            res = ApplyDocumentContent().execute(tctx, target="selection", content=["Swap"])
            assert res.get("status") == "ok", res
            reject_all_changes(doc, ctx)
            expected_old = "aaa Re\nplace bbb" if line_break else "aaa Replace bbb"
            assert text.getString() == expected_old
            assert _weight_of("Re" if line_break else "Replace") == 150.0
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_paragraph_after_recorded_replace_stays_readable_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import get_string_without_tracked_deletions
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        save({flag: "record"})
        doc.setPropertyValue("RecordChanges", False)
        text.setString("")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        text.insertString(cur, "Keep before", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "Replace me", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "Keep after", False)

        res = ApplyDocumentContent().execute(tctx, target="search", old_content="Replace me", content=["<p>New</p>"])
        assert res.get("status") == "ok", res
        paras = body_paragraphs(doc.getText())
        para_after = next(p for p in paras if "Keep after" in p.getString())
        assert get_string_without_tracked_deletions(para_after) == "Keep after"
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_end_insert_continues_direct_font_uno(ctx: Any, doc: Any) -> None:
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.record_changes import record_changes

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()

    def _run_seed(tail_only: bool) -> None:
        text.setString("")
        cur = text.createTextCursor()
        cur.setAllPropertiesToDefault()
        if tail_only:
            text.insertString(cur, "Plain ", False)
        cur.setPropertyValue("CharWeight", 150.0)
        cur.setPropertyValue("CharHeight", 20.0)
        cur.setPropertyValue("CharColor", 0xFF0000)
        text.insertString(cur, "Styled", False)

        res = ApplyDocumentContent().execute(tctx, target="end", content="<p>First</p><p>Second</p>")
        assert res.get("status") == "ok", res
        paras = body_paragraphs(doc.getText())
        assert [p.getString() for p in paras] == [
            "Plain Styled" if tail_only else "Styled",
            "First",
            "Second",
        ]
        if tail_only:
            plain_cur = text.createTextCursorByRange(paras[0].getStart())
            plain_cur.goRight(len("Plain "), True)
            assert plain_cur.getPropertyValue("CharWeight") != 150.0
        for block in paras[1:]:
            p_cur = text.createTextCursorByRange(block.getStart())
            p_cur.gotoEndOfParagraph(True)
            assert p_cur.getPropertyValue("CharWeight") == 150.0
            assert p_cur.getPropertyValue("CharHeight") == 20.0
            assert int(p_cur.getPropertyValue("CharColor")) == 0xFF0000

    _run_seed(False)
    _run_seed(True)

    # Three appends to a blank document give ['A', 'B', 'C'] with no trailing empty paragraph.
    text.setString("")
    for letter in ("A", "B", "C"):
        res = ApplyDocumentContent().execute(tctx, target="end", content=f"<p>{letter}</p>")
        assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["A", "B", "C"]

    # Spaces-only last paragraph keeps its own content.
    text.setString("   ")
    res = ApplyDocumentContent().execute(tctx, target="end", content="<p>AfterSpaces</p>")
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["   ", "AfterSpaces"]

    # Page-break last paragraph keeps its break.
    text.setString("")
    cur = text.createTextCursor()
    cur.setAllPropertiesToDefault()
    text.insertString(cur, "First", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("BreakType", PAGE_BEFORE)
    res = ApplyDocumentContent().execute(tctx, target="end", content="<p>AfterBreak</p>")
    assert res.get("status") == "ok", res
    paras = body_paragraphs(doc.getText())
    assert [p.getString() for p in paras] == ["First", "AfterBreak"]
    assert paras[1].getPropertyValue("BreakType") == PAGE_BEFORE

    # With recording: no trailing paragraph after Accept, and original texts/styles after Reject.
    def _seed_two_paras() -> None:
        text.setString("")
        c = text.createTextCursor()
        c.setAllPropertiesToDefault()
        c.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(c, "First", False)
        text.insertControlCharacter(c, 0, False)
        c.setPropertyValue("ParaStyleName", "Heading 1")
        text.insertString(c, "Second", False)

    _seed_two_paras()
    with record_changes(doc, True):
        res = ApplyDocumentContent().execute(
            tctx, target="end", content='<p data-lo-style="Heading2">One</p><p>Two</p>'
        )
        assert res.get("status") == "ok", res
    accept_all_changes(doc, ctx)
    assert body_texts(doc.getText()) == ["First", "Second", "One", "Two"]

    _seed_two_paras()
    with record_changes(doc, True):
        ApplyDocumentContent().execute(
            tctx, target="end", content='<p data-lo-style="Heading2">One</p><p>Two</p>'
        )
    reject_all_changes(doc, ctx)
    paras_after_reject = body_paragraphs(doc.getText())
    assert [p.getString() for p in paras_after_reject] == ["First", "Second"]
    assert [p.getPropertyValue("ParaStyleName") for p in paras_after_reject] == ["Standard", "Heading 1"]


def _body_element_kinds(doc: Any) -> list[tuple[str, str]]:
    """``("TABLE", "")`` per table and ``("P", text)`` per paragraph of the body."""
    return [(style if style == "TABLE" else "P", text) for style, text in body_shape(doc.getText())]


@native_test(nightly=True)
@with_native_doc("writer")
@roundtrip
def test_math_leading_table_leaves_no_empty_paragraph_uno(ctx: Any, doc: Any) -> None:
    """Mixed math content opening with a table leaves no blank paragraph before the table."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    html = "<table><tr><td>A</td></tr></table><p>x \\(a\\) y</p>"

    def _seed(body_paras: list[str]) -> None:
        doc.setPropertyValue("RecordChanges", False)
        text.setString("")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        for i, p in enumerate(body_paras):
            if i:
                text.insertControlCharacter(cur, 0, False)
            text.insertString(cur, p, False)

    try:
        for mode in ("off", "record"):
            save({flag: mode})
            # beginning
            _seed(["Tail"])
            res = ApplyDocumentContent().execute(tctx, target="beginning", content=[html])
            assert res.get("status") == "ok", (mode, res)
            if mode == "record":
                accept_all_changes(doc, ctx)
            kinds = _body_element_kinds(doc)
            assert kinds[0] == ("TABLE", ""), (mode, "beginning", kinds)

            # end
            _seed(["Head"])
            res = ApplyDocumentContent().execute(tctx, target="end", content=[html])
            assert res.get("status") == "ok", (mode, res)
            if mode == "record":
                accept_all_changes(doc, ctx)
            kinds = _body_element_kinds(doc)
            assert kinds[:2] == [("P", "Head"), ("TABLE", "")], (mode, "end", kinds)

            # search replace (middle paragraph)
            _seed(["Head", "Replace me", "Tail"])
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="Replace me", content=[html]
            )
            assert res.get("status") == "ok", (mode, res)
            if mode == "record":
                accept_all_changes(doc, ctx)
            kinds = _body_element_kinds(doc)
            assert [k for k, _ in kinds] == ["P", "TABLE", "P", "P"], (mode, "search", kinds)

            # full_document
            _seed(["Head", "Tail"])
            res = ApplyDocumentContent().execute(tctx, target="full_document", content=[html])
            assert res.get("status") == "ok", (mode, res)
            if mode == "record":
                accept_all_changes(doc, ctx)
            kinds = _body_element_kinds(doc)
            assert kinds[0] == ("TABLE", ""), (mode, "full_document", kinds)

            if mode == "record":
                for target, seed_paras in (
                    ("beginning", ["Tail"]),
                    ("end", ["Head"]),
                    ("search", ["Head", "Replace me", "Tail"]),
                    ("full_document", ["Head", "Tail"]),
                ):
                    _seed(seed_paras)
                    kwargs: dict[str, Any] = {"target": target, "content": [html]}
                    if target == "search":
                        kwargs["old_content"] = "Replace me"
                    res = ApplyDocumentContent().execute(tctx, **kwargs)
                    assert res.get("status") == "ok", (target, res)
                    reject_all_changes(doc, ctx)
                    assert _body_element_kinds(doc) == [("P", p) for p in seed_paras], target
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
@with_native_doc("writer")
@roundtrip
def test_recorded_whole_paragraph_styles_match_untracked_uno(ctx: Any, doc: Any) -> None:
    """Recorded whole-paragraph replaces apply data-lo-style identically to untracked on Accept and restore on Reject."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    def _seed(paras: list[str]) -> None:
        seed_styled_body(doc, [("Standard", p) for p in paras])

    def _select_para(needle: str) -> None:
        sd = doc.createSearchDescriptor()
        sd.SearchString = needle
        found = doc.findFirst(sd)
        assert found is not None
        doc.getCurrentController().select(found)

    cases = [
        ("h2_p", '<h2 data-lo-style="Heading2">Title</h2><p data-lo-style="Quotations">Quote</p>'),
        ("tbl_p", '<table><tr><td>T</td></tr></table><p data-lo-style="Quotations">After</p>'),
    ]

    try:
        for _name, html in cases:
            for target in ("search", "selection"):
                # Untracked baseline
                save({flag: "off"})
                _seed(["Before", "Middle", "After"])
                if target == "selection":
                    _select_para("Middle")
                    res = ApplyDocumentContent().execute(tctx, target="selection", content=[html])
                else:
                    res = ApplyDocumentContent().execute(
                        tctx, target="search", old_content="Middle", content=[html]
                    )
                assert res.get("status") == "ok", (_name, target, res)
                expected = body_shape(text)

                # Recorded + Accept
                save({flag: "record"})
                _seed(["Before", "Middle", "After"])
                if target == "selection":
                    _select_para("Middle")
                    res = ApplyDocumentContent().execute(tctx, target="selection", content=[html])
                else:
                    res = ApplyDocumentContent().execute(
                        tctx, target="search", old_content="Middle", content=[html]
                    )
                assert res.get("status") == "ok", (_name, target, res)
                accept_all_changes(doc, ctx)
                assert body_shape(text) == expected, (_name, target)

                # Recorded + Reject
                _seed(["Before", "Middle", "After"])
                if target == "selection":
                    _select_para("Middle")
                    res = ApplyDocumentContent().execute(tctx, target="selection", content=[html])
                else:
                    res = ApplyDocumentContent().execute(
                        tctx, target="search", old_content="Middle", content=[html]
                    )
                assert res.get("status") == "ok", (_name, target, res)
                reject_all_changes(doc, ctx)
                assert body_shape(text) == [
                    ("Standard", "Before"),
                    ("Standard", "Middle"),
                    ("Standard", "After"),
                ], (_name, target)

        # all_matches over two adjacent paragraphs
        html_adj = '<p data-lo-style="Quotations">Quoted</p>'
        save({flag: "off"})
        _seed(["Before", "Dup", "Dup", "After"])
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Dup", all_matches=True, content=[html_adj]
        )
        assert res.get("status") == "ok", res
        expected_adj = body_shape(text)

        save({flag: "record"})
        _seed(["Before", "Dup", "Dup", "After"])
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Dup", all_matches=True, content=[html_adj]
        )
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
        assert body_shape(text) == expected_adj

        _seed(["Before", "Dup", "Dup", "After"])
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Dup", all_matches=True, content=[html_adj]
        )
        assert res.get("status") == "ok", res
        reject_all_changes(doc, ctx)
        assert body_shape(text) == [
            ("Standard", "Before"),
            ("Standard", "Dup"),
            ("Standard", "Dup"),
            ("Standard", "After"),
        ]
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_html_import_math_with_style_while_recording_leaves_no_format_redline_uno(ctx: Any, doc: Any) -> None:
    """Importing styled HTML with math while recording leaves no Format redline and rejects cleanly."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    text.setString("Initial body.")
    orig = text.getString()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    html = '<p data-lo-style="Title">b <span style="color:#ff0000">red</span> $x^2$ t</p>'
    try:
        save({flag: "record"})
        res = ApplyDocumentContent().execute(tctx, target="end", content=[html])
        assert res.get("status") == "ok", res
        types = list_redline_types(doc)
        assert "Format" not in types, types
        reject_all_changes(doc, ctx)
        assert text.getString() == orig
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


def _first_text_portion_props(para: Any) -> dict[str, Any]:
    enum = para.createEnumeration()
    while enum_has_more(enum):
        p = enum.nextElement()
        if str(p.getPropertyValue("TextPortionType") or "") == "Text" and p.getString():
            return {
                "weight": float(p.getPropertyValue("CharWeight")),
                "height": float(p.getPropertyValue("CharHeight")),
                "color": int(p.getPropertyValue("CharColor")),
                "char_style": str(p.getPropertyValue("CharStyleName") or ""),
                "lang": str(p.getPropertyValue("CharLocale").Language),
            }
    raise AssertionError("No non-empty text portion found in paragraph")


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_paragraph_replace_drops_old_formatting_uno(ctx: Any, doc: Any) -> None:
    """Whole-paragraph search/selection replace drops direct char formatting while keeping paragraph layout and language."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    std_style = para_styles.getByName("Standard")
    std_left = int(std_style.getPropertyValue("ParaLeftMargin"))
    std_border_w = int(std_style.getPropertyValue("LeftBorder").OuterLineWidth)

    def _seed() -> tuple[int, int]:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Before", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "Target", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "After", False)

        paras = body_paragraphs(doc.getText())
        for idx in (0, 2):
            neighbour = text.createTextCursorByRange(paras[idx])
            neighbour.setPropertyValue("CharWeight", 150.0)
            neighbour.setPropertyValue("ParaAdjust", 3)

        mid = text.createTextCursorByRange(paras[1])
        mid.setPropertyValue("CharWeight", 150.0)
        mid.setPropertyValue("CharHeight", 18.0)
        mid.setPropertyValue("CharColor", 0xFF0000)
        mid.setPropertyValue("CharStyleName", "Emphasis")
        mid.setPropertyValue("CharLocale", Locale("pt", "PT", ""))
        mid.setPropertyValue("ParaAdjust", 3)  # CENTER
        mid.setPropertyValue("ParaLeftMargin", 900)
        border = uno.createUnoStruct("com.sun.star.table.BorderLine2")
        border.OuterLineWidth = 40
        border.Color = 0xFF0000
        mid.setPropertyValue("LeftBorder", border)
        mid.setPropertyValue("NumberingStyleName", "Numbering 123")
        left_readback = int(mid.getPropertyValue("ParaLeftMargin"))
        border_readback = int(mid.getPropertyValue("LeftBorder").OuterLineWidth)
        assert left_readback > std_left
        assert border_readback > std_border_w
        return left_readback, border_readback

    def _select_mid() -> None:
        paras = body_paragraphs(doc.getText())
        cur = doc.getText().createTextCursorByRange(paras[1])
        doc.getCurrentController().select(cur)

    try:
        for mode in ("off", "accept", "reject"):
            save({flag: "off" if mode == "off" else "record"})
            for target in ("search", "selection"):
                seed_left, seed_border_w = _seed()
                if target == "selection":
                    _select_mid()
                    res = ApplyDocumentContent().execute(tctx, target="selection", content=["<p>New text</p>"])
                else:
                    res = ApplyDocumentContent().execute(
                        tctx, target="search", old_content="Target", content=["<p>New text</p>"]
                    )
                assert res.get("status") == "ok", (mode, target, res)
                if mode == "accept":
                    redlines = doc.getRedlines()
                    # Hold every SwXRedline wrapper until reads finish: ~SwXRedline removes its
                    # SvtListener without SolarMutex (unoredline.cxx, listener.cxx), so dropping
                    # one over URP while fetching the next can race.
                    reds = [redlines.getByIndex(i) for i in range(redlines.getCount())]
                    types = {r.getPropertyValue("RedlineType") for r in reds}
                    assert types == {"Insert", "Delete"}, (target, types)
                    accept_all_changes(doc, ctx)
                elif mode == "reject":
                    reject_all_changes(doc, ctx)

                paras = body_paragraphs(doc.getText())
                assert paras[0].getString() == "Before"
                assert paras[2].getString() == "After"
                for idx in (0, 2):
                    assert _first_text_portion_props(paras[idx])["weight"] == 150.0
                    assert int(paras[idx].getPropertyValue("ParaAdjust")) == 3
                mid = paras[1]
                props = _first_text_portion_props(mid)
                if mode == "reject":
                    assert mid.getString() == "Target"
                    assert props["weight"] == 150.0
                    assert props["height"] == 18.0
                    assert props["color"] == 0xFF0000
                    assert props["char_style"] == "Emphasis"
                    assert props["lang"] == "pt"
                    assert int(mid.getPropertyValue("ParaLeftMargin")) == seed_left
                    assert int(mid.getPropertyValue("ParaAdjust")) == 3
                    assert int(mid.getPropertyValue("LeftBorder").OuterLineWidth) == seed_border_w
                    assert str(mid.getPropertyValue("ListLabelString") or "") == "1."
                else:
                    assert mid.getString() == "New text"
                    assert props["weight"] == 100.0
                    assert props["height"] == 18.0
                    assert props["color"] == -1
                    assert props["char_style"] in ("", "No Character Style")
                    assert props["lang"] == "pt"
                    assert int(mid.getPropertyValue("ParaLeftMargin")) == seed_left
                    assert int(mid.getPropertyValue("ParaAdjust")) == 3
                    assert int(mid.getPropertyValue("LeftBorder").OuterLineWidth) == seed_border_w
                    assert str(mid.getPropertyValue("ListLabelString") or "") == "1."
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_paragraph_replace_undo_restores_formatting_uno(ctx: Any, doc: Any) -> None:
    """Untracked whole-paragraph replace Undo restores old direct character/paragraph formatting."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        save({flag: "off"})
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()

        # 1. Uniformly formatted paragraph
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Replace me", False)
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValue("CharWeight", 150.0)
        cur.setPropertyValue("CharHeight", 30.0)
        cur.setPropertyValue("CharColor", 0xFF0000)
        cur.setPropertyValue("CharLocale", Locale("pt", "PT", ""))
        cur.setPropertyValue("ParaLeftMargin", 800)
        cur.setPropertyValue("NumberingStyleName", "Numbering 123")
        seed_left = int(cur.getPropertyValue("ParaLeftMargin"))
        assert seed_left > 0
        doc.getUndoManager().clear()

        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Replace me", content=["<p>Done</p>"]
        )
        assert res.get("status") == "ok", res
        assert text.getString() == "Done"

        doc.getUndoManager().undo()
        paras = body_paragraphs(doc.getText())
        assert paras[0].getString() == "Replace me"
        props = _first_text_portion_props(paras[0])
        assert props["weight"] == 150.0
        assert props["height"] == 30.0
        assert props["color"] == 0xFF0000
        assert props["lang"] == "pt"
        assert int(paras[0].getPropertyValue("ParaLeftMargin")) == seed_left
        assert str(paras[0].getPropertyValue("ListLabelString") or "") == "1."

        doc.getUndoManager().redo()
        paras = body_paragraphs(doc.getText())
        assert paras[0].getString() == "Done"
        redo_props = _first_text_portion_props(paras[0])
        assert redo_props["weight"] == 100.0
        assert redo_props["height"] == 30.0
        assert redo_props["color"] == -1
        assert redo_props["lang"] == "pt"
        assert int(paras[0].getPropertyValue("ParaLeftMargin")) == seed_left
        assert str(paras[0].getPropertyValue("ListLabelString") or "") == "1."

        # 2. Only the first word formatted
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Bold rest", False)
        cur.gotoStart(False)
        cur.goRight(4, True)
        cur.setPropertyValue("CharWeight", 150.0)
        doc.getUndoManager().clear()

        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Bold rest", content=["<p>Plain</p>"]
        )
        assert res.get("status") == "ok", res
        doc.getUndoManager().undo()
        p0 = body_paragraphs(doc.getText())[0]
        assert p0.getString() == "Bold rest"
        runs = []
        enum = p0.createEnumeration()
        while enum_has_more(enum):
            portion = enum.nextElement()
            if str(portion.getPropertyValue("TextPortionType") or "") == "Text" and portion.getString():
                runs.append((portion.getString(), float(portion.getPropertyValue("CharWeight"))))
        assert runs == [("Bold", 150.0), (" rest", 100.0)]
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_paragraph_replace_keeps_chapter_number_uno(ctx: Any, doc: Any) -> None:
    """Whole-paragraph and full_document replaces preserve chapter numbering on Heading 1."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from tests.writer.chapter_numbering_fixtures import enable_chapter_numbering

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    enable_chapter_numbering(doc, levels=2, suffix="")

    def _seed_heading() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Old Heading", False)
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValue("ParaStyleName", "Heading 1")

    try:
        # search (off) -> <h1>
        save({flag: "off"})
        _seed_heading()
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Old Heading", content=["<h1>New Heading</h1>"]
        )
        assert res.get("status") == "ok", res
        assert str(body_paragraphs(doc.getText())[0].getPropertyValue("ListLabelString") or "") == "1"

        # search (record + Accept) -> <h1>
        save({flag: "record"})
        _seed_heading()
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Old Heading", content=["<h1>New Heading</h1>"]
        )
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
        assert str(body_paragraphs(doc.getText())[0].getPropertyValue("ListLabelString") or "") == "1"

        # full_document (off) -> <h1>
        save({flag: "off"})
        _seed_heading()
        res = ApplyDocumentContent().execute(
            tctx, target="full_document", content=["<h1>Fresh Heading</h1>"]
        )
        assert res.get("status") == "ok", res
        assert str(body_paragraphs(doc.getText())[0].getPropertyValue("ListLabelString") or "") == "1"

        # search (off) -> <ul><li>a</li><li>b</li></ul>
        _seed_heading()
        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Old Heading", content=["<ul><li>a</li><li>b</li></ul>"]
        )
        assert res.get("status") == "ok", res
        paras = body_paragraphs(doc.getText())
        assert [bool(p.getPropertyValue("NumberingIsNumber")) for p in paras[:2]] == [True, True]
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_paragraph_list_replaces_bold_paragraph_uno(ctx: Any, doc: Any) -> None:
    """Replacing a bold paragraph with a <ul> gives both items bullets and normal weight."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        save({flag: "off"})
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Bold para", False)
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValue("CharWeight", 150.0)

        res = ApplyDocumentContent().execute(
            tctx, target="search", old_content="Bold para", content=["<ul><li>one</li><li>two</li></ul>"]
        )
        assert res.get("status") == "ok", res
        paras = body_paragraphs(doc.getText())
        assert len(paras) == 2
        for p in paras:
            assert bool(p.getPropertyValue("NumberingIsNumber")) is True
            assert _first_text_portion_props(p)["weight"] == 100.0
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
def test_full_document_undo_restores_formatting_uno(ctx: Any) -> None:
    """Untracked full_document Undo restores formatting of a lone paragraph; reuse=False because a reused doc can hide formatting loss."""
    from plugin.framework.config import get_config, save
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    def _state(doc: Any) -> list[tuple[str, int, str, dict[str, Any]]]:
        out = []
        for para in body_paragraphs(doc.getText()):
            s = para.getString()
            if s:
                out.append((
                    s,
                    int(para.getPropertyValue("ParaLeftMargin")),
                    str(para.getPropertyValue("ListLabelString") or ""),
                    _first_text_portion_props(para),
                ))
        return out

    try:
        save({flag: "off"})
        for char_style in ("", "Emphasis"):
            for words in (["Only"], ["First", "Second"]):
                case = (char_style, words)
                with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as doc:
                    doc.setPropertyValue("RecordChanges", False)
                    tctx = native_writer_tool_context(doc, ctx)
                    text = doc.getText()
                    text.setString("")
                    cur = text.createTextCursor()
                    for idx, word in enumerate(words):
                        if idx:
                            text.insertString(cur, "\r", False)
                        text.insertString(cur, word, False)
                    cur.gotoStart(False)
                    cur.gotoEnd(True)
                    cur.setPropertyValue("CharWeight", 150.0)
                    cur.setPropertyValue("CharHeight", 30.0)
                    cur.setPropertyValue("CharColor", 0xFF0000)
                    cur.setPropertyValue("CharLocale", Locale("pt", "PT", ""))
                    if char_style:
                        cur.setPropertyValue("CharStyleName", char_style)
                    cur.setPropertyValue("ParaLeftMargin", 800)
                    cur.setPropertyValue("NumberingStyleName", "Numbering 123")
                    expected_seeded = _state(doc)
                    assert len(expected_seeded) == len(words), case
                    for _s, margin, label, props in expected_seeded:
                        assert margin > 0, case
                        assert label != "", case
                        assert props["weight"] == 150.0, case
                        assert props["height"] == 30.0, case
                        assert props["color"] == 0xFF0000, case
                        assert props["char_style"] == char_style, case
                        assert props["lang"] == "pt", case
                    doc.getUndoManager().clear()

                    res = ApplyDocumentContent().execute(
                        tctx, target="full_document", content=["<p>Done</p>"]
                    )
                    assert res.get("status") == "ok", (case, res)
                    std_height = float(
                        doc.getStyleFamilies()
                        .getByName("ParagraphStyles")
                        .getByName("Standard")
                        .getPropertyValue("CharHeight")
                    )
                    expected_done = [(
                        "Done",
                        0,
                        "",
                        {
                            "weight": 100.0,
                            "height": std_height,
                            "color": -1,
                            "char_style": "",
                            "lang": "pt",
                        },
                    )]
                    assert len(body_paragraphs(doc.getText())) == 1, case
                    assert _state(doc) == expected_done, case

                    doc.getUndoManager().undo()
                    assert len(body_paragraphs(doc.getText())) == len(words), case
                    assert _state(doc) == expected_seeded, case

                    doc.getUndoManager().redo()
                    assert len(body_paragraphs(doc.getText())) == 1, case
                    assert _state(doc) == expected_done, case
    finally:
        save({flag: prev})


@native_test
@with_native_doc("writer")
def test_numbering_format_and_restore_numbering_keep_list_id_level_and_restart_uno(ctx: Any, doc: Any) -> None:
    """numbering_format reads a restarted level-2 list paragraph; restore_numbering puts it on another one."""
    from plugin.writer.html_import import numbering_format, restore_numbering

    seed_three_paras(doc)
    text = doc.getText()
    paras = body_paragraphs(text)
    # A list id other than the rule's default list, so joining it shows the saved ListId was applied.
    listed = text.createTextCursorByRange(paras[0].getStart())
    listed.gotoRange(paras[1].getEnd(), True)
    listed.setPropertyValues(("ListId", "NumberingStyleName"), ("wa_saved_list", "Numbering 123"))
    source = text.createTextCursorByRange(paras[1].getStart())
    source.gotoEndOfParagraph(True)
    source.setPropertyValue("NumberingLevel", 2)
    source.setPropertyValue("ParaIsNumberingRestart", True)

    fmt = numbering_format(source)
    assert fmt == {
        "NumberingIsNumber": True,
        "NumberingStyleName": "Numbering 123",
        "ListId": "wa_saved_list",
        "NumberingLevel": 2,
        "ParaIsNumberingRestart": True,
    }, fmt

    target = text.createTextCursorByRange(paras[2].getStart())
    target.gotoEndOfParagraph(True)
    assert numbering_style_name(paras[2].getPropertyValue("NumberingStyleName")) == ""
    restore_numbering(target, fmt)
    restored = body_paragraphs(text)[2]
    assert restored.getString() == "Keep after"
    assert {
        name: restored.getPropertyValue(name)
        for name in ("ListId", "NumberingStyleName", "NumberingLevel", "ParaIsNumberingRestart", "NumberingIsNumber")
    } == {
        "ListId": "wa_saved_list",
        "NumberingStyleName": "Numbering 123",
        "NumberingLevel": 2,
        "ParaIsNumberingRestart": True,
        "NumberingIsNumber": True,
    }


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_paragraph_and_full_document_keep_heading_restart_uno(ctx: Any, doc: Any) -> None:
    """Replacing a restarted chapter heading preserves its start number in search and full_document."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from tests.writer.chapter_numbering_fixtures import enable_chapter_numbering

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    enable_chapter_numbering(doc, levels=2, suffix="")

    def _seed() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Old Heading", False)
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        cur.setPropertyValue("ParaIsNumberingRestart", True)
        cur.setPropertyValue("NumberingStartValue", 5)
        assert str(body_paragraphs(doc.getText())[0].getPropertyValue("ListLabelString") or "") == "5"

    try:
        for mode in ("off", "record"):
            save({flag: mode})
            for target in ("search", "full_document"):
                _seed()
                kwargs: dict[str, Any] = {
                    "target": target,
                    "content": ["<h1>One</h1><h1>Two</h1>"],
                }
                if target == "search":
                    kwargs["old_content"] = "Old Heading"
                res = ApplyDocumentContent().execute(tctx, **kwargs)
                assert res.get("status") == "ok", res
                if mode == "record":
                    assert doc.getRedlines().getCount() > 0, (mode, target)
                    accept_all_changes(doc, ctx)
                labels = [
                    (p.getString(), str(p.getPropertyValue("ListLabelString") or ""))
                    for p in body_paragraphs(doc.getText())
                    if p.getString()
                ]
                assert labels == [("One", "5"), ("Two", "6")], (mode, target, labels)

        # Replacing a restarted heading with a bullet list must not transfer the heading restart.
        save({flag: "off"})
        _seed()
        res_ul = ApplyDocumentContent().execute(
            tctx, target="full_document", content=["<ul><li>Bullet one</li><li>Bullet two</li></ul>"]
        )
        assert res_ul.get("status") == "ok", res_ul
        ul_paras = [p for p in body_paragraphs(doc.getText()) if p.getString()]
        assert [p.getString() for p in ul_paras] == ["Bullet one", "Bullet two"]
        assert not bool(ul_paras[0].getPropertyValue("ParaIsNumberingRestart"))
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_leading_table_keeps_heading_restart_uno(ctx: Any, doc: Any) -> None:
    """Recorded full_document keeps a heading restart even when a struck leading table precedes it."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from tests.writer.chapter_numbering_fixtures import enable_chapter_numbering

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    enable_chapter_numbering(doc, levels=2, suffix="")

    try:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(1, 1)
        text.insertTextContent(cur, tbl, False)
        cur.gotoEnd(False)
        text.insertString(cur, "Old Heading", False)
        cur.gotoStartOfParagraph(True)
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        cur.setPropertyValue("ParaIsNumberingRestart", True)
        cur.setPropertyValue("NumberingStartValue", 5)

        save({flag: "record"})
        res = ApplyDocumentContent().execute(
            tctx, target="full_document", content=["<h1>One</h1><h1>Two</h1>"]
        )
        assert res.get("status") == "ok", res
        assert doc.getRedlines().getCount() > 0
        accept_all_changes(doc, ctx)
        labels = [
            (p.getString(), str(p.getPropertyValue("ListLabelString") or ""))
            for p in body_paragraphs(doc.getText())
            if p.getString()
        ]
        assert labels == [("One", "5"), ("Two", "6")], labels
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_explicit_list_restart_overrides_old_restart_uno(ctx: Any, doc: Any) -> None:
    """An explicit data-lo-list-restart on full_document is not overwritten by the old restart."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    num_style = doc.createInstance("com.sun.star.style.ParagraphStyle")
    fam.insertByName("NumPara", num_style)
    num_style.setPropertyValue("NumberingStyleName", "Numbering 123")

    try:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Old item", False)
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValue("ParaStyleName", "NumPara")
        cur.setPropertyValue("ParaIsNumberingRestart", True)
        cur.setPropertyValue("NumberingStartValue", 5)

        save({flag: "off"})
        res = ApplyDocumentContent().execute(
            tctx,
            target="full_document",
            content=['<p data-lo-style="NumPara" data-lo-list-restart="9">One</p><p data-lo-style="NumPara">Two</p>'],
        )
        assert res.get("status") == "ok", res
        labels = [
            (p.getString(), str(p.getPropertyValue("ListLabelString") or ""))
            for p in body_paragraphs(doc.getText())
            if p.getString()
        ]
        assert labels == [("One", "9."), ("Two", "10.")], labels
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_full_document_does_not_stamp_first_paragraph_language_uno(ctx: Any, doc: Any) -> None:
    """full_document does not stamp the first paragraph's direct language onto later paragraphs (CHARACTER-08)."""
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    std_lang = str(
        doc.getStyleFamilies()
        .getByName("ParagraphStyles")
        .getByName("Standard")
        .getPropertyValue("CharLocale")
        .Language
    )
    assert std_lang != "pt" and std_lang != "fr"

    def _locale(lang: str) -> Any:
        loc = Locale()
        loc.Language = lang
        return loc

    def _seed(*, leading_section: bool) -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        if leading_section:
            sec = doc.createInstance("com.sun.star.text.TextSection")
            sec.setName("LangLead")
            text.insertTextContent(text.getStart(), sec, False)
        cur = text.createTextCursor()
        cur.gotoStart(False)
        for idx, (word, lang) in enumerate([("First", "fr"), ("Second", None), ("Third", None)]):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            start = cur.getEnd()
            text.insertString(cur, word, False)
            span = text.createTextCursorByRange(start)
            span.gotoRange(cur.getEnd(), True)
            if lang is not None:
                span.setPropertyValue("CharLocale", _locale(lang))
            else:
                span.setPropertyToDefault("CharLocale")

    def _para_langs() -> list[tuple[str, str, str]]:
        out = []
        for p in body_paragraphs(doc.getText()):
            if not p.getString():
                continue
            for portion in iter_elements(p.createEnumeration()):
                if portion.getPropertyValue("TextPortionType") == "Text" and portion.getString():
                    state = (
                        "DIRECT_VALUE"
                        if (
                            p.getPropertyState("CharLocale").value == "DIRECT_VALUE"
                            or portion.getPropertyState("CharLocale").value == "DIRECT_VALUE"
                        )
                        else "DEFAULT_VALUE"
                    )
                    out.append((
                        p.getString(),
                        str(portion.getPropertyValue("CharLocale").Language),
                        state,
                    ))
                    break
        return out

    try:
        save({flag: "off"})
        for leading_section in (False, True):
            for record in (False, True):
                _seed(leading_section=leading_section)
                doc.setPropertyValue("RecordChanges", record)
                res = ApplyDocumentContent().execute(
                    tctx, target="full_document", content="<p>One</p><p>Two</p>"
                )
                assert res.get("status") == "ok", res
                if record:
                    accept_all_changes(doc, ctx)
                got = _para_langs()
                assert got == [("One", std_lang, "DEFAULT_VALUE"), ("Two", std_lang, "DEFAULT_VALUE")], (
                    leading_section,
                    record,
                    got,
                )

                # Explicit lang on the first <p> only: paragraph 1 gets fr, paragraph 2 keeps default.
                _seed(leading_section=leading_section)
                doc.setPropertyValue("RecordChanges", record)
                res2 = ApplyDocumentContent().execute(
                    tctx,
                    target="full_document",
                    content='<p lang="fr-FR">Premier</p><p>English</p>',
                )
                assert res2.get("status") == "ok", res2
                if record:
                    accept_all_changes(doc, ctx)
                got2 = _para_langs()
                assert got2 == [("Premier", "fr", "DIRECT_VALUE"), ("English", std_lang, "DEFAULT_VALUE")], (
                    leading_section,
                    record,
                    got2,
                )

                # Monolingual Portuguese document keeps its shared language on full_document.
                doc.setPropertyValue("RecordChanges", False)
                text = doc.getText()
                text.setString("")
                if leading_section:
                    sec = doc.createInstance("com.sun.star.text.TextSection")
                    sec.setName("LangMono")
                    text.insertTextContent(text.getStart(), sec, False)
                cur = text.createTextCursor()
                cur.gotoStart(False)
                for idx, word in enumerate(("Primeiro", "Segundo")):
                    if idx:
                        text.insertControlCharacter(cur, 0, False)
                    start = cur.getEnd()
                    text.insertString(cur, word, False)
                    span = text.createTextCursorByRange(start)
                    span.gotoRange(cur.getEnd(), True)
                    span.setPropertyValue("CharLocale", _locale("pt"))
                doc.setPropertyValue("RecordChanges", record)
                res_mono = ApplyDocumentContent().execute(
                    tctx, target="full_document", content="<p>Um</p><p>Dois</p>"
                )
                assert res_mono.get("status") == "ok", res_mono
                if record:
                    accept_all_changes(doc, ctx)
                got_mono = _para_langs()
                assert [(t, lang) for t, lang, _st in got_mono] == [("Um", "pt"), ("Dois", "pt")], (
                    leading_section,
                    record,
                    got_mono,
                )
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_mixed_language_paragraphs_do_not_stamp_language_uno(ctx: Any, doc: Any) -> None:
    """Paragraphs with mixed-language runs must not stamp a node language onto a full_document rewrite."""
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    std_lang = str(
        doc.getStyleFamilies()
        .getByName("ParagraphStyles")
        .getByName("Standard")
        .getPropertyValue("CharLocale")
        .Language
    )
    assert std_lang != "pt" and std_lang != "es"

    def _locale(lang: str) -> Any:
        loc = Locale()
        loc.Language = lang
        return loc

    try:
        save({flag: "off"})
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        for idx in range(2):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            for run_text, lang in (("Ola", "pt"), (" hola", "es")):
                start = cur.getEnd()
                text.insertString(cur, run_text, False)
                span = text.createTextCursorByRange(start)
                span.gotoRange(cur.getEnd(), True)
                span.setPropertyValue("CharLocale", _locale(lang))

        res = ApplyDocumentContent().execute(
            tctx, target="full_document", content="<p>One</p><p>Two</p>"
        )
        assert res.get("status") == "ok", res

        got = []
        for p in body_paragraphs(doc.getText()):
            if not p.getString():
                continue
            assert p.getPropertyState("CharLocale").value != "DIRECT_VALUE"
            for portion in iter_elements(p.createEnumeration()):
                if portion.getPropertyValue("TextPortionType") == "Text" and portion.getString():
                    assert portion.getPropertyState("CharLocale").value != "DIRECT_VALUE"
                    got.append((p.getString(), str(portion.getPropertyValue("CharLocale").Language)))
        assert got == [("One", std_lang), ("Two", std_lang)], got
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_ruby_after_8190_chars_and_table_or_in_cell_uno(ctx: Any, doc: Any) -> None:
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.html_export import document_to_content

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    pad = "x" * 8190

    # 1. Existing 8190-char paragraph + table in document, ruby appended at end.
    text.setString(pad)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(text.getEnd(), tbl, False)
    tbl.getCellByName("A1").setString("c")
    res = ApplyDocumentContent().execute(
        tctx, target="end", content="<p><ruby>漢字<rt>かんじ</rt></ruby></p>"
    )
    assert res.get("status") == "ok", res
    html = document_to_content(doc, ctx, scope="full")
    assert "<ruby>漢字<rt>かんじ</rt></ruby>" in html
    assert "かんじ" not in text.getString()
    assert "WA-RUBY" not in text.getString()

    # 2. Same 8190-char paragraph + table + ruby inside one full_document import, plus ruby in a cell.
    res = ApplyDocumentContent().execute(
        tctx,
        target="full_document",
        content=(
            f"<p>{pad}</p>"
            "<table><tr><td><ruby>東京<rt>とうきょう</rt></ruby></td></tr></table>"
            "<p><ruby>京都<rt>きょうと</rt></ruby></p>"
        ),
    )
    assert res.get("status") == "ok", res
    html = document_to_content(doc, ctx, scope="full")
    assert "<ruby>東京<rt>とうきょう</rt></ruby>" in html
    assert "<ruby>京都<rt>きょうと</rt></ruby>" in html
    body_text = text.getString()
    assert "とうきょう" not in body_text
    assert "きょうと" not in body_text
    assert "WA-RUBY" not in body_text
    cell_text = doc.getTextTables().getByIndex(0).getCellByName("A1").getString()
    assert "とうきょう" not in cell_text
    assert "WA-RUBY" not in cell_text
    assert "WA-RUBY" not in html


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
@roundtrip
def test_table_then_trailing_inline_keeps_next_paragraph_uno(ctx: Any, doc: Any) -> None:
    """Trailing bare text or inline math after a table must not merge with the next paragraph."""
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()

    def _seed(empty_first: bool = False) -> list[tuple[str, str]]:
        doc.setPropertyValue("RecordChanges", False)
        if len(doc.getRedlines()):
            accept_all_changes(doc, ctx)
        first = ("Heading 2", "") if empty_first else ("Standard", "Alpha")
        seed_styled_body(doc, [first, ("Heading 3", "Omega"), ("Standard", "End")])
        return body_shape(doc.getText())

    def _select_target(target_kind: str) -> None:
        controller = doc.getCurrentController()
        cur = text.createTextCursor()
        cur.gotoStart(False)
        if target_kind == "whole":
            cur.gotoEndOfParagraph(True)
        elif target_kind == "mid_caret":
            cur.goRight(2, False)
        controller.select(cur)

    contents = [
        "<table><tr><td>C</td></tr></table><p>x $y$</p>",
        r"<table><tr><td>C</td></tr></table>\(y\)",
        "<table><tr><td>C</td></tr></table>tail",
    ]
    targets = [("whole", False), ("mid_caret", False), ("empty_caret", True)]

    try:
        for html in contents:
            for target_kind, empty_first in targets:
                _seed(empty_first=empty_first)
                _select_target(target_kind)
                res = ApplyDocumentContent().execute(tctx, target="selection", content=html)
                assert res.get("status") == "ok", (html, target_kind, res)
                assert ("Heading 3", "Omega") in body_shape(doc.getText()), (html, target_kind)
                assert doc.getTextTables().getCount() == 1, (html, target_kind)

                _seed(empty_first=empty_first)
                _select_target(target_kind)
                doc.setPropertyValue("RecordChanges", True)
                res = ApplyDocumentContent().execute(tctx, target="selection", content=html)
                assert res.get("status") == "ok", (html, target_kind, res)
                accept_all_changes(doc, ctx)
                assert ("Heading 3", "Omega") in body_shape(doc.getText()), (html, target_kind)
                assert doc.getTextTables().getCount() == 1, (html, target_kind)

                expected_seed = _seed(empty_first=empty_first)
                _select_target(target_kind)
                doc.setPropertyValue("RecordChanges", True)
                res = ApplyDocumentContent().execute(tctx, target="selection", content=html)
                assert res.get("status") == "ok", (html, target_kind, res)
                reject_all_changes(doc, ctx)
                assert body_shape(doc.getText()) == expected_seed, (html, target_kind)
                assert len(doc.getRedlines()) == 0, (html, target_kind)

        expected_seed = _seed()
        doc.setPropertyValue("RecordChanges", True)
        res = ApplyDocumentContent().execute(
            tctx,
            target="full_document",
            content="<table><tr><td>C</td></tr></table>tail",
        )
        assert res.get("status") == "ok", res
        reject_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == expected_seed
        assert len(doc.getRedlines()) == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_whole_paragraph_replace_preserves_numbered_justified_clause_uno(ctx: Any, doc: Any) -> None:
    """DOCX-reloaded numbered, justified clause keeps layout/font on <p> (first paragraph) and resets on headings/lists/other styles."""
    import tempfile
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    def _seed_docx(url: str) -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        for idx, clause in enumerate(("First clause text", "Second clause text", "Third clause text")):
            text.insertString(cur, clause, False)
            if idx < 2:
                text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)

        for p in body_paragraphs(doc.getText()):
            pc = text.createTextCursorByRange(p)
            pc.setPropertyValue("ParaStyleName", "Standard")
            pc.setPropertyValue("NumberingStyleName", "Numbering 123")
            pc.setPropertyValue("ParaAdjust", PARA_ADJUST_BLOCK)
            pc.setPropertyValue("ParaLeftMargin", 1500)
            pc.setPropertyValue("ParaFirstLineIndent", -700)
            pc.setPropertyValue("ParaBottomMargin", 300)
            ts = uno.createUnoStruct("com.sun.star.style.TabStop")
            ts.Position = 2000
            ts.Alignment = TAB_ALIGN_LEFT
            ts.DecimalChar = "."
            ts.FillChar = " "
            uno.invoke(pc, "setPropertyValue", ("ParaTabStops", uno.Any("[]com.sun.star.style.TabStop", (ts,))))
            pc.setPropertyValue("CharFontName", "Times New Roman")
            pc.setPropertyValue("CharHeight", 11.0)

        # Bold prefix on target clause to verify bold is cleared while font/size stay.
        bcur = text.createTextCursorByRange(body_paragraphs(doc.getText())[1].getStart())
        bcur.goRight(6, True)
        bcur.setPropertyValue("CharWeight", 150.0)

        pv = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
        pv.Name = "FilterName"
        pv.Value = "MS Word 2007 XML"
        doc.storeToURL(url, (pv,))

    def _first_font(para: Any) -> tuple[str, float, float]:
        enum = para.createEnumeration()
        while enum_has_more(enum):
            q = enum.nextElement()
            if q.getPropertyValue("TextPortionType") == "Text" and q.getString():
                return (
                    str(q.getPropertyValue("CharFontName")),
                    float(q.getPropertyValue("CharHeight")),
                    float(q.getPropertyValue("CharWeight")),
                )
        return ("", 0.0, 0.0)

    # Every case loads its own copy of one stored DOCX, so each edit starts from the same reloaded clause.
    # On Windows TestingFactory.close_doc can leave the previous Writer open, making a second load of the
    # same path read-only, so each iteration loads from its own copied file.
    tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    src_path = os.path.join(tmpdir.name, "clause.docx")
    src_url = uno.systemPathToFileUrl(src_path)
    hidden = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
    hidden.Name = "Hidden"
    hidden.Value = True
    desk = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    try:
        _seed_docx(src_url)
        cases = (
            ("p", ["<p>Second clause revised</p>"]),
            ("p_same_style", ['<p data-lo-style="Standard">Second clause revised</p>']),
            ("p_same_style_para", ['<p data-lo-style="Standard" data-lo-para="margin-left:3cm">Second clause revised</p>']),
            ("p_same_style_top", ['<p data-lo-style="Standard" data-lo-para="margin-top:1cm">Second clause revised</p>']),
            ("ol1", ["<ol><li>Second clause revised</li></ol>"]),
            ("two_p", ["<p>Second clause revised</p>", "<p>And another</p>"]),
            ("h2", ["<h2>Second clause revised</h2>"]),
            ("ul", ["<ul><li>one</li><li>two</li></ul>"]),
            ("quot", ['<p data-lo-style="Quotations">Second clause revised</p>']),
        )
        for kind, content in cases:
            for mode in ("off", "accept", "reject"):
                if mode == "reject" and kind not in ("p", "p_same_style", "p_same_style_para"):
                    continue
                save({flag: "off" if mode == "off" else "record"})
                iter_path = os.path.join(tmpdir.name, f"clause_{kind}_{mode}.docx")
                shutil.copyfile(src_path, iter_path)
                d = desk.loadComponentFromURL(uno.systemPathToFileUrl(iter_path), "_blank", 0, (hidden,))
                try:
                    tctx = native_writer_tool_context(d, ctx)
                    res = ApplyDocumentContent().execute(
                        tctx, target="search", old_content="Second clause text", content=content
                    )
                    assert res.get("status") == "ok", (kind, mode, res)
                    if mode == "accept":
                        accept_all_changes(d, ctx)
                    elif mode == "reject":
                        reject_all_changes(d, ctx)

                    paras = body_paragraphs(d.getText())
                    labels = [str(p.getPropertyValue("ListLabelString") or "") for p in paras]
                    if kind in ("p", "p_same_style", "p_same_style_para", "p_same_style_top", "ol1"):
                        assert labels == ["1.", "2.", "3."], (kind, mode, labels)
                        if kind in ("p_same_style", "p_same_style_para", "p_same_style_top") and mode != "reject":
                            assert paras[1].getPropertyValue("ParaStyleName") == "Standard", (kind, mode)
                        assert int(paras[1].getPropertyValue("ParaAdjust")) == 2
                        expected_left = 3000 if (kind == "p_same_style_para" and mode != "reject") else 1499
                        assert abs(int(paras[1].getPropertyValue("ParaLeftMargin")) - expected_left) <= 5, (
                            kind,
                            mode,
                            paras[1].getPropertyValue("ParaLeftMargin"),
                        )
                        if kind == "p_same_style_top" and mode != "reject":
                            assert abs(int(paras[1].getPropertyValue("ParaTopMargin")) - 1000) <= 5, (
                                mode,
                                paras[1].getPropertyValue("ParaTopMargin"),
                            )
                        assert int(paras[1].getPropertyValue("ParaFirstLineIndent")) < 0
                        assert int(paras[1].getPropertyValue("ParaBottomMargin")) == int(
                            paras[0].getPropertyValue("ParaBottomMargin")
                        ), (kind, mode, paras[1].getPropertyValue("ParaBottomMargin"), paras[0].getPropertyValue("ParaBottomMargin"))
                        assert len(paras[1].getPropertyValue("ParaTabStops") or ()) >= 1
                        fname, fsize, fweight = _first_font(paras[1])
                        assert (fname, fsize) == ("Times New Roman", 11.0), (kind, mode, fname, fsize)
                        assert fweight == (150.0 if mode == "reject" else 100.0)
                    elif kind == "two_p":
                        assert labels == ["1.", "2.", "", "3."], (kind, mode, labels)
                        assert int(paras[1].getPropertyValue("ParaAdjust")) == 2
                        p2_style = (
                            d.getStyleFamilies()
                            .getByName("ParagraphStyles")
                            .getByName(paras[2].getPropertyValue("ParaStyleName"))
                        )
                        assert paras[2].getPropertyState("ParaAdjust").value != "DIRECT_VALUE"
                        assert int(paras[2].getPropertyValue("ParaAdjust")) == int(
                            p2_style.getPropertyValue("ParaAdjust")
                        )
                        assert _first_font(paras[1]) == ("Times New Roman", 11.0, 100.0)
                        assert _first_font(paras[2]) == ("Times New Roman", 11.0, 100.0)
                    elif kind == "h2":
                        assert labels == ["1.", "", "2."], (kind, mode, labels)
                        assert paras[1].getPropertyValue("ParaStyleName") == "Heading 2"
                        assert int(paras[1].getPropertyValue("ParaLeftMargin")) == 0
                        assert int(paras[1].getPropertyValue("ParaAdjust")) != 2
                    elif kind == "quot":
                        assert labels == ["1.", "", "2."], (kind, mode, labels)
                        assert paras[1].getPropertyValue("ParaStyleName") == "Quotations"
                        assert int(paras[1].getPropertyValue("ParaAdjust")) != 2
                    elif kind == "ul":
                        assert int(paras[1].getPropertyValue("ParaAdjust")) != 2
                        assert int(paras[1].getPropertyValue("ParaFirstLineIndent")) == 0
                        assert bool(paras[2].getPropertyValue("NumberingIsNumber")) is True
                        assert labels[0] == "1." and labels[-1] == "2."
                finally:
                    TestingFactory.close_doc(d)
    finally:
        tmpdir.cleanup()
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_paragraph_same_style_keeps_borders_and_background_uno(ctx: Any, doc: Any) -> None:
    """Same-style replace keeps all four direct borders and background unless overridden by data-lo-para."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    border = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    border.OuterLineWidth = 35
    border.Color = 0x336699
    try:
        for mode in ("off", "accept"):
            save({flag: "off" if mode == "off" else "record"})
            for bg_case in ("keep", "override", "transparent"):
                doc.setPropertyValue("RecordChanges", False)
                text = doc.getText()
                text.setString("")
                cur = text.createTextCursor()
                text.insertString(cur, "Boxed clause", False)
                p_seed = body_paragraphs(doc.getText())[0]
                pc = text.createTextCursorByRange(p_seed)
                pc.setPropertyValue("ParaStyleName", "Standard")
                for bname in ("LeftBorder", "RightBorder", "TopBorder", "BottomBorder"):
                    pc.setPropertyValue(bname, border)
                p_seed.setPropertyValue("FillStyle", uno.Enum("com.sun.star.drawing.FillStyle", "SOLID"))
                p_seed.setPropertyValue("FillColor", 0xFFEEAA)
                assert int(p_seed.getPropertyValue("ParaBackColor")) == 0xFFEEAA

                if bg_case == "override":
                    html = '<p data-lo-style="Standard" data-lo-para="background-color:#00ff00">Updated box</p>'
                    expected_bg = 0x00FF00
                elif bg_case == "transparent":
                    html = '<p data-lo-style="Standard" data-lo-para="background-color:transparent">Updated box</p>'
                    expected_bg = -1
                else:
                    html = '<p data-lo-style="Standard">Updated box</p>'
                    expected_bg = 0xFFEEAA

                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content="Boxed clause",
                    content=[html],
                )
                assert res.get("status") == "ok", (mode, bg_case, res)
                if mode == "accept":
                    accept_all_changes(doc, ctx)
                p0 = body_paragraphs(doc.getText())[0]
                for bname in ("LeftBorder", "RightBorder", "TopBorder", "BottomBorder"):
                    assert int(p0.getPropertyValue(bname).OuterLineWidth) == 35, (mode, bg_case, bname)
                assert int(p0.getPropertyValue("ParaBackColor")) == expected_bg, (
                    mode,
                    bg_case,
                    hex(int(p0.getPropertyValue("ParaBackColor"))),
                )
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_whole_paragraph_text_body_data_lo_para_overrides_alignment_uno(ctx: Any, doc: Any) -> None:
    """Text body host with direct justification lets data-lo-para="text-align:right" win."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        for mode in ("off", "accept"):
            save({flag: "off" if mode == "off" else "record"})
            doc.setPropertyValue("RecordChanges", False)
            text = doc.getText()
            text.setString("")
            cur = text.createTextCursor()
            text.insertString(cur, "Justified body clause", False)
            pc = text.createTextCursorByRange(body_paragraphs(doc.getText())[0])
            pc.setPropertyValue("ParaStyleName", "Text body")
            pc.setPropertyValue("ParaAdjust", PARA_ADJUST_BLOCK)
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content="Justified body clause",
                content=['<p data-lo-para="text-align:right">Right aligned</p>'],
            )
            assert res.get("status") == "ok", (mode, res)
            if mode == "accept":
                accept_all_changes(doc, ctx)
            assert int(body_paragraphs(doc.getText())[0].getPropertyValue("ParaAdjust")) == 1, mode  # RIGHT

        # Same-style with multi-property data-lo-para overrides both margin and alignment
        save({flag: "off"})
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Justified clause", False)
        pc = text.createTextCursorByRange(body_paragraphs(doc.getText())[0])
        pc.setPropertyValue("ParaStyleName", "Standard")
        pc.setPropertyValue("ParaAdjust", PARA_ADJUST_BLOCK)
        pc.setPropertyValue("ParaLeftMargin", 1499)
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Justified clause",
            content=['<p data-lo-style="Standard" data-lo-para="margin-left:3cm; text-align:right">Right</p>'],
        )
        assert res.get("status") == "ok", res
        p_css = body_paragraphs(doc.getText())[0]
        assert int(p_css.getPropertyValue("ParaAdjust")) == 1  # RIGHT
        assert abs(int(p_css.getPropertyValue("ParaLeftMargin")) - 3000) <= 5
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_whole_paragraph_same_style_restore_anchor_positions_uno(ctx: Any, doc: Any) -> None:
    """Same-style restore works when target is first in text or follows a table (off and Accept)."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        for pos, mode in (("first", "off"), ("after_table", "off"), ("after_table", "accept")):
            save({flag: "off" if mode == "off" else "record"})
            doc.setPropertyValue("RecordChanges", False)
            text = doc.getText()
            text.setString("")
            cur = text.createTextCursor()
            if pos == "after_table":
                tbl = doc.createInstance("com.sun.star.text.TextTable")
                tbl.initialize(1, 1)
                text.insertTextContent(cur, tbl, False)
            text.insertString(cur, "Lead clause", False)
            p_target = body_paragraphs(doc.getText())[0]
            pc = text.createTextCursorByRange(p_target)
            pc.setPropertyValue("ParaStyleName", "Standard")
            pc.setPropertyValue("ParaAdjust", PARA_ADJUST_BLOCK)
            pc.setPropertyValue("ParaLeftMargin", 1400)
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content="Lead clause",
                content=['<p data-lo-style="Standard">Lead revised</p>'],
            )
            assert res.get("status") == "ok", (pos, mode, res)
            if mode == "accept":
                accept_all_changes(doc, ctx)
            p_after = body_paragraphs(doc.getText())[0]
            assert p_after.getPropertyValue("ParaStyleName") == "Standard", (pos, mode)
            assert int(p_after.getPropertyValue("ParaAdjust")) == 2, (pos, mode)
            assert abs(int(p_after.getPropertyValue("ParaLeftMargin")) - 1400) <= 5, (
                pos,
                mode,
                p_after.getPropertyValue("ParaLeftMargin"),
            )
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_whole_paragraph_single_item_ul_keeps_bullet_layout_uno(ctx: Any, doc: Any) -> None:
    """Single-item <ul> on a directly bulleted host paragraph keeps its bullet and layout via _direct_list_tag."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        save({flag: "off"})
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Bullet clause", False)
        pc = text.createTextCursorByRange(body_paragraphs(doc.getText())[0])
        pc.setPropertyValue("NumberingStyleName", "List 1")
        pc.setPropertyValue("ParaAdjust", PARA_ADJUST_BLOCK)
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Bullet clause",
            content=["<ul><li>Bullet revised</li></ul>"],
        )
        assert res.get("status") == "ok", res
        p_ul = body_paragraphs(doc.getText())[0]
        assert p_ul.getString() == "Bullet revised"
        assert bool(p_ul.getPropertyValue("NumberingIsNumber")) is True
        assert int(p_ul.getPropertyValue("ParaAdjust")) == 2
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_search_partial_multiblock_joins_tail_and_styles_inner_blocks_uno(ctx: Any, doc: Any) -> None:
    """target=search on a partial multi-paragraph match rejoins the tail and styles inner blocks."""
    from plugin.writer.apply_document_content import ApplyDocumentContent

    def _seed() -> None:
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Text body")
        text.insertString(cur, "Lead one", False)
        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Quotations")
        text.insertString(cur, "Tail two", False)

    doc.setPropertyValue("RecordChanges", False)
    _seed()
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="one\nTail",
        content='<p>ONE</p><p data-lo-style="Heading 2">INNER</p><p>TAIL</p>',
    )
    assert res.get("status") == "ok", res
    assert "warnings" not in res, res
    assert body_shape(doc.getText()) == [
        ("Text body", "Lead ONE"),
        ("Heading 2", "INNER"),
        ("Quotations", "TAIL two"),
    ]

    _seed()
    res_masked = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="one\nTail",
        content='<p data-lo-style="Heading 1">ONE</p><p data-lo-style="Heading 2">INNER</p><p>TAIL</p>',
    )
    assert res_masked.get("status") == "ok", res_masked
    assert res_masked["warnings"][0]["code"] == "STYLE_IGNORED_PARTIAL_MATCH", res_masked
    assert body_shape(doc.getText()) == [
        ("Text body", "Lead ONE"),
        ("Heading 2", "INNER"),
        ("Quotations", "TAIL two"),
    ]


@native_test
@with_native_doc("writer")
@roundtrip
def test_search_partial_multiblock_recorded_styles_inner_without_second_delete_uno(
    ctx: Any, doc: Any
) -> None:
    """Recorded target=search partial multiblock writes style inner blocks and keep exact Delete coverage."""
    from plugin.framework.uno_context import enum_has_more
    from plugin.writer.apply_document_content import ApplyDocumentContent

    def _seed() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Text body")
        text.insertString(cur, "Lead one", False)
        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Quotations")
        text.insertString(cur, "Tail two", False)
        doc.setPropertyValue("RecordChanges", True)

    def _delete_texts() -> list[str]:
        texts: list[str] = []
        enum = doc.getRedlines().createEnumeration()
        while enum_has_more(enum):
            rl = enum.nextElement()
            if str(rl.getPropertyValue("RedlineType")) == "Delete":
                rs = rl.getPropertyValue("RedlineStart")
                re = rl.getPropertyValue("RedlineEnd")
                c = rs.getText().createTextCursorByRange(rs)
                c.gotoRange(re, True)
                texts.append(normalize_linebreaks(c.getString()))
        return texts

    content = '<p>ONE</p><p data-lo-style="Heading 2">INNER</p><p>TAIL</p>'
    seed_shape = [("Text body", "Lead one"), ("Quotations", "Tail two")]

    doc.setPropertyValue("RecordChanges", True)
    try:
        # 1. Mid-paragraph start and mid-paragraph end (skip_first_style=True, skip_last_style=True).
        _seed()
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="one\nTail",
            content=content,
        )
        assert res.get("status") == "ok", res
        assert "warnings" not in res, res
        # setString("") across a paragraph break splits the Delete redline into "one\n" and "Tail".
        assert _delete_texts() == ["one\n", "Tail"]

        accept_all_changes(doc, ctx)
        # Struck paragraphs are restored after setString("") so the rejoined tail keeps
        # its original Quotations style, matching the untracked path.
        assert body_shape(doc.getText()) == [
            ("Text body", "Lead ONE"),
            ("Heading 2", "INNER"),
            ("Quotations", "TAIL two"),
        ]

        _seed()
        res_rej = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="one\nTail",
            content=content,
        )
        assert res_rej.get("status") == "ok", res_rej
        reject_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == seed_shape

        # 2. Paragraph-start and mid-paragraph end. The import lands at the start of the
        # end paragraph, so the deletion is split around the insertion.
        _seed()
        res_start = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Lead one\nTail",
            content=content,
        )
        assert res_start.get("status") == "ok", res_start
        assert _delete_texts() == ["Lead one\n", "Tail"]

        accept_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == [
            ("Text body", "ONE"),
            ("Heading 2", "INNER"),
            ("Quotations", "TAIL two"),
        ]

        _seed()
        res_start_rej = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Lead one\nTail",
            content=content,
        )
        assert res_start_rej.get("status") == "ok", res_start_rej
        reject_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == seed_shape
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_recorded_partial_block_replace_authors_deletion_separately_uno(ctx: Any, doc: Any) -> None:
    from plugin.framework.config import get_config, save
    from plugin.writer import review_authors
    from plugin.writer.apply_document_content import ApplyDocumentContent

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        save({flag: "record"})
        seed_three_paras(doc)
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            content="<p>A</p><p>B</p>",
            target="search",
            old_content="place",
        )
        assert res.get("status") == "ok", res

        redline_pairs: list[tuple[str, str]] = []
        enum = doc.getRedlines().createEnumeration()
        while enum_has_more(enum):
            rl = enum.nextElement()
            redline_pairs.append(
                (str(rl.getPropertyValue("RedlineType")), str(rl.getPropertyValue("RedlineAuthor")))
            )
        assert sorted(redline_pairs) == [
            ("Delete", review_authors.DELETE_AUTHOR),
            ("Insert", review_authors.INSERT_AUTHOR),
        ]

        accept_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["Keep before", "ReA", "B me", "Keep after"]
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_recorded_full_document_table_only_uno(ctx: Any, doc: Any) -> None:
    """Recorded full_document on a table-only body keeps the trailing paragraph Standard on Reject."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    def _seed_table_only() -> None:
        save({flag: "off"})
        doc.setPropertyValue("RecordChanges", False)
        res = ApplyDocumentContent().execute(
            tctx, target="full_document", content=["<table><tr><td>Old</td></tr></table>"]
        )
        assert res.get("status") == "ok", res

    try:
        _seed_table_only()
        save({flag: "record"})
        res = ApplyDocumentContent().execute(tctx, target="full_document", content=["<h1>New heading</h1>"])
        assert res.get("status") == "ok", res
        reject_all_changes(doc, ctx)
        shape = body_shape(doc.getText())
        assert shape[0] == ("TABLE", ""), shape
        assert shape[-1] == ("Standard", ""), shape

        _seed_table_only()
        save({flag: "record"})
        res = ApplyDocumentContent().execute(tctx, target="full_document", content=["<h1>New heading</h1>"])
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
        assert body_shape(doc.getText()) == [("Standard", ""), ("Heading 1", "New heading")]
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


# 13 shape cases x untracked, record + accept-all, and record + reject-all (plus 2 ODF save/reload
# round trips) on a fresh (reuse=False) document; needs headroom above the 30 s CI default.
@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
@roundtrip
def test_recorded_whole_paragraph_shapes_and_roundtrip_uno(ctx: Any, doc: Any) -> None:
    """Whole-paragraph replace shapes preserve page breaks, styles, numbering, and ODF round-trip."""
    import os
    import tempfile
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    def _snap() -> list[tuple[Any, ...]]:
        out: list[tuple[Any, ...]] = []
        enum = doc.getText().createEnumeration()
        while enum_has_more(enum):
            el = enum.nextElement()
            if el.supportsService("com.sun.star.text.TextTable"):
                out.append(("TABLE",))
            else:
                out.append((
                    el.getString(),
                    str(el.getPropertyValue("ParaStyleName")),
                    bool(el.getPropertyValue("NumberingIsNumber")),
                    str(el.getPropertyValue("ListLabelString") or ""),
                    str(el.getPropertyValue("BreakType").value),
                    str(el.getPropertyValue("PageDescName") or ""),
                    bool(el.getPropertyValue("ParaIsHyphenation")),
                    int(el.getPropertyValue("ParaOrphans")),
                    str(el.getPropertyValue("CharFontName") or ""),
                    float(el.getPropertyValue("CharHeight") or 0.0),
                ))
        return out

    def _apply_base(html: str) -> None:
        save({flag: "off"})
        accept_all_changes(doc, ctx)
        doc.setPropertyValue("RecordChanges", False)
        res = ApplyDocumentContent().execute(tctx, target="full_document", content=[html])
        assert res.get("status") == "ok", res

    def _seed_page_break_follower() -> None:
        _apply_base('<p>First</p><p>Middle</p><p data-lo-para="page-break-before:always">After</p>')

    def _seed_alice_insert_heading() -> None:
        _apply_base("<p>Intro</p><h1>Head</h1><p>Body</p>")
        doc.setPropertyValue("RecordChanges", True)
        text = doc.getText()
        cur = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
        cur.goRight(2, False)
        text.insertString(cur, "mid ", False)
        doc.setPropertyValue("RecordChanges", False)

    def _seed_second_para_in_list() -> None:
        _apply_base("<ol><li>Item 1</li><li>Item 2</li></ol>")
        text = doc.getText()
        p2 = body_paragraphs(text)[1]
        cur = text.createTextCursorByRange(p2.getStart())
        cur.setPropertyValue("NumberingIsNumber", False)

    def _seed_before_heading() -> None:
        _apply_base("<p>First</p><p>Clause</p><h1>Heading</h1>")

    def _seed_last_list_item() -> None:
        _apply_base("<ol><li>One</li><li>Two</li></ol><p>Outro</p>")

    def _seed_last_list_before_table() -> None:
        _apply_base("<ol><li>One</li><li>Two</li></ol><table><tr><td>Cell</td></tr></table>")

    def _seed_numbered_justified() -> None:
        _apply_base("<p>Plain</p><p>Target clause</p>")
        text = doc.getText()
        cur = text.createTextCursorByRange(body_paragraphs(text)[1])
        cur.setPropertyValue("NumberingStyleName", "Numbering 123")
        cur.setPropertyValue("ParaAdjust", PARA_ADJUST_BLOCK)

    def _seed_first_heading() -> None:
        _apply_base("<h1>First</h1><p>Second</p>")

    def _seed_alice_struck_prev_break() -> None:
        _apply_base("<p>One</p><p>Two</p><p>Three</p>")
        doc.setPropertyValue("RecordChanges", True)
        text = doc.getText()
        cur = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
        assert cur.goLeft(1, True)
        cur.setString("")
        doc.setPropertyValue("RecordChanges", False)

    def _seed_hyphenation_orphans_predecessor() -> None:
        _apply_base("<p>Lead</p><p>Target</p><p>Tail</p>")
        text = doc.getText()
        cur = text.createTextCursorByRange(body_paragraphs(text)[0])
        cur.setPropertyValue("ParaIsHyphenation", False)
        cur.setPropertyValue("ParaOrphans", 3)

    def _seed_replaced_para_page_break() -> None:
        _apply_base('<p>A</p><p data-lo-para="page-break-before:always">Clause</p><p>B</p>')

    def _seed_heading_plus_direct_font() -> None:
        _apply_base("<h2>Title</h2><p>Body</p>")
        text = doc.getText()
        cur = text.createTextCursorByRange(body_paragraphs(text)[1])
        cur.setPropertyValue("CharFontName", "Times New Roman")
        cur.setPropertyValue("CharHeight", 12.0)

    cases = [
        ("page_break_follower", _seed_page_break_follower, "Middle", "<p>New</p>", False),
        ("alice_insert_heading", _seed_alice_insert_heading, "Hemid ad", "<p>New</p>", False),
        ("second_para_in_list", _seed_second_para_in_list, "Item 2", "<p>New</p>", False),
        ("odf_store_before_heading", _seed_before_heading, "Clause", "<p>New</p>", True),
        ("odf_store_last_list_item", _seed_last_list_item, "Two", "<p>New</p>", True),
        ("last_list_before_table", _seed_last_list_before_table, "Two", "<p>New</p>", False),
        ("numbered_justified", _seed_numbered_justified, "Target clause", "<p>New clause</p>", False),
        ("first_para_heading", _seed_first_heading, "First", "<h1>New</h1>", False),
        ("alice_struck_prev_break", _seed_alice_struck_prev_break, "Two", "<p>New</p>", False),
        ("hyphenation_orphans_predecessor", _seed_hyphenation_orphans_predecessor, "Target", "<p>New</p>", False),
        ("replaced_para_page_break", _seed_replaced_para_page_break, "Clause", "<p>New</p>", False),
        ("heading_plus_direct_font", _seed_heading_plus_direct_font, "Body", "<p>New body</p>", False),
        ("wrapped_table_middle", _seed_before_heading, "Clause", "<div><table><tr><td>X</td></tr></table></div>", False),
    ]

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            for name, seeder, old_text, new_html, store_odf in cases:
                seeder()
                if name == "alice_insert_heading":
                    accept_all_changes(doc, ctx)
                save({flag: "off"})
                res = ApplyDocumentContent().execute(tctx, target="search", old_content=old_text, content=[new_html])
                assert res.get("status") == "ok", (name, "untracked", res)
                accept_all_changes(doc, ctx)
                untracked = _snap()

                seeder()
                reject_all_changes(doc, ctx)
                reject_ref = _snap()

                # Record -> Accept
                seeder()
                seed_snap = _snap()
                save({flag: "record"})
                res = ApplyDocumentContent().execute(tctx, target="search", old_content=old_text, content=[new_html])
                assert res.get("status") == "ok", (name, "record", res)
                accept_all_changes(doc, ctx)
                assert _snap() == untracked, (name, "accept", _snap(), untracked)

                # Record -> (optional ODF store) -> Reject
                seeder()
                save({flag: "record"})
                res = ApplyDocumentContent().execute(tctx, target="search", old_content=old_text, content=[new_html])
                assert res.get("status") == "ok", (name, "reject", res)
                if store_odf:
                    pv = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
                    pv.Name = "FilterName"
                    pv.Value = "writer8"
                    doc.storeToURL(uno.systemPathToFileUrl(os.path.join(tmpdir, f"{name}.odt")), (pv,))
                reject_all_changes(doc, ctx)
                assert _snap() == reject_ref, (name, "reject", _snap(), reject_ref)

                # Record -> one Undo
                seeder()
                save({flag: "record"})
                res = ApplyDocumentContent().execute(tctx, target="search", old_content=old_text, content=[new_html])
                assert res.get("status") == "ok", (name, "undo", res)
                doc.getUndoManager().undo()
                assert _snap() == seed_snap, (name, "undo", _snap(), seed_snap)

            # Review Off with RecordChanges on when the predecessor break is not pending.
            _apply_base("<p>Para one.</p><p>Para two.</p>")
            seed_snap = _snap()
            doc.setPropertyValue("RecordChanges", True)
            res = ApplyDocumentContent().execute(tctx, target="search", old_content="Para two.", content=["<p>New two.</p>"])
            assert res.get("status") == "ok", ("review_off_record", res)
            reject_all_changes(doc, ctx)
            assert _snap() == seed_snap, ("review_off_record_reject", _snap(), seed_snap)
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
@roundtrip
def test_recorded_all_matches_over_touching_matches_accepts_every_replacement_uno(ctx: Any, doc: Any) -> None:
    """Three or more touching matches each sit next to the previous change's review anchor."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    cases = [
        ("Pay 1000 by 2020.", "0", "Pay 1999 by 2929.", ["9"]),
        ("Say foofoofoo bar.", "foo", "Say quxquxqux bar.", ["qux"]),
        ("Say foofoo bar.", "foo", "Say quxqux bar.", "qux"),
    ]
    try:
        save({flag: "record"})
        for original, old, accepted, content in cases:
            for resolve, want in ((accept_all_changes, accepted), (reject_all_changes, original)):
                reset_body(doc, ctx, original)
                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx),
                    target="search", old_content=old, content=content, all_matches=True,
                )
                assert res.get("status") == "ok", res
                resolve(doc, ctx)
                assert body_texts(doc.getText()) == [want], (original, content, resolve.__name__)
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_over_user_bookmark_keeps_it_on_reject_uno(ctx: Any, doc: Any) -> None:
    """A user's bookmark inside a recorded replace is back in place after Reject All."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    text = doc.getText()

    def seed(expand: bool) -> None:
        reset_body(doc, ctx, "Call the client today.")
        bookmarks = doc.getBookmarks()
        for name in bookmarks.getElementNames():
            bookmarks.getByName(name).dispose()
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(9, False)  # start of "client"
        cur.goRight(6 if expand else 3, expand)  # the whole word, or the point after "cli"
        mark = doc.createInstance("com.sun.star.text.Bookmark")
        mark.setName("UserMark")
        text.insertTextContent(cur, mark, expand)

    def mark_offset_and_text() -> tuple[int, str] | None:
        bookmarks = doc.getBookmarks()
        if not bookmarks.hasByName("UserMark"):
            return None
        anchor = bookmarks.getByName("UserMark").getAnchor()
        before = text.createTextCursor()
        before.gotoStart(False)
        before.gotoRange(anchor.getStart(), True)
        return len(before.getString()), anchor.getString()

    try:
        save({flag: "record"})
        for expand, kept in ((False, (12, "")), (True, (9, "client"))):
            for resolve in (accept_all_changes, reject_all_changes):
                seed(expand)
                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx),
                    target="search", old_content="client", content=["customer"],
                )
                assert res.get("status") == "ok", res
                resolve(doc, ctx)
                if resolve is reject_all_changes:
                    assert body_texts(text) == ["Call the client today."]
                    assert mark_offset_and_text() == kept, expand
                else:
                    assert body_texts(text) == ["Call the customer today."]
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_recorded_inline_replace_across_list_items_undoes_in_one_step_uno(ctx: Any, doc: Any) -> None:
    """One Undo of a recorded inline replace that spans two list items keeps every item in its list."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    text = doc.getText()

    def items() -> list[tuple[str, bool, str]]:
        return [
            (p.getString(), bool(p.getPropertyValue("NumberingIsNumber")), str(p.getPropertyValue("ListLabelString")))
            for p in body_paragraphs(text)
        ]

    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    try:
        for mode, user_records in (("record", False), ("off", True)):
            doc.setPropertyValue("RecordChanges", False)
            text.setString("")
            cursor = text.createTextCursor()
            for i, item in enumerate(("Apple", "Banana", "Cherry", "Damson")):
                if i:
                    text.insertControlCharacter(cursor, 0, False)  # PARAGRAPH_BREAK
                text.insertString(cursor, item, False)
            whole = text.createTextCursor()
            whole.gotoStart(False)
            whole.gotoEnd(True)
            whole.setPropertyValue("NumberingStyleName", "Numbering 123")
            before = items()
            doc.getUndoManager().clear()

            save({flag: mode})
            doc.setPropertyValue("RecordChanges", user_records)
            try:
                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx),
                    target="search", start_anchor="Banana", end_anchor="Cherry", content="<b>Berry mix</b>",
                )
            finally:
                doc.setPropertyValue("RecordChanges", False)
                save({flag: prev})
            assert res["status"] == "ok", res
            assert doc.getRedlines().getCount() > 0

            doc.getUndoManager().undo()

            assert items() == before, mode
            assert doc.getRedlines().getCount() == 0, mode
    finally:
        save({flag: prev})


@native_test
@with_native_doc("writer")
@roundtrip
def test_data_uri_image_imports_as_picture_uno(ctx: Any, doc: Any) -> None:
    """Data-URI images past the 256-char tag limit must import as graphics, not literal text."""
    import base64

    from plugin.tests.testing_utils import TestingFactory, logo_32_path
    from plugin.writer.apply_document_content import ApplyDocumentContent

    with open(logo_32_path(), "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode("ascii")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    html = f'<p>Pic: <img src="data:image/png;base64,{b64}" width="32" height="32" alt="x"/></p>'
    res = ApplyDocumentContent().execute(tool_ctx, target="end", content=html)
    assert res.get("status") == "ok", res
    assert doc.getGraphicObjects().getCount() == 1
    assert "<img" not in doc.getText().getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_bare_data_uri_image_imports_as_picture_uno(ctx: Any, doc: Any) -> None:
    """A bare data-URI <img> without a wrapping <p> must still take the HTML import path."""
    import base64

    from plugin.tests.testing_utils import TestingFactory, logo_32_path
    from plugin.writer.apply_document_content import ApplyDocumentContent

    with open(logo_32_path(), "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode("ascii")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    html = f'<img src="data:image/png;base64,{b64}" width="32" height="32"/>'
    res = ApplyDocumentContent().execute(tool_ctx, target="end", content=html)
    assert res.get("status") == "ok", res
    assert doc.getGraphicObjects().getCount() == 1
    assert "<img" not in doc.getText().getString()


@native_test
@with_native_doc("writer")
def test_space_round_trip_restores_ordinary_spaces_and_keeps_nbsp_uno(ctx: Any, doc: Any) -> None:
    """Leading spaces and double spaces round-trip as ordinary spaces while standalone nbsp stays."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    expected_paras = [
        "Text  two spaces.",
        "Text   three spaces.",
        " Leading one.",
        "  Leading two.",
        "Keep\xa0nbsp here",
        "Trailing  ",
    ]

    def _seed() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        for idx, line in enumerate(expected_paras):
            if idx > 0:
                text.insertControlCharacter(cur, 0, False)
            text.insertString(cur, line, False)

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()

    for record in (False, True):
        _seed()
        got = get_tool.execute(tctx, scope="full")
        assert got.get("status") == "ok", got

        doc.setPropertyValue("RecordChanges", record)
        try:
            res = apply_tool.execute(tctx, target="full_document", content=got["content"])
            assert res.get("status") == "ok", res
            if record:
                accept_all_changes(doc, ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        actual = body_texts(doc.getText())
        # Tracked full_document replace leaves a known trailing empty leftover paragraph after Accept All.
        expected = [*expected_paras, ""] if record else expected_paras
        assert actual == expected, (record, actual)

    # Empty heading and bare <li> fillers must also survive import without leaving nbsp.
    res = apply_tool.execute(
        tctx,
        target="full_document",
        content="<h1>\xa0</h1><ul><li>\xa0</li></ul><p>After.</p>",
    )
    assert res.get("status") == "ok", res
    actual_empty = body_texts(doc.getText())
    assert actual_empty == ["", "", "After."], actual_empty


@native_test
@with_native_doc("writer")
def test_space_normalization_across_inline_header_table_and_bounds_uno(ctx: Any, doc: Any) -> None:
    """Pin inline search/insert, header write, leading table at end, range bounds, and Delete-redline guard."""
    from plugin.doc.text_helpers import iter_elements
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.html_replace import replace_xtext_with_html

    tctx = native_writer_tool_context(doc, ctx)
    apply_tool = ApplyDocumentContent()

    def _seed_paras(*lines: str) -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        for idx, line in enumerate(lines):
            if idx > 0:
                text.insertControlCharacter(cur, 0, False)
            text.insertString(cur, line, False)

    # 1. Inline search replace (replace_single_range_with_content inline branch) + in-paragraph bounds:
    # prefix "Keep \xa0this." and suffix "end \xa0here" in the same host paragraph must stay untouched.
    _seed_paras("Keep \xa0this. Term ends.  The Buyer end \xa0here")
    res = apply_tool.execute(
        tctx,
        target="search",
        old_content="Term ends.  The",
        content="<b>Term</b> ends. \xa0The",
    )
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["Keep \xa0this. Term ends.  The Buyer end \xa0here"], body_texts(doc.getText())

    # 2. Inline insert at caret/after-match (insert_inline_at_cursor) also respects in-paragraph bounds:
    res = apply_tool.execute(
        tctx,
        target="search",
        old_content="Buyer",
        position="after",
        content=" <i>shall</i> \xa0pay",
    )
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["Keep \xa0this. Term ends.  The Buyer shall  pay end \xa0here"]

    # 3. Leading table at end (insert_mixed_or_plain_html with start_anchor before table drop):
    res = apply_tool.execute(
        tctx,
        target="end",
        content="<table><tr><td><p>Cell \xa0two.</p></td></tr></table><p>Tail \xa0two.</p>",
    )
    assert res.get("status") == "ok", res
    tables = doc.getTextTables()
    assert tables.getCount() == 1
    assert tables.getByIndex(0).getCellByName("A1").getString() == "Cell  two."
    assert body_texts(doc.getText()) == ["Keep \xa0this. Term ends.  The Buyer shall  pay end \xa0here", "Tail  two."]

    # 3b. Leading table under full_document (start_anchor is None; Finding 1):
    res = apply_tool.execute(
        tctx,
        target="full_document",
        content="<table><tr><td><p>Party \xa0A</p></td></tr></table><p>Body \xa0two.</p>",
    )
    assert res.get("status") == "ok", res
    tables = doc.getTextTables()
    assert tables.getCount() == 1
    assert tables.getByIndex(0).getCellByName("A1").getString() == "Party  A"
    assert body_texts(doc.getText()) == ["Body  two."]

    # 4. Header write via replace_xtext_with_html, plus tracked rewrite over an old header table (Finding 3):
    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    std_style = page_styles.getByName("Standard")
    std_style.setPropertyValue("HeaderIsOn", True)
    header = std_style.getPropertyValue("HeaderText")
    replace_xtext_with_html(
        header,
        "<table><tr><td><p>Old \xa0cell</p></td></tr></table><p>Tail</p>",
        model=doc,
    )
    header_tbl = next(el for el in iter_elements(header.createEnumeration()) if el.supportsService("com.sun.star.text.TextTable"))
    header_tbl.getCellByName("A1").setString("Old \xa0cell")
    doc.setPropertyValue("RecordChanges", True)
    try:
        replace_xtext_with_html(
            header,
            "<p>\xa0Lead \xa0header.</p><p>Keep\xa0nbsp</p>",
            model=doc,
        )
        assert body_texts(header)[:2] == [" Lead  header.", "Keep\xa0nbsp"]
        reject_all_changes(doc, ctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)
    restored_tbl = next(el for el in iter_elements(header.createEnumeration()) if el.supportsService("com.sun.star.text.TextTable"))
    assert restored_tbl.getCellByName("A1").getString() == "Old \xa0cell"

    # 5. Recording-on two-paragraph partial block replace over struck "ends. \xa0The" / "Buyer \xa0here" (Finding 2):
    _seed_paras("Prefix ends. \xa0The", "Buyer \xa0here")
    sel_cur = doc.getText().createTextCursor()
    sel_cur.gotoStart(False)
    sel_cur.goRight(len("Prefix "), False)
    sel_cur.gotoEnd(True)
    doc.getCurrentController().select(sel_cur)
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = apply_tool.execute(
            tctx,
            target="selection",
            content="<p>New \xa0block.</p>",
        )
        assert res.get("status") == "ok", res
        reject_all_changes(doc, ctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert body_texts(doc.getText()) == ["Prefix ends. \xa0The", "Buyer \xa0here"]


@native_test
@with_native_doc("writer")
@roundtrip
def test_tab_round_trip_in_span_and_heading_uno(ctx: Any, doc: Any) -> None:
    """Tabs exported via common/body.xsl:69 map back to '\\t' on read and survive HTML/plain write-back."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Before ", False)
    cur.setPropertyValue("CharWeight", 150.0)
    text.insertString(cur, "BoldA\tBoldB", False)
    cur.setPropertyValue("CharWeight", 100.0)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Heading 2")
    text.insertString(cur, "HeadA\tHeadB", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Pre ", False)
    cur.setPropertyValue("CharWeight", 150.0)
    text.insertString(cur, "Col1\t\tCol3", False)
    cur.setPropertyValue("CharWeight", 100.0)

    tctx = native_writer_tool_context(doc, ctx)
    got = GetDocumentContent().execute(tctx, scope="full")
    assert got.get("status") == "ok", got
    content = got["content"]
    assert "\xa0 " * 4 not in content, content
    assert "BoldA\tBoldB" in content, content
    assert "HeadA\tHeadB" in content, content
    assert "Col1\t\tCol3" in content, content

    write_res = ApplyDocumentContent().execute(tctx, target="full_document", content=content)
    assert write_res.get("status") == "ok", write_res
    assert body_texts(doc.getText()) == ["Before BoldA\tBoldB", "HeadA\tHeadB", "Pre Col1\t\tCol3"]

    rep_res = ApplyDocumentContent().execute(
        tctx, target="search", old_content="BoldA\tBoldB", content="BoldA\tUpdatedB"
    )
    assert rep_res.get("status") == "ok", rep_res
    assert body_texts(doc.getText())[0] == "Before BoldA\tUpdatedB"


@native_test
@with_native_doc("writer")
def test_plain_text_inline_insert_and_search_replace_normalize_nbsp_uno(ctx: Any, doc: Any) -> None:
    """Plain-text insert_inline_at_cursor and literal search replace apply the nbsp_space_offsets rule."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from tests.writer.doc_builders import accept_all_changes

    tctx = native_writer_tool_context(doc, ctx)
    apply_tool = ApplyDocumentContent()

    def _seed(line: str) -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        text.insertString(text.createTextCursor(), line, False)

    for record in (False, True):
        # 1. Literal search replace (use_preserve / setString / replace_preserving_format):
        _seed("Alpha old Section 4.\xa0 The end")
        doc.setPropertyValue("RecordChanges", record)
        try:
            res = apply_tool.execute(
                tctx,
                target="search",
                old_content="old",
                content="new \xa0spaces and\xa0nbsp",
            )
            assert res.get("status") == "ok", res

            # 2. Plain-text inline insert (insert_inline_at_cursor without HTML import):
            res2 = apply_tool.execute(
                tctx,
                target="search",
                old_content="end",
                position="after",
                content=" \xa0tail\xa0keep",
            )
            assert res2.get("status") == "ok", res2
            if record:
                accept_all_changes(doc, ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        assert body_texts(doc.getText()) == [
            "Alpha new  spaces and\xa0nbsp Section 4.\xa0 The end  tail\xa0keep"
        ]

    # 3. Replacing ordinary double-space with echoed " \xa0" is a no-op under RecordChanges:
    _seed("Text  two spaces.")
    doc.setPropertyValue("RecordChanges", True)
    try:
        noop = apply_tool.execute(
            tctx, target="search", old_content="Text  two spaces.", content="Text \xa0two spaces."
        )
        assert noop.get("status") == "ok", noop
        assert doc.getRedlines().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert body_texts(doc.getText()) == ["Text  two spaces."]

    # 4. Echoing real leading NBSPs unchanged while editing another word keeps those NBSPs untouched:
    for record in (False, True):
        _seed("\xa0\xa0By: Alice")
        doc.setPropertyValue("RecordChanges", record)
        try:
            kept = apply_tool.execute(
                tctx, target="search", old_content="\xa0\xa0By: Alice", content="\xa0\xa0By: Bob"
            )
            assert kept.get("status") == "ok", kept
            if record:
                accept_all_changes(doc, ctx)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        assert body_texts(doc.getText()) == ["\xa0\xa0By: Bob"]


@native_test
@with_native_doc("writer", reuse=False)
def test_plain_replace_across_comment_keeps_alignment_and_comment_uno(ctx: Any, doc: Any) -> None:
    """Plain search replace across a point or range comment stays aligned and refuses crossing an anchor."""
    from plugin.writer.apply_document_content import ApplyDocumentContent

    sent = "The Supplier shall deliver the Goods to the Buyer within ten days."
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    def _annotation_count() -> int:
        count = 0
        e = doc.getTextFields().createEnumeration()
        while enum_has_more(e):
            if e.nextElement().supportsService("com.sun.star.text.textfield.Annotation"):
                count += 1
        return count

    def _seed_point() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString(sent)
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("The Supplier"), False)
        ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
        ann.setPropertyValue("Author", "Reviewer")
        ann.setPropertyValue("Content", "Check party")
        text.insertTextContent(cur, ann, False)

    # Point comment: edit after, far after, and right before the anchor.
    _seed_point()
    res = tool.execute(tctx, target="search", old_content="Supplier shall deliver", content="Supplier must deliver")
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["The Supplier must deliver the Goods to the Buyer within ten days."]
    assert _annotation_count() == 1

    _seed_point()
    res = tool.execute(tctx, target="search", old_content=sent, content=sent.replace("ten", "thirty"))
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["The Supplier shall deliver the Goods to the Buyer within thirty days."]
    assert _annotation_count() == 1

    _seed_point()
    res = tool.execute(tctx, target="search", old_content="The Supplier shall", content="The Vendor shall")
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["The Vendor shall deliver the Goods to the Buyer within ten days."]
    assert _annotation_count() == 1

    # Range comment on "shall deliver": edit after, inside, and crossing the end anchor.
    def _seed_range() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString(sent)
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("The Supplier "), False)
        cur.goRight(len("shall deliver"), True)
        ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
        ann.setPropertyValue("Author", "Reviewer")
        ann.setPropertyValue("Content", "Check verb")
        text.insertTextContent(cur, ann, True)

    _seed_range()
    res = tool.execute(tctx, target="search", old_content=sent, content=sent.replace("ten", "thirty"))
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["The Supplier shall deliver the Goods to the Buyer within thirty days."]
    assert _annotation_count() == 1

    _seed_range()
    res = tool.execute(tctx, target="search", old_content="shall deliver", content="must deliver")
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["The Supplier must deliver the Goods to the Buyer within ten days."]
    assert _annotation_count() == 1

    _seed_range()
    ref = tool.execute(
        tctx,
        target="search",
        old_content="The Supplier shall deliver the Goods",
        content="The Supplier acts",
    )
    assert ref.get("status") == "error", ref
    assert ref.get("code") == "OBJECT_IN_REPLACE_RANGE", ref
    assert "Annotation" in ref.get("message", ""), ref
    assert body_texts(doc.getText()) == [sent]
    assert _annotation_count() == 1


@native_test(timeout=120)
@with_native_doc("writer", reuse=False)
def test_first_paragraph_style_does_not_stamp_following_paragraphs_uno(ctx: Any, doc: Any) -> None:
    """Starting paragraph style size, slant, colour, and alignment do not stamp onto following paragraphs (PARAGRAPH-04)."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    lead_style = doc.createInstance("com.sun.star.style.ParagraphStyle")
    fam.insertByName("Big Lead", lead_style)
    lead_style.setParentStyle("Standard")
    lead_style.setPropertyValue("FollowStyle", "Big Lead")
    lead_style.setPropertyValue("CharHeight", 20.0)
    lead_style.setPropertyValue("CharPosture", ITALIC)
    lead_style.setPropertyValue("CharColor", 0x336699)
    lead_style.setPropertyValue("ParaAdjust", 3)

    tb_style = fam.getByName("Text body")
    tb_height = float(tb_style.getPropertyValue("CharHeight"))
    std_style = fam.getByName("Standard")
    std_height = float(std_style.getPropertyValue("CharHeight"))

    def _seed_lead_body() -> None:
        doc.setPropertyValue("RecordChanges", False)
        seed_styled_body(
            doc,
            [
                ("Text body", "Intro plain."),
                ("Big Lead", "Lead paragraph."),
                ("Text body", "Middle body."),
                ("Standard", "Third body."),
                ("Text body", "Outro plain."),
            ],
        )

    def _assert_clean_body_para(para: Any, expected_style: str, expected_height: float) -> None:
        assert para.getPropertyValue("ParaStyleName") == expected_style
        assert para.getPropertyState("ParaAdjust").value != "DIRECT_VALUE"
        assert para.getPropertyState("CharHeight").value != "DIRECT_VALUE"
        assert para.getPropertyState("CharPosture").value != "DIRECT_VALUE"
        assert para.getPropertyState("CharColor").value != "DIRECT_VALUE"
        assert float(para.getPropertyValue("CharHeight")) == expected_height
        assert para.getPropertyValue("CharPosture") == SLANT_NONE
        assert int(para.getPropertyValue("CharColor")) == -1

    try:
        save({flag: "off"})
        # 1. full_document starting on Big Lead (FollowStyle == Big Lead) with deliberate <i> inside Text body.
        seed_styled_body(
            doc,
            [
                ("Big Lead", "Lead paragraph."),
                ("Text body", "Body one."),
                ("Standard", "Body two."),
            ],
        )
        res = ApplyDocumentContent().execute(
            tctx,
            target="full_document",
            content=(
                '<p data-lo-style="BigLead">Lead paragraph.</p>'
                '<p data-lo-style="Textbody">Plain <i>italic</i> tail.</p>'
                '<p data-lo-style="Standard">Body two.</p>'
            ),
        )
        assert res.get("status") == "ok", res
        paras = body_paragraphs(doc.getText())
        assert [p.getString() for p in paras] == ["Lead paragraph.", "Plain italic tail.", "Body two."]
        assert paras[0].getPropertyValue("ParaStyleName") == "Big Lead"
        # Para 2 keeps deliberate italic run while Plain / tail stay regular, uncoloured, normal height.
        runs = [
            (
                r.getString(),
                float(r.getPropertyValue("CharHeight")),
                r.getPropertyValue("CharPosture"),
                int(r.getPropertyValue("CharColor")),
            )
            for r in iter_elements(paras[1].createEnumeration())
            if r.getPropertyValue("TextPortionType") == "Text" and r.getString()
        ]
        assert runs == [
            ("Plain ", tb_height, SLANT_NONE, -1),
            ("italic", tb_height, ITALIC, -1),
            (" tail.", tb_height, SLANT_NONE, -1),
        ], runs
        assert paras[1].getPropertyState("ParaAdjust").value != "DIRECT_VALUE"
        _assert_clean_body_para(paras[2], "Standard", std_height)

        # 2. Multi-paragraph target="search" starting on Big Lead (both untracked and recorded + Accept).
        for record in (False, True):
            _seed_lead_body()
            doc.setPropertyValue("RecordChanges", record)
            res2 = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content="Lead paragraph.\nMiddle body.\nThird body.",
                content=[
                    '<p data-lo-style="BigLead">Lead paragraph.</p>',
                    '<p data-lo-style="Textbody">Middle body.</p>',
                    '<p data-lo-style="Standard">Third body.</p>',
                ],
            )
            assert res2.get("status") == "ok", (record, res2)
            if record:
                accept_all_changes(doc, ctx)
            paras2 = body_paragraphs(doc.getText())
            assert [p.getString() for p in paras2] == [
                "Intro plain.",
                "Lead paragraph.",
                "Middle body.",
                "Third body.",
                "Outro plain.",
            ]
            assert paras2[1].getPropertyValue("ParaStyleName") == "Big Lead"
            _assert_clean_body_para(paras2[2], "Text body", tb_height)
            _assert_clean_body_para(paras2[3], "Standard", std_height)

        # 3. Customized Standard style itself does not stamp CharHeight onto Heading 1.
        doc.setPropertyValue("RecordChanges", False)
        h1_height = float(fam.getByName("Heading 1").getPropertyValue("CharHeight"))
        std_style.setPropertyValue("CharHeight", 20.0)
        seed_styled_body(doc, [("Standard", "Old body.")])
        res3 = ApplyDocumentContent().execute(
            tctx,
            target="full_document",
            content="<h1>Head One</h1><p>Body one.</p>",
        )
        assert res3.get("status") == "ok", res3
        paras3 = body_paragraphs(doc.getText())
        assert paras3[0].getPropertyValue("ParaStyleName") == "Heading 1"
        assert paras3[0].getPropertyState("CharHeight").value != "DIRECT_VALUE"
        assert float(paras3[0].getPropertyValue("CharHeight")) == h1_height

        # 4. Multi-block whole-paragraph replace keeps host language and direct uniform font.
        std_style.setPropertyValue("CharHeight", std_height)
        seed_styled_body(doc, [("Standard", "Lead clause."), ("Standard", "Tail clause.")])
        p_lead = body_paragraphs(doc.getText())[0]
        lc = doc.getText().createTextCursorByRange(p_lead)
        lc.setPropertyValue("CharFontName", "DejaVu Sans")
        lc.setPropertyValue("CharHeight", 11.0)
        lc.setPropertyValue("CharLocale", Locale("de", "DE", ""))
        res4 = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="Lead clause.",
            content=["<p>Erster Absatz.</p>", "<p>Zweiter Absatz.</p>"],
        )
        assert res4.get("status") == "ok", res4
        paras4 = body_paragraphs(doc.getText())
        assert [p.getString() for p in paras4[:2]] == ["Erster Absatz.", "Zweiter Absatz."]
        for p in paras4[:2]:
            r = next(
                r for r in iter_elements(p.createEnumeration())
                if r.getPropertyValue("TextPortionType") == "Text" and r.getString()
            )
            assert str(r.getPropertyValue("CharFontName")) == "DejaVu Sans"
            assert float(r.getPropertyValue("CharHeight")) == 11.0
            assert str(r.getPropertyValue("CharLocale").Language) == "de"
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test(timeout=120)
@with_native_doc("writer", reuse=False)
def test_inline_and_partial_selection_html_replace_does_not_spread_bold_uno(ctx: Any, doc: Any) -> None:
    """Inline and partial-paragraph HTML replacements do not spread bold onto plain text (CHARACTER-09)."""
    from plugin.framework.config import get_config, save
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)

    def _seed_bold_quick(*, with_link: bool = False) -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.setAllPropertiesToDefault()
        text.insertString(cur, "The quick brown fox jumps over the lazy dog.", False)
        cur.gotoStart(False)
        cur.goRight(4, False)
        cur.goRight(5, True)
        cur.setPropertyValue("CharWeight", 150.0)
        if with_link:
            lc = text.createTextCursor()
            lc.gotoStart(False)
            lc.goRight(9, False)
            lc.goRight(6, True)
            lc.setPropertyValue("HyperLinkURL", "https://example.com")

    def _runs(para: Any) -> list[tuple[str, float]]:
        return [
            (r.getString(), float(r.getPropertyValue("CharWeight")))
            for r in iter_elements(para.createEnumeration())
            if r.getPropertyValue("TextPortionType") == "Text" and r.getString()
        ]

    try:
        save({flag: "off"})

        # 1. Search at paragraph start ending on a bold run, with an adjacent hyperlink preserved.
        _seed_bold_quick(with_link=True)
        res1 = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="The quick",
            content='The <span style="font-weight:bold">quick</span>',
        )
        assert res1.get("status") == "ok", res1
        assert "\u200b" not in doc.getText().getString()
        p0 = body_paragraphs(doc.getText())[0]
        runs1 = [
            (r.getString(), float(r.getPropertyValue("CharWeight")), str(r.getPropertyValue("HyperLinkURL") or ""))
            for r in iter_elements(p0.createEnumeration())
            if r.getPropertyValue("TextPortionType") == "Text" and r.getString()
        ]
        assert runs1[0] == ("The ", 100.0, ""), runs1
        assert runs1[1] == ("quick", 150.0, ""), runs1
        assert runs1[2] == (" brown", 100.0, "https://example.com"), runs1

        # 2. Partial selection crossing start of bold run ("e qui").
        _seed_bold_quick()
        sel = doc.getText().createTextCursor()
        sel.gotoStart(False)
        sel.goRight(2, False)
        sel.goRight(5, True)
        doc.getCurrentController().select(sel)
        res2 = ApplyDocumentContent().execute(
            tctx,
            target="selection",
            content='<p data-lo-style="Standard">e <span style="font-weight:bold">qui</span></p>',
        )
        assert res2.get("status") == "ok", res2
        assert "\u200b" not in doc.getText().getString()
        paras2 = body_paragraphs(doc.getText())
        assert len(paras2) == 1, [_runs(p) for p in paras2]
        assert _runs(paras2[0]) == [
            ("The ", 100.0),
            ("quick", 150.0),
            (" brown fox jumps over the lazy dog.", 100.0),
        ], [_runs(p) for p in paras2]

        # 3. Partial selection crossing end of bold run ("ick bro").
        _seed_bold_quick()
        sel = doc.getText().createTextCursor()
        sel.gotoStart(False)
        sel.goRight(6, False)
        sel.goRight(7, True)
        doc.getCurrentController().select(sel)
        res3 = ApplyDocumentContent().execute(
            tctx,
            target="selection",
            content='<p data-lo-style="Standard"><span style="font-weight:bold">ick</span> bro</p>',
        )
        assert res3.get("status") == "ok", res3
        assert "\u200b" not in doc.getText().getString()
        paras3 = body_paragraphs(doc.getText())
        assert len(paras3) == 1, [_runs(p) for p in paras3]
        assert _runs(paras3[0]) == [
            ("The ", 100.0),
            ("quick", 150.0),
            (" brown fox jumps over the lazy dog.", 100.0),
        ], [_runs(p) for p in paras3]

        # 4. Whole-paragraph direct font/size host (Word-origin shape): inline HTML replace keeps
        # host font/size without spreading bold onto plain text.
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        cur.setAllPropertiesToDefault()
        text.insertString(cur, "The quick brown fox.", False)
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValue("CharFontName", "DejaVu Sans")
        cur.setPropertyValue("CharHeight", 11.0)
        res4 = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="quick",
            content="<b>fast</b>",
        )
        assert res4.get("status") == "ok", res4
        assert "\u200b" not in text.getString()
        runs4 = [
            (
                r.getString(),
                str(r.getPropertyValue("CharFontName")),
                float(r.getPropertyValue("CharHeight")),
                float(r.getPropertyValue("CharWeight")),
            )
            for r in iter_elements(body_paragraphs(text)[0].createEnumeration())
            if r.getPropertyValue("TextPortionType") == "Text" and r.getString()
        ]
        assert runs4 == [
            ("The ", "DejaVu Sans", 11.0, 100.0),
            ("fast", "DejaVu Sans", 11.0, 150.0),
            (" brown fox.", "DejaVu Sans", 11.0, 100.0),
        ], runs4

        # Same host with para-start bold run: 'The ' stays regular DejaVu Sans 11, 'fast' stays bold DejaVu Sans 11.
        res5 = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="The fast",
            content='The <span style="font-weight:bold">fast</span>',
        )
        assert res5.get("status") == "ok", res5
        assert "\u200b" not in text.getString()
        runs5 = [
            (
                r.getString(),
                str(r.getPropertyValue("CharFontName")),
                float(r.getPropertyValue("CharHeight")),
                float(r.getPropertyValue("CharWeight")),
            )
            for r in iter_elements(body_paragraphs(text)[0].createEnumeration())
            if r.getPropertyValue("TextPortionType") == "Text" and r.getString()
        ]
        assert runs5 == [
            ("The ", "DejaVu Sans", 11.0, 100.0),
            ("fast", "DejaVu Sans", 11.0, 150.0),
            (" brown fox.", "DejaVu Sans", 11.0, 100.0),
        ], runs5

        # 5. Whole-paragraph inline replace (search and selection) on a direct DejaVu Sans 11 host
        # keeps host font/size while dropping partial run-local bold.
        def _runs_full(para: Any) -> list[tuple[str, str, float, float]]:
            return [
                (
                    r.getString(),
                    str(r.getPropertyValue("CharFontName")),
                    float(r.getPropertyValue("CharHeight")),
                    float(r.getPropertyValue("CharWeight")),
                )
                for r in iter_elements(para.createEnumeration())
                if r.getPropertyValue("TextPortionType") == "Text" and r.getString()
            ]

        res6 = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="The fast brown fox.",
            content="The <b>quick</b> fox.",
        )
        assert res6.get("status") == "ok", res6
        assert _runs_full(body_paragraphs(text)[0]) == [
            ("The ", "DejaVu Sans", 11.0, 100.0),
            ("quick", "DejaVu Sans", 11.0, 150.0),
            (" fox.", "DejaVu Sans", 11.0, 100.0),
        ], _runs_full(body_paragraphs(text)[0])

        sel_all = text.createTextCursor()
        sel_all.gotoStart(False)
        sel_all.gotoEnd(True)
        doc.getCurrentController().select(sel_all)
        res7 = ApplyDocumentContent().execute(
            tctx,
            target="selection",
            content="A <b>swift</b> hare.",
        )
        assert res7.get("status") == "ok", res7
        assert _runs_full(body_paragraphs(text)[0]) == [
            ("A ", "DejaVu Sans", 11.0, 100.0),
            ("swift", "DejaVu Sans", 11.0, 150.0),
            (" hare.", "DejaVu Sans", 11.0, 100.0),
        ], _runs_full(body_paragraphs(text)[0])
    finally:
        save({flag: prev})
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_empty_paragraph_in_imported_text_frame_leaves_no_wa_empty_token_uno(ctx: Any, doc: Any) -> None:
    """Empty paragraphs inside existing and newly imported text frames never retain [[WA-EMPTY:...]] tokens."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    apply_tool = ApplyDocumentContent()

    # 1. Brand-new floating <div> frame containing a blank paragraph (<p>&nbsp;</p>) and an empty table cell.
    new_frame_html = (
        '<p>Intro.</p>'
        '<div style="width:3in; float:left; position:relative; left:0cm;" id="FreshBox">'
        '<p>First line</p><p>&nbsp;</p><p>Third line</p>'
        '<table><tr><td>A1</td><td>&nbsp;</td></tr></table>'
        '</div>'
        '<p>Outro.</p>'
    )
    res = apply_tool.execute(tctx, target="full_document", content=new_frame_html)
    assert res.get("status") == "ok", res
    assert "[[WA-" not in doc.getText().getString()
    frames = doc.getTextFrames()
    assert frames.getCount() >= 1
    for name in frames.getElementNames():
        ftext = frames.getByName(name).getText().getString()
        assert "[[WA-" not in ftext, (name, ftext)

    # 2. Existing frame with a blank line round-tripped via get_content -> full_document.
    with TestingFactory.native_doc(ctx, reuse=False) as doc2:
        tctx2 = native_writer_tool_context(doc2, ctx)
        reset_body(doc2, ctx, "Host paragraph.")
        frame = doc2.createInstance("com.sun.star.text.TextFrame")
        frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
        sz = Size()
        sz.Width, sz.Height = 4000, 2000
        frame.setSize(sz)
        doc2.getText().insertTextContent(doc2.getText().getStart(), frame, False)
        frame.setName("BlankBox")
        ft = frame.getText()
        fc = ft.createTextCursor()
        ft.insertString(fc, "First line", False)
        ft.insertControlCharacter(fc, PARAGRAPH_BREAK, False)
        ft.insertControlCharacter(fc, PARAGRAPH_BREAK, False)
        ft.insertString(fc, "Third line", False)

        read = GetDocumentContent().execute(tctx2, scope="full")
        res2 = apply_tool.execute(tctx2, target="full_document", content=read["content"])
        assert res2.get("status") == "ok", res2
        restored = doc2.getTextFrames().getByName("BlankBox").getText()
        assert "[[WA-" not in restored.getString()
        assert [p.getString() for p in body_paragraphs(restored)] == ["First line", "", "Third line"]


@native_test
@with_native_doc("writer", reuse=False)
def test_paragraph_tabs_all_shapes_and_eight_leading_spaces_roundtrip_uno(ctx: Any, doc: Any) -> None:
    """Paragraph tabs (0, 1, 2, 3 stops; leading/trailing/double/after-break) round-trip and 8 leading spaces stay spaces."""
    import uno
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    def _stops(*positions: int) -> Any:
        items = []
        for pos in positions:
            ts = uno.createUnoStruct("com.sun.star.style.TabStop")
            ts.Position = pos
            ts.Alignment = uno.Enum("com.sun.star.style.TabAlign", "LEFT")
            ts.DecimalChar = "."
            ts.FillChar = " "
            items.append(ts)
        return uno.Any("[]com.sun.star.style.TabStop", tuple(items))

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    lines = [
        "Name:\tNoStops",
        "Left\tOneStop\tExtra",
        "1.1\tTwoStops\tCol3",
        "A\tThreeStops",
        "\tLeadTab",
        "Double\t\tTab",
        "TrailTab\t",
        "\t",
        "        LeadEightOnly",
        "        eight\tTabbedLine",
    ]
    for idx, line in enumerate(lines):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, line, False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Line1", False)
    text.insertControlCharacter(cur, 1, False)  # LINE_BREAK
    text.insertString(cur, "\tAfterBreak", False)

    paras = body_paragraphs(text)
    uno.invoke(paras[1], "setPropertyValue", ("ParaTabStops", _stops(4000)))
    uno.invoke(paras[2], "setPropertyValue", ("ParaTabStops", _stops(3000, 7000)))
    uno.invoke(paras[3], "setPropertyValue", ("ParaTabStops", _stops(2000, 4000, 6000)))

    expected = lines + ["Line1\n\tAfterBreak"]
    tctx = native_writer_tool_context(doc, ctx)

    # Range read of the 8-leading-spaces paragraph must not turn spaces into a tab.
    start = sum(len(s) + 1 for s in expected[:8])
    end = start + len(expected[8])
    rng = GetDocumentContent().execute(tctx, scope="range", start=start, end=end)
    assert rng.get("status") == "ok", rng
    assert "\t" not in rng["content"], rng["content"]

    full = GetDocumentContent().execute(tctx, scope="full")
    assert full.get("status") == "ok", full
    wrote = ApplyDocumentContent().execute(tctx, target="full_document", content=full["content"])
    assert wrote.get("status") == "ok", wrote
    assert body_texts(doc.getText()) == expected


@native_test
@with_native_doc("writer", reuse=False)
def test_literal_backslashes_and_trailing_empties_roundtrip_uno(ctx: Any, doc: Any) -> None:
    """Existing \\n, \\t, \\(...\\), and trailing empty paragraphs survive full_document and search writes."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    initial = [
        "C:\\new\\table.txt KEY path",
        "write \\(x\\) inline KEY tex",
        "",
        "",
    ]
    for idx, line in enumerate(initial):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        if line:
            text.insertString(cur, line, False)

    tctx = native_writer_tool_context(doc, ctx)
    got = GetDocumentContent().execute(tctx, scope="full")
    assert got.get("status") == "ok", got
    assert "C:&#92;new&#92;table.txt" in got["content"], got["content"]
    assert "&#92;(x\\)" in got["content"], got["content"]

    w1 = ApplyDocumentContent().execute(tctx, target="full_document", content=got["content"])
    assert w1.get("status") == "ok", w1
    assert body_texts(doc.getText()) == initial
    assert doc.getEmbeddedObjects().getCount() == 0

    # Plain-text search edit echoing existing escapes keeps backslashes literal and edits only KEY.
    w5_path = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="C:\\new\\table.txt KEY path",
        content="C:\\new\\table.txt NEW path",
    )
    assert w5_path.get("status") == "ok", w5_path
    w5_tex = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="write \\(x\\) inline KEY tex",
        content="write \\(x\\) inline NEW tex",
    )
    assert w5_tex.get("status") == "ok", w5_tex
    assert body_texts(doc.getText()) == [
        "C:\\new\\table.txt NEW path",
        "write \\(x\\) inline NEW tex",
        "",
        "",
    ]
    assert doc.getEmbeddedObjects().getCount() == 0


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_math_inline_spacing_delimiters_and_left_alignment_roundtrip_uno(ctx: Any, doc: Any) -> None:
    """Inline math adds no spaces across rounds, stays math after letters on range read, and keeps left alignment."""
    from plugin.tests.testing_utils import pinned_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent
    from plugin.writer.math.math_mml_convert import PARA_CENTER, insert_writer_math_formula

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "The value (", False)
    insert_writer_math_formula(doc, cur, "a^2", display_block=False)
    text.insertString(cur, ") holds.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Next value", False)
    insert_writer_math_formula(doc, cur, "b^2", display_block=False)
    text.insertString(cur, " here.", False)
    text.insertControlCharacter(cur, 0, False)
    # Left-aligned standalone formula (Standard alignment, not centered).
    insert_writer_math_formula(doc, cur, "E = m c^2", display_block=False)

    tctx = native_writer_tool_context(doc, ctx)
    adj_before = body_paragraphs(doc.getText())[2].getPropertyValue("ParaAdjust")
    assert adj_before != PARA_CENTER

    # Two full-document rounds: no spaces added inside parens, left-aligned standalone formula stays non-centered.
    for _round in range(2):
        full = GetDocumentContent().execute(tctx, scope="full")
        assert full.get("status") == "ok", full
        res = ApplyDocumentContent().execute(tctx, target="full_document", content=full["content"])
        assert res.get("status") == "ok", res
    assert body_texts(doc.getText())[0] == "The value () holds."
    assert body_paragraphs(doc.getText())[2].getPropertyValue("ParaAdjust") == adj_before
    assert doc.getEmbeddedObjects().getCount() == 3

    # Range read of "Next value<formula> here." emits \(...\) and writes back as a live Math object.
    p0_len = len(body_texts(doc.getText())[0])
    p1_text = body_texts(doc.getText())[1]
    rng = GetDocumentContent().execute(tctx, scope="range", start=p0_len + 1, end=p0_len + 1 + len(p1_text))
    assert rng.get("status") == "ok", rng
    assert r"value\(" in rng["content"], rng["content"]

    sel_cur = doc.getText().createTextCursorByRange(body_paragraphs(doc.getText())[1].getStart())
    sel_cur.gotoRange(body_paragraphs(doc.getText())[1].getEnd(), True)
    doc.getCurrentController().select(sel_cur)
    sel_ctx = pinned_writer_tool_context(doc, ctx)
    sel_got = GetDocumentContent().execute(sel_ctx, scope="selection")
    assert sel_got.get("status") == "ok", sel_got
    sel_res = ApplyDocumentContent().execute(sel_ctx, target="selection", content=sel_got["content"])
    assert sel_res.get("status") == "ok", sel_res
    assert body_texts(doc.getText())[1] == "Next value here."
    assert doc.getEmbeddedObjects().getCount() == 3


@native_test
@with_native_doc("writer", reuse=False)
def test_range_bookmarks_survive_full_search_and_selection_writeback_uno(ctx: Any, doc: Any) -> None:
    """NOTES-04 / HEADINGS-05 / ADDRESSING-09: range bookmarks and TOC targets survive W1, W2, and W6."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    doc.setPropertyValue("RecordChanges", False)
    body = doc.getText()
    cur = body.createTextCursor()
    cur.setPropertyValue("ParaStyleName", "Heading 2")
    body.insertString(cur, "Payment terms", False)
    body.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Text body")
    body.insertString(cur, "Alpha beta gamma delta.", False)
    body.insertControlCharacter(cur, 0, False)
    body.insertString(cur, "As set out in ", False)

    paras = [el for el in iter_elements(body.createEnumeration()) if el.supportsService("com.sun.star.text.Paragraph")]
    head_para, mid_para, ref_para = paras[0], paras[1], paras[2]

    # Whole-heading range bookmark _Ref777 and mid-paragraph range bookmark RangeMark.
    h_cur = body.createTextCursorByRange(head_para.getStart())
    h_cur.gotoRange(head_para.getEnd(), True)
    bm_head = doc.createInstance("com.sun.star.text.Bookmark")
    bm_head.setName("_Ref777")
    body.insertTextContent(h_cur, bm_head, True)

    m_cur = body.createTextCursorByRange(mid_para.getStart())
    m_cur.goRight(6, False)
    m_cur.goRight(10, True)
    bm_mid = doc.createInstance("com.sun.star.text.Bookmark")
    bm_mid.setName("RangeMark")
    body.insertTextContent(m_cur, bm_mid, True)

    ref_field = doc.createInstance("com.sun.star.text.textfield.GetReference")
    ref_field.setPropertyValue("ReferenceFieldSource", 2)  # BOOKMARK
    ref_field.setPropertyValue("SourceName", "_Ref777")
    ref_field.setPropertyValue("ReferenceFieldPart", 2)  # TEXT
    body.insertTextContent(ref_para.getEnd(), ref_field, False)

    # TOC creates a __RefHeading___Toc... cross-reference bookmark on the heading.
    toc = doc.createInstance("com.sun.star.text.ContentIndex")
    toc.setPropertyValue("CreateFromOutline", True)
    toc.setPropertyValue("Level", 3)
    end_cur = body.createTextCursor()
    end_cur.gotoEnd(False)
    body.insertControlCharacter(end_cur, 0, False)
    body.insertTextContent(end_cur, toc, False)
    toc.update()
    doc.getTextFields().refresh()

    def _toc_target_name() -> str:
        for p in iter_elements(body.createEnumeration()):
            if p.supportsService("com.sun.star.text.Paragraph") and p.getPropertyValue("ParaStyleName") == "Contents 2":
                for portion in iter_elements(p.createEnumeration()):
                    url = portion.getPropertyValue("HyperLinkURL")
                    if url:
                        return str(url).lstrip("#")
        raise AssertionError("TOC row for Heading 2 not found")

    toc_bm = _toc_target_name()
    assert doc.getBookmarks().hasByName(toc_bm)

    tctx = native_writer_tool_context(doc, ctx)
    get_tool = GetDocumentContent()
    apply_tool = ApplyDocumentContent()

    # 1. W2 lifted block write-back of the heading keeps _Ref777 range, GetReference text, and TOC target.
    full = get_tool.execute(tctx, scope="full")["content"]
    head_block = re.search(r"<h2\b[^>]*>.*?</h2>", full, re.DOTALL)
    assert head_block is not None, full
    assert 'data-lo-bookmark-end="_Ref777"' in head_block.group(0), head_block.group(0)
    r_w2 = apply_tool.execute(tctx, target="search", old_content="Payment terms", content=[head_block.group(0)])
    assert r_w2.get("status") == "ok", r_w2
    doc.getTextFields().refresh()
    bms = doc.getBookmarks()
    assert bms.getByName("_Ref777").getAnchor().getString() == "Payment terms"
    assert bms.hasByName(toc_bm)
    assert not any("Copy 1" in n for n in bms.getElementNames()), list(bms.getElementNames())
    assert "As set out in Payment terms" in body_texts(body)[2]

    # 2. W6 selection round-trip of the heading keeps _Ref777 range, GetReference text, and TOC target.
    live_head = next(
        el for el in iter_elements(body.createEnumeration())
        if el.supportsService("com.sun.star.text.Paragraph") and el.getString() == "Payment terms"
    )
    sel_cur = body.createTextCursorByRange(live_head.getStart())
    sel_cur.gotoRange(live_head.getEnd(), True)
    doc.getCurrentController().select(sel_cur)
    sel_html = get_tool.execute(tctx, scope="selection")["content"]
    assert 'data-lo-bookmark-end="_Ref777"' in sel_html, sel_html
    r_w6 = apply_tool.execute(tctx, target="selection", content=[sel_html])
    assert r_w6.get("status") == "ok", r_w6
    doc.getTextFields().refresh()
    assert bms.getByName("_Ref777").getAnchor().getString() == "Payment terms"
    assert bms.hasByName(toc_bm)
    assert "As set out in Payment terms" in body_texts(body)[2]

    # 3. Block rewrite that omits the bookmark anchor still preserves _Ref777 over the new heading text.
    from plugin.writer.html_replace import replace_single_range_with_content

    live_head = next(
        el for el in iter_elements(body.createEnumeration())
        if el.supportsService("com.sun.star.text.Paragraph") and el.getString() == "Payment terms"
    )
    head_cur = body.createTextCursorByRange(live_head.getStart())
    head_cur.gotoRange(live_head.getEnd(), True)
    replace_single_range_with_content(
        doc, head_cur, '<h2 data-lo-style="Heading2">Payment conditions</h2>', ctx=ctx
    )
    doc.getTextFields().refresh()
    assert bms.getByName("_Ref777").getAnchor().getString() == "Payment conditions"
    assert bms.hasByName(toc_bm)
    assert toc_bm not in list(bms.getElementNames())
    assert "As set out in Payment conditions" in body_texts(body)[2]

    # 3b. Adding a paragraph under a single-paragraph heading (omitting anchors) keeps _Ref777
    # on the heading alone and keeps the TOC target as a cross-reference bookmark.
    live_head = next(
        el for el in iter_elements(body.createEnumeration())
        if el.supportsService("com.sun.star.text.Paragraph") and el.getString() == "Payment conditions"
    )
    head_cur = body.createTextCursorByRange(live_head.getStart())
    head_cur.gotoRange(live_head.getEnd(), True)
    replace_single_range_with_content(
        doc, head_cur, '<h2 data-lo-style="Heading2">Payment conditions</h2><p>Added sentence.</p>', ctx=ctx
    )
    doc.getTextFields().refresh()
    assert bms.getByName("_Ref777").getAnchor().getString() == "Payment conditions"
    assert bms.hasByName(toc_bm)
    assert toc_bm not in list(bms.getElementNames())
    assert "As set out in Payment conditions" in body_texts(body)[3]

    # 4. W2 on mid-paragraph range bookmark preserves exact sub-paragraph span ("beta gamma").
    full2 = get_tool.execute(tctx, scope="full")["content"]
    mid_block = re.search(r"<p\b[^>]*>Alpha .*?</p>", full2, re.DOTALL)
    assert mid_block is not None and 'data-lo-bookmark-end="RangeMark"' in mid_block.group(0), full2
    r_mid = apply_tool.execute(
        tctx, target="search", old_content="Alpha beta gamma delta.", content=[mid_block.group(0)]
    )
    assert r_mid.get("status") == "ok", r_mid
    assert bms.getByName("RangeMark").getAnchor().getString() == "beta gamma"

    # 5. W1 full_document round-trip (after removing TOC and GetReference field) preserves both range bookmarks.
    toc.dispose()
    for tf in iter_elements(doc.getTextFields().createEnumeration()):
        tf.dispose()
    full3 = get_tool.execute(tctx, scope="full")["content"]
    r_w1 = apply_tool.execute(tctx, target="full_document", content=[full3])
    assert r_w1.get("status") == "ok", r_w1
    assert bms.getByName("_Ref777").getAnchor().getString() == "Payment conditions"
    assert bms.getByName("RangeMark").getAnchor().getString() == "beta gamma"


@native_test
@with_native_doc("writer", reuse=False)
def test_list_numbered_headings_mint_no_export_bookmarks_uno(ctx: Any, doc: Any) -> None:
    """HEADINGS-17: writing back list-numbered headings creates no a_<number>__<title> bookmarks."""
    from pathlib import Path
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent
    from tests.writer import corpus_fixture as cf

    word_styles = (
        '<w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/><w:lang w:val="en-US"/></w:rPr></w:rPrDefault></w:docDefaults>'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
        '<w:pPr><w:outlineLvl w:val="0"/></w:pPr><w:rPr><w:b/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
        '<w:pPr><w:outlineLvl w:val="1"/></w:pPr><w:rPr><w:b/></w:rPr></w:style>'
    )
    word_numbering = (
        '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="multilevel"/>'
        '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>'
        '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/></w:lvl>'
        "</w:abstractNum>"
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
    )

    def _num(lvl: int) -> str:
        return f'<w:numPr><w:ilvl w:val="{lvl}"/><w:numId w:val="1"/></w:numPr>'

    body_xml = (
        cf.para(cf.run("Definitions"), "Heading1", _num(0))
        + cf.para(cf.run("Meaning of terms"), "Heading2", _num(1))
        + cf.para(cf.run("Body one."))
        + cf.para(cf.run("Services"), "Heading1", _num(0))
        + cf.para(cf.run("Body two."))
    )

    loaded = None
    with tempfile.TemporaryDirectory() as tmp:
        docx_path = Path(tmp) / "list_headings.docx"
        cf.write_docx(docx_path, body_xml, styles=word_styles, numbering=word_numbering)
        desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
        hidden = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
        hidden.Name = "Hidden"
        hidden.Value = True
        try:
            loaded = desktop.loadComponentFromURL(uno.systemPathToFileUrl(str(docx_path)), "_blank", 0, (hidden,))
            loaded.setPropertyValue("RecordChanges", False)
            lctx = native_writer_tool_context(loaded, ctx)
            get_tool = GetDocumentContent()
            apply_tool = ApplyDocumentContent()

            full = get_tool.execute(lctx, scope="full")["content"]
            svc_block = re.search(r"<h1\b[^>]*>(?:(?!</h1>).)*?Services.*?</h1>", full, re.DOTALL)
            assert svc_block is not None, full
            before_texts = body_texts(loaded.getText())

            r_w2 = apply_tool.execute(lctx, target="search", old_content="Services", content=[svc_block.group(0)])
            assert r_w2.get("status") == "ok", r_w2
            assert body_texts(loaded.getText()) == before_texts
            assert list(loaded.getBookmarks().getElementNames()) == []

            r_w1 = apply_tool.execute(lctx, target="full_document", content=[full])
            assert r_w1.get("status") == "ok", r_w1
            assert list(loaded.getBookmarks().getElementNames()) == []
        finally:
            if loaded is not None:
                TestingFactory.close_doc(loaded)


@native_test
@with_native_doc("writer", reuse=False)
def test_duplicate_bookmark_id_dropped_with_warning_uno(ctx: Any, doc: Any) -> None:
    """NOTES-16: inserting HTML with an existing bookmark id creates no 'Copy 1' bookmark and warns."""
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc.setPropertyValue("RecordChanges", False)
    body = doc.getText()
    body.setString("First paragraph.")
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("Existing")
    body.insertTextContent(body.getStart(), bm, False)

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    res_point = tool.execute(tctx, target="end", content=['<p>New <a id="Existing"/>text ends.</p>'])
    assert res_point.get("status") == "ok", res_point
    assert list(doc.getBookmarks().getElementNames()) == ["Existing"]
    assert any(w["code"] == "BOOKMARK_DUPLICATE_IGNORED" for w in res_point.get("warnings", [])), res_point

    res_range = tool.execute(
        tctx,
        target="end",
        content=['<p>Copied <a id="Existing"/>range<span data-lo-bookmark-end="Existing"/> here.</p>'],
    )
    assert res_range.get("status") == "ok", res_range
    assert list(doc.getBookmarks().getElementNames()) == ["Existing"]
    assert any(w["code"] == "BOOKMARK_DUPLICATE_IGNORED" for w in res_range.get("warnings", [])), res_range

    # Track Changes on: replacing a bookmarked paragraph while echoing its anchor strips the
    # duplicate id quietly (bookmark stays on the struck text, no Copy 1, no false warning).
    doc.setPropertyValue("RecordChanges", True)
    res_tc = tool.execute(
        tctx,
        target="search",
        old_content="First paragraph.",
        content=['<p><a id="Existing"/>Revised first paragraph.</p>'],
    )
    assert res_tc.get("status") == "ok", res_tc
    assert list(doc.getBookmarks().getElementNames()) == ["Existing"]
    assert not any(w["code"] == "BOOKMARK_DUPLICATE_IGNORED" for w in res_tc.get("warnings", [])), res_tc


@native_test
@with_native_doc("writer", reuse=False)
def test_range_bookmark_in_imported_text_frame_leaves_no_wa_bm_token_uno(ctx: Any, doc: Any) -> None:
    """Range bookmarks inside an imported positioned <div> frame are placed and leave no [[WA-BM:]] token."""
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    apply_tool = ApplyDocumentContent()

    html = (
        '<p>Intro.</p>'
        '<div style="width:3in; float:left; position:relative; left:0cm;" id="BmFrame">'
        '<p>Before <a id="FrameRange"/>inside frame<span data-lo-bookmark-end="FrameRange"/> after.</p>'
        '</div>'
        '<p>Outro.</p>'
    )
    res = apply_tool.execute(tctx, target="full_document", content=html)
    assert res.get("status") == "ok", res
    assert "[[WA-BM:" not in doc.getText().getString()
    frames = doc.getTextFrames()
    assert frames.getCount() >= 1
    for name in frames.getElementNames():
        ftext = frames.getByName(name).getText().getString()
        assert "[[WA-BM:" not in ftext, (name, ftext)
    assert doc.getBookmarks().hasByName("FrameRange")
    assert doc.getBookmarks().getByName("FrameRange").getAnchor().getString() == "inside frame"


@native_test
@with_native_doc("writer", reuse=False)
def test_text_frame_tab_preserved_alongside_eight_leading_spaces_uno(ctx: Any, doc: Any) -> None:
    """A tab inside a text frame stays a tab alongside 8 leading spaces, and range reads keep 8 leading bold spaces."""
    from plugin.writer.get_document_content import GetDocumentContent

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "        LeadEightOnly", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("CharWeight", BOLD)
    text.insertString(cur, "        BoldEightOnly", False)
    cur.setPropertyValue("CharWeight", 100.0)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Host paragraph", False)

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setPropertyValue("AnchorType", AT_PARAGRAPH)
    frame.setSize(Size(4000, 1500))
    text.insertTextContent(body_paragraphs(text)[2].getEnd(), frame, False)
    frame.getText().setString("Name\tValue")

    tctx = native_writer_tool_context(doc, ctx)
    full = GetDocumentContent().execute(tctx, scope="full")
    assert full.get("status") == "ok", full
    assert "Name\tValue" in full["content"], full["content"]
    assert "\tLeadEightOnly" not in full["content"], full["content"]

    # Range read over the bold 8-leading-spaces paragraph (no tab in the range) keeps all 8 spaces.
    p0_len = len("        LeadEightOnly")
    p1_len = len("        BoldEightOnly")
    rng = GetDocumentContent().execute(tctx, scope="range", start=p0_len + 1, end=p0_len + 1 + p1_len)
    assert rng.get("status") == "ok", rng
    assert "\t" not in rng["content"], rng["content"]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_partial_block_replace_keeps_tail_on_last_block_uno(ctx: Any, doc: Any) -> None:
    """A recorded partial block search replace joins the surviving tail onto the last new block."""
    tctx = native_writer_tool_context(doc, ctx)
    seed = [
        ("Text body", "Keep before"),
        ("Quotations", "Replace me now"),
        ("Text body", "Keep after"),
    ]

    def _run_write() -> None:
        seed_styled_body(doc, seed)
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="place me", content="<p>A</p><p>B</p>"
            )
            assert res.get("status") == "ok", res
        finally:
            doc.setPropertyValue("RecordChanges", False)
        assert doc.getRedlines().getCount() > 0

    _run_write()
    accept_all_changes(doc, ctx)
    assert body_shape(doc.getText()) == [
        ("Text body", "Keep before"),
        ("Quotations", "ReA"),
        ("Quotations", "B now"),
        ("Text body", "Keep after"),
    ], body_shape(doc.getText())

    _run_write()
    reject_all_changes(doc, ctx)
    assert body_shape(doc.getText()) == seed, body_shape(doc.getText())

    _run_write()
    doc.getUndoManager().undo()
    assert body_shape(doc.getText()) == seed, body_shape(doc.getText())


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_partial_block_replace_ending_at_paragraph_end_keeps_last_block_style_uno(
    ctx: Any, doc: Any
) -> None:
    """A recorded partial block replace ending at a paragraph end keeps the last imported block's style."""
    tctx = native_writer_tool_context(doc, ctx)
    seed = [
        ("Text body", "Keep before"),
        ("Quotations", "Replace me now"),
        ("Text body", "Keep after"),
    ]

    def _run_write() -> None:
        seed_styled_body(doc, seed)
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="me now", content="<p>A</p><h2>B</h2>"
            )
            assert res.get("status") == "ok", res
        finally:
            doc.setPropertyValue("RecordChanges", False)
        assert doc.getRedlines().getCount() > 0

    _run_write()
    accept_all_changes(doc, ctx)
    assert body_shape(doc.getText()) == [
        ("Text body", "Keep before"),
        ("Quotations", "Replace A"),
        ("Heading 2", "B"),
        ("Text body", "Keep after"),
    ], body_shape(doc.getText())

    _run_write()
    reject_all_changes(doc, ctx)
    assert body_shape(doc.getText()) == seed, body_shape(doc.getText())

    _run_write()
    doc.getUndoManager().undo()
    assert body_shape(doc.getText()) == seed, body_shape(doc.getText())


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_partial_block_replace_in_numbered_clause_keeps_numbering_uno(
    ctx: Any, doc: Any
) -> None:
    """A recorded partial block replace inside a numbered clause keeps continuous numbering on Accept and Reject."""
    tctx = native_writer_tool_context(doc, ctx)
    seed = [
        ("Text body", "First clause"),
        ("Text body", "Second clause text here"),
        ("Text body", "Third clause"),
    ]

    def _labels() -> list[tuple[str, str]]:
        return [
            (str(p.getPropertyValue("ListLabelString") or ""), p.getString())
            for p in body_paragraphs(doc.getText())
        ]

    def _run_write() -> None:
        seed_styled_body(doc, seed)
        text = doc.getText()
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValue("NumberingStyleName", "Numbering 123")
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = ApplyDocumentContent().execute(
                tctx, target="search", old_content="clause text", content="<p>A</p><p>B</p>"
            )
            assert res.get("status") == "ok", res
        finally:
            doc.setPropertyValue("RecordChanges", False)
        assert doc.getRedlines().getCount() > 0

    _run_write()
    accept_all_changes(doc, ctx)
    assert _labels() == [
        ("1.", "First clause"),
        ("2.", "Second A"),
        ("3.", "B here"),
        ("4.", "Third clause"),
    ], _labels()

    _run_write()
    reject_all_changes(doc, ctx)
    assert _labels() == [
        ("1.", "First clause"),
        ("2.", "Second clause text here"),
        ("3.", "Third clause"),
    ], _labels()


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_previous_shape_replace_preserves_struck_style_and_italic_run_uno(
    ctx: Any, doc: Any
) -> None:
    """A recorded previous-shape replace restores the struck paragraph's style and direct italic run."""
    tctx = native_writer_tool_context(doc, ctx)
    seed_styled_body(
        doc,
        [
            ("Heading 1", "First heading"),
            ("Text body", "Struck body text"),
        ],
    )
    paras = body_paragraphs(doc.getText())
    assert len(paras) == 2
    cur = doc.getText().createTextCursorByRange(paras[1].getStart())
    cur.goRight(len("Struck "), False)
    cur.goRight(len("body"), True)
    cur.setPropertyValue("CharPosture", ITALIC)

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tctx,
            target="search",
            old_content="Struck body text",
            content="<p>Replacement text</p>",
        )
        assert res.get("status") == "ok", res
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert doc.getRedlines().getCount() > 0
    paras_after = body_paragraphs(doc.getText())
    struck_para = paras_after[1]
    assert struck_para.getPropertyValue("ParaStyleName") == "Text body"
    portions = [
        (p.getString(), p.getPropertyValue("CharPosture"))
        for p in iter_elements(struck_para.createEnumeration())
        if p.getString()
    ]
    assert ("body", ITALIC) in portions, portions


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_previous_shape_replace_preserves_inline_char_override_uno(
    ctx: Any, doc: Any
) -> None:
    """A recorded previous-shape replace keeps inline CharColor overrides on struck paragraphs."""
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    expected = [("Beta blue ", 0x0000FF), ("red", 0xFF0000), (" word", 0x0000FF)]

    def _portions(para: Any) -> list[tuple[str, Any]]:
        return [
            (p.getString(), p.getPropertyValue("CharColor"))
            for p in iter_elements(para.createEnumeration())
            if p.getString()
        ]

    for prev_style in ("Standard", "Text body"):
        seed_styled_body(
            doc,
            [
                (prev_style, "Intro para"),
                ("Standard", "Alpha first line"),
                ("Standard", "Beta blue red word"),
                ("Standard", "Outro para"),
            ],
        )
        paras = body_paragraphs(text)
        assert len(paras) == 4
        beta = paras[2]
        beta.setPropertyValue("CharColor", 0x0000FF)
        cur = text.createTextCursorByRange(beta.getStart())
        cur.goRight(len("Beta blue "), False)
        cur.goRight(len("red"), True)
        cur.setPropertyValue("CharColor", 0xFF0000)

        doc.setPropertyValue("RecordChanges", True)
        try:
            res = ApplyDocumentContent().execute(
                tctx,
                target="search",
                old_content="<p>Alpha first line</p><p>Beta blue red word</p>",
                content="<p>Alpha edited</p><p>Beta edited</p>",
            )
            assert res.get("status") == "ok", res
        finally:
            doc.setPropertyValue("RecordChanges", False)

        struck_beta = [p for p in body_paragraphs(text) if p.getString() == "Beta blue red word"]
        assert len(struck_beta) == 1, prev_style
        assert _portions(struck_beta[0]) == expected, (prev_style, _portions(struck_beta[0]))

        reject_all_changes(doc, ctx)
        restored = body_paragraphs(text)
        assert len(restored) == 4, prev_style
        assert _portions(restored[2]) == expected, (prev_style, _portions(restored[2]))

    seed_styled_body(
        doc,
        [
            ("Text body", "Intro para"),
            ("Standard", "Alpha first line"),
            ("Standard", ""),
            ("Standard", "Beta line"),
            ("Standard", "Outro para"),
        ],
    )
    paras = body_paragraphs(text)
    assert len(paras) == 5
    paras[2].setPropertyValue("CharHeight", 8.0)
    sel = text.createTextCursorByRange(paras[1].getStart())
    sel.gotoRange(paras[3].getEnd(), True)
    doc.getCurrentController().select(sel)

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tctx,
            target="selection",
            content="<p>Alpha edited</p><p>Beta edited</p>",
        )
        assert res.get("status") == "ok", res
    finally:
        doc.setPropertyValue("RecordChanges", False)

    struck_empty = [p for p in body_paragraphs(text) if not p.getString()]
    assert len(struck_empty) == 1
    assert struck_empty[0].getPropertyValue("CharHeight") == 8.0


def _seed_direct_props_body(doc: Any, *, charlie_page_break: bool = False) -> tuple[Any, ...]:
    """Seed four Text body paragraphs with rich direct paragraph properties on paragraph 1."""
    seed_styled_body(
        doc,
        [
            ("Text body", "Alpha clause."),
            ("Text body", "Bravo clause with details."),
            ("Text body", "Charlie clause."),
            ("Text body", "Delta clause."),
        ],
    )
    paras = body_paragraphs(doc.getText())
    bravo = paras[1]
    ts = uno.createUnoStruct("com.sun.star.style.TabStop")
    ts.Position = 5000
    ts.Alignment = TAB_ALIGN_RIGHT
    ts.FillChar = "."
    ts.DecimalChar = "."
    uno.invoke(bravo, "setPropertyValue", ("ParaTabStops", uno.Any("[]com.sun.star.style.TabStop", (ts,))))
    bravo.setPropertyValue("ParaKeepTogether", True)
    bravo.setPropertyValue("ParaWidows", 4)
    bravo.setPropertyValue("OutlineLevel", 2)
    bravo.setPropertyValue("SnapToGrid", False)
    ls = uno.createUnoStruct("com.sun.star.style.LineSpacing")
    ls.Mode = 1
    ls.Height = 600
    bravo.setPropertyValue("ParaLineSpacing", ls)
    if charlie_page_break:
        paras[2].setPropertyValue("BreakType", PAGE_BEFORE)
    return _direct_props_snapshot(bravo)


def _direct_props_snapshot(para: Any) -> tuple[Any, ...]:
    stops = tuple(
        (ts.Position, ts.Alignment.value, ts.FillChar)
        for ts in (para.getPropertyValue("ParaTabStops") or ())
    )
    ls = para.getPropertyValue("ParaLineSpacing")
    return (
        stops,
        para.getPropertyValue("ParaKeepTogether"),
        para.getPropertyValue("ParaWidows"),
        para.getPropertyValue("OutlineLevel"),
        para.getPropertyValue("SnapToGrid"),
        (ls.Mode, ls.Height),
    )


def _html_blocks(html: str) -> list[str]:
    return [line for line in html.splitlines() if line.strip()]


@native_test
@with_native_doc("writer", reuse=False)
def test_multi_block_search_keeps_later_paragraph_props_uno(ctx: Any, doc: Any) -> None:
    """Multi-block search write keeps direct paragraph properties on later paragraphs across track-changes modes."""
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    old_three = "Alpha clause.\nBravo clause with details.\nCharlie clause."

    # 1. Track Changes off.
    expected_bravo = _seed_direct_props_body(doc)
    read_blocks = _html_blocks(GetDocumentContent().execute(tctx, scope="full")["content"])
    updated_three = "\n".join(read_blocks[:3]).replace("details", "updated")
    res = ApplyDocumentContent().execute(tctx, target="search", old_content=old_three, content=updated_three)
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == [
        "Alpha clause.",
        "Bravo clause with updated.",
        "Charlie clause.",
        "Delta clause.",
    ]
    assert _direct_props_snapshot(paras[1]) == expected_bravo

    # 2. Track Changes on + Accept All (with direct PAGE_BEFORE on Charlie).
    expected_bravo = _seed_direct_props_body(doc, charlie_page_break=True)
    expected_pages = doc.getCurrentController().getPropertyValue("PageCount")
    read_blocks = _html_blocks(GetDocumentContent().execute(tctx, scope="full")["content"])
    updated_three = "\n".join(read_blocks[:3]).replace("details", "updated")
    with review_mode("record"):
        res = ApplyDocumentContent().execute(tctx, target="search", old_content=old_three, content=updated_three)
        assert res.get("status") == "ok", res
    accept_all_changes(doc, ctx)
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == [
        "Alpha clause.",
        "Bravo clause with updated.",
        "Charlie clause.",
        "Delta clause.",
    ]
    assert _direct_props_snapshot(paras[1]) == expected_bravo
    assert paras[2].getPropertyValue("BreakType").value == "PAGE_BEFORE"
    assert doc.getCurrentController().getPropertyValue("PageCount") == expected_pages

    # 3. Track Changes on + Reject All restores original text, properties, and page break.
    expected_bravo = _seed_direct_props_body(doc, charlie_page_break=True)
    expected_pages = doc.getCurrentController().getPropertyValue("PageCount")
    read_blocks = _html_blocks(GetDocumentContent().execute(tctx, scope="full")["content"])
    updated_three = "\n".join(read_blocks[:3]).replace("details", "updated")
    with review_mode("record"):
        res = ApplyDocumentContent().execute(tctx, target="search", old_content=old_three, content=updated_three)
        assert res.get("status") == "ok", res
    reject_all_changes(doc, ctx)
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == [
        "Alpha clause.",
        "Bravo clause with details.",
        "Charlie clause.",
        "Delta clause.",
    ]
    assert _direct_props_snapshot(paras[1]) == expected_bravo
    assert paras[2].getPropertyValue("BreakType").value == "PAGE_BEFORE"
    assert doc.getCurrentController().getPropertyValue("PageCount") == expected_pages

    # 4. First block changes style (keep_layout=False): Alpha switches to Heading 2 without keeping
    # its old direct prop, while Bravo still keeps its full snapshot.
    expected_bravo = _seed_direct_props_body(doc)
    body_paragraphs(text)[0].setPropertyValue("ParaWidows", 3)
    read_blocks = _html_blocks(GetDocumentContent().execute(tctx, scope="full")["content"])
    reheaded = "\n".join(
        ['<h2 data-lo-style="Heading2">Alpha clause.</h2>', read_blocks[1].replace("details", "updated"), read_blocks[2]]
    )
    res = ApplyDocumentContent().execute(tctx, target="search", old_content=old_three, content=reheaded)
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == [
        "Alpha clause.",
        "Bravo clause with updated.",
        "Charlie clause.",
        "Delta clause.",
    ]
    assert paras[0].getPropertyValue("ParaStyleName") == "Heading 2"
    assert paras[0].getPropertyState("ParaWidows").value != "DIRECT_VALUE"
    assert _direct_props_snapshot(paras[1]) == expected_bravo


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_keeps_surviving_paragraph_props_when_a_block_is_inserted_uno(ctx: Any, doc: Any) -> None:
    """full_document restores direct paragraph properties on equal counts and on a surviving line after an insert."""
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    # 1. Equal block count: Bravo keeps all direct properties.
    expected_bravo = _seed_direct_props_body(doc)
    read_html = GetDocumentContent().execute(tctx, scope="full")["content"]
    res = ApplyDocumentContent().execute(tctx, target="full_document", content=read_html)
    assert res.get("status") == "ok", res
    assert _direct_props_snapshot(body_paragraphs(text)[1]) == expected_bravo

    # 2. Extra paragraph inserted: Inserted has no direct widows or tab stops; Bravo keeps its snapshot.
    expected_bravo = _seed_direct_props_body(doc)
    blocks = _html_blocks(GetDocumentContent().execute(tctx, scope="full")["content"])
    expanded = "\n".join([blocks[0], '<p data-lo-style="Textbody">Inserted.</p>', *blocks[1:]])
    res = ApplyDocumentContent().execute(tctx, target="full_document", content=expanded)
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == [
        "Alpha clause.",
        "Inserted.",
        "Bravo clause with details.",
        "Charlie clause.",
        "Delta clause.",
    ]
    assert paras[1].getPropertyState("ParaWidows").value != "DIRECT_VALUE"
    assert paras[1].getPropertyState("ParaTabStops").value != "DIRECT_VALUE"
    assert _direct_props_snapshot(paras[2]) == expected_bravo


@native_test
@with_native_doc("writer", reuse=False)
def test_full_document_add_line_keeps_first_page_style_once_uno(ctx: Any, doc: Any) -> None:
    """Adding a line above the first paragraph leaves that paragraph's page style on the new first paragraph only."""
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    seed_styled_body(
        doc,
        [
            ("Text body", "Agreement title."),
            ("Text body", "Bravo clause."),
            ("Text body", "Charlie clause."),
        ],
    )
    body_paragraphs(text)[0].setPropertyValue("PageDescName", "First Page")
    html = GetDocumentContent().execute(tctx, scope="full")["content"]
    res = ApplyDocumentContent().execute(
        tctx,
        target="full_document",
        content='<p data-lo-style="Textbody">Draft notice.</p>' + html,
    )
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == [
        "Draft notice.",
        "Agreement title.",
        "Bravo clause.",
        "Charlie clause.",
    ]
    assert paras[0].getPropertyValue("PageDescName") == "First Page"
    assert paras[1].getPropertyValue("PageDescName") in ("", None)
    assert paras[2].getPropertyValue("PageDescName") in ("", None)
    assert paras[3].getPropertyValue("PageDescName") in ("", None)
    assert doc.getCurrentController().getPropertyValue("PageCount") == 1


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_partial_selection_write_keeps_inner_paragraph_props_uno(ctx: Any, doc: Any) -> None:
    """A partial multi-paragraph selection write keeps direct paragraph properties on inner paragraphs."""
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    def _select_partial() -> None:
        paras = body_paragraphs(text)
        sel = text.createTextCursorByRange(paras[0].getStart())
        sel.goRight(1, False)
        end_cur = text.createTextCursorByRange(paras[3].getEnd())
        end_cur.goLeft(1, False)
        sel.gotoRange(end_cur.getStart(), True)
        doc.getCurrentController().select(sel)

    # 1. Track Changes off.
    expected_bravo = _seed_direct_props_body(doc)
    _select_partial()
    read_res = GetDocumentContent().execute(tctx, scope="selection")
    assert read_res.get("status") == "ok", read_res
    res = ApplyDocumentContent().execute(tctx, target="selection", content=read_res["content"])
    assert res.get("status") == "ok", res
    assert _direct_props_snapshot(body_paragraphs(text)[1]) == expected_bravo

    # 2. Track Changes on + Accept All / Reject All.
    for resolve, expected_bravo_text in (
        (accept_all_changes, "Bravo clause with updated."),
        (reject_all_changes, "Bravo clause with details."),
    ):
        expected_bravo = _seed_direct_props_body(doc)
        _select_partial()
        read_res = GetDocumentContent().execute(tctx, scope="selection")
        assert read_res.get("status") == "ok", read_res
        updated = read_res["content"].replace("details", "updated")
        with review_mode("record"):
            res = ApplyDocumentContent().execute(tctx, target="selection", content=updated)
            assert res.get("status") == "ok", res
        resolve(doc, ctx)
        paras = body_paragraphs(text)
        assert [p.getString() for p in paras] == [
            "Alpha clause.",
            expected_bravo_text,
            "Charlie clause.",
            "Delta clause.",
        ]
        assert _direct_props_snapshot(paras[1]) == expected_bravo


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_partial_selection_write_keeps_fully_covered_edge_props_uno(ctx: Any, doc: Any) -> None:
    """Partial selection writes keep direct props on fully covered edge paragraphs and stamp from target."""
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    def _select(start_para: int, start_offset: int, end_para: int, end_back: int) -> None:
        paras = body_paragraphs(text)
        sel = text.createTextCursorByRange(paras[start_para].getStart())
        if start_offset:
            sel.goRight(start_offset, False)
        end_cur = text.createTextCursorByRange(paras[end_para].getEnd())
        if end_back:
            end_cur.goLeft(end_back, False)
        sel.gotoRange(end_cur.getStart(), True)
        doc.getCurrentController().select(sel)

    # (a) Last edge fully covered, two hosts: untracked and recorded + Accept All.
    expected_bravo = _seed_direct_props_body(doc)
    _select(0, 1, 1, 0)
    read_res = GetDocumentContent().execute(tctx, scope="selection")
    assert read_res.get("status") == "ok", read_res
    updated = read_res["content"].replace("details", "updated")
    res = ApplyDocumentContent().execute(tctx, target="selection", content=updated)
    assert res.get("status") == "ok", res
    assert body_texts(text) == [
        "Alpha clause.",
        "Bravo clause with updated.",
        "Charlie clause.",
        "Delta clause.",
    ]
    assert _direct_props_snapshot(body_paragraphs(text)[1]) == expected_bravo

    expected_bravo = _seed_direct_props_body(doc)
    _select(0, 1, 1, 0)
    read_res = GetDocumentContent().execute(tctx, scope="selection")
    assert read_res.get("status") == "ok", read_res
    updated = read_res["content"].replace("details", "updated")
    with review_mode("record"):
        res = ApplyDocumentContent().execute(tctx, target="selection", content=updated)
        assert res.get("status") == "ok", res
    accept_all_changes(doc, ctx)
    assert body_texts(text) == [
        "Alpha clause.",
        "Bravo clause with updated.",
        "Charlie clause.",
        "Delta clause.",
    ]
    assert _direct_props_snapshot(body_paragraphs(text)[1]) == expected_bravo

    # (b) First edge fully covered, untracked, end paragraph with a conflicting value.
    expected_bravo = _seed_direct_props_body(doc)
    body_paragraphs(text)[2].setPropertyValue("ParaWidows", 3)
    _select(1, 0, 2, 1)
    read_res = GetDocumentContent().execute(tctx, scope="selection")
    assert read_res.get("status") == "ok", read_res
    res = ApplyDocumentContent().execute(tctx, target="selection", content=read_res["content"])
    assert res.get("status") == "ok", res
    assert _direct_props_snapshot(body_paragraphs(text)[1]) == expected_bravo

    # (c) Inner paragraph, untracked, start at a paragraph start, end paragraph with conflicting value.
    expected_bravo = _seed_direct_props_body(doc)
    body_paragraphs(text)[3].setPropertyValue("ParaWidows", 3)
    _select(0, 0, 3, 1)
    read_res = GetDocumentContent().execute(tctx, scope="selection")
    assert read_res.get("status") == "ok", read_res
    res = ApplyDocumentContent().execute(tctx, target="selection", content=read_res["content"])
    assert res.get("status") == "ok", res
    assert _direct_props_snapshot(body_paragraphs(text)[1]) == expected_bravo


@native_test
@with_native_doc("writer", reuse=False)
def test_same_style_block_write_keeps_outline_level_and_asian_flags_uno(ctx: Any, doc: Any) -> None:
    """Same-style block write keeps OutlineLevel, SnapToGrid, and ParaIsHangingPunctuation."""
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    seed_styled_body(doc, [("Text body", "Clause heading text.")])
    para = body_paragraphs(text)[0]
    para.setPropertyValue("OutlineLevel", 3)
    para.setPropertyValue("SnapToGrid", False)
    para.setPropertyValue("ParaIsHangingPunctuation", False)

    read_html = GetDocumentContent().execute(tctx, scope="full")["content"]
    assert '<h3 data-lo-style="Textbody">' in read_html, read_html

    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content="Clause heading text.", content=read_html
    )
    assert res.get("status") == "ok", res
    after = body_paragraphs(text)[0]
    assert after.getPropertyValue("ParaStyleName") == "Text body"
    assert after.getPropertyValue("OutlineLevel") == 3
    assert after.getPropertyValue("SnapToGrid") is False
    assert after.getPropertyValue("ParaIsHangingPunctuation") is False


@native_test
@with_native_doc("writer", reuse=False)
def test_line_break_shapes_survive_write_back_uno(ctx: Any, doc: Any) -> None:
    """Trailing line breaks, <br>-only paragraphs, and a space after <br> survive full and inline writes."""
    from plugin.writer.get_document_content import GetDocumentContent

    rows = (
        "Alpha before.",
        "Sig line\n",
        "\n",
        "one \n two KEY",
        "Two trail\n\n",
        "Omega after.",
    )
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)

    for recording in (False, True):
        reset_body(doc, ctx, *rows)
        got = GetDocumentContent().execute(tctx, scope="full")
        assert got.get("status") == "ok", got
        doc.setPropertyValue("RecordChanges", recording)
        try:
            res = ApplyDocumentContent().execute(tctx, target="full_document", content=got["content"])
            assert res.get("status") == "ok", res
        finally:
            doc.setPropertyValue("RecordChanges", False)
        if recording:
            accept_all_changes(doc, ctx)
            assert body_texts(text)[: len(rows)] == list(rows)
        else:
            assert body_texts(text) == list(rows)

    reset_body(doc, ctx, *rows)
    got = GetDocumentContent().execute(tctx, scope="full")
    assert got.get("status") == "ok", got
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(tctx, target="full_document", content=got["content"])
        assert res.get("status") == "ok", res
    finally:
        doc.setPropertyValue("RecordChanges", False)
    reject_all_changes(doc, ctx)
    assert body_texts(text) == list(rows)

    reset_body(doc, ctx, "Alpha one two three.")
    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content="Alpha", content="<b>Alpha</b><br/> x"
    )
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["Alpha\n x one two three."]


@native_test
@with_native_doc("writer", reuse=False)
def test_inline_write_that_imports_nothing_fails_and_rolls_back_uno(ctx: Any, doc: Any) -> None:
    """Inline HTML with visible text that imports nothing fails with HTML_IMPORT_FAILED and rolls back."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    reset_body(doc, ctx, "The quick brown fox.")
    res = tool.execute(tctx, target="search", old_content="quick", content="<title>quick</title>")
    assert res.get("status") == "error", res
    assert res.get("code") == "HTML_IMPORT_FAILED", res
    assert body_texts(text) == ["The quick brown fox."]

    res_after = tool.execute(
        tctx,
        target="search",
        old_content="quick",
        position="after",
        content="<title>very</title>",
    )
    assert res_after.get("status") == "error", res_after
    assert res_after.get("code") == "HTML_IMPORT_FAILED", res_after
    assert body_texts(text) == ["The quick brown fox."]

    # Negative case: inline content with no visible plain text (e.g. a point bookmark) still succeeds.
    res_bm = tool.execute(
        tctx,
        target="search",
        old_content="quick",
        position="after",
        content='<a id="bm1"></a>',
    )
    assert res_bm.get("status") == "ok", res_bm
    assert doc.getBookmarks().hasByName("bm1")

    # Selected whole paragraph: dropping the leftover before checking inserted_nothing still refuses.
    reset_body(doc, ctx, "Before", "Please remedy this.", "After")
    para = body_paragraphs(text)[1]
    sel_cur = text.createTextCursorByRange(para.getStart())
    sel_cur.gotoEndOfParagraph(True)
    doc.getCurrentController().select(sel_cur)
    res_sel = tool.execute(tctx, target="search", old_content="Please remedy this.", content="<title>quick</title>")
    assert res_sel.get("status") == "error", res_sel
    assert res_sel.get("code") == "HTML_IMPORT_FAILED", res_sel
    assert body_texts(text) == ["Before", "Please remedy this.", "After"]


@native_test
@with_native_doc("writer", reuse=False)
def test_run_writer_mutation_with_optional_review_import_error_rolls_back_uno(ctx: Any, doc: Any) -> None:
    """LibrePy fallback rolls back a partial Writer edit when ToolExecutionError is raised mid-write."""
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.html_import import run_writer_mutation_with_optional_review

    text = doc.getText()
    reset_body(doc, ctx, "Original text.")

    def partial_then_fail() -> None:
        text.insertString(text.getEnd(), " PARTIAL", False)
        raise ToolExecutionError("mid-write failure", code="WRITE_FAILED")

    with without_edit_review():
        try:
            run_writer_mutation_with_optional_review(doc, ctx, partial_then_fail)
        except ToolExecutionError as exc:
            assert exc.code == "WRITE_FAILED"
        else:
            raise AssertionError("Expected ToolExecutionError")

    assert body_texts(text) == ["Original text."]
    assert not doc.getUndoManager().isRedoPossible()


@native_test
@with_native_doc("writer")
def test_bare_ampersand_in_tabbed_paragraph_keeps_raw_text_uno(ctx: Any, doc: Any) -> None:
    tctx = native_writer_tool_context(doc, ctx)
    res = ApplyDocumentContent().execute(
        tctx,
        target="full_document",
        content="<p>AT&T\tInc.</p>",
    )
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["AT&T\tInc."]

    res_bm = ApplyDocumentContent().execute(
        tctx,
        target="full_document",
        content='<p><a id="bm1"></a>M&A</p>',
    )
    assert res_bm.get("status") == "ok", res_bm
    assert body_texts(doc.getText()) == ["M&A"]


@native_test
@with_native_doc("writer", reuse=False)
def test_bookmarked_heading_rewrite_keeps_bold_and_italic_uno(ctx: Any, doc: Any) -> None:
    """Rewriting both ends of a _Toc-bookmarked heading keeps bold and italic on the right text."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    heading = "Section 1: IMPORTANT terms apply"
    # Deleting the trailing " apply" hits _Toc12345's paragraph-end offset under Writer's
    # half-open deletion rule, so surgical_replace routes this rewrite to _whole() ->
    # _plan_paragraph_edits.
    rewritten = "Section 1.1: IMPORTANT terms"

    def _run_case(bookmark_name: str | None) -> None:
        doc.setPropertyValue("RecordChanges", False)
        bms = doc.getBookmarks()
        for name in bms.getElementNames():
            bms.getByName(name).dispose()
        text.setString(heading)

        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        cur.setPropertyValue("CharWeight", 100.0)
        cur.setPropertyValue("CharPosture", SLANT_NONE)

        bold_cur = text.createTextCursor()
        bold_cur.gotoStart(False)
        bold_cur.goRight(len("Section 1: "), False)
        bold_cur.goRight(len("IMPORTANT"), True)
        bold_cur.setPropertyValue("CharWeight", 150.0)

        italic_cur = text.createTextCursor()
        italic_cur.gotoStart(False)
        italic_cur.goRight(len("Section 1: IMPORTANT "), False)
        italic_cur.goRight(len("terms"), True)
        italic_cur.setPropertyValue("CharPosture", ITALIC)

        if bookmark_name is not None:
            bm_cur = text.createTextCursor()
            bm_cur.gotoStart(False)
            bm_cur.gotoEnd(True)
            bm = doc.createInstance("com.sun.star.text.Bookmark")
            bm.setName(bookmark_name)
            text.insertTextContent(bm_cur, bm, True)

        res = tool.execute(
            tctx,
            target="search",
            old_content=heading,
            content=rewritten,
        )
        assert res.get("status") == "ok", res
        assert body_texts(text) == [rewritten]

        para0 = body_paragraphs(text)[0]
        bold_texts = [
            p.getString()
            for p in iter_elements(para0.createEnumeration())
            if p.getPropertyValue("TextPortionType") == "Text" and p.getPropertyValue("CharWeight") == 150.0
        ]
        italic_texts = [
            p.getString()
            for p in iter_elements(para0.createEnumeration())
            if p.getPropertyValue("TextPortionType") == "Text" and p.getPropertyValue("CharPosture") == ITALIC
        ]
        assert bold_texts == ["IMPORTANT"], (bookmark_name, bold_texts)
        assert italic_texts == ["terms"], (bookmark_name, italic_texts)
        if bookmark_name is not None:
            assert doc.getBookmarks().hasByName(bookmark_name)
            assert doc.getBookmarks().getByName(bookmark_name).getAnchor().getString() == rewritten

    _run_case("_Toc12345")
    _run_case(None)


@native_test
@with_native_doc("writer")
def test_style_fill_not_stamped_or_made_direct_on_block_replace_uno(ctx, doc):
    """Style-borne paragraph fill is not made direct on struck paragraphs or stamped onto imported blocks."""
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    if not fam.hasByName("FillProbe"):
        style = doc.createInstance("com.sun.star.style.ParagraphStyle")
        fam.insertByName("FillProbe", style)
    fam.getByName("FillProbe").setPropertyValue("ParaBackColor", 0xFFEE00)

    text = doc.getText()
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    def _seed() -> None:
        seed_styled_body(
            doc,
            [
                ("Standard", "Lead one"),
                ("FillProbe", "Mid two"),
                ("FillProbe", "Tail three"),
                ("Standard", "After four"),
            ],
        )

    def _body_paras() -> list[Any]:
        paras: list[Any] = []
        enum = text.createEnumeration()
        while enum_has_more(enum):
            el = enum.nextElement()
            if el.supportsService("com.sun.star.text.Paragraph"):
                paras.append(el)
        return paras

    # Recorded partial block replace: struck FillProbe paragraphs keep style-inherited fill,
    # and imported paragraphs do not inherit FillProbe's fill as direct formatting.
    _seed()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = tool.execute(
            tctx,
            target="search",
            old_content="one\nMid two\nTail three",
            content="<p>NEW A</p><p>NEW M</p><p>NEW B</p>",
        )
        assert res.get("status") == "ok", res

        by_text = {str(p.getString() or ""): p for p in _body_paras()}
        mid = by_text["Mid two"]
        assert mid.getPropertyState("FillStyle").value == "DEFAULT_VALUE"
        assert mid.getPropertyValue("ParaBackColor") == 0xFFEE00
        assert mid.getPropertyValue("ParaStyleName") == "FillProbe"

        for name in ("NEW M", "NEW B"):
            assert by_text[name].getPropertyValue("FillStyle").value == "NONE", name
    finally:
        doc.setPropertyValue("RecordChanges", False)

    accept_all_changes(doc, ctx)
    by_text_accepted = {str(p.getString() or ""): p for p in _body_paras()}
    for name in ("NEW M", "NEW B"):
        assert by_text_accepted[name].getPropertyValue("FillStyle").value == "NONE", name

    # Untracked partial block replace inside a FillProbe paragraph: imported blocks have no fill.
    _seed()
    res_untracked = tool.execute(
        tctx,
        target="search",
        old_content="two",
        content="<p>NEW A</p><p>NEW M</p><p>NEW B</p>",
    )
    assert res_untracked.get("status") == "ok", res_untracked
    by_text_untracked = {str(p.getString() or ""): p for p in _body_paras()}
    for name in ("NEW M", "NEW B"):
        assert by_text_untracked[name].getPropertyValue("FillStyle").value == "NONE", name


@native_test
@with_native_doc("writer", reuse=False)
def test_stamped_style_and_direct_para_props_cleared_on_insert_and_mapped_replace_uno(
    ctx: Any, doc: Any
) -> None:
    """Style-borne and direct target paragraph props are not stamped onto inserted or mapped paragraphs."""

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    def _tab_stop(pos: int, align: Any = TAB_ALIGN_LEFT) -> Any:
        ts = uno.createUnoStruct("com.sun.star.style.TabStop")
        ts.Position = pos
        ts.Alignment = align
        ts.FillChar = " "
        ts.DecimalChar = "."
        return ts

    # 1. Style-borne props (tab stops, widows/orphans, keep-together, split, hyphenation, context margin)
    # on an insert target do not land as direct formatting on an inserted Text body paragraph.
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    style_name = "StampedParaProbe"
    if not fam.hasByName(style_name):
        st = doc.createInstance("com.sun.star.style.ParagraphStyle")
        fam.insertByName(style_name, st)
    st = fam.getByName(style_name)
    st.setParentStyle("Standard")
    st.setPropertyValue("FollowStyle", style_name)
    set_para_props(st, {"ParaTabStops": (_tab_stop(3000),)})
    st.setPropertyValue("ParaWidows", 4)
    st.setPropertyValue("ParaOrphans", 3)
    st.setPropertyValue("ParaKeepTogether", True)
    st.setPropertyValue("ParaSplit", False)
    st.setPropertyValue("ParaIsHyphenation", True)
    st.setPropertyValue("ParaContextMargin", True)

    seed_styled_body(doc, [(style_name, "Styled lead.")])
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    doc.getCurrentController().select(cur)
    res = tool.execute(
        tctx, target="selection", content='<p data-lo-style="Textbody">Inserted body.</p>'
    )
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Styled lead.", "Inserted body."]
    inserted = paras[1]
    assert inserted.getPropertyValue("ParaStyleName") == "Text body"
    for prop in (
        "ParaTabStops",
        "ParaWidows",
        "ParaOrphans",
        "ParaSplit",
        "ParaIsHyphenation",
        "ParaContextMargin",
    ):
        assert inserted.getPropertyState(prop).value != "DIRECT_VALUE", prop

    # 2. Direct target props on Alpha are cleared on mapped Charlie (both same-style and style-changed).
    seed_styled_body(doc, [("Text body", "Alpha."), ("Text body", "Charlie.")])
    p0 = body_paragraphs(text)[0]
    set_para_props(p0, {"ParaTabStops": (_tab_stop(2000),)})
    p0.setPropertyValue("ParaWidows", 4)
    p0.setPropertyValue("ParaOrphans", 3)
    p0.setPropertyValue("ParaIsHyphenation", True)

    res2 = tool.execute(
        tctx,
        target="search",
        old_content="Alpha.\nCharlie.",
        content='<p data-lo-style="Textbody">Alpha updated.</p><p data-lo-style="Textbody">Charlie updated.</p>',
    )
    assert res2.get("status") == "ok", res2
    paras = body_paragraphs(text)
    assert [(t.Position, t.Alignment.value) for t in paras[0].getPropertyValue("ParaTabStops")] == [
        (2000, "LEFT")
    ]
    assert paras[0].getPropertyValue("ParaWidows") == 4
    for prop in ("ParaTabStops", "ParaWidows", "ParaOrphans", "ParaIsHyphenation"):
        assert paras[1].getPropertyState(prop).value != "DIRECT_VALUE", prop

    # Style-changed Charlie also drops Alpha's stamped direct tab stop.
    res3 = tool.execute(
        tctx,
        target="search",
        old_content="Alpha updated.\nCharlie updated.",
        content='<p data-lo-style="Textbody">Alpha two.</p><h2 data-lo-style="Heading2">Charlie head.</h2>',
    )
    assert res3.get("status") == "ok", res3
    paras = body_paragraphs(text)
    assert paras[1].getPropertyValue("ParaStyleName") == "Heading 2"
    assert paras[1].getPropertyState("ParaTabStops").value != "DIRECT_VALUE"


@native_test
@with_native_doc("writer", reuse=False)
def test_untracked_partial_write_from_para_start_does_not_stamp_end_props_uno(
    ctx: Any, doc: Any
) -> None:
    """An untracked partial write starting at paragraph start clears end-paragraph direct props from earlier new blocks."""

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    ts = uno.createUnoStruct("com.sun.star.style.TabStop")
    ts.Position = 3000
    ts.Alignment = TAB_ALIGN_LEFT
    ts.FillChar = " "
    ts.DecimalChar = "."

    def _seed_and_select(p0_left: int | None = None) -> None:
        seed_styled_body(doc, [("Text body", "Alpha clause."), ("Text body", "Bravo tail.")])
        paras = body_paragraphs(text)
        if p0_left is not None:
            paras[0].setPropertyValue("ParaLeftMargin", p0_left)
        set_para_props(paras[1], {"ParaTabStops": (ts,)})
        paras[1].setPropertyValue("ParaWidows", 4)
        paras[1].setPropertyValue("ParaLeftMargin", 1500)
        sel = text.createTextCursorByRange(paras[0].getStart())
        end_cur = text.createTextCursorByRange(paras[1].getEnd())
        end_cur.goLeft(len("tail."), False)
        sel.gotoRange(end_cur.getStart(), True)
        doc.getCurrentController().select(sel)

    # 1. Equal count, P0 has no direct props: P0 must not keep Bravo's tab stops, widows, or indent.
    _seed_and_select(p0_left=None)
    res = tool.execute(tctx, target="selection", content="<p>New Alpha.</p><p>New Bravo </p>")
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["New Alpha.", "New Bravo tail."]
    for prop in ("ParaTabStops", "ParaWidows", "ParaLeftMargin"):
        assert paras[0].getPropertyState(prop).value != "DIRECT_VALUE", prop
    stops = [(t.Position, t.Alignment.value) for t in paras[1].getPropertyValue("ParaTabStops")]
    assert len(stops) == 1 and abs(stops[0][0] - 3000) <= 5 and stops[0][1] == "LEFT", stops
    assert paras[1].getPropertyValue("ParaWidows") == 4
    assert abs(int(paras[1].getPropertyValue("ParaLeftMargin")) - 1500) <= 5

    # 2. Equal count, P0 has its own direct left margin: P0 keeps 400 and drops Bravo's tab stops/widows.
    _seed_and_select(p0_left=400)
    res2 = tool.execute(tctx, target="selection", content="<p>New Alpha.</p><p>New Bravo </p>")
    assert res2.get("status") == "ok", res2
    paras = body_paragraphs(text)
    assert abs(int(paras[0].getPropertyValue("ParaLeftMargin")) - 400) <= 5
    assert paras[0].getPropertyState("ParaTabStops").value != "DIRECT_VALUE"
    assert paras[0].getPropertyState("ParaWidows").value != "DIRECT_VALUE"
    assert abs(int(paras[1].getPropertyValue("ParaLeftMargin")) - 1500) <= 5

    # 3. Unequal count (2 -> 3) from paragraph start: the first paragraph keeps P0's own layout
    # (400 left margin) and drops Bravo's props; the unmapped second paragraph clears all stamped
    # props and shows Text body's own values; the tail keeps Bravo's props.
    text_body = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Text body")
    _seed_and_select(p0_left=400)
    res3 = tool.execute(
        tctx, target="selection", content="<p>New A1.</p><p>New A2.</p><p>New Bravo </p>"
    )
    assert res3.get("status") == "ok", res3
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["New A1.", "New A2.", "New Bravo tail."]
    assert abs(int(paras[0].getPropertyValue("ParaLeftMargin")) - 400) <= 5
    for prop in ("ParaTabStops", "ParaWidows"):
        assert paras[0].getPropertyState(prop).value != "DIRECT_VALUE", prop
    for prop in ("ParaLeftMargin", "ParaTabStops", "ParaWidows"):
        assert paras[1].getPropertyState(prop).value != "DIRECT_VALUE", prop
    assert abs(int(paras[1].getPropertyValue("ParaLeftMargin")) - int(text_body.getPropertyValue("ParaLeftMargin"))) <= 5
    assert [t.Position for t in paras[1].getPropertyValue("ParaTabStops")] == [
        t.Position for t in text_body.getPropertyValue("ParaTabStops")
    ]
    assert paras[1].getPropertyValue("ParaWidows") == text_body.getPropertyValue("ParaWidows")
    assert paras[2].getPropertyValue("ParaWidows") == 4
    assert abs(int(paras[2].getPropertyValue("ParaLeftMargin")) - 1500) <= 5

    # 4. Unequal count (2 -> 3) starting mid-paragraph: the unmapped middle paragraph clears the
    # stamped direct ParaAdjust and spacing and shows Text body's own values.
    seed_styled_body(doc, [("Text body", "Clause three text."), ("Text body", "Clause four tail.")])
    paras = body_paragraphs(text)
    for p in paras:
        p.setPropertyValue("ParaAdjust", PARA_ADJUST_BLOCK)
        p.setPropertyValue("ParaTopMargin", 500)
        p.setPropertyValue("ParaBottomMargin", 600)
    sel = text.createTextCursorByRange(paras[0].getStart())
    sel.goRight(len("Clause "), False)
    end_cur = text.createTextCursorByRange(paras[1].getEnd())
    end_cur.goLeft(len("tail."), False)
    sel.gotoRange(end_cur.getStart(), True)
    doc.getCurrentController().select(sel)
    res4 = tool.execute(
        tctx,
        target="selection",
        content="<p>three updated.</p><p>Inserted middle.</p><p>four </p>",
    )
    assert res4.get("status") == "ok", res4
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == [
        "Clause three updated.",
        "Inserted middle.",
        "four tail.",
    ]
    for prop in ("ParaAdjust", "ParaTopMargin", "ParaBottomMargin"):
        assert paras[1].getPropertyState(prop).value != "DIRECT_VALUE", prop
    assert int(paras[1].getPropertyValue("ParaAdjust")) == int(text_body.getPropertyValue("ParaAdjust"))
    assert abs(int(paras[1].getPropertyValue("ParaTopMargin")) - int(text_body.getPropertyValue("ParaTopMargin"))) <= 5
    assert abs(int(paras[1].getPropertyValue("ParaBottomMargin")) - int(text_body.getPropertyValue("ParaBottomMargin"))) <= 5


@native_test
@with_native_doc("writer", reuse=False)
def test_unmapped_paragraphs_take_style_values_on_whole_and_partial_writes_uno(
    ctx: Any, doc: Any
) -> None:
    """Unmapped paragraphs on whole and partial writes drop stamped props and show style values."""

    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text_body = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Text body")
    style_tabs = [t.Position for t in text_body.getPropertyValue("ParaTabStops")]
    style_adjust = int(text_body.getPropertyValue("ParaAdjust"))
    style_top = int(text_body.getPropertyValue("ParaTopMargin"))
    style_widows = text_body.getPropertyValue("ParaWidows")

    ts = uno.createUnoStruct("com.sun.star.style.TabStop")
    ts.Position = 2000
    ts.Alignment = TAB_ALIGN_LEFT
    ts.FillChar = " "
    ts.DecimalChar = "."

    def _seed() -> None:
        seed_styled_body(doc, [("Text body", "Alpha."), ("Text body", "Charlie.")])
        paras = body_paragraphs(text)
        for p in paras:
            for prop in ("ParaTabStops", "ParaAdjust", "ParaTopMargin", "ParaWidows"):
                p.setPropertyToDefault(prop)
        set_para_props(paras[0], {"ParaTabStops": (ts,)})
        paras[0].setPropertyValue("ParaAdjust", PARA_ADJUST_BLOCK)
        paras[0].setPropertyValue("ParaTopMargin", 500)
        paras[0].setPropertyValue("ParaWidows", 4)

    def _assert_alpha_props(para: Any) -> None:
        assert para.getPropertyState("ParaTabStops").value == "DIRECT_VALUE"
        stops = [t.Position for t in para.getPropertyValue("ParaTabStops")]
        assert len(stops) == 1 and abs(stops[0] - 2000) <= 5, stops
        assert para.getPropertyState("ParaAdjust").value == "DIRECT_VALUE"
        assert int(para.getPropertyValue("ParaAdjust")) == 2

    def _assert_style_props(para: Any) -> None:
        for prop in ("ParaTabStops", "ParaAdjust", "ParaTopMargin", "ParaWidows"):
            assert para.getPropertyState(prop).value != "DIRECT_VALUE", prop
        assert [t.Position for t in para.getPropertyValue("ParaTabStops")] == style_tabs
        assert int(para.getPropertyValue("ParaAdjust")) == style_adjust
        assert abs(int(para.getPropertyValue("ParaTopMargin")) - style_top) <= 5
        assert para.getPropertyValue("ParaWidows") == style_widows

    # 1. Untracked whole search 2 -> 3: paras[0] keeps Alpha's props; paras[1] and paras[2] show style values.
    _seed()
    res1 = tool.execute(
        tctx,
        target="search",
        old_content="Alpha.\nCharlie.",
        content="<p>A1.</p><p>A2.</p><p>C.</p>",
    )
    assert res1.get("status") == "ok", res1
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["A1.", "A2.", "C."]
    _assert_alpha_props(paras[0])
    _assert_style_props(paras[1])
    _assert_style_props(paras[2])

    # 2. Untracked whole 1 -> 2 with explicit data-lo-para: explicit wins while other stamped props clear.
    _seed()
    res2 = tool.execute(
        tctx,
        target="search",
        old_content="Alpha.",
        content='<p>A1.</p><p data-lo-para="text-align:justify">A2.</p>',
    )
    assert res2.get("status") == "ok", res2
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["A1.", "A2.", "Charlie."]
    assert paras[1].getPropertyState("ParaAdjust").value == "DIRECT_VALUE"
    assert int(paras[1].getPropertyValue("ParaAdjust")) == 2
    for prop in ("ParaTabStops", "ParaTopMargin", "ParaWidows"):
        assert paras[1].getPropertyState(prop).value != "DIRECT_VALUE", prop
    assert [t.Position for t in paras[1].getPropertyValue("ParaTabStops")] == style_tabs

    # 3. Recorded whole 2 -> 3: new later paragraphs show style values, and Reject All restores Alpha and Charlie.
    _seed()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res3 = tool.execute(
            tctx,
            target="search",
            old_content="Alpha.\nCharlie.",
            content="<p>A1.</p><p>A2.</p><p>C.</p>",
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert res3.get("status") == "ok", res3
    paras = body_paragraphs(text)
    a2 = next(p for p in paras if p.getString() == "A2.")
    c_para = next(p for p in paras if p.getString().startswith("C."))
    _assert_style_props(a2)
    _assert_style_props(c_para)
    reject_all_changes(doc, ctx)
    assert body_texts(text) == ["Alpha.", "Charlie."]
    restored = body_paragraphs(text)
    _assert_alpha_props(restored[0])
    assert restored[1].getPropertyState("ParaTabStops").value != "DIRECT_VALUE"

    # 4. Recorded partial selection mid-Alpha to mid-Charlie (2 -> 3): Mid. shows style values, and Reject All restores both.
    _seed()
    paras = body_paragraphs(text)
    sel = text.createTextCursorByRange(paras[0].getStart())
    sel.goRight(2, False)
    end_cur = text.createTextCursorByRange(paras[1].getStart())
    end_cur.goRight(4, False)
    sel.gotoRange(end_cur.getStart(), True)
    doc.getCurrentController().select(sel)
    doc.setPropertyValue("RecordChanges", True)
    try:
        res4 = tool.execute(
            tctx,
            target="selection",
            content="<p>pha one.</p><p>Mid.</p><p>Char</p>",
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert res4.get("status") == "ok", res4
    mid = next(p for p in body_paragraphs(text) if p.getString() == "Mid.")
    _assert_style_props(mid)
    reject_all_changes(doc, ctx)
    assert body_texts(text) == ["Alpha.", "Charlie."]
    restored = body_paragraphs(text)
    _assert_alpha_props(restored[0])
    # SwRedlineExtraData_FormatColl::Reject (sw/source/core/doc/docredln.cxx:1191) restores the
    # pool defaults saved by lcl_CopyStyle (DocumentRedlineManager.cxx:450-452) via InsertItemSet,
    # so compare resolved values rather than property state on the rejected tail paragraph.
    assert [t.Position for t in restored[1].getPropertyValue("ParaTabStops")] == style_tabs
    assert int(restored[1].getPropertyValue("ParaAdjust")) == style_adjust
    assert abs(int(restored[1].getPropertyValue("ParaTopMargin")) - style_top) <= 5
    assert restored[1].getPropertyValue("ParaWidows") == style_widows


@native_test
@with_native_doc("writer", reuse=False)
def test_display_formula_keeps_centering_on_centered_host_uno(ctx: Any, doc: Any) -> None:
    """A display formula keeps direct CENTER alignment when replacing a centered host paragraph."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    # 1. Count mismatch (1 -> 2): unmapped display formula keeps CENTER / DIRECT_VALUE.
    seed_styled_body(doc, [("Text body", "Alpha.")])
    p0 = body_paragraphs(text)[0]
    p0.setPropertyToDefault("ParaAdjust")
    p0.setPropertyValue("ParaAdjust", PARA_ADJUST_CENTER)
    res1 = tool.execute(
        tctx,
        target="search",
        old_content="Alpha.",
        content="<p>Intro</p><p>$$x+1$$</p>",
    )
    assert res1.get("status") == "ok", res1
    formula_para = body_paragraphs(text)[1]
    assert int(formula_para.getPropertyValue("ParaAdjust")) == 3
    assert formula_para.getPropertyState("ParaAdjust").value == "DIRECT_VALUE"

    # 2. Equal counts (2 -> 2) with only paragraph 0 centered: mapped formula keeps CENTER / DIRECT_VALUE.
    seed_styled_body(doc, [("Text body", "Alpha."), ("Text body", "Bravo.")])
    paras = body_paragraphs(text)
    for p in paras:
        p.setPropertyToDefault("ParaAdjust")
    paras[0].setPropertyValue("ParaAdjust", PARA_ADJUST_CENTER)
    res2 = tool.execute(
        tctx,
        target="search",
        old_content="Alpha.\nBravo.",
        content="<p>Intro</p><p>$$x+1$$</p>",
    )
    assert res2.get("status") == "ok", res2
    formula_para2 = body_paragraphs(text)[1]
    assert int(formula_para2.getPropertyValue("ParaAdjust")) == 3
    assert formula_para2.getPropertyState("ParaAdjust").value == "DIRECT_VALUE"

    # 3. Control: a non-formula unmapped paragraph still drops the host's stamped CENTER alignment.
    seed_styled_body(doc, [("Text body", "Alpha.")])
    p0 = body_paragraphs(text)[0]
    p0.setPropertyToDefault("ParaAdjust")
    p0.setPropertyValue("ParaAdjust", PARA_ADJUST_CENTER)
    res3 = tool.execute(
        tctx,
        target="search",
        old_content="Alpha.",
        content="<p>Intro</p><p>More</p>",
    )
    assert res3.get("status") == "ok", res3
    plain_para = body_paragraphs(text)[1]
    assert plain_para.getPropertyState("ParaAdjust").value != "DIRECT_VALUE"


def _seed_end_para_props(para: Any) -> None:
    """Direct end-paragraph properties a partial replace must keep on Accept and Reject."""

    ts = uno.createUnoStruct("com.sun.star.style.TabStop")
    ts.Position = 3000
    ts.Alignment = TAB_ALIGN_LEFT
    ts.FillChar = " "
    ts.DecimalChar = "."
    set_para_props(para, {"ParaTabStops": (ts,)})
    para.setPropertyValue("ParaWidows", 4)
    para.setPropertyValue("ParaLeftMargin", 1500)
    para.setPropertyValue("ParaKeepTogether", True)
    para.setPropertyValue("ParaSplit", False)


def _assert_end_para_props(para: Any) -> None:
    """The direct properties ``_seed_end_para_props`` wrote are still on *para*."""
    stops = [(t.Position, t.Alignment.value) for t in para.getPropertyValue("ParaTabStops")]
    assert len(stops) == 1 and abs(stops[0][0] - 3000) <= 5 and stops[0][1] == "LEFT", stops
    assert para.getPropertyValue("ParaWidows") == 4
    assert abs(int(para.getPropertyValue("ParaLeftMargin")) - 1500) <= 5
    assert para.getPropertyValue("ParaKeepTogether") is True
    assert para.getPropertyValue("ParaSplit") is False


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_partial_write_ending_mid_para_keeps_end_direct_props_uno(
    ctx: Any, doc: Any
) -> None:
    """Recorded partial writes ending mid-paragraph preserve the end paragraph's direct props on Accept and Reject."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    def _seed() -> None:
        seed_styled_body(doc, [("Text body", "Alpha clause."), ("Text body", "Bravo tail.")])
        _seed_end_para_props(body_paragraphs(text)[1])

    for mode in ("selection", "search"):
        for resolve, expected_texts in (
            (accept_all_changes, ["AlNew Alpha.", "New Bravo tail."]),
            (reject_all_changes, ["Alpha clause.", "Bravo tail."]),
        ):
            _seed()
            with review_mode("record"):
                if mode == "selection":
                    paras = body_paragraphs(text)
                    sel = text.createTextCursorByRange(paras[0].getStart())
                    sel.goRight(2, False)
                    end_cur = text.createTextCursorByRange(paras[1].getEnd())
                    end_cur.goLeft(len("tail."), False)
                    sel.gotoRange(end_cur.getStart(), True)
                    doc.getCurrentController().select(sel)
                    res = tool.execute(
                        tctx, target="selection", content="<p>New Alpha.</p><p>New Bravo </p>"
                    )
                else:
                    res = tool.execute(
                        tctx,
                        target="search",
                        old_content="pha clause.\nBravo ",
                        content="<p>New Alpha.</p><p>New Bravo </p>",
                    )
            assert res.get("status") == "ok", (mode, res)
            resolve(doc, ctx)
            paras = body_paragraphs(text)
            assert [p.getString() for p in paras] == expected_texts, (mode, [p.getString() for p in paras])
            for prop in ("ParaTabStops", "ParaWidows", "ParaLeftMargin", "ParaKeepTogether", "ParaSplit"):
                assert paras[0].getPropertyState(prop).value != "DIRECT_VALUE", (mode, prop)
            _assert_end_para_props(paras[1])


def _write_from_para_start(doc: Any, tctx: Any, mode: str, content: str) -> dict[str, Any]:
    """Partial write over ``Alpha clause.`` through ``Bravo `` by *mode* (``selection`` or ``search``)."""
    text = doc.getText()
    if mode == "selection":
        paras = body_paragraphs(text)
        sel = text.createTextCursorByRange(paras[0].getStart())
        end_cur = text.createTextCursorByRange(paras[1].getEnd())
        end_cur.goLeft(len("tail."), False)
        sel.gotoRange(end_cur.getStart(), True)
        doc.getCurrentController().select(sel)
        return ApplyDocumentContent().execute(tctx, target="selection", content=content)
    return ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="Alpha clause.\nBravo ",
        content=content,
    )


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_partial_write_from_para_start_keeps_end_direct_props_uno(
    ctx: Any, doc: Any
) -> None:
    """Recorded partial writes from a paragraph start keep the end paragraph's direct props."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    seed_texts = ["Alpha clause.", "Bravo tail.", "Charlie."]

    def _seed() -> None:
        seed_styled_body(
            doc,
            [
                ("Text body", "Alpha clause."),
                ("Quotations", "Bravo tail."),
                ("Text body", "Charlie."),
            ],
        )
        paras = body_paragraphs(text)
        paras[0].setPropertyValue("ParaLeftMargin", 700)
        paras[0].setPropertyValue("ParaWidows", 3)
        _seed_end_para_props(paras[1])

    def _assert_start_props(para: Any) -> None:
        assert para.getPropertyValue("ParaStyleName") == "Text body"
        assert abs(int(para.getPropertyValue("ParaLeftMargin")) - 700) <= 5
        assert para.getPropertyValue("ParaWidows") == 3

    contents = (
        ("<p>New Alpha.</p><p>New Bravo </p>", ["New Alpha.", "New Bravo tail.", "Charlie."], True),
        ("<p>Only </p>", ["Only tail.", "Charlie."], False),
    )
    for mode in ("selection", "search"):
        for content, accept_texts, two_block in contents:
            for resolve, expected in (
                (accept_all_changes, accept_texts),
                (reject_all_changes, seed_texts),
            ):
                _seed()
                with review_mode("record"):
                    res = _write_from_para_start(doc, tctx, mode, content)
                assert res.get("status") == "ok", (mode, content, res)
                resolve(doc, ctx)
                paras = body_paragraphs(text)
                texts = [p.getString() for p in paras]
                assert texts == expected, (mode, content, texts)
                if resolve is accept_all_changes:
                    tail = paras[1] if two_block else paras[0]
                    assert tail.getPropertyValue("ParaStyleName") == "Quotations", (mode, content)
                    _assert_end_para_props(tail)
                    if two_block:
                        _assert_start_props(paras[0])
                else:
                    _assert_start_props(paras[0])
                    assert paras[1].getPropertyValue("ParaStyleName") == "Quotations", (mode, content)
                    _assert_end_para_props(paras[1])


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_partial_write_from_para_start_bookmark_on_first_para_uno(ctx: Any, doc: Any) -> None:
    """A bookmark over exactly the first paragraph of a recorded from-start partial write lands on the first new paragraph after Accept All, and after Reject All it ends after that paragraph's break.

    The write imports at the end paragraph's start, after the struck text, and
    ``bookmark_restore.extend_bookmarks_over_insert`` documents that widening on Reject All.
    """
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    for mode in ("selection", "search"):
        for resolve, want_texts, want_mark in (
            (accept_all_changes, ["New Alpha.", "New Bravo tail.", "Charlie."], "New Alpha."),
            (reject_all_changes, ["Alpha clause.", "Bravo tail.", "Charlie."], "Alpha clause.\n"),
        ):
            seed_styled_body(
                doc,
                [
                    ("Text body", "Alpha clause."),
                    ("Quotations", "Bravo tail."),
                    ("Text body", "Charlie."),
                ],
            )
            clear_bookmarks(doc)
            paras = body_paragraphs(text)
            add_range_bookmark(doc, text, paras[0].getStart(), paras[0].getEnd(), "bmP0")
            with review_mode("record"):
                res = _write_from_para_start(doc, tctx, mode, "<p>New Alpha.</p><p>New Bravo </p>")
            assert res.get("status") == "ok", (mode, resolve.__name__, res)
            resolve(doc, ctx)
            assert body_texts(text) == want_texts, (mode, resolve.__name__, body_texts(text))
            assert doc.getBookmarks().hasByName("bmP0"), (mode, resolve.__name__)
            got_mark = normalize_linebreaks(doc.getBookmarks().getByName("bmP0").getAnchor().getString())
            assert got_mark == want_mark, (mode, resolve.__name__, got_mark)


@native_test
@with_native_doc("writer", reuse=False)
def test_partial_write_from_para_start_restores_first_layout_when_end_has_no_direct_props_uno(
    ctx: Any, doc: Any
) -> None:
    """A partial write from a paragraph start restores the first paragraph's layout onto the first new paragraph when the end paragraph has none.

    The import lands in the end paragraph. With no direct properties there, the first new
    paragraph still receives the first paragraph's direct layout while later unmapped
    paragraphs show their style's own values. Reject restores the seed.
    """
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text_body = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Text body")
    style_left = int(text_body.getPropertyValue("ParaLeftMargin"))
    seed_paras = [
        ("Text body", "Alpha clause."),
        ("Text body", "Bravo tail."),
        ("Text body", "Charlie."),
    ]
    seed_texts = ["Alpha clause.", "Bravo tail.", "Charlie."]
    accepted = ["One.", "Two.", "Bravo2 tail.", "Charlie."]
    content = "<p>One.</p><p>Two.</p><p>Bravo2 </p>"

    def _seed() -> None:
        seed_styled_body(doc, seed_paras)
        body_paragraphs(text)[0].setPropertyValue("ParaLeftMargin", 700)

    def _write() -> dict[str, Any]:
        return tool.execute(
            tctx,
            target="search",
            old_content="Alpha clause.\nBravo ",
            content=content,
        )

    def _assert_accepted() -> None:
        paras = body_paragraphs(text)
        texts = [p.getString() for p in paras]
        assert texts == accepted, texts
        assert abs(int(paras[0].getPropertyValue("ParaLeftMargin")) - 700) <= 5, (
            paras[0].getPropertyValue("ParaLeftMargin"),
        )
        assert paras[1].getPropertyState("ParaLeftMargin").value != "DIRECT_VALUE"
        assert abs(int(paras[1].getPropertyValue("ParaLeftMargin")) - style_left) <= 5, (
            paras[1].getPropertyValue("ParaLeftMargin"),
        )
        assert paras[2].getPropertyState("ParaLeftMargin").value != "DIRECT_VALUE"

    _seed()
    with review_mode("record"):
        res = _write()
    assert res.get("status") == "ok", res
    accept_all_changes(doc, ctx)
    _assert_accepted()

    _seed()
    with review_mode("record"):
        res = _write()
    assert res.get("status") == "ok", res
    reject_all_changes(doc, ctx)
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == seed_texts, [p.getString() for p in paras]
    assert abs(int(paras[0].getPropertyValue("ParaLeftMargin")) - 700) <= 5
    assert paras[1].getPropertyState("ParaLeftMargin").value != "DIRECT_VALUE"

    _seed()
    with review_mode("off"):
        res = _write()
    assert res.get("status") == "ok", res
    _assert_accepted()


@native_test
@with_native_doc("writer")
def test_recorded_full_document_keeps_cell_paragraph_styles_uno(ctx: Any, doc: Any) -> None:
    """Recorded full_document replace restores <td> styles from the struck table while keeping <th>."""
    body = doc.getText()
    body.setString("Before\nAfter")
    cur = body.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEndOfParagraph(False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    body.insertTextContent(cur, tbl, False)
    for cell_name, text in (("A1", "One"), ("B1", "Two")):
        cell = tbl.getCellByName(cell_name)
        cell_cur = cell.createTextCursor()
        cell_cur.setPropertyValue("ParaStyleName", "Standard")
        cell.insertString(cell_cur, text, False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx,
            target="full_document",
            content="<p>Before</p><table><tr><td>One</td><th>Two</th></tr></table><p>After</p>",
        )
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tables = doc.getTextTables()
    assert tables.getCount() == 1
    new_tbl = tables.getByIndex(0)
    styles = [
        body_paragraphs(new_tbl.getCellByName(name))[0].getPropertyValue("ParaStyleName")
        for name in ("A1", "B1")
    ]
    assert styles == ["Standard", "Table Heading"], styles


@native_test
@with_native_doc("writer", reuse=False)
def test_second_recorded_full_document_keeps_cell_paragraph_styles_uno(ctx: Any, doc: Any) -> None:
    """A second Record-mode full_document write skips the already-struck table when pairing."""
    body = doc.getText()
    body.setString("Before\nAfter")
    cur = body.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEndOfParagraph(False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    body.insertTextContent(cur, tbl, False)
    for cell_name, text in (("A1", "One"), ("B1", "Two")):
        cell = tbl.getCellByName(cell_name)
        cell_cur = cell.createTextCursor()
        cell_cur.setPropertyValue("ParaStyleName", "Standard")
        cell.insertString(cell_cur, text, False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    html = "<p>Before</p><table><tr><td>One</td><td>Two</td></tr></table><p>After</p>"
    try:
        with review_mode("record"):
            first = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=html)
            assert first.get("status") == "ok", first
            second = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=html)
            assert second.get("status") == "ok", second
        accept_all_changes(doc, ctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tables = doc.getTextTables()
    assert tables.getCount() == 1
    new_tbl = tables.getByIndex(0)
    styles = [
        body_paragraphs(new_tbl.getCellByName(name))[0].getPropertyValue("ParaStyleName")
        for name in ("A1", "B1")
    ]
    assert styles == ["Standard", "Standard"], styles


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_full_document_over_leading_table_keeps_cell_paragraph_styles_uno(
    ctx: Any, doc: Any
) -> None:
    """A recorded full_document write over a leading table does not double-count it."""
    body = doc.getText()
    body.setString("After")
    cur = body.createTextCursor()
    cur.gotoStart(False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    body.insertTextContent(cur, tbl, False)
    for cell_name, text in (("A1", "One"), ("B1", "Two")):
        cell = tbl.getCellByName(cell_name)
        cell_cur = cell.createTextCursor()
        cell_cur.setPropertyValue("ParaStyleName", "Standard")
        cell.insertString(cell_cur, text, False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    html = "<table><tr><td>One</td><td>Two</td></tr></table><p>After</p>"
    try:
        with review_mode("record"):
            res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=html)
            assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tables = doc.getTextTables()
    assert tables.getCount() == 1
    new_tbl = tables.getByIndex(0)
    styles = [
        body_paragraphs(new_tbl.getCellByName(name))[0].getPropertyValue("ParaStyleName")
        for name in ("A1", "B1")
    ]
    assert styles == ["Standard", "Standard"], styles


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_full_document_over_table_only_document_keeps_cell_paragraph_styles_uno(
    ctx: Any, doc: Any
) -> None:
    """A recorded full_document write over a table-only document keeps cell paragraph styles."""
    body = doc.getText()
    body.setString("")
    cur = body.createTextCursor()
    cur.gotoStart(False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    body.insertTextContent(cur, tbl, False)
    for cell_name, text in (("A1", "One"), ("B1", "Two")):
        cell = tbl.getCellByName(cell_name)
        cell_cur = cell.createTextCursor()
        cell_cur.setPropertyValue("ParaStyleName", "Standard")
        cell.insertString(cell_cur, text, False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    html = "<table><tr><td>One</td><td>Two</td></tr></table>"
    try:
        with review_mode("record"):
            res = ApplyDocumentContent().execute(tool_ctx, target="full_document", content=html)
            assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tables = doc.getTextTables()
    assert tables.getCount() == 1
    new_tbl = tables.getByIndex(0)
    styles = [
        body_paragraphs(new_tbl.getCellByName(name))[0].getPropertyValue("ParaStyleName")
        for name in ("A1", "B1")
    ]
    assert styles == ["Standard", "Standard"], styles


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_full_document_skips_cell_styles_when_shape_changes_uno(ctx: Any, doc: Any) -> None:
    """Recorded full_document replace keeps Table Contents when a table's cell names or cell paragraph count change."""
    body = doc.getText()
    body.setString("Before\nMid\nAfter")
    cur = body.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEndOfParagraph(False)
    tbl1 = doc.createInstance("com.sun.star.text.TextTable")
    tbl1.initialize(1, 1)
    body.insertTextContent(cur, tbl1, False)
    cell1 = tbl1.getCellByName("A1")
    c1_cur = cell1.createTextCursor()
    c1_cur.setPropertyValue("ParaStyleName", "Heading 1")
    cell1.insertString(c1_cur, "Title", False)
    cell1.insertControlCharacter(c1_cur, PARAGRAPH_BREAK, False)
    c1_cur.setPropertyValue("ParaStyleName", "Standard")
    cell1.insertString(c1_cur, "Body", False)

    cur.gotoEnd(False)
    cur.gotoStartOfParagraph(False)
    tbl2 = doc.createInstance("com.sun.star.text.TextTable")
    tbl2.initialize(2, 1)
    body.insertTextContent(cur, tbl2, False)
    for cell_name, style, text in (("A1", "Heading 2", "Head"), ("A2", "Standard", "Body")):
        cell = tbl2.getCellByName(cell_name)
        cell_cur = cell.createTextCursor()
        cell_cur.setPropertyValue("ParaStyleName", style)
        cell.insertString(cell_cur, text, False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx,
            target="full_document",
            content=(
                "<p>Before</p>"
                "<table><tr><td><p>Body</p></td></tr></table>"
                "<p>Mid</p>"
                "<table><tr><td>New</td></tr><tr><td>Head</td></tr><tr><td>Body</td></tr></table>"
                "<p>After</p>"
            ),
        )
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    tables = doc.getTextTables()
    assert tables.getCount() == 2
    t1_paras = body_paragraphs(tables.getByIndex(0).getCellByName("A1"))
    assert [p.getString() for p in t1_paras] == ["Body"]
    assert t1_paras[0].getPropertyValue("ParaStyleName") == "Table Contents"
    t2_a1_paras = body_paragraphs(tables.getByIndex(1).getCellByName("A1"))
    assert [p.getString() for p in t2_a1_paras] == ["New"]
    assert t2_a1_paras[0].getPropertyValue("ParaStyleName") == "Table Contents"


@native_test
@with_native_doc("writer", reuse=False)
def test_host_borders_and_outline_do_not_leak_and_explicit_break_survives_uno(
    ctx: Any, doc: Any
) -> None:
    """Copied host borders/OutlineLevel clear on later paragraphs, while explicit border and page break survive."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    border = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    border.Color = 0x000000
    border.OuterLineWidth = 35
    border.LineStyle = 0

    # 1. Different-width inline border and content-asked page-break-before survive on an unmapped paragraph.
    seed_styled_body(doc, [("Text body", "Alpha.")])
    p0 = body_paragraphs(text)[0]
    p0.setPropertyValue("LeftBorder", border)
    p0.setPropertyValue("BreakType", PAGE_BEFORE)

    res = tool.execute(
        tctx,
        target="search",
        old_content="Alpha.",
        content='<p>First</p><p style="border-left: 2pt solid #000000; page-break-before: always">Second</p>',
    )
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["First", "Second"]
    assert paras[1].getPropertyState("LeftBorder").value == "DIRECT_VALUE"
    assert paras[1].getPropertyValue("LeftBorder").OuterLineWidth > 35
    assert paras[1].getPropertyValue("BreakType") == PAGE_BEFORE

    # 2. 2 -> 2 mapped rewrite: P0's LeftBorder and OutlineLevel 2 do not leak onto plain P1.
    seed_styled_body(doc, [("Text body", "Alpha."), ("Text body", "Bravo.")])
    paras = body_paragraphs(text)
    paras[0].setPropertyValue("LeftBorder", border)
    paras[0].setPropertyValue("OutlineLevel", 2)
    res2 = tool.execute(
        tctx,
        target="search",
        old_content="Alpha.\nBravo.",
        content="<p>First.</p><p>Second.</p>",
    )
    assert res2.get("status") == "ok", res2
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["First.", "Second."]
    assert paras[0].getPropertyState("LeftBorder").value == "DIRECT_VALUE"
    assert paras[0].getPropertyValue("OutlineLevel") == 2
    assert paras[1].getPropertyState("LeftBorder").value != "DIRECT_VALUE"
    assert paras[1].getPropertyState("OutlineLevel").value != "DIRECT_VALUE"

    # 3. 1 -> 2 unmapped rewrite: P0's LeftBorder and OutlineLevel 2 clear on the unmapped paragraph.
    seed_styled_body(doc, [("Text body", "Alpha.")])
    p0 = body_paragraphs(text)[0]
    p0.setPropertyValue("LeftBorder", border)
    p0.setPropertyValue("OutlineLevel", 2)
    res3 = tool.execute(
        tctx,
        target="search",
        old_content="Alpha.",
        content="<p>First.</p><p>Unmapped.</p>",
    )
    assert res3.get("status") == "ok", res3
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["First.", "Unmapped."]
    assert paras[0].getPropertyState("LeftBorder").value == "DIRECT_VALUE"
    assert paras[0].getPropertyValue("OutlineLevel") == 2
    assert paras[1].getPropertyState("LeftBorder").value != "DIRECT_VALUE"
    assert paras[1].getPropertyState("OutlineLevel").value != "DIRECT_VALUE"


_LEADING_TABLE_HTML = (
    "<table><tr><td>T</td></tr></table>"
    '<p data-lo-style="Textbody">B</p>'
    '<p data-lo-style="Textbody">C</p>'
)


def _seed_leading_table_hosts(
    doc: Any,
    *,
    count: int = 3,
    prefix: bool = False,
    suffix: bool = False,
    old_table: bool = False,
    h2_page_break: bool = False,
) -> None:
    """Seed Text body hosts H1 (RIGHT), H2 (CENTER, margin 2000), H3 (margin 1000)."""
    rows: list[tuple[str, str]] = []
    if prefix:
        rows.append(("Text body", "P0"))
    rows.extend(("Text body", f"H{idx}") for idx in range(1, count + 1))
    if suffix:
        rows.append(("Text body", "P4"))
    seed_styled_body(doc, rows)
    paras = body_paragraphs(doc.getText())
    for para in paras:
        para.setPropertyToDefault("ParaAdjust")
        para.setPropertyToDefault("ParaLeftMargin")
        para.setPropertyToDefault("BreakType")
    offset = 1 if prefix else 0
    paras[offset].setPropertyValue("ParaAdjust", PARA_ADJUST_RIGHT)
    if count >= 2:
        paras[offset + 1].setPropertyValue("ParaAdjust", PARA_ADJUST_CENTER)
        paras[offset + 1].setPropertyValue("ParaLeftMargin", 2000)
        if h2_page_break:
            paras[offset + 1].setPropertyValue("BreakType", PAGE_BEFORE)
    if count >= 3:
        paras[offset + 2].setPropertyValue("ParaLeftMargin", 1000)
    if old_table:
        insert_named_table(doc, "OldLead", 1, 1, {"A1": "old"}, at=doc.getText().getStart())


@native_test
@with_native_doc("writer", reuse=False)
def test_leading_imported_table_keeps_paragraph_slots_uno(ctx: Any, doc: Any) -> None:
    """An imported leading table takes host slot 0 at body start, mid-document, and after an old table."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    default_adjust = int(
        doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Text body").getPropertyValue("ParaAdjust")
    )

    # 1. full_document over 3 hosts: T takes H1's slot, B takes H2, C takes H3.
    _seed_leading_table_hosts(doc, count=3)
    res1 = tool.execute(tctx, target="full_document", content=_LEADING_TABLE_HTML)
    assert res1.get("status") == "ok", res1
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["B", "C"]
    assert int(paras[0].getPropertyValue("ParaAdjust")) == 3
    assert paras[0].getPropertyValue("ParaLeftMargin") == 2000
    assert int(paras[1].getPropertyValue("ParaAdjust")) == default_adjust
    assert paras[1].getPropertyValue("ParaLeftMargin") == 1000

    # 2. full_document over 2 hosts: true count mismatch (3 != 2) restores nothing.
    _seed_leading_table_hosts(doc, count=2)
    res2 = tool.execute(tctx, target="full_document", content=_LEADING_TABLE_HTML)
    assert res2.get("status") == "ok", res2
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["B", "C"]
    assert int(paras[0].getPropertyValue("ParaAdjust")) == default_adjust
    assert paras[0].getPropertyValue("ParaLeftMargin") == 0
    assert int(paras[1].getPropertyValue("ParaAdjust")) == default_adjust
    assert paras[1].getPropertyValue("ParaLeftMargin") == 0

    # 3. Mid-document search over H1..H3 in [P0, H1, H2, H3, P4].
    _seed_leading_table_hosts(doc, count=3, prefix=True, suffix=True)
    res3 = tool.execute(tctx, target="search", old_content="H1\nH2\nH3", content=_LEADING_TABLE_HTML)
    assert res3.get("status") == "ok", res3
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["P0", "B", "C", "P4"]
    assert int(paras[1].getPropertyValue("ParaAdjust")) == 3
    assert paras[1].getPropertyValue("ParaLeftMargin") == 2000
    assert int(paras[2].getPropertyValue("ParaAdjust")) == default_adjust
    assert paras[2].getPropertyValue("ParaLeftMargin") == 1000

    # 4. Search after an existing leading table: OldLead is skipped and preserved, T takes H1's slot.
    _seed_leading_table_hosts(doc, count=3, suffix=True, old_table=True)
    res4 = tool.execute(tctx, target="search", old_content="H1\nH2\nH3", content=_LEADING_TABLE_HTML)
    assert res4.get("status") == "ok", res4
    assert doc.getTextTables().hasByName("OldLead")
    separator, *paras = body_paragraphs(text)
    assert separator.getString() == ""  # keeps T apart from OldLead
    assert [p.getString() for p in paras] == ["B", "C", "P4"]
    assert int(paras[0].getPropertyValue("ParaAdjust")) == 3
    assert paras[0].getPropertyValue("ParaLeftMargin") == 2000
    assert int(paras[1].getPropertyValue("ParaAdjust")) == default_adjust
    assert paras[1].getPropertyValue("ParaLeftMargin") == 1000


@native_test
@with_native_doc("writer", reuse=False)
def test_leading_imported_table_restores_break_uno(ctx: Any, doc: Any) -> None:
    """full_document with a leading table preserves H2's page break on B when counts match and refuses on mismatch."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    # Equal count (3 -> 3): B receives H2's PAGE_BEFORE break and the document stays 2 pages.
    _seed_leading_table_hosts(doc, count=3, h2_page_break=True)
    res = tool.execute(tctx, target="full_document", content=_LEADING_TABLE_HTML)
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["B", "C"]
    assert paras[0].getPropertyValue("BreakType") == PAGE_BEFORE
    assert doc.getCurrentController().getPropertyValue("PageCount") == 2

    # Mismatched count (2 -> 3): H2's break cannot map, so the write rolls back.
    _seed_leading_table_hosts(doc, count=2, h2_page_break=True)
    res_mismatch = tool.execute(tctx, target="full_document", content=_LEADING_TABLE_HTML)
    assert res_mismatch.get("status") == "error", res_mismatch
    assert res_mismatch.get("code") == "OBJECT_IN_REPLACE_RANGE", res_mismatch
    assert body_texts(text) == ["H1", "H2"]


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_leading_imported_table_keeps_paragraph_slots_uno(ctx: Any, doc: Any) -> None:
    """Recorded mid-document search with a leading table maps B/C while pending and restores hosts on Reject All."""
    text = doc.getText()
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    default_adjust = int(
        doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Text body").getPropertyValue("ParaAdjust")
    )

    _seed_leading_table_hosts(doc, count=3, prefix=True, suffix=True)
    with review_mode("record"):
        res = tool.execute(tctx, target="search", old_content="H1\nH2\nH3", content=_LEADING_TABLE_HTML)
    assert res.get("status") == "ok", res

    by_text = {p.getString(): p for p in body_paragraphs(text)}
    assert "B" in by_text and "C" in by_text, list(by_text)
    assert int(by_text["B"].getPropertyValue("ParaAdjust")) == 3
    assert by_text["B"].getPropertyValue("ParaLeftMargin") == 2000
    assert int(by_text["C"].getPropertyValue("ParaAdjust")) == default_adjust
    assert by_text["C"].getPropertyValue("ParaLeftMargin") == 1000

    reject_all_changes(doc, ctx)
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["P0", "H1", "H2", "H3", "P4"]
    assert int(paras[1].getPropertyValue("ParaAdjust")) == 1
    assert paras[1].getPropertyValue("ParaLeftMargin") == 0
    assert int(paras[2].getPropertyValue("ParaAdjust")) == 3
    assert paras[2].getPropertyValue("ParaLeftMargin") == 2000
    assert int(paras[3].getPropertyValue("ParaAdjust")) == default_adjust
    assert paras[3].getPropertyValue("ParaLeftMargin") == 1000


@native_test
def test_imported_heading_keeps_style_bottom_margin_uno(ctx: Any) -> None:
    """Plain imported headings keep their style's bottom margin, while explicit data-lo-para wins."""
    cases = (
        ("<h1>Definitions</h1><h2>New sub</h2>", [("Definitions", 0), ("New sub", 0)]),
        ('<h1 data-lo-para="margin-bottom:0.499cm">Definitions</h1>', [("Definitions", 499)]),
    )
    for html, expected in cases:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            path = Path(folder) / "word_legal_headings.docx"
            write_word_legal_headings(path)
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
                tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
                res = ApplyDocumentContent().execute(
                    tool_ctx, target="search", old_content="Definitions", content=html
                )
                assert res.get("status") == "ok", res
                fam = doc.getStyleFamilies().getByName("ParagraphStyles")
                by_text = {p.getString(): p for p in body_paragraphs(doc.getText())}
                for text, expected_margin in expected:
                    para = by_text[text]
                    actual = int(para.getPropertyValue("ParaBottomMargin"))
                    assert actual == expected_margin, (text, actual, expected_margin)
                    if expected_margin == 0:
                        style = fam.getByName(para.getPropertyValue("ParaStyleName"))
                        assert actual == int(style.getPropertyValue("ParaBottomMargin"))


@native_test
@with_native_doc("writer", reuse=False)
def test_mid_paragraph_block_search_keeps_host_half_cm_bottom_margin_uno(ctx: Any, doc: Any) -> None:
    """A mid-paragraph block write must not reset a direct 0.5 cm (499) margin on the host head paragraph."""
    seed_styled_body(doc, [("Standard", "Keep head target tail")])
    text = doc.getText()
    head = body_paragraphs(text)[0]
    head.setPropertyValue("ParaBottomMargin", 500)
    assert int(head.getPropertyValue("ParaBottomMargin")) == 499

    tctx = native_writer_tool_context(doc, ctx)
    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content="target", content="<p>A</p><p>B</p>"
    )
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert len(paras) == 2, [p.getString() for p in paras]
    assert int(paras[0].getPropertyValue("ParaBottomMargin")) == 499


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_list_inserted_next_to_formatted_paragraph_keeps_first_bullet_uno(
    ctx: Any, doc: Any
) -> None:
    """Inserting <ul> or <ol> next to a directly formatted paragraph keeps the first item's numbering."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    def _seed_anchor(kind: str) -> None:
        text.setString("")
        cur = text.createTextCursor()
        cur.setAllPropertiesToDefault()
        clear_direct_numbering(cur)
        if kind == "centered":
            cur.setPropertyValue("ParaAdjust", PARA_ADJUST_CENTER)
        elif kind == "bold":
            cur.setPropertyValue("CharWeight", 150.0)
        text.insertString(cur, "Anchor", False)

    places = (
        ("after", {"target": "search", "old_content": "Anchor", "position": "after"}, True),
        ("before", {"target": "search", "old_content": "Anchor", "position": "before"}, False),
        ("end", {"target": "end"}, True),
        ("beginning", {"target": "beginning"}, False),
    )

    for kind in ("centered", "bold"):
        for place, kwargs, anchor_first in places:
            for tag in ("ul", "ol"):
                _seed_anchor(kind)
                res = tool.execute(
                    tctx, content=f"<{tag}><li>One</li><li>Two</li></{tag}>", **kwargs
                )
                assert res.get("status") == "ok", (kind, place, tag, res)
                paras = body_paragraphs(text)
                expected = ["Anchor", "One", "Two"] if anchor_first else ["One", "Two", "Anchor"]
                assert [p.getString() for p in paras] == expected, (kind, place, tag)
                anchor, item1, item2 = (paras[0], paras[1], paras[2]) if anchor_first else (paras[2], paras[0], paras[1])
                assert anchor.getPropertyValue("NumberingStyleName") == "", (kind, place, tag)
                if kind == "centered":
                    assert int(anchor.getPropertyValue("ParaAdjust")) == 3, (place, tag)
                else:
                    assert anchor.getPropertyValue("CharWeight") == 150.0, (place, tag)

                num1 = item1.getPropertyValue("NumberingStyleName")
                num2 = item2.getPropertyValue("NumberingStyleName")
                assert num1 and num1 == num2, (kind, place, tag, num1, num2)
                assert item1.getPropertyValue("ListId") == item2.getPropertyValue("ListId"), (kind, place, tag)
                if tag == "ol":
                    assert item1.getPropertyValue("ListLabelString") == "1.", (kind, place)
                    assert item2.getPropertyValue("ListLabelString") == "2.", (kind, place)

    # Single-item lists keep their numbering too.
    for tag in ("ul", "ol"):
        _seed_anchor("centered")
        res = tool.execute(
            tctx,
            target="search",
            old_content="Anchor",
            position="after",
            content=f"<{tag}><li>Solo</li></{tag}>",
        )
        assert res.get("status") == "ok", (tag, res)
        paras = body_paragraphs(text)
        assert [p.getString() for p in paras] == ["Anchor", "Solo"]
        assert paras[1].getPropertyValue("NumberingStyleName"), tag
        if tag == "ol":
            assert paras[1].getPropertyValue("ListLabelString") == "1."

    # Wrapped lists (e.g. inside <blockquote>) keep the first item's numbering too.
    _seed_anchor("centered")
    res = tool.execute(
        tctx,
        target="search",
        old_content="Anchor",
        position="after",
        content="<blockquote><ol><li>One</li><li>Two</li></ol></blockquote>",
    )
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Anchor", "One", "Two"]
    num1 = paras[1].getPropertyValue("NumberingStyleName")
    num2 = paras[2].getPropertyValue("NumberingStyleName")
    assert num1 and num1 == num2, (num1, num2)
    assert paras[1].getPropertyValue("ListId") == paras[2].getPropertyValue("ListId")
    assert paras[1].getPropertyValue("ListLabelString") == "1."
    assert paras[2].getPropertyValue("ListLabelString") == "2."

    # Caret in an empty centered paragraph with a page break keeps both the first bullet and PAGE_BEFORE.
    text.setString("")
    cur = text.createTextCursor()
    cur.setAllPropertiesToDefault()
    clear_direct_numbering(cur)
    text.insertString(cur, "Before", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaAdjust", PARA_ADJUST_CENTER)
    cur.setPropertyValue("BreakType", PAGE_BEFORE)
    doc.getCurrentController().select(cur)
    res = tool.execute(tctx, target="selection", content="<ul><li>One</li><li>Two</li></ul>")
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Before", "One", "Two"]
    assert paras[1].getPropertyValue("NumberingStyleName")
    assert paras[1].getPropertyValue("ListId") == paras[2].getPropertyValue("ListId")
    assert paras[1].getPropertyValue("BreakType") == PAGE_BEFORE

    # target="end" still carries the preceding paragraph's direct font onto inserted list items.
    text.setString("")
    cur = text.createTextCursor()
    cur.setAllPropertiesToDefault()
    clear_direct_numbering(cur)
    cur.setPropertyValue("CharWeight", 150.0)
    cur.setPropertyValue("CharHeight", 20.0)
    cur.setPropertyValue("CharColor", 0xFF0000)
    text.insertString(cur, "Styled", False)
    res = tool.execute(tctx, target="end", content="<ul><li>One</li><li>Two</li></ul>")
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["Styled", "One", "Two"]
    for item in paras[1:]:
        assert item.getPropertyValue("NumberingStyleName")
        p_cur = text.createTextCursorByRange(item.getStart())
        p_cur.gotoEndOfParagraph(True)
        assert p_cur.getPropertyValue("CharWeight") == 150.0
        assert p_cur.getPropertyValue("CharHeight") == 20.0
        assert int(p_cur.getPropertyValue("CharColor")) == 0xFF0000


def _assert_inline_block_layout(para: Any, expected_break: Any, *, label: object) -> None:
    """Assert margins, indent, line height, 4-sided border, and page break on *para*."""
    assert abs(int(para.getPropertyValue("ParaLeftMargin")) - 2000) <= 5, (
        label, para.getPropertyValue("ParaLeftMargin")
    )
    assert abs(int(para.getPropertyValue("ParaTopMargin")) - 1000) <= 5, (
        label, para.getPropertyValue("ParaTopMargin")
    )
    assert abs(int(para.getPropertyValue("ParaFirstLineIndent")) - 1000) <= 5, (
        label, para.getPropertyValue("ParaFirstLineIndent")
    )
    ls = para.getPropertyValue("ParaLineSpacing")
    assert (int(ls.Mode), int(ls.Height)) == (0, 200), (label, ls.Mode, ls.Height)
    for side in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
        border = para.getPropertyValue(side)
        assert int(border.OuterLineWidth) > 0, (label, side, border.OuterLineWidth)
    assert para.getPropertyValue("BreakType") == expected_break, (
        label, para.getPropertyValue("BreakType"), expected_break
    )


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_first_paragraph_layout_table_uno(ctx: Any, doc: Any) -> None:
    """First added or replaced <p style=...> keeps margins, indent, line height, border, and page breaks."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    undo_mgr = doc.getUndoManager()
    default_adjust = int(
        doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Standard").getPropertyValue("ParaAdjust")
    )

    def _seed_three(kind: str) -> None:
        seed_styled_body(doc, [("Standard", "first"), ("Standard", "second"), ("Standard", "third")])
        second = body_paragraphs(text)[1]
        if kind == "spaced":
            second.setPropertyValue("ParaBottomMargin", 500)
        elif kind == "centered":
            second.setPropertyValue("ParaAdjust", PARA_ADJUST_CENTER)
        elif kind == "list":
            second.setPropertyValue("NumberingStyleName", "List 1")
        elif kind == "bold":
            cur = text.createTextCursorByRange(second)
            cur.setPropertyValue("CharWeight", 150.0)
        undo_mgr.clear()

    def _assert_second_formatting(para: Any, kind: str, label: object) -> None:
        if kind == "spaced":
            assert abs(int(para.getPropertyValue("ParaBottomMargin")) - 500) <= 5, (
                label, para.getPropertyValue("ParaBottomMargin")
            )
        elif kind == "centered":
            assert int(para.getPropertyValue("ParaAdjust")) == 3, (label, para.getPropertyValue("ParaAdjust"))
        elif kind == "list":
            assert numbering_style_name(para.getPropertyValue("NumberingStyleName")) == "List 1", label
        elif kind == "bold":
            cur = text.createTextCursorByRange(para)
            assert float(cur.getPropertyValue("CharWeight")) == 150.0, label
        else:
            assert int(para.getPropertyValue("ParaBottomMargin")) == 0, label
            assert int(para.getPropertyValue("ParaAdjust")) == default_adjust, label
            assert numbering_style_name(para.getPropertyValue("NumberingStyleName")) == "", label

    break_specs = (
        ("page-break-before:always", PAGE_BEFORE),
        ("page-break-after:always", PAGE_AFTER),
        ("break-before:page", PAGE_BEFORE),
        ("break-after:page", PAGE_AFTER),
    )

    for kind in ("plain", "spaced", "centered", "list", "bold"):
        for position in ("after", "replace"):
            for break_css, expected_break in break_specs:
                label = (kind, position, break_css)
                _seed_three(kind)
                content = (
                    '<p style="margin-left:2cm; margin-top:1cm; text-indent:1cm; line-height:200%; '
                    f'border:1pt solid #000000; {break_css}">New</p>'
                )
                res = tool.execute(
                    tctx,
                    target="search",
                    old_content="second",
                    position=position,
                    content=content,
                )
                assert res.get("status") == "ok", (label, res)
                paras = body_paragraphs(text)
                if position == "after":
                    assert [p.getString() for p in paras] == ["first", "second", "New", "third"], label
                    _assert_second_formatting(paras[1], kind, label)
                    new_para = paras[2]
                    if kind == "list":
                        assert numbering_style_name(new_para.getPropertyValue("NumberingStyleName")) == "", label
                    third = paras[3]
                else:
                    assert [p.getString() for p in paras] == ["first", "New", "third"], label
                    new_para = paras[1]
                    if kind == "list":
                        assert numbering_style_name(new_para.getPropertyValue("NumberingStyleName")) == "List 1", label
                    elif kind == "centered":
                        assert int(new_para.getPropertyValue("ParaAdjust")) == 3, label
                    elif kind == "spaced":
                        assert abs(int(new_para.getPropertyValue("ParaBottomMargin")) - 500) <= 5, label
                    third = paras[2]

                _assert_inline_block_layout(new_para, expected_break, label=label)
                assert paras[0].getPropertyValue("BreakType") == BREAK_NONE, label
                assert third.getPropertyValue("BreakType") == BREAK_NONE, label
                assert int(paras[0].getPropertyValue("ParaLeftMargin")) == 0, label
                assert int(third.getPropertyValue("ParaLeftMargin")) == 0, label

                undo_mgr.undo()
                undone = body_paragraphs(text)
                assert [p.getString() for p in undone] == ["first", "second", "third"], label
                _assert_second_formatting(undone[1], kind, (label, "undo"))

    # Inline margin-left:0 (equal to Standard's default) overrides an old 5 mm ParaLeftMargin,
    # both as the sole replaced block and as the second of two replaced blocks.
    for old_content, content in (
        ("second", '<p style="margin-left:0">New</p>'),
        ("first\nsecond", '<p>first</p><p style="margin-left:0">New</p>'),
    ):
        seed_styled_body(doc, [("Standard", "first"), ("Standard", "second"), ("Standard", "third")])
        body_paragraphs(text)[1].setPropertyValue("ParaLeftMargin", 500)
        undo_mgr.clear()
        res = tool.execute(tctx, target="search", old_content=old_content, position="replace", content=content)
        assert res.get("status") == "ok", (old_content, res)
        paras = body_paragraphs(text)
        assert [p.getString() for p in paras] == ["first", "New", "third"], old_content
        assert int(paras[1].getPropertyValue("ParaLeftMargin")) == 0, old_content
        undo_mgr.undo()
        undone = body_paragraphs(text)
        assert [p.getString() for p in undone] == ["first", "second", "third"], old_content
        assert abs(int(undone[1].getPropertyValue("ParaLeftMargin")) - 500) <= 5, old_content

    # Unsupported CSS length units (em, %) are ignored by LibreOffice, so the replaced
    # paragraph keeps its old direct margin and first-line indent.
    for css in ("margin-left:2em", "text-indent:10%"):
        for old_content, content in (
            ("second", f'<p style="{css}">New</p>'),
            ("first\nsecond", f'<p>first</p><p style="{css}">New</p>'),
        ):
            label = (css, old_content)
            seed_styled_body(doc, [("Standard", "first"), ("Standard", "second"), ("Standard", "third")])
            second = body_paragraphs(text)[1]
            second.setPropertyValue("ParaLeftMargin", 900)
            second.setPropertyValue("ParaFirstLineIndent", 600)
            undo_mgr.clear()
            res = tool.execute(tctx, target="search", old_content=old_content, position="replace", content=content)
            assert res.get("status") == "ok", (label, res)
            paras = body_paragraphs(text)
            assert [p.getString() for p in paras] == ["first", "New", "third"], label
            assert abs(int(paras[1].getPropertyValue("ParaLeftMargin")) - 900) <= 5, (
                label, paras[1].getPropertyValue("ParaLeftMargin")
            )
            assert abs(int(paras[1].getPropertyValue("ParaFirstLineIndent")) - 600) <= 5, (
                label, paras[1].getPropertyValue("ParaFirstLineIndent")
            )

    # Trailing !important on an inline page break still triggers the leading-block guard.
    seed_styled_body(doc, [("Standard", "first"), ("Standard", "second"), ("Standard", "third")])
    body_paragraphs(text)[1].setPropertyValue("ParaBottomMargin", 500)
    undo_mgr.clear()
    res = tool.execute(
        tctx,
        target="search",
        old_content="second",
        position="after",
        content='<h2 style="page-break-after:always !important">New</h2>',
    )
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["first", "second", "New", "third"]
    assert paras[2].getPropertyValue("BreakType") == PAGE_AFTER, paras[2].getPropertyValue("BreakType")


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_first_heading_and_data_lo_style_layout_uno(ctx: Any, doc: Any) -> None:
    """First <h2> and <p data-lo-style='Heading2'> keep page breaks, margins, and line height on every target."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    undo_mgr = doc.getUndoManager()

    targets = (
        ("before", {"target": "search", "old_content": "second", "position": "before"}, ["first", "New chapter", "second", "third"], 1),
        ("after", {"target": "search", "old_content": "second", "position": "after"}, ["first", "second", "New chapter", "third"], 2),
        ("end", {"target": "end"}, ["first", "second", "third", "New chapter"], 3),
        ("beginning", {"target": "beginning"}, ["New chapter", "first", "second", "third"], 0),
        ("full_document", {"target": "full_document"}, ["New chapter"], 0),
    )
    variants = (
        ("h2_legacy", '<h2 style="margin-left:2cm; margin-top:1cm; line-height:200%; page-break-before:always">New chapter</h2>', PAGE_BEFORE),
        ("h2_modern", '<h2 style="margin-left:2cm; margin-top:1cm; line-height:200%; break-before:page">New chapter</h2>', PAGE_BEFORE),
        ("lo_style_legacy", '<p data-lo-style="Heading2" style="margin-left:2cm; margin-top:1cm; line-height:200%; page-break-before:always">New chapter</p>', PAGE_BEFORE),
        ("lo_style_modern", '<p data-lo-style="Heading2" style="margin-left:2cm; margin-top:1cm; line-height:200%; break-after:page">New chapter</p>', PAGE_AFTER),
    )

    for variant, content, expected_break in variants:
        for place, kwargs, expected_texts, heading_idx in targets:
            label = (variant, place)
            seed_styled_body(doc, [("Standard", "first"), ("Standard", "second"), ("Standard", "third")])
            # Format every neighbor so both plain and formatted neighbor paths are exercised.
            body_paragraphs(text)[1].setPropertyValue("ParaAdjust", PARA_ADJUST_CENTER)
            undo_mgr.clear()

            res = tool.execute(tctx, content=content, **kwargs)
            assert res.get("status") == "ok", (label, res)
            paras = body_paragraphs(text)
            assert [p.getString() for p in paras] == expected_texts, label
            heading = paras[heading_idx]
            assert heading.getPropertyValue("ParaStyleName") == "Heading 2", label
            assert heading.getPropertyValue("BreakType") == expected_break, (
                label, heading.getPropertyValue("BreakType")
            )
            assert abs(int(heading.getPropertyValue("ParaLeftMargin")) - 2000) <= 5, (
                label, heading.getPropertyValue("ParaLeftMargin")
            )
            assert abs(int(heading.getPropertyValue("ParaTopMargin")) - 1000) <= 5, (
                label, heading.getPropertyValue("ParaTopMargin")
            )
            ls = heading.getPropertyValue("ParaLineSpacing")
            assert (int(ls.Mode), int(ls.Height)) == (0, 200), (label, ls.Mode, ls.Height)
            if place != "full_document":
                second_para = next(p for p in paras if p.getString() == "second")
                assert int(second_para.getPropertyValue("ParaAdjust")) == 3, label

            undo_mgr.undo()
            undone = body_paragraphs(text)
            assert [p.getString() for p in undone] == ["first", "second", "third"], label
            assert int(undone[1].getPropertyValue("ParaAdjust")) == 3, (label, "undo")


@native_test(timeout=120)
@with_native_doc("writer", reuse=False)
def test_first_list_after_formatted_paragraph_keeps_layout_and_undo_uno(ctx: Any, doc: Any) -> None:
    """Content opening with a list after a formatted paragraph keeps numbering, break, margins, and single Undo."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    undo_mgr = doc.getUndoManager()

    seed_styled_body(doc, [("Standard", "first"), ("Standard", "second"), ("Standard", "third")])
    second = body_paragraphs(text)[1]
    second.setPropertyValue("ParaAdjust", PARA_ADJUST_CENTER)
    second.setPropertyValue("ParaBottomMargin", 500)
    undo_mgr.clear()

    res = tool.execute(
        tctx,
        target="search",
        old_content="second",
        position="after",
        content='<ul><li style="margin-left:2cm; break-before:page">Item 1</li><li>Item 2</li></ul>',
    )
    assert res.get("status") == "ok", res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["first", "second", "Item 1", "Item 2", "third"]
    assert int(paras[1].getPropertyValue("ParaAdjust")) == 3
    assert abs(int(paras[1].getPropertyValue("ParaBottomMargin")) - 500) <= 5
    assert numbering_style_name(paras[1].getPropertyValue("NumberingStyleName")) == ""

    num1 = numbering_style_name(paras[2].getPropertyValue("NumberingStyleName"))
    num2 = numbering_style_name(paras[3].getPropertyValue("NumberingStyleName"))
    assert num1 and num1 == num2, (num1, num2)
    assert paras[2].getPropertyValue("ListId") == paras[3].getPropertyValue("ListId")
    assert paras[2].getPropertyValue("BreakType") == PAGE_BEFORE
    assert abs(int(paras[2].getPropertyValue("ParaLeftMargin")) - 2000) <= 5

    undo_mgr.undo()
    undone = body_paragraphs(text)
    assert [p.getString() for p in undone] == ["first", "second", "third"]
    assert int(undone[1].getPropertyValue("ParaAdjust")) == 3
    assert abs(int(undone[1].getPropertyValue("ParaBottomMargin")) - 500) <= 5


@native_test(timeout=120)
@with_native_doc("writer", reuse=False)
def test_first_block_inline_break_over_existing_break_uno(ctx: Any, doc: Any) -> None:
    """A replace keeps the old page break, an insert writes the content's own, and neither writes PAGE_BOTH."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    undo_mgr = doc.getUndoManager()

    replace = {"target": "search", "old_content": "second", "position": "replace"}
    before = {"target": "search", "old_content": "second", "position": "before"}
    # For each row: the paragraph that gets the old break, how to write, and the new paragraph's break.
    for seeded, old_break, kwargs, css, expected_break in (
        (1, PAGE_BEFORE, replace, "break-after:page", PAGE_BEFORE),
        (1, PAGE_AFTER, replace, "page-break-before:always", PAGE_AFTER),
        (1, PAGE_BOTH, replace, "page-break-after:always", PAGE_BOTH),
        (1, PAGE_BEFORE, replace, "page-break-before:auto", PAGE_BEFORE),
        (1, PAGE_BEFORE, before, "page-break-after:always", PAGE_AFTER),
        (0, PAGE_BEFORE, {"target": "beginning"}, "page-break-after:always", PAGE_AFTER),
    ):
        label = (old_break.value, kwargs["target"], kwargs.get("position"), css)
        seed_styled_body(doc, [("Standard", "first"), ("Standard", "second"), ("Standard", "third")])
        body_paragraphs(text)[seeded].setPropertyValue("BreakType", old_break)
        undo_mgr.clear()

        res = tool.execute(tctx, content=f'<p style="{css}">New</p>', **kwargs)
        assert res.get("status") == "ok", (label, res)
        new_para = next(p for p in body_paragraphs(text) if p.getString() == "New")
        assert new_para.getPropertyValue("BreakType") == expected_break, (
            label, new_para.getPropertyValue("BreakType"), expected_break
        )

        undo_mgr.undo()
        undone = body_paragraphs(text)
        assert [p.getString() for p in undone] == ["first", "second", "third"], (label, "undo")
        assert undone[seeded].getPropertyValue("BreakType") == old_break, (
            label, "undo", undone[seeded].getPropertyValue("BreakType")
        )


_HEADING_LOOK_PROPS = ("CharFontName", "CharHeight", "CharWeight", "CharPosture", "NumberingStyleName")
_ALL_HEADINGS = "".join(f"<h{n}>H{n}</h{n}>" for n in range(1, 7)) + "<p>Text</p>"


def _heading_looks(doc: Any, levels: Sequence[int] = range(1, 7)) -> list[tuple[Any, ...]]:
    """The look of the heading styles of *levels*. Reading creates a style, so read one before an edit only if the document has it."""
    styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    return [
        tuple(styles.getByName(f"Heading {n}").getPropertyValue(p) for p in _HEADING_LOOK_PROPS)
        for n in levels
    ]


@native_test(timeout=180)
def test_new_headings_keep_writer_heading_styles_uno(ctx: Any) -> None:
    with TestingFactory.native_doc(ctx, reuse=False) as other:
        expected = _heading_looks(other)
    assert [look[-1] for look in expected] == ["Outline"] * 6

    for target in ("end", "beginning", "full_document", "before", "after", "header"):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            doc.getText().setString("Anchor")
            if target == "header":
                page_style = doc.getText().createTextCursor().getPropertyValue("PageStyleName")
                res = PageSetHeaderFooterText().execute(
                    writer_services_tool_context(doc, ctx), style=page_style, region="header", content=_ALL_HEADINGS
                )
            else:
                args = (
                    {"target": "search", "old_content": "Anchor", "position": target}
                    if target in ("before", "after")
                    else {"target": target}
                )
                res = ApplyDocumentContent().execute(
                    native_writer_tool_context(doc, ctx), content=_ALL_HEADINGS, **args
                )
            assert res.get("status") == "ok", (target, res)
            assert _heading_looks(doc) == expected, target
            if target == "end":
                enable_chapter_numbering(doc, levels=2)
                labels = {p.getString(): p.getPropertyValue("ListLabelString") for p in body_paragraphs(doc.getText())}
                assert (labels["H1"], labels["H2"]) == ("1", "1.1"), labels


@native_test(timeout=120)
def test_undo_of_new_headings_leaves_writer_heading_styles_uno(ctx: Any) -> None:
    with TestingFactory.native_doc(ctx, reuse=False) as other:
        expected = _heading_looks(other)
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="end", content=_ALL_HEADINGS)
        assert res.get("status") == "ok", res
        doc.getUndoManager().undo()
        assert body_texts(doc.getText()) == [""]
        assert _heading_looks(doc) == expected


@native_test(timeout=120)
def test_new_heading_keeps_word_files_own_heading_style_uno(ctx: Any) -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "word_legal_headings.docx"
        write_word_legal_headings(path)
        with TestingFactory.native_doc(ctx, reuse=False) as other:
            heading_5 = _heading_looks(other)[4]
        with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
            own = _heading_looks(doc, (1, 2))
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx), target="end", content="<h1>New</h1><h2>Sub</h2><h5>Deep</h5>"
            )
            assert res.get("status") == "ok", res
            assert _heading_looks(doc)[:2] == own
            # A level the file lacks gets LibreOffice's own look.
            assert _heading_looks(doc)[4] == heading_5


def _seed_sized(doc: Any, text: str, style: str, size: float) -> None:
    """One paragraph in *style* with a font and size set directly on its text."""
    seed_styled_body(doc, [(style, text)])
    cur = doc.getText().createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setPropertyValues(("CharFontName", "CharHeight"), ("Liberation Mono", size))


def _run_sizes(para: Any) -> list[tuple[str, float]]:
    return [(r.getString(), r.getPropertyValue("CharHeight")) for r in iter_elements(para.createEnumeration())]


@native_test(timeout=180)
@with_native_doc("writer", reuse=False)
def test_new_heading_takes_its_style_size_not_the_neighbors_uno(ctx: Any, doc: Any) -> None:
    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    styles = doc.getStyleFamilies().getByName("ParagraphStyles")

    def apply(content: str, **args: Any) -> dict[str, Any]:
        _seed_sized(doc, "Dear Sir", "Standard", 12.0)
        res = tool.execute(tctx, content=content, **(args or {"target": "end"}))
        assert res.get("status") == "ok", (content, res)
        return {p.getString(): p for p in body_paragraphs(doc.getText())}

    for args in (
        {"target": "end"},
        {"target": "beginning"},
        {"target": "search", "old_content": "Dear Sir", "position": "before"},
        {"target": "search", "old_content": "Dear Sir", "position": "after"},
    ):
        paras = apply('<h2>Head</h2><p style="font-size:9pt">Small</p><p>Body</p>', **args)
        size = styles.getByName("Heading 2").getPropertyValue("CharHeight")
        assert size != 12.0
        assert _run_sizes(paras["Head"]) == [("Head", size)], args
        # The font is still taken over, and body text keeps the size.
        assert paras["Head"].getPropertyValue("CharFontName") == "Liberation Mono", args
        assert paras["Body"].getPropertyValue("CharHeight") == 12.0, args

    size = styles.getByName("Heading 2").getPropertyValue("CharHeight")
    for content, expected in (
        ('<h2 style="font-size:12pt">Head</h2>', [("Head", 12.0)]),
        ('<h2 style="font-size:20pt">Head</h2>', [("Head", 20.0)]),
        ('<h2><span style="font-size:12pt">Head</span></h2>', [("Head", 12.0)]),
        ('<h2><span style="font-size:20pt">Head</span></h2>', [("Head", 20.0)]),
        ('<h2 data-lo-para="font-size:12pt">Head</h2>', [("Head", 12.0)]),
        ('<h2><span style="font-size:20pt">He</span>ad</h2>', [("He", 20.0), ("ad", size)]),
        ('<h2 style="font-size:12pt"><span style="font-size:20pt">He</span>ad</h2>', [("He", 20.0), ("ad", 12.0)]),
        ('<h2 style="font:12pt Arial">Head</h2>', [("Head", 12.0)]),
        ('<h2 style="font-size:1.5em">Head</h2>', [("Head", size)]),
    ):
        paras = apply(content)
        assert _run_sizes(paras["Head"]) == expected, content

    # Text before the first block makes a paragraph of its own, which keeps the size.
    _seed_sized(doc, "Dear Sir", "Standard", 20.0)
    res = tool.execute(tctx, target="end", content="Intro line<h2>Head</h2><p>Body</p>")
    assert res.get("status") == "ok", res
    paras = {p.getString(): p for p in body_paragraphs(doc.getText())}
    assert _run_sizes(paras["Intro line"]) == [("Intro line", 20.0)], _run_sizes(paras["Intro line"])

    # Replacing only the start of a paragraph merges the first block into it: no new heading there.
    _seed_sized(doc, "Dear Sir and Madam", "Standard", 20.0)
    res = tool.execute(tctx, target="search", old_content="Dear Sir", content="<h2>Head</h2><p>Body</p>")
    assert res.get("status") == "ok", res
    head = body_paragraphs(doc.getText())[0]
    assert head.getPropertyValue("ParaStyleName") == "Standard"
    assert _run_sizes(head) == [("Head", 20.0)], _run_sizes(head)

    # A new heading inside a partial replace of several paragraphs keeps its style's size too.
    seed_styled_body(doc, [("Standard", "Dear Sir and Madam"), ("Standard", "Second one")])
    cur = doc.getText().createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setPropertyValue("CharHeight", 20.0)
    res = tool.execute(
        tctx, target="search", old_content="Sir and Madam\nSecond", content="<p>x</p><h2>Head</h2><p>y</p>"
    )
    assert res.get("status") == "ok", res
    paras = body_paragraphs(doc.getText())
    assert [_run_sizes(p) for p in paras] == [[("Dear x", 20.0)], [("Head", size)], [("y one", 20.0)]]


@native_test
@with_native_doc("writer", reuse=False)
def test_replaced_heading_keeps_its_own_size_uno(ctx: Any, doc: Any) -> None:
    _seed_sized(doc, "Old title", "Heading 2", 20.0)
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="search", old_content="Old title", content="<h2>New title</h2>"
    )
    assert res.get("status") == "ok", res
    assert _run_sizes(body_paragraphs(doc.getText())[0]) == [("New title", 20.0)]

    # As many new headings as were replaced keep the size; a later one takes its style's size.
    size = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 2").getPropertyValue("CharHeight")
    for content, expected in (
        (
            "<h2>New title</h2><p>Body2</p><h2>Second new</h2><h2>Third, added</h2>",
            {"New title": 12.0, "Second new": 12.0, "Third, added": size},
        ),
        # More and fewer paragraphs between the headings than the old text had.
        ("<h2>New title</h2><p>Body a</p><p>Body b</p><h2>Second new</h2>", {"New title": 12.0, "Second new": 12.0}),
        ("<h2>New title</h2><h2>Second new</h2>", {"New title": 12.0, "Second new": 12.0}),
    ):
        seed_styled_body(
            doc,
            [("Heading 2", "Old title"), ("Standard", "Body"), ("Heading 2", "Second title"), ("Standard", "Tail")],
        )
        cur = doc.getText().createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        cur.setPropertyValue("CharHeight", 12.0)
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Old title\nBody\nSecond title",
            content=content,
        )
        assert res.get("status") == "ok", (content, res)
        sizes = {p.getString(): p.getPropertyValue("CharHeight") for p in body_paragraphs(doc.getText())}
        assert {title: sizes[title] for title in expected} == expected, (content, sizes)


@native_test(timeout=120)
@with_native_doc("writer", reuse=False)
def test_replace_keeps_box_when_css_draws_no_border_uno(ctx: Any, doc: Any) -> None:
    """Border or padding CSS that LibreOffice cannot apply alone keeps the replaced paragraph's box."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    sides = ("Left", "Right", "Top", "Bottom")

    for css in ("border-color:red", "padding:3mm"):
        seed_styled_body(doc, [("Standard", "first"), ("Standard", "second"), ("Standard", "third")])
        second = body_paragraphs(text)[1]
        line = uno.createUnoStruct("com.sun.star.table.BorderLine2")
        line.OuterLineWidth = line.LineWidth = 50
        for side in sides:
            second.setPropertyValue(f"{side}Border", line)
            second.setPropertyValue(f"{side}BorderDistance", 200)

        res = tool.execute(
            tctx, target="search", old_content="second", position="replace", content=f'<p style="{css}">New</p>'
        )
        assert res.get("status") == "ok", (css, res)
        new_para = body_paragraphs(text)[1]
        assert new_para.getString() == "New", css
        for side in sides:
            width = new_para.getPropertyValue(f"{side}Border").OuterLineWidth
            distance = new_para.getPropertyValue(f"{side}BorderDistance")
            assert width > 0, (css, side, width)
            assert abs(distance - 200) <= 5, (css, side, distance)


@native_test(timeout=120)
@with_native_doc("writer", reuse=False)
def test_recorded_replace_keeps_old_margin_over_inline_value_uno(ctx: Any, doc: Any) -> None:
    """With Track Changes on, a first block keeps the old left margin over an inline one, which the import can drop.

    A top or bottom margin is written after the import, so a named one arrives.
    """
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()

    seed_styled_body(doc, [("Standard", "first"), ("Standard", "second"), ("Standard", "third")])
    body_paragraphs(text)[1].setPropertyValues(("ParaBottomMargin", "ParaLeftMargin"), (500, 500))
    doc.setPropertyValue("RecordChanges", True)

    res = tool.execute(
        tctx,
        target="search",
        old_content="second",
        position="replace",
        content='<p style="margin-left:1cm; margin-bottom:0">New</p>',
    )
    assert res.get("status") == "ok", res
    new_para = next(p for p in body_paragraphs(text) if p.getString() == "New")
    margin = new_para.getPropertyValue("ParaLeftMargin")
    assert abs(margin - 500) <= 5, margin
    assert new_para.getPropertyValue("ParaBottomMargin") == 0


def _temp_picture(name: str = "chart.png") -> str:
    path = os.path.join(tempfile.mkdtemp(prefix="wa_html_picture_"), name)
    shutil.copyfile(logo_32_path(), path)
    return path


def _img(path: str) -> str:
    return f'<img src="{uno.systemPathToFileUrl(path)}" width="32" height="32">'


def _pictures(doc: Any) -> list[Any]:
    graphics = doc.getGraphicObjects()
    return [graphics.getByName(name) for name in graphics.getElementNames()]


def _saved_docx(doc: Any, part: str) -> tuple[list[str], str, str]:
    """Save as .docx; return its media names, ``word/<part>.xml`` and that part's relationships."""
    out = os.path.join(tempfile.mkdtemp(prefix="wa_html_picture_docx_"), "out.docx")
    try:
        doc.storeToURL(uno.systemPathToFileUrl(out), (create_property_value("FilterName", "MS Word 2007 XML"),))
        with zipfile.ZipFile(out) as saved:
            media = [n for n in saved.namelist() if n.startswith("word/media/")]
            xml = saved.read(f"word/{part}.xml").decode()
            rels = saved.read(f"word/_rels/{part}.xml.rels").decode()
    finally:
        shutil.rmtree(os.path.dirname(out), ignore_errors=True)
    return media, xml, rels


def _turn_header_on(doc: Any, content: str) -> Any:
    style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    style.setPropertyValue("HeaderIsOn", True)
    header = style.getPropertyValue("HeaderText")
    header.setString(content)
    return header


@native_test
@with_native_doc("writer")
def test_apply_content_stores_temp_pictures_uno(ctx: Any, doc: Any) -> None:
    """An ``<img>`` from the temp folder is saved in the document, in one undo step with its write."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    path = _temp_picture()
    try:
        for place, kwargs in (
            ("body", {"target": "end", "content": f"<p>{_img(path)}</p>"}),
            ("cell", {"target": "search", "old_content": "CELLMARK", "content": _img(path)}),
            ("header", {"target": "search", "old_content": "HEADMARK", "content": f"<p>{_img(path)}</p>"}),
            ("full_document", {"target": "full_document", "content": f"<p>All {_img(path)}</p>"}),
        ):
            reset_body(doc, ctx, "Body")
            doc.getStyleFamilies().getByName("PageStyles").getByName("Standard").setPropertyValue("HeaderIsOn", False)
            if place == "cell":
                table = insert_named_table(doc, "PictureCell", 1, 1)
                table.getCellByName("A1").setString("CELLMARK")
            elif place == "header":
                _turn_header_on(doc, "HEADMARK")
            undo = doc.getUndoManager()
            undo.clear()

            res = ApplyDocumentContent().execute(tool_ctx, **kwargs)

            assert res.get("status") == "ok", (place, res)
            assert "warnings" not in res, (place, res)
            [picture] = _pictures(doc)
            assert not picture.Graphic.Linked, place
            assert abs(picture.Width - 847) <= 2 and abs(picture.Height - 847) <= 2, (place, picture.Width, picture.Height)
            part = "header1" if place == "header" else "document"
            media, xml, rels = _saved_docx(doc, part)
            assert media, place
            used = set(re.findall(r'r:(?:embed|link)="(\w+)"', xml))
            assert used and used <= set(re.findall(r'Id="(\w+)"', rels)), (place, used, rels)
            assert len(undo.getAllUndoActionTitles()) == 1, (place, undo.getAllUndoActionTitles())
            undo.undo()
            assert not _pictures(doc), place
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


@native_test
@with_native_doc("writer")
def test_apply_content_links_user_pictures_only_in_body_uno(ctx: Any, doc: Any) -> None:
    """A user's picture stays linked in the body, as with image_insert, and is stored in a header."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    user_path, cleanup = linked_logo_for_test()
    temp_path = _temp_picture()
    try:
        reset_body(doc, ctx, "Body")
        res = ApplyDocumentContent().execute(tool_ctx, target="end", content=f"<p>{_img(user_path)}</p>")
        assert res.get("status") == "ok", res
        [linked] = _pictures(doc)
        assert linked.Graphic.Linked
        linked_name = linked.getName()

        # A later write stores its own picture and leaves the linked one that was already there.
        res = ApplyDocumentContent().execute(tool_ctx, target="end", content=f"<p>{_img(temp_path)}</p>")
        assert res.get("status") == "ok", res
        states = {p.getName(): bool(p.Graphic.Linked) for p in _pictures(doc)}
        assert states.pop(linked_name) is True
        assert list(states.values()) == [False], states

        reset_body(doc, ctx, "Body")
        _turn_header_on(doc, "MARK")
        res = ApplyDocumentContent().execute(
            tool_ctx, target="search", old_content="MARK", content=_img(user_path))
        assert res.get("status") == "ok", res
        [stored] = _pictures(doc)
        assert not stored.Graphic.Linked
    finally:
        shutil.rmtree(os.path.dirname(temp_path), ignore_errors=True)
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)


@native_test
@with_native_doc("writer")
def test_apply_content_warns_about_missing_picture_uno(ctx: Any, doc: Any) -> None:
    missing = os.path.join(tempfile.gettempdir(), "wa no such folder", "nothere.png")
    tool_ctx = native_writer_tool_context(doc, ctx)
    reset_body(doc, ctx, "Body")

    res = ApplyDocumentContent().execute(tool_ctx, target="end", content=f"<p>Text {_img(missing)}</p>")

    assert res.get("status") == "ok", res
    [warning] = [w for w in res["warnings"] if w["code"] == "IMAGE_FILE_MISSING"]
    assert uno.systemPathToFileUrl(missing) in warning["message"], warning
    assert "Text" in doc.getText().getString()


@native_test
@with_native_doc("writer")
def test_apply_content_keeps_write_for_file_server_picture_uno(ctx: Any, doc: Any) -> None:
    """A file address with no local path cannot be converted to one; the write stays and warns."""
    from plugin.writer.page import PageSetHeaderFooterText

    url = "file://server/share/logo.png"
    img = f'<p>Text <img src="{url}" width="32" height="32"></p>'
    tool_ctx = native_writer_tool_context(doc, ctx)
    reset_body(doc, ctx, "Body")
    _turn_header_on(doc, "HEADMARK")

    for place, run in (
        ("body", lambda: ApplyDocumentContent().execute(tool_ctx, target="end", content=img)),
        ("header", lambda: PageSetHeaderFooterText().execute(tool_ctx, style="Standard", region="header", content=img)),
    ):
        res = run()
        assert res.get("status") == "ok", (place, res)
        [warning] = [w for w in res["warnings"] if w["code"] == "IMAGE_FILE_MISSING"]
        assert url in warning["message"], (place, warning)


@native_test
@with_native_doc("writer")
def test_apply_content_stores_pictures_with_a_repeated_name_uno(ctx: Any, doc: Any) -> None:
    """LibreOffice keeps a repeated ``name=``, so added pictures cannot be told apart by name."""
    tool_ctx = native_writer_tool_context(doc, ctx)
    path = _temp_picture()
    try:
        reset_body(doc, ctx, "LOGO one", "LOGO two", "LOGO three")
        img = f'<img name="logo" src="{uno.systemPathToFileUrl(path)}" width="32" height="32">'

        res = ApplyDocumentContent().execute(
            tool_ctx, target="search", old_content="LOGO", all_matches=True, content=img)

        assert res.get("status") == "ok", res
        graphics = doc.getGraphicObjects()
        linked = [bool(graphics.getByIndex(i).Graphic.Linked) for i in range(graphics.getCount())]
        assert linked == [False, False, False], linked
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


@native_test
@with_native_doc("writer")
def test_apply_content_stores_web_pictures_uno(ctx: Any, doc: Any) -> None:
    """A loaded web picture is stored; one with nothing to draw stays a link and keeps the write."""
    served = tempfile.mkdtemp(prefix="wa_html_web_picture_")
    shutil.copyfile(logo_32_path(), os.path.join(served, "a.png"))
    Path(served, "zero.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="0" height="0"><rect width="4" height="4"/></svg>')
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), partial(_QuietHandler, directory=served))
    thread = run_in_background(server.serve_forever, name="html-picture-server", dedicated=True)
    try:
        tool_ctx = native_writer_tool_context(doc, ctx)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        for name, stored in (("a.png", True), ("zero.svg", False)):
            reset_body(doc, ctx, "Body")
            res = ApplyDocumentContent().execute(
                tool_ctx, target="end", content=f'<p><img src="{url}/{name}" width="32" height="32"></p>')
            assert res.get("status") == "ok", (name, res)
            [picture] = _pictures(doc)
            assert bool(picture.Graphic.Linked) is not stored, name
            assert abs(picture.Width - 847) <= 2 and abs(picture.Height - 847) <= 2, (name, picture.Width, picture.Height)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        shutil.rmtree(served, ignore_errors=True)


@native_test
@with_native_doc("writer")
def test_search_replace_inline_tag_keeps_surrounding_font_uno(ctx: Any, doc: Any) -> None:
    """An inline tag keeps the direct font around it; a font set by the HTML itself wins."""
    tctx = native_writer_tool_context(doc, ctx)
    code_style = doc.getStyleFamilies().getByName("CharacterStyles").getByName("Source Text")
    keep_style_alive(code_style)
    for html, font in (
        ("<b>Rep</b>", "Courier New"),
        ('<span style="font-family:Arial">Rep</span>', "Arial"),
        ("<code>Rep</code>", code_style.getPropertyValue("CharFontName")),
    ):
        reset_body(doc, ctx, "The letter makes a point.")
        cur = doc.getText().createTextCursor()
        cur.gotoEnd(True)
        # A font name and family set directly, as a Word import leaves them.
        cur.setPropertyValue("CharFontName", "Courier New")
        cur.setPropertyValue("CharFontFamily", 5)
        with without_edit_review():
            res = ApplyDocumentContent().execute(tctx, target="search", old_content="makes", content=html)
        assert res.get("status") == "ok", res
        [para] = body_paragraphs(doc.getText())
        assert para.getString() == "The letter Rep a point."
        word = doc.getText().createTextCursorByRange(para.getStart())
        word.goRight(len("The letter "), False)
        word.goRight(len("Rep"), True)
        assert word.getString() == "Rep"
        assert word.getPropertyValue("CharFontName") == font, html
        assert word.getPropertyValue("CharWeight") == (BOLD if html.startswith("<b>") else 100.0), html
        if html.startswith("<b>"):
            assert word.getPropertyValue("CharFontFamily") == 5


@native_test
@with_native_doc("writer", reuse=False)
def test_search_replace_link_in_automatic_color_text_stays_visible_uno(ctx: Any, doc: Any) -> None:
    """A link put into automatic-colour text over a coloured paragraph style is not transparent."""
    style = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Standard")
    keep_style_alive(style)
    style.setPropertyValue("CharColor", 0x2E74B5)
    reset_body(doc, ctx, "The letter makes a point.")
    cur = doc.getText().createTextCursor()
    cur.gotoEnd(True)
    cur.setPropertyValue("CharColor", -1)
    with without_edit_review():
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="makes",
            content='<a href="http://x.y/">Rep</a>',
        )
    assert res.get("status") == "ok", res
    [para] = body_paragraphs(doc.getText())
    word = doc.getText().createTextCursorByRange(para.getStart())
    word.goRight(len("The letter "), False)
    word.goRight(len("Rep"), True)
    assert word.getString() == "Rep"
    assert word.getPropertyValue("HyperLinkURL") == "http://x.y/"
    # Automatic colour (-1) reads as transparency 100; on a real colour that is invisible text.
    assert word.getPropertyValue("CharTransparence") != 100 or word.getPropertyValue("CharColor") == -1


@native_test
@with_native_doc("writer")
def test_search_replace_between_two_colors_is_not_white_uno(ctx: Any, doc: Any) -> None:
    """Text put between, or over, runs of different direct colours is not painted white."""
    tctx = native_writer_tool_context(doc, ctx)
    for old, html in (("makes", "<b>Rep</b>"), ("The letter makes a point.", "one <b>Rep</b> two")):
        reset_body(doc, ctx, "The letter makes a point.")
        cur = doc.getText().createTextCursor()
        cur.goRight(len("The letter makes"), True)
        cur.setPropertyValue("CharColor", 0)
        cur.collapseToEnd()
        cur.gotoEnd(True)
        cur.setPropertyValue("CharColor", 0x1F1F1F)
        with without_edit_review():
            res = ApplyDocumentContent().execute(tctx, target="search", old_content=old, content=html)
        assert res.get("status") == "ok", res
        [para] = body_paragraphs(doc.getText())
        word = doc.getText().createTextCursorByRange(para.getStart())
        word.goRight(para.getString().index("Rep"), False)
        word.goRight(len("Rep"), True)
        assert word.getString() == "Rep"
        assert word.getPropertyValue("CharColor") != 0xFFFFFF, html


@native_test
@with_native_doc("writer")
def test_search_replace_keeps_deleted_underline_color_uno(ctx: Any, doc: Any) -> None:
    """Replacing a word keeps that word's underline colour; tagged old_content follows the neighbours."""
    reset_body(doc, ctx, "The letter makes a point.")
    cur = doc.getText().createTextCursor()
    cur.goRight(len("The letter makes"), True)
    cur.setPropertyValue("CharUnderline", 1)
    cur.setPropertyValue("CharUnderlineHasColor", True)
    cur.setPropertyValue("CharUnderlineColor", 0xFF0000)
    cur.collapseToEnd()
    cur.gotoEnd(True)
    cur.setPropertyValue("CharUnderline", 1)
    cur.setPropertyValue("CharUnderlineHasColor", True)
    cur.setPropertyValue("CharUnderlineColor", 0x0000FF)
    with without_edit_review():
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="search", old_content="makes", content="<b>Rep</b>"
        )
    assert res.get("status") == "ok", res
    [para] = body_paragraphs(doc.getText())
    word = doc.getText().createTextCursorByRange(para.getStart())
    word.goRight(len("The letter "), False)
    word.goRight(len("Rep"), True)
    assert word.getString() == "Rep"
    assert word.getPropertyValue("CharUnderline") == 1
    assert word.getPropertyValue("CharUnderlineHasColor") is True
    assert int(word.getPropertyValue("CharUnderlineColor")) == 0xFF0000

    reset_body(doc, ctx, "The letter makes a point.")
    cur = doc.getText().createTextCursor()
    cur.goRight(len("The letter makes"), True)
    cur.setPropertyValue("CharUnderline", 1)
    cur.setPropertyValue("CharUnderlineHasColor", True)
    cur.setPropertyValue("CharUnderlineColor", 0xFF0000)
    cur.collapseToEnd()
    cur.gotoEnd(True)
    cur.setPropertyValue("CharUnderline", 1)
    cur.setPropertyValue("CharUnderlineHasColor", True)
    cur.setPropertyValue("CharUnderlineColor", 0x0000FF)
    with without_edit_review():
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="<b>makes</b>",
            content="<b>Rep</b>",
        )
    assert res.get("status") == "ok", res
    [para] = body_paragraphs(doc.getText())
    word = doc.getText().createTextCursorByRange(para.getStart())
    word.goRight(len("The letter "), False)
    word.goRight(len("Rep"), True)
    assert word.getString() == "Rep"
    assert word.getPropertyValue("CharUnderlineHasColor") is False


@native_test
@with_native_doc("writer")
def test_link_keeps_its_own_character_style_uno(ctx: Any, doc: Any) -> None:
    """A link with its own character style keeps it and clears the marker target on round trip."""
    style = doc.createInstance("com.sun.star.style.CharacterStyle")
    doc.getStyleFamilies().getByName("CharacterStyles").insertByName("Plain Link", style)
    body = doc.getText()
    body.setString("See foobar now.")
    link = body.createTextCursor()
    link.gotoStart(False)
    link.goRight(4, False)
    link.goRight(6, True)
    link.setPropertyValue("HyperLinkURL", "http://example.org/")
    link.setPropertyValue("UnvisitedCharStyleName", "Plain Link")
    link.setPropertyValue("VisitedCharStyleName", "Plain Link")

    html = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    html = "".join(html) if isinstance(html, list) else html
    args = {"target": "search", "old_content": html, "content": html}
    assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"

    link = body.createTextCursor()
    link.gotoStart(False)
    link.goRight(5, False)
    link.goRight(3, True)
    assert link.getPropertyValue("UnvisitedCharStyleName") == "Plain Link"
    assert link.getPropertyValue("CharUnderline") == 0
    assert link.getPropertyValue("CharColor") == -1
    assert link.getPropertyValue("HyperLinkTarget") == ""


@native_test
@with_native_doc("writer")
def test_link_keeps_dot_character_style_uno(ctx: Any, doc: Any) -> None:
    """A style name with a dot (encoded with '_' in HTML) survives a round trip."""
    style = doc.createInstance("com.sun.star.style.CharacterStyle")
    doc.getStyleFamilies().getByName("CharacterStyles").insertByName("Hyperlink.0", style)
    body = doc.getText()
    body.setString("See foobar now.")
    link = body.createTextCursor()
    link.gotoStart(False)
    link.goRight(4, False)
    link.goRight(6, True)
    link.setPropertyValue("HyperLinkURL", "http://example.org/")
    link.setPropertyValue("UnvisitedCharStyleName", "Hyperlink.0")
    link.setPropertyValue("VisitedCharStyleName", "Hyperlink.0")

    html = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    html = "".join(html) if isinstance(html, list) else html
    args = {"target": "search", "old_content": html, "content": html}
    assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"

    link = body.createTextCursor()
    link.gotoStart(False)
    link.goRight(5, False)
    link.goRight(3, True)
    assert link.getPropertyValue("UnvisitedCharStyleName") == "Hyperlink.0"
    assert link.getPropertyValue("CharUnderline") == 0
    assert link.getPropertyValue("CharColor") == -1
    assert link.getPropertyValue("HyperLinkTarget") == ""


@native_test
@with_native_doc("writer")
def test_styled_link_in_hidden_header_keeps_style_and_clears_marker_uno(ctx: Any, doc: Any) -> None:
    """A styled link in a header with no visible layout frame keeps its style and drops the marker."""
    style = doc.createInstance("com.sun.star.style.CharacterStyle")
    doc.getStyleFamilies().getByName("CharacterStyles").insertByName("Plain Link", style)
    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    page_style.setPropertyValue("FirstIsShared", False)
    tctx = native_writer_tool_context(doc, ctx)
    html = '<p>x <a href="http://example.org/" class="text-Plain_20_Link">hdr</a></p>'
    res = PageSetHeaderFooterText().execute(tctx, style="Standard", region="header", content=html)
    assert res.get("status") == "ok", res

    hdr_text = page_style.getPropertyValue("HeaderTextRight")
    link = hdr_text.createTextCursor()
    link.gotoStart(False)
    link.goRight(2, False)
    link.goRight(3, True)
    assert link.getString() == "hdr"
    assert link.getPropertyValue("UnvisitedCharStyleName") == "Plain Link"
    assert link.getPropertyValue("CharUnderline") == 0
    assert link.getPropertyValue("CharColor") == -1
    assert link.getPropertyValue("HyperLinkTarget") == ""
    assert hyperlink_fixup.linked_ranges(doc) == []


@native_test
@with_native_doc("writer")
def test_styled_link_in_hidden_header_frame_keeps_style_and_clears_marker_uno(ctx: Any, doc: Any) -> None:
    """A styled link inside a text frame in a hidden header keeps its style and drops the marker."""
    style = doc.createInstance("com.sun.star.style.CharacterStyle")
    doc.getStyleFamilies().getByName("CharacterStyles").insertByName("Plain Link", style)
    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    page_style.setPropertyValue("FirstIsShared", False)
    tctx = native_writer_tool_context(doc, ctx)
    html = (
        '<p>x</p>'
        '<div style="width:3in; float:left; position:relative; left:0cm;" id="F1">'
        '<p><a href="http://example.org/" class="text-Plain_20_Link" target="_blank">frm</a></p>'
        '</div>'
        '<p>end</p>'
    )
    res = PageSetHeaderFooterText().execute(tctx, style="Standard", region="header", content=html)
    assert res.get("status") == "ok", res

    frames = doc.getTextFrames()
    assert frames.hasByName("F1"), list(frames.getElementNames())
    frame_text = frames.getByName("F1").getText()
    link = frame_text.createTextCursor()
    link.gotoStart(False)
    link.goRight(3, True)
    assert link.getString() == "frm"
    assert link.getPropertyValue("HyperLinkTarget") == "_blank"
    assert link.getPropertyValue("UnvisitedCharStyleName") == "Plain Link"
    assert hyperlink_fixup.linked_ranges(doc) == []


@native_test
@with_native_doc("writer")
def test_styled_link_around_new_picture_restores_target_uno(ctx: Any, doc: Any) -> None:
    """A styled link around a new picture restores the original target on the picture too."""
    style = doc.createInstance("com.sun.star.style.CharacterStyle")
    doc.getStyleFamilies().getByName("CharacterStyles").insertByName("Plain Link", style)
    html = (
        f'<p>Hi <a href="http://example.org/" class="text-Plain_20_Link" target="_blank">'
        f'see <img src="file://{logo_32_path()}"/> logo</a> end</p>'
    )
    res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="full_document", content=html)
    assert res.get("status") == "ok", res

    graphics = doc.getGraphicObjects()
    assert graphics.getCount() == 1
    pic = graphics.getByIndex(0)
    assert pic.getPropertyValue("HyperLinkTarget") == "_blank"

    body = doc.getText()
    link = body.createTextCursor()
    link.gotoStart(False)
    link.goRight(len("Hi "), False)
    link.goRight(3, True)
    assert link.getString() == "see"
    assert link.getPropertyValue("UnvisitedCharStyleName") == "Plain Link"
    assert link.getPropertyValue("HyperLinkTarget") == "_blank"


@native_test
@with_native_doc("writer")
def test_unmatched_link_class_keeps_explicit_target_uno(ctx: Any, doc: Any) -> None:
    """A class with no matching character style still restores the link's original target."""
    html = '<p>See <a href="http://example.org/" class="text-NoSuchStyle" target="_blank">here</a> now.</p>'
    res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="full_document", content=html)
    assert res.get("status") == "ok", res

    body = doc.getText()
    link = body.createTextCursor()
    link.gotoStart(False)
    link.goRight(len("See "), False)
    link.goRight(4, True)
    assert link.getString() == "here"
    assert link.getPropertyValue("HyperLinkTarget") == "_blank"


@native_test
@with_native_doc("writer")
def test_styled_link_with_bold_middle_stays_one_link_uno(ctx: Any, doc: Any) -> None:
    """Restoring a styled link that contains a bold run keeps it as one hyperlink."""
    style = doc.createInstance("com.sun.star.style.CharacterStyle")
    doc.getStyleFamilies().getByName("CharacterStyles").insertByName("Plain Link", style)
    body = doc.getText()
    body.setString("See foobarbaz now.")
    bold_cur = body.createTextCursor()
    bold_cur.gotoStart(False)
    bold_cur.goRight(7, False)
    bold_cur.goRight(3, True)
    bold_cur.setPropertyValue("CharWeight", BOLD)
    link = body.createTextCursor()
    link.gotoStart(False)
    link.goRight(4, False)
    link.goRight(9, True)
    link.setPropertyValue("HyperLinkURL", "http://example.org/")
    link.setPropertyValue("UnvisitedCharStyleName", "Plain Link")
    link.setPropertyValue("VisitedCharStyleName", "Plain Link")

    html = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    html = "".join(html) if isinstance(html, list) else html
    args = {"target": "search", "old_content": html, "content": html}
    assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"

    ranges = hyperlink_fixup.linked_ranges(doc)
    assert len(ranges) == 1
    assert ranges[0].getString() == "foobarbaz"
    assert ranges[0].getPropertyValue("UnvisitedCharStyleName") == "Plain Link"
    assert ranges[0].getPropertyValue("HyperLinkTarget") == ""


@native_test
@with_native_doc("writer")
def test_hidden_text_and_underline_kinds_survive_a_write_uno(ctx, doc):
    heading_style = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
    heading_style.setPropertyValue("ParaLeftMargin", 600)
    heading_style.setPropertyValue("ParaFirstLineIndent", 1270)
    body = doc.getText()
    cursor = body.createTextCursor()
    for words in (
        "See the reason today.",
        "PARTIES:",
        "Shown secret words.",
        "Thick none one two end.",
        "Trail secret keep hidden end.",
        "Top of Form",
    ):
        body.insertString(cursor, words, False)
        body.insertControlCharacter(cursor, 0, False)  # PARAGRAPH_BREAK
    body.insertString(cursor, "ARTICLE 1", False)
    body.insertControlCharacter(cursor, 1, False)  # LINE_BREAK
    body.insertString(cursor, "DEFINITIONS", False)
    body.insertControlCharacter(cursor, 0, False)
    body.insertString(cursor, "This 25th Day", False)
    body.insertControlCharacter(cursor, 0, False)
    body.insertString(cursor, "See the site now", False)
    body.insertControlCharacter(cursor, 0, False)
    body.insertString(cursor, "Terms & Conditions", False)

    def words_at(paragraph, skip, length):
        found = body.createTextCursor()
        found.gotoStart(False)
        for _ in range(paragraph):
            found.gotoNextParagraph(False)
        found.goRight(skip, False)
        found.goRight(length, True)
        return found

    words_at(0, 8, 6).setPropertyValue("CharUnderline", 2)  # DOUBLE
    words_at(1, 0, 8).setPropertyValue("ParaStyleName", "Heading 1")
    words_at(1, 0, 8).setPropertyValue("CharUnderline", 12)  # BOLD
    words_at(2, 6, 6).setPropertyValue("CharHidden", True)
    words_at(3, 0, 23).setPropertyValue("CharUnderline", 12)
    words_at(3, 6, 4).setPropertyValue("CharUnderline", 0)
    words_at(3, 11, 3).setPropertyValue("CharUnderline", 1)
    words_at(3, 15, 3).setPropertyValue("CharUnderline", 2)
    words_at(4, 6, 7).setPropertyValue("CharHidden", True)  # "secret "
    words_at(4, 17, 7).setPropertyValue("CharHidden", True)  # " hidden"
    words_at(5, 0, 11).setPropertyValue("CharHidden", True)
    words_at(5, 4, 2).setPropertyValue("CharHidden", False)  # "of" visible
    words_at(6, 0, 21).setPropertyValue("CharUnderline", 2)
    words_at(7, 0, 13).setPropertyValue("CharHidden", True)
    words_at(7, 7, 2).setPropertyValue("CharEscapement", 14000)
    words_at(7, 7, 2).setPropertyValue("CharEscapementHeight", 58)
    words_at(8, 0, 16).setPropertyValue("CharUnderline", 2)
    words_at(8, 8, 4).setPropertyValue("HyperLinkURL", "http://example.org/")
    words_at(9, 0, 6).setPropertyValue("CharUnderline", 2)

    html = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    args = {"target": "full_document", "content": html}
    assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"

    assert words_at(0, 8, 6).getPropertyValue("CharUnderline") == 2, html
    assert words_at(0, 0, 7).getPropertyValue("CharUnderline") == 0
    assert words_at(1, 0, 8).getPropertyValue("CharUnderline") == 12, html
    assert words_at(1, 0, 8).getPropertyValue("ParaLeftMargin") == heading_style.getPropertyValue("ParaLeftMargin")
    assert words_at(1, 0, 8).getPropertyValue("ParaFirstLineIndent") == heading_style.getPropertyValue("ParaFirstLineIndent")
    assert words_at(2, 6, 6).getPropertyValue("CharHidden") is True, html
    assert words_at(2, 0, 5).getPropertyValue("CharHidden") is False
    for skip, length, expected in ((0, 6, 12), (6, 4, 0), (11, 3, 1), (15, 3, 2), (18, 5, 12)):
        assert words_at(3, skip, length).getPropertyValue("CharUnderline") == expected, (skip, length, html)
    for skip, length, expected in ((0, 6, False), (6, 7, True), (13, 4, False), (17, 7, True), (24, 5, False)):
        assert words_at(4, skip, length).getPropertyValue("CharHidden") is expected, (skip, length, html)
    for skip, length, expected in ((0, 4, True), (4, 2, False), (6, 5, True)):
        assert words_at(5, skip, length).getPropertyValue("CharHidden") is expected, (skip, length, html)
    assert words_at(6, 0, 21).getPropertyValue("CharUnderline") == 2, html
    assert words_at(7, 0, 13).getPropertyValue("CharHidden") is True, html
    assert words_at(7, 7, 2).getPropertyValue("CharEscapementHeight") == 58, html
    for skip, length, expected in ((0, 8, 2), (8, 4, 1), (12, 4, 2)):
        assert words_at(8, skip, length).getPropertyValue("CharUnderline") == expected, (skip, length, html)
    assert words_at(9, 0, 18).getString() == "Terms & Conditions", html
    assert words_at(9, 0, 6).getPropertyValue("CharUnderline") == 2, html


def _seed_numbered_clauses(doc: Any, texts: Sequence[str], num_style: str = "Numbering 123") -> list[Any]:
    text = doc.getText()
    cur = text.createTextCursor()
    cur.setPropertyValue("NumberingStyleName", num_style)
    for idx, line in enumerate(texts):
        if idx:
            text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        text.insertString(cur, line, False)
    return body_paragraphs(text)


@native_test
def test_insert_before_keeps_restart_uncounted_and_keep_with_next_uno(ctx: Any) -> None:
    """Inserting before a clause keeps restart, uncounted, and direct keep-with-next on the target."""
    tool = ApplyDocumentContent()

    # 1. Restart at 1 stays "1." (not "3.") when inserting a list before it, including Undo/Redo.
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("ParaIsNumberingRestart", True)
        paras[2].setPropertyValue("NumberingStartValue", 1)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Third item",
            position="before",
            content="<ol><li>Added A</li><li>Added B</li></ol>",
        )
        assert res["status"] == "ok", res
        after = body_paragraphs(doc.getText())
        assert [p.getString() for p in after] == ["First item", "Second item", "Added A", "Added B", "Third item"]
        assert after[2].getPropertyValue("ParaIsNumberingRestart") is False
        assert after[4].getPropertyValue("ListLabelString") == "1."
        assert after[4].getPropertyValue("ParaIsNumberingRestart") is True
        assert after[4].getPropertyValue("NumberingStartValue") == 1
        doc.getUndoManager().undo()
        undone = body_paragraphs(doc.getText())
        assert [p.getString() for p in undone] == ["First item", "Second item", "Third item"]
        assert undone[2].getPropertyValue("ListLabelString") == "1."
        assert undone[2].getPropertyValue("ParaIsNumberingRestart") is True
        doc.getUndoManager().redo()
        redone = body_paragraphs(doc.getText())
        assert redone[4].getPropertyValue("ListLabelString") == "1."
        assert redone[4].getPropertyValue("ParaIsNumberingRestart") is True

    # 2. exit_list=False keeps restart and uncounted flags off the added block and on the target.
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("ParaIsNumberingRestart", True)
        paras[2].setPropertyValue("NumberingStartValue", 3)
        cur = doc.getText().createTextCursorByRange(paras[2].getStart())
        html_insert.insert_html_at_cursor(doc, ctx, cur, "<p>Inserted</p>", exit_list=False)
        after = body_paragraphs(doc.getText())
        assert after[2].getPropertyValue("ParaIsNumberingRestart") is False
        assert after[2].getPropertyValue("NumberingStartValue") == -1
        assert after[3].getPropertyValue("ListLabelString") == "3."
        assert after[3].getPropertyValue("ParaIsNumberingRestart") is True
        assert after[3].getPropertyValue("NumberingStartValue") == 3

    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("NumberingIsNumber", False)
        cur = doc.getText().createTextCursorByRange(paras[2].getStart())
        html_insert.insert_html_at_cursor(doc, ctx, cur, "<p>Inserted</p>", exit_list=False)
        after = body_paragraphs(doc.getText())
        assert after[2].getPropertyValue("NumberingIsNumber") is True
        assert after[2].getPropertyValue("ListLabelString") == "3."
        assert after[3].getPropertyValue("NumberingIsNumber") is False
        assert after[3].getPropertyValue("ListLabelString") == ""

    # 3. target='beginning' preserves restart and uncounted on the original first paragraph.
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        paras = _seed_numbered_clauses(doc, ("First item", "Second item"))
        paras[0].setPropertyValue("ParaIsNumberingRestart", True)
        paras[0].setPropertyValue("NumberingStartValue", 3)
        html_insert.insert_content_at_position(doc, ctx, "<p>Preamble</p>", "beginning")
        after = body_paragraphs(doc.getText())
        assert after[0].getPropertyValue("ParaIsNumberingRestart") is False
        assert after[1].getPropertyValue("ListLabelString") == "3."
        assert after[1].getPropertyValue("ParaIsNumberingRestart") is True

    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        paras = _seed_numbered_clauses(doc, ("First item", "Second item"))
        paras[0].setPropertyValue("NumberingIsNumber", False)
        html_insert.insert_content_at_position(doc, ctx, "<p>Preamble</p>", "beginning")
        after = body_paragraphs(doc.getText())
        assert after[1].getPropertyValue("NumberingIsNumber") is False
        assert after[2].getPropertyValue("ListLabelString") == "1."

    # 4. Direct ParaKeepTogether overrides stay on the target (both unguarded and guarded inserts).
    for html in ("<p>Note</p>", "<h2>Sub</h2>", '<p style="margin-left:1cm">Indented</p>'):
        with TestingFactory.native_doc(ctx, reuse=False) as doc:
            text = doc.getText()
            cur = text.createTextCursor()
            cur.setPropertyValue("ParaStyleName", "Heading 1")
            cur.setPropertyValue("ParaKeepTogether", False)
            cur.setPropertyValue("ParaSplit", False)
            text.insertString(cur, "Target Heading", False)
            res = tool.execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content="Target Heading",
                position="before",
                content=html,
            )
            assert res["status"] == "ok", res
            after = body_paragraphs(text)
            assert after[0].getPropertyState("ParaKeepTogether").value == "DEFAULT_VALUE", html
            assert after[0].getPropertyState("ParaSplit").value == "DEFAULT_VALUE", html
            assert after[1].getPropertyValue("ParaKeepTogether") is False, html
            assert after[1].getPropertyState("ParaKeepTogether").value == "DIRECT_VALUE", html
            assert after[1].getPropertyValue("ParaSplit") is False, html
            assert after[1].getPropertyState("ParaSplit").value == "DIRECT_VALUE", html

    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        text = doc.getText()
        cur = text.createTextCursor()
        cur.setPropertyValue("ParaKeepTogether", True)
        cur.setPropertyValue("ParaSplit", False)
        text.insertString(cur, "Keep with next", False)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Keep with next",
            position="before",
            content="<p>Inserted</p>",
        )
        assert res["status"] == "ok", res
        after = body_paragraphs(text)
        assert after[0].getPropertyValue("ParaKeepTogether") is False
        assert after[0].getPropertyState("ParaKeepTogether").value == "DEFAULT_VALUE"
        assert after[0].getPropertyValue("ParaSplit") is True
        assert after[0].getPropertyState("ParaSplit").value == "DEFAULT_VALUE"
        assert after[1].getPropertyValue("ParaKeepTogether") is True
        assert after[1].getPropertyState("ParaKeepTogether").value == "DIRECT_VALUE"
        assert after[1].getPropertyValue("ParaSplit") is False
        assert after[1].getPropertyState("ParaSplit").value == "DIRECT_VALUE"

    # 5. Outline-numbered heading keeps restart, uncounted, and direct keep-with-next.
    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        enable_chapter_numbering(doc)
        text = doc.getText()
        cur = text.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        text.insertString(cur, "Chapter One", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        cur.setPropertyValue("ParaIsNumberingRestart", True)
        cur.setPropertyValue("NumberingStartValue", 5)
        cur.setPropertyValue("ParaKeepTogether", False)
        text.insertString(cur, "Chapter Five", False)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Chapter Five",
            position="before",
            content="<h2>Added Heading</h2>",
        )
        assert res["status"] == "ok", res
        after = body_paragraphs(text)
        assert after[1].getPropertyValue("ParaIsNumberingRestart") is False
        assert after[1].getPropertyState("ParaKeepTogether").value == "DEFAULT_VALUE"
        assert after[2].getPropertyValue("ListLabelString") == "5"
        assert after[2].getPropertyValue("ParaIsNumberingRestart") is True
        assert after[2].getPropertyValue("ParaKeepTogether") is False
        assert after[2].getPropertyState("ParaKeepTogether").value == "DIRECT_VALUE"

    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        enable_chapter_numbering(doc)
        text = doc.getText()
        cur = text.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        text.insertString(cur, "Chapter One", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        cur.setPropertyValue("NumberingIsNumber", False)
        text.insertString(cur, "Uncounted Chapter", False)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Uncounted Chapter",
            position="before",
            content="<h2>Added Heading</h2>",
        )
        assert res["status"] == "ok", res
        after = body_paragraphs(text)
        assert after[1].getPropertyValue("NumberingIsNumber") is True
        assert after[2].getPropertyValue("NumberingIsNumber") is False
        assert after[2].getPropertyValue("ListLabelString") == ""


@native_test
def test_insert_before_inline_and_guarded_keep_list_uno(ctx: Any) -> None:
    """Inline markup and guarded keep_list inserts before a clause keep numbering and keep flags."""
    tool = ApplyDocumentContent()

    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("ParaIsNumberingRestart", True)
        paras[2].setPropertyValue("NumberingStartValue", 1)
        paras[2].setPropertyValue("ParaKeepTogether", True)
        paras[2].setPropertyValue("ParaSplit", False)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Third item",
            position="before",
            content="<b>Note:</b> ",
        )
        assert res["status"] == "ok", res
        after = body_paragraphs(doc.getText())
        assert after[2].getString() == "Note: Third item"
        assert after[2].getPropertyValue("ListLabelString") == "1."
        assert after[2].getPropertyValue("ParaIsNumberingRestart") is True
        assert after[2].getPropertyValue("NumberingStartValue") == 1
        assert after[2].getPropertyValue("ParaKeepTogether") is True
        assert after[2].getPropertyState("ParaKeepTogether").value == "DIRECT_VALUE"
        assert after[2].getPropertyValue("ParaSplit") is False
        assert after[2].getPropertyState("ParaSplit").value == "DIRECT_VALUE"
        doc.getUndoManager().undo()
        undone = body_paragraphs(doc.getText())
        assert undone[2].getString() == "Third item"
        assert undone[2].getPropertyValue("ListLabelString") == "1."
        assert undone[2].getPropertyValue("ParaKeepTogether") is True
        doc.getUndoManager().redo()
        redone = body_paragraphs(doc.getText())
        assert redone[2].getString() == "Note: Third item"
        assert redone[2].getPropertyValue("ListLabelString") == "1."
        assert redone[2].getPropertyValue("ParaKeepTogether") is True
        assert redone[2].getPropertyValue("ParaSplit") is False

    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("NumberingIsNumber", False)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Third item",
            position="before",
            content="<i>See</i> ",
        )
        assert res["status"] == "ok", res
        after = body_paragraphs(doc.getText())
        assert after[2].getString() == "See Third item"
        assert after[2].getPropertyValue("NumberingIsNumber") is False
        assert after[2].getPropertyValue("ListLabelString") == ""

    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("ParaIsNumberingRestart", True)
        paras[2].setPropertyValue("NumberingStartValue", 3)
        cur = doc.getText().createTextCursorByRange(paras[2].getStart())
        html_insert.insert_html_at_cursor(doc, ctx, cur, '<p style="margin-left:1cm">Inserted</p>', exit_list=False)
        after = body_paragraphs(doc.getText())
        assert after[2].getPropertyValue("ParaIsNumberingRestart") is False
        assert after[2].getPropertyValue("NumberingStartValue") == -1
        assert after[2].getPropertyValue("ParaLeftMargin") == 1000
        assert after[3].getPropertyValue("ListLabelString") == "3."
        assert after[3].getPropertyValue("ParaIsNumberingRestart") is True
        assert after[3].getPropertyValue("NumberingStartValue") == 3

    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("NumberingIsNumber", False)
        cur = doc.getText().createTextCursorByRange(paras[2].getStart())
        html_insert.insert_html_at_cursor(doc, ctx, cur, '<p style="margin-left:1cm">Inserted</p>', exit_list=False)
        after = body_paragraphs(doc.getText())
        assert after[2].getPropertyValue("NumberingIsNumber") is True
        assert after[2].getPropertyValue("ListLabelString") == "3."
        assert after[2].getPropertyValue("ParaLeftMargin") == 1000
        assert after[3].getPropertyValue("NumberingIsNumber") is False
        assert after[3].getPropertyValue("ListLabelString") == ""


@native_test
def test_insert_before_recording_keeps_list_numbering_and_keep_flags_uno(ctx: Any) -> None:
    """With Track Changes recording, inserting before a list clause keeps numbering and keep flags."""
    tool = ApplyDocumentContent()

    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        # 1. Block <p> before restart=1 stays "1." (not "3.") across live, Undo/Redo, ODT reload + Reject All.
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("ParaIsNumberingRestart", True)
        paras[2].setPropertyValue("NumberingStartValue", 1)
        doc.setPropertyValue("RecordChanges", True)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Third item",
            position="before",
            content="<p>Inserted note</p>",
        )
        assert res["status"] == "ok", res
        assert list_redline_types(doc) == ["Insert"]
        after = body_paragraphs(doc.getText())
        assert [p.getString() for p in after] == ["First item", "Second item", "Inserted note", "Third item"]
        assert after[2].getPropertyValue("ParaIsNumberingRestart") is False
        assert after[3].getPropertyValue("ListLabelString") == "1."
        assert after[3].getPropertyValue("ParaIsNumberingRestart") is True
        assert after[3].getPropertyValue("NumberingStartValue") == 1
        doc.getUndoManager().undo()
        undone = body_paragraphs(doc.getText())
        assert [p.getString() for p in undone] == ["First item", "Second item", "Third item"]
        assert undone[2].getPropertyValue("ListLabelString") == "1."
        assert undone[2].getPropertyValue("ParaIsNumberingRestart") is True
        doc.getUndoManager().redo()
        redone = body_paragraphs(doc.getText())
        assert [p.getString() for p in redone] == ["First item", "Second item", "Inserted note", "Third item"]
        assert redone[3].getPropertyValue("ListLabelString") == "1."
        assert redone[3].getPropertyValue("ParaIsNumberingRestart") is True

        with tempfile.TemporaryDirectory() as tmpdir:
            odt_url = uno.systemPathToFileUrl(os.path.join(tmpdir, "restarted.odt"))
            doc.storeToURL(odt_url, (create_property_value("FilterName", "writer8"),))
            desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
            reloaded = desktop.loadComponentFromURL(
                odt_url, "_blank", 0, (create_property_value("Hidden", True),)
            )
            try:
                reject_all_changes(reloaded, ctx)
                rej_odt = body_paragraphs(reloaded.getText())
                assert [p.getString() for p in rej_odt] == ["First item", "Second item", "Third item"]
                assert rej_odt[2].getPropertyValue("ListLabelString") == "1."
                assert rej_odt[2].getPropertyValue("ParaIsNumberingRestart") is True
                assert rej_odt[2].getPropertyValue("NumberingStartValue") == 1
            finally:
                TestingFactory.close_doc(reloaded)

        reject_all_changes(doc, ctx)
        rej = body_paragraphs(doc.getText())
        assert [p.getString() for p in rej] == ["First item", "Second item", "Third item"]
        assert rej[2].getPropertyValue("ListLabelString") == "1."
        assert rej[2].getPropertyValue("ParaIsNumberingRestart") is True

        # 2. Block <ol><li> with review_mode("record") keeps "1." on live and Accept All.
        reset_body(doc, ctx)
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("ParaIsNumberingRestart", True)
        paras[2].setPropertyValue("NumberingStartValue", 1)
        with review_mode("record"):
            res = tool.execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content="Third item",
                position="before",
                content="<ol><li>Added A</li><li>Added B</li></ol>",
            )
        assert res["status"] == "ok", res
        assert res.get("tracked") is True, res
        assert list_redline_types(doc) == ["Insert"]
        after = body_paragraphs(doc.getText())
        assert after[2].getPropertyValue("ParaIsNumberingRestart") is False
        assert after[4].getPropertyValue("ListLabelString") == "1."
        assert after[4].getPropertyValue("ParaIsNumberingRestart") is True
        accept_all_changes(doc, ctx)
        acc = body_paragraphs(doc.getText())
        assert acc[4].getPropertyValue("ListLabelString") == "1."
        assert acc[4].getPropertyValue("ParaIsNumberingRestart") is True

        # 3. exit_list=False before uncounted clause and target="beginning" before restart=3.
        reset_body(doc, ctx)
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("NumberingIsNumber", False)
        doc.setPropertyValue("RecordChanges", True)
        cur = doc.getText().createTextCursorByRange(paras[2].getStart())
        html_insert.insert_html_at_cursor(doc, ctx, cur, "<p>Inserted</p>", exit_list=False)
        assert list_redline_types(doc) == ["Insert"]
        after = body_paragraphs(doc.getText())
        assert after[2].getPropertyValue("NumberingIsNumber") is True
        assert after[2].getPropertyValue("ListLabelString") == "3."
        assert after[3].getPropertyValue("NumberingIsNumber") is False
        assert after[3].getPropertyValue("ListLabelString") == ""
        reject_all_changes(doc, ctx)
        rej = body_paragraphs(doc.getText())
        assert rej[2].getPropertyValue("NumberingIsNumber") is False
        assert rej[2].getPropertyValue("ListLabelString") == ""

        reset_body(doc, ctx)
        paras = _seed_numbered_clauses(doc, ("First item", "Second item"))
        paras[0].setPropertyValue("ParaIsNumberingRestart", True)
        paras[0].setPropertyValue("NumberingStartValue", 3)
        doc.setPropertyValue("RecordChanges", True)
        html_insert.insert_content_at_position(doc, ctx, "<p>Preamble</p>", "beginning")
        assert list_redline_types(doc) == ["Insert"]
        after = body_paragraphs(doc.getText())
        assert after[0].getPropertyValue("ParaIsNumberingRestart") is False
        assert after[1].getPropertyValue("ListLabelString") == "3."
        assert after[1].getPropertyValue("ParaIsNumberingRestart") is True
        reject_all_changes(doc, ctx)
        rej = body_paragraphs(doc.getText())
        assert rej[0].getPropertyValue("ListLabelString") == "3."
        assert rej[0].getPropertyValue("ParaIsNumberingRestart") is True

        # 4. Inline markup before restart=1 + keep/split overrides and before uncounted clause.
        reset_body(doc, ctx)
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("ParaIsNumberingRestart", True)
        paras[2].setPropertyValue("NumberingStartValue", 1)
        paras[2].setPropertyValue("ParaKeepTogether", True)
        paras[2].setPropertyValue("ParaSplit", False)
        doc.setPropertyValue("RecordChanges", True)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Third item",
            position="before",
            content="<b>Note:</b> ",
        )
        assert res["status"] == "ok", res
        assert list_redline_types(doc) == ["Insert"]
        after = body_paragraphs(doc.getText())
        assert after[2].getString() == "Note: Third item"
        assert after[2].getPropertyValue("ListLabelString") == "1."
        assert after[2].getPropertyValue("ParaIsNumberingRestart") is True
        assert after[2].getPropertyValue("ParaKeepTogether") is True
        assert after[2].getPropertyState("ParaKeepTogether").value == "DIRECT_VALUE"
        assert after[2].getPropertyValue("ParaSplit") is False
        assert after[2].getPropertyState("ParaSplit").value == "DIRECT_VALUE"
        reject_all_changes(doc, ctx)
        rej = body_paragraphs(doc.getText())
        assert rej[2].getString() == "Third item"
        assert rej[2].getPropertyValue("ListLabelString") == "1."
        assert rej[2].getPropertyValue("ParaKeepTogether") is True
        assert rej[2].getPropertyValue("ParaSplit") is False

        reset_body(doc, ctx)
        paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
        paras[2].setPropertyValue("NumberingIsNumber", False)
        doc.setPropertyValue("RecordChanges", True)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Third item",
            position="before",
            content="<i>See</i> ",
        )
        assert res["status"] == "ok", res
        assert list_redline_types(doc) == ["Insert"]
        after = body_paragraphs(doc.getText())
        assert after[2].getString() == "See Third item"
        assert after[2].getPropertyValue("NumberingIsNumber") is False
        assert after[2].getPropertyValue("ListLabelString") == ""
        reject_all_changes(doc, ctx)
        rej = body_paragraphs(doc.getText())
        assert rej[2].getString() == "Third item"
        assert rej[2].getPropertyValue("NumberingIsNumber") is False


@native_test
def test_insert_before_styled_start_keeps_list_numbering_and_keep_flags_uno(ctx: Any) -> None:
    """Inserting a block before a clause starting in bold or a character style keeps restart and keep flags."""
    tool = ApplyDocumentContent()

    with TestingFactory.native_doc(ctx, reuse=False) as doc:

        def seed(*, char_style: str | None = None) -> None:
            reset_body(doc, ctx)
            paras = _seed_numbered_clauses(doc, ("First item", "Second item", "Third item"))
            paras[2].setPropertyValue("ParaIsNumberingRestart", True)
            paras[2].setPropertyValue("NumberingStartValue", 1)
            paras[2].setPropertyValue("ParaKeepTogether", True)
            paras[2].setPropertyValue("ParaSplit", False)
            first_word = doc.getText().createTextCursorByRange(paras[2].getStart())
            first_word.goRight(len("Third"), True)
            if char_style is not None:
                first_word.setPropertyValue("CharStyleName", char_style)
            else:
                first_word.setPropertyValue("CharWeight", BOLD)

        for recording in (False, True):
            seed()
            doc.setPropertyValue("RecordChanges", recording)
            res = tool.execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content="Third item",
                position="before",
                content="<p>Ins</p>",
            )
            assert res["status"] == "ok", (recording, res)
            after = body_paragraphs(doc.getText())
            assert [p.getString() for p in after] == ["First item", "Second item", "Ins", "Third item"]
            assert after[2].getPropertyState("ParaKeepTogether").value == "DEFAULT_VALUE"
            assert after[2].getPropertyState("ParaSplit").value == "DEFAULT_VALUE"
            assert after[3].getPropertyValue("ListLabelString") == "1."
            assert after[3].getPropertyValue("ParaIsNumberingRestart") is True
            assert after[3].getPropertyValue("NumberingStartValue") == 1
            assert after[3].getPropertyValue("ParaKeepTogether") is True
            assert after[3].getPropertyState("ParaKeepTogether").value == "DIRECT_VALUE"
            assert after[3].getPropertyValue("ParaSplit") is False
            assert after[3].getPropertyState("ParaSplit").value == "DIRECT_VALUE"
            doc.getUndoManager().undo()
            undone = body_paragraphs(doc.getText())
            assert [p.getString() for p in undone] == ["First item", "Second item", "Third item"]
            assert undone[2].getPropertyValue("ListLabelString") == "1."
            assert undone[2].getPropertyValue("ParaIsNumberingRestart") is True
            assert undone[2].getPropertyValue("ParaKeepTogether") is True
            doc.getUndoManager().redo()
            redone = body_paragraphs(doc.getText())
            assert [p.getString() for p in redone] == ["First item", "Second item", "Ins", "Third item"]
            assert redone[3].getPropertyValue("ListLabelString") == "1."
            assert redone[3].getPropertyValue("ParaIsNumberingRestart") is True
            assert redone[3].getPropertyValue("ParaKeepTogether") is True

        # Recording only: fresh insert has one Insert redline and Reject All keeps restart and keep.
        seed()
        doc.setPropertyValue("RecordChanges", True)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Third item",
            position="before",
            content="<p>Ins</p>",
        )
        assert res["status"] == "ok", res
        assert list_redline_types(doc) == ["Insert"]
        reject_all_changes(doc, ctx)
        rej = body_paragraphs(doc.getText())
        assert [p.getString() for p in rej] == ["First item", "Second item", "Third item"]
        assert rej[2].getPropertyValue("ListLabelString") == "1."
        assert rej[2].getPropertyValue("ParaIsNumberingRestart") is True
        assert rej[2].getPropertyValue("ParaKeepTogether") is True

        # Recording with a character-style start keeps the restarted label.
        seed(char_style="Emphasis")
        doc.setPropertyValue("RecordChanges", True)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Third item",
            position="before",
            content="<p>Ins</p>",
        )
        assert res["status"] == "ok", res
        after = body_paragraphs(doc.getText())
        assert [p.getString() for p in after] == ["First item", "Second item", "Ins", "Third item"]
        assert after[3].getPropertyValue("ListLabelString") == "1."


@native_test
def test_insert_before_recording_keeps_outline_heading_numbering_and_keep_flags_uno(ctx: Any) -> None:
    """With Track Changes recording, inserting before an outline heading keeps numbering and keep flags."""
    tool = ApplyDocumentContent()

    with TestingFactory.native_doc(ctx, reuse=False) as doc:
        enable_chapter_numbering(doc)
        text = doc.getText()
        cur = text.createTextCursor()
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        text.insertString(cur, "Chapter One", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        cur.setPropertyValue("ParaIsNumberingRestart", True)
        cur.setPropertyValue("NumberingStartValue", 5)
        cur.setPropertyValue("ParaKeepTogether", False)
        cur.setPropertyValue("ParaSplit", False)
        text.insertString(cur, "Chapter Five", False)
        text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        cur.setPropertyValue("ParaStyleName", "Heading 1")
        cur.setPropertyValue("NumberingIsNumber", False)
        text.insertString(cur, "Uncounted Chapter", False)
        doc.setPropertyValue("RecordChanges", True)

        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Chapter Five",
            position="before",
            content="<h2>Added Heading</h2>",
        )
        assert res["status"] == "ok", res
        assert list_redline_types(doc) == ["Insert"]
        after = body_paragraphs(text)
        assert after[1].getPropertyValue("ParaIsNumberingRestart") is False
        assert after[1].getPropertyState("ParaKeepTogether").value == "DEFAULT_VALUE"
        assert after[1].getPropertyState("ParaSplit").value == "DEFAULT_VALUE"
        assert after[2].getPropertyValue("ListLabelString") == "5"
        assert after[2].getPropertyValue("ParaIsNumberingRestart") is True
        assert after[2].getPropertyValue("ParaKeepTogether") is False
        assert after[2].getPropertyState("ParaKeepTogether").value == "DIRECT_VALUE"
        assert after[2].getPropertyValue("ParaSplit") is False
        assert after[2].getPropertyState("ParaSplit").value == "DIRECT_VALUE"

        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Uncounted Chapter",
            position="before",
            content="<h2>Added Before Uncounted</h2>",
        )
        assert res["status"] == "ok", res
        assert list_redline_types(doc) == ["Insert", "Insert"]
        after = body_paragraphs(text)
        assert after[3].getPropertyValue("NumberingIsNumber") is True
        assert after[4].getPropertyValue("NumberingIsNumber") is False
        assert after[4].getPropertyValue("ListLabelString") == ""

        reject_all_changes(doc, ctx)
        rej = body_paragraphs(text)
        assert [p.getString() for p in rej] == ["Chapter One", "Chapter Five", "Uncounted Chapter"]
        assert rej[1].getPropertyValue("ListLabelString") == "5"
        assert rej[1].getPropertyValue("ParaIsNumberingRestart") is True
        assert rej[1].getPropertyValue("ParaKeepTogether") is False
        assert rej[1].getPropertyValue("ParaSplit") is False
        assert rej[2].getPropertyValue("NumberingIsNumber") is False
        assert rej[2].getPropertyValue("ListLabelString") == ""


@native_test
@with_native_doc("writer", reuse=False)
def test_insert_before_keeps_page_breaks_on_inline_and_empty_import_uno(ctx: Any, doc: Any) -> None:
    """Inline markup and empty <p></p> keep direct breaks/page style; block inserts still move them."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    undo_mgr = doc.getUndoManager()

    # Inline markup at paragraph start keeps PAGE_BEFORE/AFTER/BOTH, with Undo/Redo.
    for brk in (PAGE_BEFORE, PAGE_AFTER, PAGE_BOTH):
        seed_styled_body(doc, [("Standard", "Before"), ("Standard", "Target"), ("Standard", "After")])
        target = body_paragraphs(text)[1]
        target.setPropertyValue("BreakType", brk)
        undo_mgr.clear()
        res = tool.execute(tctx, target="search", old_content="Target", position="before", content="<b>Note:</b> ")
        assert res["status"] == "ok", (brk.value, res)
        after = body_paragraphs(text)
        assert after[1].getString() == "Note: Target"
        assert after[1].getPropertyValue("BreakType") == brk
        assert after[1].getPropertyState("BreakType").value == "DIRECT_VALUE"
        if brk == PAGE_BEFORE:
            undo_mgr.undo()
            undone = body_paragraphs(text)
            assert undone[1].getString() == "Target"
            assert undone[1].getPropertyValue("BreakType") == PAGE_BEFORE
            undo_mgr.redo()
            redone = body_paragraphs(text)
            assert redone[1].getString() == "Note: Target"
            assert redone[1].getPropertyValue("BreakType") == PAGE_BEFORE

    # Inline markup with <br> and direct PageDescName + PageNumberOffset survive.
    seed_styled_body(doc, [("Standard", "Before"), ("Standard", "Target"), ("Standard", "After")])
    target = body_paragraphs(text)[1]
    target.setPropertyValue("PageDescName", "First Page")
    target.setPropertyValue("PageNumberOffset", 3)
    res = tool.execute(tctx, target="search", old_content="Target", position="before", content="<b>Note:</b><br>")
    assert res["status"] == "ok", res
    after = body_paragraphs(text)
    assert after[1].getString() == "Note:\nTarget"
    assert after[1].getPropertyValue("PageDescName") == "First Page"
    assert after[1].getPropertyValue("PageNumberOffset") == 3

    # Empty <p></p> before plain, bold-start, beginning, and PageDescName targets keeps the break.
    for bold, kwargs, page_desc in (
        (False, {"target": "search", "old_content": "Target", "position": "before"}, False),
        (True, {"target": "search", "old_content": "Target", "position": "before"}, False),
        (True, {"target": "search", "old_content": "Target", "position": "before"}, True),
        (False, {"target": "beginning"}, False),
    ):
        idx = 0 if kwargs["target"] == "beginning" else 1
        rows = [("Standard", "Target"), ("Standard", "After")] if idx == 0 else [
            ("Standard", "Before"),
            ("Standard", "Target"),
            ("Standard", "After"),
        ]
        seed_styled_body(doc, rows)
        target = body_paragraphs(text)[idx]
        if bold:
            cur = text.createTextCursorByRange(target)
            cur.setPropertyValue("CharWeight", BOLD)
        if page_desc:
            target.setPropertyValue("PageDescName", "First Page")
            target.setPropertyValue("PageNumberOffset", 3)
        else:
            target.setPropertyValue("BreakType", PAGE_BEFORE)
        res = tool.execute(tctx, content="<p></p>", **kwargs)
        assert res["status"] == "ok", (bold, kwargs, page_desc, res)
        kept = body_paragraphs(text)[idx]
        assert kept.getString() == "Target"
        if page_desc:
            assert kept.getPropertyValue("PageDescName") == "First Page"
            assert kept.getPropertyValue("PageNumberOffset") == 3
        else:
            assert kept.getPropertyValue("BreakType") == PAGE_BEFORE
            assert kept.getPropertyState("BreakType").value == "DIRECT_VALUE"

    # Empty <p></p> into a standalone empty paragraph keeps PAGE_BEFORE.
    seed_styled_body(doc, [("Standard", "Before"), ("Standard", ""), ("Standard", "After")])
    target = body_paragraphs(text)[1]
    target.setPropertyValue("BreakType", PAGE_BEFORE)
    cur = text.createTextCursorByRange(target.getStart())
    html_insert.insert_content_at_position(doc, ctx, "<p></p>", "selection", selection=cur)
    assert body_paragraphs(text)[1].getPropertyValue("BreakType") == PAGE_BEFORE

    # Style-borne break stays inherited; direct NONE override stays direct.
    h1 = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Heading 1")
    h1.setPropertyValue("BreakType", PAGE_BEFORE)
    seed_styled_body(doc, [("Standard", "Before"), ("Heading 1", "Target"), ("Standard", "After")])
    res = tool.execute(tctx, target="search", old_content="Target", position="before", content="<b>Note:</b> ")
    assert res["status"] == "ok", res
    styled_after = body_paragraphs(text)[1]
    assert styled_after.getPropertyValue("BreakType") == PAGE_BEFORE
    assert styled_after.getPropertyState("BreakType").value == "DEFAULT_VALUE"

    seed_styled_body(doc, [("Standard", "Before"), ("Heading 1", "Target"), ("Standard", "After")])
    body_paragraphs(text)[1].setPropertyValue("BreakType", BREAK_NONE)
    res = tool.execute(tctx, target="search", old_content="Target", position="before", content="<b>Note:</b> ")
    assert res["status"] == "ok", res
    none_after = body_paragraphs(text)[1]
    assert none_after.getPropertyValue("BreakType") == BREAK_NONE
    assert none_after.getPropertyState("BreakType").value == "DIRECT_VALUE"

    # Block inserts that add a paragraph still move PAGE_BEFORE onto the first added block.
    for bold in (False, True):
        seed_styled_body(doc, [("Standard", "Before"), ("Standard", "Target"), ("Standard", "After")])
        target = body_paragraphs(text)[1]
        if bold:
            cur = text.createTextCursorByRange(target)
            cur.setPropertyValue("CharWeight", BOLD)
        target.setPropertyValue("BreakType", PAGE_BEFORE)
        res = tool.execute(tctx, target="search", old_content="Target", position="before", content="<p>Intro</p>")
        assert res["status"] == "ok", (bold, res)
        after = body_paragraphs(text)
        assert [p.getString() for p in after] == ["Before", "Intro", "Target", "After"]
        assert after[1].getPropertyValue("BreakType") == PAGE_BEFORE
        assert after[2].getPropertyValue("BreakType") == BREAK_NONE

    # Inline markup isolated inside the target paragraph (floated image or anchor) stays in
    # the target paragraph and keeps PAGE_BEFORE there without adding a split or duplicating it.
    png_b64 = base64.b64encode(Path(logo_32_path()).read_bytes()).decode("ascii")
    for label, html, expected_texts in (
        (
            "floated_img",
            f'<img src="data:image/png;base64,{png_b64}" align="left">',
            ["Before", "Target", "After"],
        ),
        (
            "anchor_leadin",
            '<a name="x"></a><b>x</b> ',
            ["Before", "x Target", "After"],
        ),
    ):
        seed_styled_body(doc, [("Standard", "Before"), ("Standard", "Target"), ("Standard", "After")])
        body_paragraphs(text)[1].setPropertyValue("BreakType", PAGE_BEFORE)
        before_graphics = doc.getGraphicObjects().getCount()
        res = tool.execute(tctx, target="search", old_content="Target", position="before", content=html)
        assert res["status"] == "ok", (label, res)
        after = body_paragraphs(text)
        assert [p.getString() for p in after] == expected_texts, label
        assert after[1].getPropertyValue("BreakType") == PAGE_BEFORE, label
        assert after[2].getPropertyValue("BreakType") == BREAK_NONE, label
        if label == "floated_img":
            assert doc.getGraphicObjects().getCount() == before_graphics + 1
        else:
            assert doc.getBookmarks().hasByName("x")


@native_test
@with_native_doc("writer")
def test_empty_insert_before_page_break_adds_no_undo_uno(ctx: Any, doc: Any) -> None:
    """Empty <p></p> or a comment before a page break leaves the break and adds no undo step."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    undo_mgr = doc.getUndoManager()

    for content in ("<p></p>", "<!-- empty -->", "<!-- costs $$ -->"):
        seed_styled_body(doc, [("Standard", "Before"), ("Standard", "Target"), ("Standard", "After")])
        target = body_paragraphs(text)[1]
        target.setPropertyValue("BreakType", PAGE_BEFORE)
        undo_mgr.clear()
        res = tool.execute(tctx, target="search", old_content="Target", position="before", content=content)
        assert res["status"] == "ok", (content, res)
        kept = body_paragraphs(text)[1]
        assert kept.getString() == "Target"
        assert kept.getPropertyValue("BreakType") == PAGE_BEFORE
        assert kept.getPropertyState("BreakType").value == "DIRECT_VALUE"
        assert undo_mgr.isUndoPossible() is False, (content, undo_mgr.getAllUndoActionTitles())

        seed_styled_body(doc, [("Standard", "Before"), ("Standard", "Target"), ("Standard", "After")])
        target = body_paragraphs(text)[1]
        target.setPropertyValue("PageDescName", "First Page")
        target.setPropertyValue("PageNumberOffset", 3)
        undo_mgr.clear()
        res = tool.execute(tctx, target="search", old_content="Target", position="before", content=content)
        assert res["status"] == "ok", (content, res)
        kept = body_paragraphs(text)[1]
        assert kept.getString() == "Target"
        assert kept.getPropertyValue("PageDescName") == "First Page"
        assert kept.getPropertyValue("PageNumberOffset") == 3
        assert undo_mgr.isUndoPossible() is False, (content, undo_mgr.getAllUndoActionTitles())


@native_test
@with_native_doc("writer")
def test_html_comments_with_markup_and_script_style_uno(ctx: Any, doc: Any) -> None:
    """HTML comments with markup are not written as text or notes; lone script/style add no undo step."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    undo_mgr = doc.getUndoManager()
    doc.setPropertyValue("RecordChanges", False)

    def _annotation_count() -> int:
        fields = doc.getTextFields().createEnumeration()
        count = 0
        while enum_has_more(fields):
            if fields.nextElement().supportsService("com.sun.star.text.TextField.Annotation"):
                count += 1
        return count

    for content, expected in (
        ("Hello <!-- <br> --> world", ["Before", "Hello worldTarget", "After"]),
        ("<p>Hello <!-- <br> --> world</p>", ["Before", "Hello world", "Target", "After"]),
        ("<!-- <br> -->Hello", ["Before", "HelloTarget", "After"]),
        ("Hello <!-- don't <br> > --> world", ["Before", "Hello worldTarget", "After"]),
        ("Hello <!-- \n<br>\n --> world", ["Before", "Hello worldTarget", "After"]),
        ("Hello <!-- <p>x</p> --> world", ["Before", "Hello worldTarget", "After"]),
    ):
        reset_body(doc, ctx, "Before", "Target", "After")
        res = tool.execute(tctx, target="search", old_content="Target", position="before", content=content)
        assert res["status"] == "ok", (content, res)
        assert body_texts(text) == expected, content
        assert _annotation_count() == 0, content

    for content in (
        "<!-- <br> -->",
        "<script>alert(1)</script>",
        "<style>p{color:red}</style>",
        "<p><script>x</script></p>",
        "<p><style>p{}</style></p>",
    ):
        for kwargs in (
            {"target": "search", "old_content": "Target", "position": "before"},
            {"target": "search", "old_content": "Target", "position": "after"},
            {"target": "beginning"},
            {"target": "end"},
        ):
            reset_body(doc, ctx, "Before", "Target", "After")
            undo_mgr.clear()
            res = tool.execute(tctx, content=content, **kwargs)
            assert res["status"] == "ok", (content, kwargs, res)
            assert res["inserted"] is False, (content, kwargs, res)
            assert body_texts(text) == ["Before", "Target", "After"], (content, kwargs)
            assert undo_mgr.isUndoPossible() is False, (content, kwargs, undo_mgr.getAllUndoActionTitles())

    reset_body(doc, ctx, "Before", "Target", "After")
    res = tool.execute(
        tctx,
        target="end",
        content="<p>Intro</p><!-- <table><tr><td>old</td></tr></table> --><p>End</p>",
    )
    assert res["status"] == "ok", res
    assert body_texts(text) == ["Before", "Target", "After", "Intro", "End"]

    reset_body(doc, ctx, "Before", "Target", "After")
    res = tool.execute(tctx, target="end", content="&nbsp;")
    assert res["status"] == "ok", res
    assert res.get("inserted") is not False, res


@native_test
@with_native_doc("writer")
def test_angle_bracket_text_and_id_anchor_are_not_dropped_uno(ctx: Any, doc: Any) -> None:
    """Angle-bracket prose and an id bookmark are written; they are not treated as empty inserts."""
    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    text = doc.getText()
    doc.setPropertyValue("RecordChanges", False)

    reset_body(doc, ctx, "Before", "Target word here", "After")
    res = tool.execute(tctx, target="search", old_content="Target word", content="<b><Client></b>")
    assert res.get("status") == "ok", res
    assert "<Client>" in body_paragraphs(text)[1].getString()

    reset_body(doc, ctx, "Before", "Target word here", "After")
    para = body_paragraphs(text)[1]
    sel = text.createTextCursorByRange(para.getStart())
    sel.goRight(len("Target "), False)
    sel.goRight(len("word"), True)
    doc.getCurrentController().select(sel)
    res = tool.execute(tctx, target="selection", content="<Client>")
    assert res.get("status") == "ok", res
    assert "<Client>" in body_paragraphs(text)[1].getString()

    reset_body(doc, ctx, "Before", "Target word here", "After")
    clear_bookmarks(doc)
    res = tool.execute(
        tctx,
        target="search",
        old_content="Target word",
        position="before",
        content='<span id="bm1"></span>',
    )
    assert res.get("status") == "ok", res
    assert doc.getBookmarks().hasByName("bm1")


@native_test
@with_native_doc("writer")
def test_text_body_style_indents_survive_html_writes_uno(ctx, doc):
    text_body = doc.getStyleFamilies().getByName("ParagraphStyles").getByName("Text body")
    indent_props = ("ParaLeftMargin", "ParaRightMargin", "ParaFirstLineIndent")
    saved_props = [
        (prop, text_body.getPropertyState(prop).value == "DIRECT_VALUE", text_body.getPropertyValue(prop))
        for prop in indent_props
    ]
    try:
        text_body.setPropertyValue("ParaLeftMargin", 600)
        text_body.setPropertyValue("ParaRightMargin", 300)
        text_body.setPropertyValue("ParaFirstLineIndent", 1270)
        body = doc.getText()

        def seed_text_body(text_value):
            body.setString("")
            cur = body.createTextCursor()
            body.insertString(cur, text_value, False)
            cur.gotoStart(False)
            cur.gotoEnd(True)
            cur.setPropertyValue("ParaStyleName", "Text body")
            return cur

        def assert_style_indents(para, label):
            assert para.getPropertyValue("ParaStyleName") == "Text body", label
            for prop, expected in zip(indent_props, (600, 300, 1270)):
                assert para.getPropertyState(prop).value != "DIRECT_VALUE", (label, prop)
                assert para.getPropertyValue(prop) == expected, (label, prop)

        # Round-trip full_document with an inline styled span.
        cur = seed_text_body("Original text here")
        cur.collapseToStart()
        cur.goRight(9, False)
        cur.goRight(4, True)
        cur.setPropertyValue("CharWeight", 150.0)
        html = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
        args = {"target": "full_document", "content": html}
        assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"
        assert_style_indents(body_paragraphs(body)[0], "full_document span")

        # Search replace writing <p> with an inline styled span into Text body.
        seed_text_body("Original text here")
        args = {
            "target": "search",
            "old_content": "Original text here",
            "content": '<p><span style="font-weight:bold">Updated</span> text</p>',
        }
        assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"
        assert_style_indents(body_paragraphs(body)[0], "search span")

        # data-lo-para text formatting moved to inline CSS by extract_block_lo_styles.
        args = {
            "target": "full_document",
            "content": '<p data-lo-style="Textbody" data-lo-para="font-weight:bold">Bold para</p>',
        }
        assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"
        assert_style_indents(body_paragraphs(body)[0], "data-lo-para")

        # Explicit inline margin-left:0 stays 0 while sibling indents keep the style's values.
        args = {
            "target": "full_document",
            "content": '<p style="margin-left:0; font-weight:bold">Flush left</p>',
        }
        assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"
        para = body_paragraphs(body)[0]
        assert para.getPropertyValue("ParaStyleName") == "Text body"
        assert para.getPropertyValue("ParaLeftMargin") == 0
        assert para.getPropertyState("ParaRightMargin").value != "DIRECT_VALUE"
        assert para.getPropertyValue("ParaRightMargin") == 300
        assert para.getPropertyState("ParaFirstLineIndent").value != "DIRECT_VALUE"
        assert para.getPropertyValue("ParaFirstLineIndent") == 1270

        # Insert at end after a paragraph with deliberate direct zero indents keeps them on the new paragraph.
        body.setString("")
        cur = body.createTextCursor()
        body.insertString(cur, "First", False)
        body.insertControlCharacter(cur, 0, False)
        body.insertString(cur, "Last host", False)
        paras = body_paragraphs(body)
        for p in paras:
            p.setPropertyValue("ParaStyleName", "Text body")
        paras[1].setPropertyValue("ParaLeftMargin", 0)
        paras[1].setPropertyValue("ParaFirstLineIndent", 0)
        args = {"target": "end", "content": "<p>New</p>"}
        assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"
        new_para = body_paragraphs(body)[2]
        assert new_para.getPropertyValue("ParaStyleName") == "Text body"
        assert new_para.getPropertyState("ParaLeftMargin").value == "DIRECT_VALUE"
        assert new_para.getPropertyValue("ParaLeftMargin") == 0
        assert new_para.getPropertyState("ParaFirstLineIndent").value == "DIRECT_VALUE"
        assert new_para.getPropertyValue("ParaFirstLineIndent") == 0
        assert new_para.getPropertyState("ParaRightMargin").value != "DIRECT_VALUE"
        assert new_para.getPropertyValue("ParaRightMargin") == 300

        # List items in Text body with styled spans keep non-direct indents through full_document.
        body.setString("")
        cur = body.createTextCursor()
        body.insertString(cur, "Plain item", False)
        body.insertControlCharacter(cur, 0, False)
        body.insertString(cur, "Item word", False)
        for p in body_paragraphs(body):
            p.setPropertyValue("ParaStyleName", "Text body")
            p.setPropertyValue("NumberingStyleName", "List 1")
        html = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
        html = html.replace("Item word", '<span style="font-weight:bold">Item</span> word', 1)
        args = {"target": "full_document", "content": html}
        assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"
        item_para = body_paragraphs(body)[1]
        assert item_para.getPropertyValue("NumberingStyleName") == "List 1"
        for prop in indent_props:
            assert item_para.getPropertyState(prop).value != "DIRECT_VALUE", prop

        # Mid-paragraph three-block insert pairs records[1:] so the second block keeps margin-left:0.
        body.setString("")
        cur = body.createTextCursor()
        body.insertString(cur, "Original text here", False)
        body.insertControlCharacter(cur, 0, False)
        body.insertString(cur, "Next para", False)
        for p in body_paragraphs(body):
            p.setPropertyValue("ParaStyleName", "Text body")
        args = {
            "target": "search",
            "old_content": "text",
            "content": (
                '<p>AAA</p><p style="margin-left:0; font-weight:bold">ZERO</p>'
                '<p><span style="font-weight:bold">x</span> CCC</p>'
            ),
        }
        assert TestingFactory.execute_tool(doc, ctx, "apply_content", args, doc_type="writer")["status"] == "ok"
        paras = body_paragraphs(body)
        assert paras[1].getString() == "ZERO"
        assert paras[1].getPropertyValue("ParaLeftMargin") == 0
        assert paras[1].getPropertyState("ParaRightMargin").value != "DIRECT_VALUE"
        assert paras[1].getPropertyValue("ParaRightMargin") == 300
        assert paras[1].getPropertyState("ParaFirstLineIndent").value != "DIRECT_VALUE"
        assert paras[1].getPropertyValue("ParaFirstLineIndent") == 1270
        assert_style_indents(paras[2], "mid-paragraph third block")
    finally:
        for prop, is_direct, value in saved_props:
            if is_direct:
                text_body.setPropertyValue(prop, value)
            else:
                text_body.setPropertyToDefault(prop)


def _run_cases(para: Any) -> list[tuple[str, int]]:
    return [
        (run.getString(), int(run.getPropertyValue("CharCaseMap")))
        for run in iter_elements(para.createEnumeration())
        if run.getString()
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_normal_case_paragraph_in_capitals_style_stays_normal_uno(ctx: Any, doc: Any) -> None:
    """A paragraph set back to normal case in a capitals style stays normal in the body and a header."""
    styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    styles.getByName("Standard").setPropertyValue("CharCaseMap", UPPERCASE)
    text = doc.getText()
    text.setString("Hello World Now")
    para = body_paragraphs(text)[0]
    para.setPropertyValue("CharCaseMap", 0)
    word = text.createTextCursorByRange(para.getStart())
    word.goRight(6, False)
    word.goRight(5, True)
    word.setPropertyValue("CharCaseMap", SMALLCAPS)
    caps = text.createTextCursorByRange(para.getEnd())
    caps.goLeft(3, True)
    caps.setPropertyValue("CharCaseMap", UPPERCASE)

    tctx = native_writer_tool_context(doc, ctx)
    html = TestingFactory.execute_tool(doc, ctx, "get_content", {}, doc_type="writer")["content"]
    assert "text-transform:none" in html, html
    res = ApplyDocumentContent().execute(tctx, target="full_document", content=html)
    assert res["status"] == "ok", res
    assert _run_cases(body_paragraphs(text)[0]) == [
        ("Hello ", 0),
        ("World", SMALLCAPS),
        (" ", 0),
        ("Now", UPPERCASE),
    ], html

    bold_html = (
        '<p style="text-transform:none">a <b style="text-transform:uppercase">Bold</b> z</p>'
    )
    bold_res = ApplyDocumentContent().execute(tctx, target="full_document", content=bold_html)
    assert bold_res["status"] == "ok", bold_res
    bold_cases = _run_cases(body_paragraphs(text)[0])
    assert ("Bold", UPPERCASE) in bold_cases, bold_cases
    assert all(case != UPPERCASE or run == "Bold" for run, case in bold_cases), bold_cases

    page_ctx = writer_services_tool_context(doc, ctx)
    page_style = text.createTextCursor().getPropertyValue("PageStyleName")
    styles.getByName("Header").setPropertyValue("CharCaseMap", UPPERCASE)
    header_html = (
        '<p style="text-transform:none">Hello <span style="font-variant:small-caps">World</span>'
        ' <span style="text-transform:uppercase">Now</span></p>'
    )
    set_header = PageSetHeaderFooterText().execute(
        page_ctx, style=page_style, region="header", content=header_html
    )
    assert set_header["status"] == "ok", set_header
    header = doc.getStyleFamilies().getByName("PageStyles").getByName(page_style).getPropertyValue("HeaderText")
    header_para = body_paragraphs(header)[0]
    header_para.setPropertyValue("CharCaseMap", 0)
    header_word = header.createTextCursorByRange(header_para.getStart())
    header_word.goRight(6, False)
    header_word.goRight(5, True)
    header_word.setPropertyValue("CharCaseMap", SMALLCAPS)
    header_caps = header.createTextCursorByRange(header_para.getEnd())
    header_caps.goLeft(3, True)
    header_caps.setPropertyValue("CharCaseMap", UPPERCASE)
    got = PageGetHeaderFooterText().execute(
        page_ctx, style=page_style, region="header", include_images=False
    )
    assert got["status"] == "ok", got
    again = PageSetHeaderFooterText().execute(
        page_ctx, style=page_style, region="header", content=got["content"]
    )
    assert again["status"] == "ok", again
    header = doc.getStyleFamilies().getByName("PageStyles").getByName(page_style).getPropertyValue("HeaderText")
    assert _run_cases(body_paragraphs(header)[0]) == [
        ("Hello ", 0),
        ("World", SMALLCAPS),
        (" ", 0),
        ("Now", UPPERCASE),
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_unnumbered_heading_stays_unnumbered_after_rewrite_uno(ctx: Any, doc: Any) -> None:
    """Rewriting a paragraph whose numbering is off leaves it unnumbered; an insert at a blank unnumbered heading still numbers."""
    styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    styles.getByName("Heading 2").setPropertyValue("NumberingStyleName", "Numbering 123")
    styles.getByName("Text body").setPropertyValue("CharFontName", "Arial")
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()
    text.setString("First\rPlain\rAfter")
    paras = body_paragraphs(text)
    for para in paras:
        para.setPropertyValue("ParaStyleName", "Heading 2")
    paras[1].setPropertyValue("NumberingStyleName", "")
    before_after = str(paras[2].getPropertyValue("ListLabelString") or "")
    before_first = str(paras[0].getPropertyValue("ListLabelString") or "")
    assert before_first and before_after, (before_first, before_after)
    assert str(paras[1].getPropertyValue("ListLabelString") or "") == ""

    undo_mgr = doc.getUndoManager()
    res = ApplyDocumentContent().execute(
        tctx, target="search", old_content="<h2>Plain</h2>", content="<h2>Plain edited</h2>"
    )
    assert res["status"] == "ok", res
    paras = body_paragraphs(text)
    assert paras[1].getString() == "Plain edited"
    assert str(paras[1].getPropertyValue("ListLabelString") or "") == ""
    assert str(paras[0].getPropertyValue("ListLabelString") or "") == before_first
    assert str(paras[2].getPropertyValue("ListLabelString") or "") == before_after
    undo_mgr.undo()
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["First", "Plain", "After"]
    assert str(paras[1].getPropertyValue("ListLabelString") or "") == ""

    numbered = ApplyDocumentContent().execute(
        tctx, target="search", old_content="<h2>First</h2>", content="<h2>First edited</h2>"
    )
    assert numbered["status"] == "ok", numbered
    paras = body_paragraphs(text)
    assert paras[0].getString() == "First edited"
    assert str(paras[0].getPropertyValue("ListLabelString") or "") == before_first

    listed = ApplyDocumentContent().execute(
        tctx, target="search", old_content="<h2>Plain</h2>", content="<ol><li>Item</li></ol>"
    )
    assert listed["status"] == "ok", listed
    item = next(p for p in body_paragraphs(text) if p.getString() == "Item")
    assert numbering_style_name(item.getPropertyValue("NumberingStyleName")), item.getPropertyValue("NumberingStyleName")
    assert str(item.getPropertyValue("ListLabelString") or "")

    styles_fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    if not styles_fam.hasByName("Clause L2"):
        clause = doc.createInstance("com.sun.star.style.ParagraphStyle")
        styles_fam.insertByName("Clause L2", clause)
    styles_fam.getByName("Clause L2").setPropertyValue("NumberingStyleName", "Numbering 123")
    text.setString("First\rPlain\rAfter")
    paras = body_paragraphs(text)
    for para in paras:
        para.setPropertyValue("ParaStyleName", "Clause L2")
    paras[1].setPropertyValue("NumberingStyleName", "")
    clause_after = str(paras[2].getPropertyValue("ListLabelString") or "")
    assert clause_after
    clause_res = ApplyDocumentContent().execute(
        tctx, target="search", old_content="<p>Plain</p>", content="<p>Plain edited</p>"
    )
    assert clause_res["status"] == "ok", clause_res
    paras = body_paragraphs(text)
    assert paras[1].getString() == "Plain edited"
    assert paras[1].getPropertyValue("ParaStyleName") == "Clause L2"
    assert str(paras[1].getPropertyValue("ListLabelString") or "") == ""
    assert str(paras[2].getPropertyValue("ListLabelString") or "") == clause_after

    text.setString("First\rPlain\rAfter")
    paras = body_paragraphs(text)
    for para in paras:
        para.setPropertyValue("ParaStyleName", "Heading 2")
    paras[1].setPropertyValue("NumberingStyleName", "")
    two_after = str(paras[2].getPropertyValue("ListLabelString") or "")
    two_res = ApplyDocumentContent().execute(
        tctx,
        target="search",
        old_content="<h2>First</h2><h2>Plain</h2>",
        content="<h2>First x</h2><h2>Plain x</h2>",
    )
    assert two_res["status"] == "ok", two_res
    paras = body_paragraphs(text)
    assert [p.getString() for p in paras] == ["First x", "Plain x", "After"]
    assert str(paras[1].getPropertyValue("ListLabelString") or "") == ""
    assert str(paras[2].getPropertyValue("ListLabelString") or "") == two_after

    page_ctx = writer_services_tool_context(doc, ctx)
    page_style = text.createTextCursor().getPropertyValue("PageStyleName")
    page = doc.getStyleFamilies().getByName("PageStyles").getByName(page_style)
    page.setPropertyValue("HeaderIsOn", True)
    header = page.getPropertyValue("HeaderText")
    header.setString("Plain\rNext")
    header_paras = body_paragraphs(header)
    for para in header_paras:
        para.setPropertyValue("ParaStyleName", "Heading 2")
    header_paras[0].setPropertyValue("NumberingStyleName", "")
    header_next = str(header_paras[1].getPropertyValue("ListLabelString") or "")
    assert header_next
    header_res = PageSetHeaderFooterText().execute(
        page_ctx,
        style=page_style,
        region="header",
        content="<h2>Plain x</h2><h2>Next x</h2>",
    )
    assert header_res["status"] == "ok", header_res
    header = doc.getStyleFamilies().getByName("PageStyles").getByName(page_style).getPropertyValue("HeaderText")
    header_paras = body_paragraphs(header)
    assert header_paras[0].getString() == "Plain x"
    assert header_paras[1].getString() == "Next x"
    assert str(header_paras[0].getPropertyValue("ListLabelString") or "") == ""
    assert str(header_paras[1].getPropertyValue("ListLabelString") or "") == header_next

    text.setString("First\rPlain\r")
    paras = body_paragraphs(text)
    for para in paras:
        para.setPropertyValue("ParaStyleName", "Heading 2")
    paras[2].setPropertyValue("NumberingStyleName", "")
    end_res = ApplyDocumentContent().execute(tctx, target="end", content="<h2>New sec</h2>")
    assert end_res["status"] == "ok", end_res
    new_sec = next(p for p in body_paragraphs(text) if p.getString() == "New sec")
    assert str(new_sec.getPropertyValue("ListLabelString") or "")

    text.setString("")
    table = insert_named_table(doc, "HeadCell", 1, 1, {"A1": ""})
    cell = table.getCellByName("A1")
    cell_text = cell.getText()
    cell_text.setString("In a cell\rNext cell")
    cell_paras = body_paragraphs(cell_text)
    for para in cell_paras:
        para.setPropertyValue("ParaStyleName", "Heading 2")
    cell_paras[0].setPropertyValue("NumberingStyleName", "")
    next_label = str(cell_paras[1].getPropertyValue("ListLabelString") or "")
    assert next_label
    cell_res = ApplyDocumentContent().execute(
        tctx, target="search", old_content="<h2>In a cell</h2>", content="<h2>In my cell</h2>"
    )
    assert cell_res["status"] == "ok", cell_res
    cell_paras = body_paragraphs(cell.getText())
    assert cell_paras[0].getString() == "In my cell"
    assert str(cell_paras[0].getPropertyValue("ListLabelString") or "") == ""
    assert str(cell_paras[1].getPropertyValue("ListLabelString") or "") == next_label
    undo_mgr.undo()
    cell_paras = body_paragraphs(table.getCellByName("A1").getText())
    assert cell_paras[0].getString() == "In a cell"
    assert str(cell_paras[0].getPropertyValue("ListLabelString") or "") == ""
