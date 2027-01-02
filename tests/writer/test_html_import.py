
from contextlib import contextmanager
import itertools
from typing import Any, Callable, Sequence
from unittest.mock import MagicMock, patch
import uuid

import pytest
import uno

from plugin.writer import field_restore, html_import, html_import_styles, html_insert, html_replace, html_ruby
from plugin.writer.html_import import (
    _wrap_html_fragment,
    content_has_markup,
    ensure_html_linebreaks,
    insert_html_fragment_at_cursor,
)
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum, without_edit_review


def test_ensure_html_linebreaks_does_not_unescape_again():
    """ensure_html_linebreaks leaves normalized character references escaped.

    Entry points normalize complete references while keeping ``< > & " '``
    escaped, so ``&lt;p&gt;`` must stay an entity, not a ``<p>`` element.
    """
    from plugin.writer.html_import_styles import normalize_character_references

    norm = normalize_character_references("&lt;p&gt;hello&lt;/p&gt;")
    assert norm == "&lt;p&gt;hello&lt;/p&gt;"
    out = ensure_html_linebreaks(norm)
    assert "<p>hello</p>" not in out
    assert "&lt;p&gt;hello&lt;/p&gt;" in out

    inside = normalize_character_references("<p>see &lt;b&gt;x&lt;/b&gt;</p>")
    wrapped = ensure_html_linebreaks(inside)
    assert "<b>" not in wrapped
    assert "&lt;b&gt;x&lt;/b&gt;" in wrapped
    assert "<p>see" in wrapped


def test_ensure_html_linebreaks_escapes_prose_angle_brackets():
    out = ensure_html_linebreaks("<p>List<String> and 2 < 3</p>")
    assert "List&lt;String&gt;" in out
    assert "2 &lt; 3" in out
    assert "<p>" in out and "</p>" in out


def test_insert_content_entry_points_normalize_complete_entities():
    from plugin.writer import html_import

    raw = "<p>&sect 2o &amp;lt;b&amp;gt;x&amp;lt;/b&amp;gt;</p>"
    expected = "<p>&sect 2o &amp;lt;b&amp;gt;x&amp;lt;/b&amp;gt;</p>"

    model = MagicMock()
    model.getPropertyValue.return_value = False

    with patch.object(html_import, "insert_mixed_or_plain_html") as mock_mixed:
        html_replace.replace_full_document(model, MagicMock(), raw)
        assert mock_mixed.call_args.args[3] == expected

    cursor = MagicMock()
    model.getText.return_value.createTextCursor.return_value = cursor
    with patch.object(html_import, "insert_mixed_or_plain_html") as mock_mixed:
        html_insert.insert_content_at_position(model, MagicMock(), raw, "beginning")
        assert mock_mixed.call_args.args[3] == expected

    text_range = MagicMock()
    text_range.getText.return_value = MagicMock()
    with patch.object(html_import, "insert_mixed_or_plain_html") as mock_mixed, \
         patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"):
        html_replace.replace_single_range_with_content(model, text_range, raw, MagicMock())
        assert mock_mixed.call_args.args[3] == expected


def test_place_ruby_clears_token_and_skips_when_base_mismatches():
    import re
    from plugin.writer import field_restore, html_import, html_ruby

    hit_cur = MagicMock()
    hit_cur.goRight.return_value = True
    hit_cur.getString.return_value = "OTHER"
    m = re.match(r"\[\[WA-RUBY:([a-zA-Z0-9]+):(\d+)\]\]", "[[WA-RUBY:abc123:0]]")
    assert m is not None
    with patch.object(field_restore, "find_tokens", return_value=[(hit_cur, m)]):
        html_import._place_ruby(
            MagicMock(), [html_ruby.ImportRubySpan("漢字", "かんじ", 0)], "abc123", model=None,
        )
    hit_cur.setString.assert_called_once_with("")
    hit_cur.setPropertyValue.assert_not_called()


def test_place_ruby_writes_ruby_position():
    import re
    from plugin.writer import field_restore, html_import, html_ruby

    hit_cur = MagicMock()
    hit_cur.goRight.return_value = True
    hit_cur.getString.return_value = "東京"
    m = re.match(r"\[\[WA-RUBY:([a-zA-Z0-9]+):(\d+)\]\]", "[[WA-RUBY:abc123:0]]")
    assert m is not None
    with patch.object(field_restore, "find_tokens", return_value=[(hit_cur, m)]):
        html_import._place_ruby(
            MagicMock(), [html_ruby.ImportRubySpan("東京", "とうきょう", position=1)], "abc123", model=None,
        )
    hit_cur.setPropertyValue.assert_any_call("RubyPosition", 1)


@pytest.mark.parametrize(
    "html_input,expected_reading",
    [
        ("<p><ruby>漢字<rt>かん\tじ</rt></ruby></p>", "かん\tじ"),
        ("<p><ruby>漢字<rt>かん<br/> じ</rt></ruby></p>", "かん じ"),
    ],
)
def test_place_ruby_decodes_import_tokens_in_reading(html_input: str, expected_reading: str) -> None:
    prepped = html_import.prep_import_html(html_input, MagicMock(), blocks=True, math=False)
    hit_cur = MagicMock()
    hit_cur.goRight.return_value = True
    hit_cur.getString.return_value = "漢字"
    m = html_ruby.RUBY_TOKEN_RE.match(f"{html_ruby.ruby_token_prefix(prepped.nonce)}0]]")
    assert m is not None
    with patch.object(field_restore, "find_tokens", return_value=[(hit_cur, m)]):
        html_import._place_ruby(MagicMock(), prepped.ruby_spans, prepped.nonce, model=None)
    hit_cur.setPropertyValue.assert_any_call("RubyText", expected_reading)


def test_html_import_avoids_document_helpers_ops_review_authors():
    """LibrePy RPS insert loads html_import.py; chat export/replace stay local imports."""
    import plugin.writer.html_import as fmt
    from tests.harness.import_guards import assert_no_toplevel_import

    assert_no_toplevel_import(fmt, {"plugin.doc.document_helpers", "ops", "review_authors"})


@pytest.mark.parametrize(
    "html_input,expected",
    [
        ("<b>foo</b>", "foo"),
        ("<p>Hello</p><p>World</p>", "Hello\nWorld"),
        ("<ruby>漢字<rt>かんじ</rt></ruby>", "漢字"),
        ("  plain text search  ", "plain text search"),
        (
            '<h1 data-lo-style="Heading1"><a id="a_3__Chapter_Two"><span>3.</span></a>Chapter Two</h1>',
            "Chapter Two",
        ),
        (
            '<ol><li><div data-lo-style="Standard" data-lo-list="Numbering 123">'
            '<span class="Numbering_20_Symbols" style="display:block;float:left;min-width:0.7cm;">2.</span>\n'
            "<!--Next 'div' is emulating the top height of a draw:frame.-->\n\n"
            "<!--Next 'div' is a draw:frame. -->\n"
            '<div style="width:1.1811in; padding:0;  float:left; position:relative; left:0cm; " class="graphic-fr1" id="Frame1">\n'
            "<!--Next 'div' was a 'draw:text-box'.-->\n"
            '<div style="min-height:0in;">\n'
            '<p data-lo-style="Framecontents">Frame body</p>\n'
            '</div></div><div style="clear:both; line-height:0; width:0; height:0; margin:0; padding:0;">\xa0</div>'
            'Two with frame<span class="odfLiEnd"/>\xa0</div></li></ol>',
            "Two with frame",
        ),
        (
            "<!--Next 'div' was a 'text:p'.-->\n"
            '<div data-lo-style="Standard">HOST\n'
            "<!--Next 'span' is a draw:frame. -->\n"
            '<span style="width:1.1811in; padding:0; " class="graphic-fr1" id="InlineBox">\n'
            "<!--Next 'div' was a 'draw:text-box'.-->\n"
            '<div style="min-height:0in;display:inline;">\n'
            '<p data-lo-style="Framecontents">Inline frame</p>\n'
            "</div></span> frames\n"
            "<!--Next 'div' is a draw:frame. -->\n"
            '<div style="width:1.1811in; padding:0;  float:left; position:relative; left:0cm; top:0cm; " class="graphic-fr2" id="CharBox">\n'
            "<!--Next 'div' was a 'draw:text-box'.-->\n"
            '<div style="min-height:0in;">\n'
            '<p data-lo-style="Framecontents">Char frame</p>\n'
            '</div></div><div style="clear:both; line-height:0; width:0; height:0; margin:0; padding:0;">\xa0</div>'
            " paragraph here.</div>",
            "HOST frames paragraph here.",
        ),
    ],
)
def test_html_to_plain_text_values(html_input: str, expected: str):
    from plugin.writer.html_import import html_to_plain_text

    assert html_to_plain_text(html_input) == expected


def test_content_has_markup_cases():
    # Unclosed elements and attribute variants are markup
    assert content_has_markup("<h4>Title</h4>") is True
    assert content_has_markup("<h4>Title") is True
    assert content_has_markup('<a href="x">t</a>') is True
    assert content_has_markup('<a href="x">t') is True
    assert content_has_markup("<b class=x>t</b>") is True
    assert content_has_markup("<b class=x>t") is True

    # Unknown angle-bracket prose is not markup
    assert content_has_markup("<spanish>hi</spanish>") is False
    assert content_has_markup("a < b") is False
    assert content_has_markup("List<String>") is False

    # TeX, MathML, HTML, and ruby are markup
    assert content_has_markup(r"formula \(x\)") is True
    assert content_has_markup(r"formula \[x\]") is True
    assert content_has_markup("cost $$10") is True
    assert content_has_markup("<math>...</math>") is True
    assert content_has_markup("<b>bold</b>") is True
    assert content_has_markup("<ruby>漢字<rt>かんじ</rt></ruby>") is True
    assert content_has_markup("<p>前<ruby>漢字<rt>かんじ</rt></ruby>後</p>") is True
    assert content_has_markup("The identity $x^2$ holds.") is False

    # Markdown and plain prose are not markup
    assert content_has_markup("**bold**") is False
    assert content_has_markup("# Heading") is False
    assert content_has_markup("| col1 | col2 |") is False
    assert content_has_markup("Issue # 5") is False
    assert content_has_markup("a | b") is False
    assert content_has_markup("2**3") is False
    assert content_has_markup("__init__") is False
    assert content_has_markup("```code```") is False
    assert content_has_markup("- [ ] todo") is False
    assert content_has_markup("Jane Doe") is False
    assert content_has_markup("Hello world, this is plain text.") is False
    assert content_has_markup("") is False
    assert content_has_markup(None) is False

    from plugin.writer.html_import import content_needs_html_import
    assert content_needs_html_import("The identity $x^2$ holds.") is True
    assert content_needs_html_import("costs $5 and $7") is False
    assert content_needs_html_import("R$ 5,00 e R$ 9,00") is False
    assert content_needs_html_import("Select $A:$B in Calc") is False


def test_styled_insert_propagates_style_pass_failure():
    from plugin.writer import html_import, html_import_styles

    cursor = MagicMock()
    cursor.getText.return_value.getString.return_value = ""
    cursor.getText.return_value.createTextCursor.return_value.getString.return_value = ""
    with patch.object(html_import_styles, "apply_block_lo_styles", side_effect=RuntimeError("style")), \
         patch.object(html_import, "insert_html_fragment_at_cursor"):
        with pytest.raises(RuntimeError, match="style"):
            html_import.insert_mixed_or_plain_html(
                MagicMock(), MagicMock(), cursor,
                '<p data-lo-style="Heading1">x</p>',
                apply_styles=True,
            )


def test_uno_read_probes_raise_on_disposal_and_default_otherwise():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.framework.uno_context import supports_service
    from plugin.writer.html_insert import _cursor_paragraph_has_content
    from plugin.writer.html_import_styles import resolve_paragraph_style_token

    class RuntimeException(Exception):
        pass

    closed = MagicMock()
    closed.supportsService.side_effect = DisposedException("closed")
    with pytest.raises(DocumentDisposedError):
        supports_service(closed, "com.sun.star.drawing.Shape")

    odd = MagicMock()
    odd.supportsService.side_effect = RuntimeException("uno")
    assert supports_service(odd, "com.sun.star.drawing.Shape") is False

    # Fail safe: an unreadable paragraph still counts as non-empty.
    cursor = MagicMock()
    cursor.getText.side_effect = RuntimeException("uno")
    assert _cursor_paragraph_has_content(cursor) is True

    fam = MagicMock()
    names = ("Heading 1", "Heading 1", "Text Body")
    fam.getElementNames.return_value = names
    fam.hasByName.return_value = True
    assert resolve_paragraph_style_token(fam, "Heading1", element_names=names)[0] == "Heading 1"


@pytest.mark.parametrize(
    ("html", "expected_count", "expected_headings"),
    [
        # Unclosed tag closes when the next paragraph begins.
        ("<h1>Title<p>Next", 2, [{"level": 1, "text": "Title"}]),
        # data-lo-style to non-heading style overrides the heading tag.
        ('<h1 data-lo-style="Quotations">Title</h1>', 1, []),
        # Heading11 is beyond LibreOffice heading level 1-10 range.
        ('<p data-lo-style="Heading11">Title</p>', 1, []),
        # Shared first child slot: outer style token overrides inner tag level.
        ('<blockquote data-lo-style="Heading2"><h1>Title</h1></blockquote>', 1, [{"level": 2, "text": "Title"}]),
        ('<li data-lo-style="Heading3"><h1>Title</h1></li>', 1, [{"level": 3, "text": "Title"}]),
        ('<blockquote data-lo-style="Quotations"><h1>Title</h1></blockquote>', 1, []),
        # Entity references decoded and nested markup text combined.
        ("<h1>Tom &amp; <b>Jerry</b></h1>", 1, [{"level": 1, "text": "Tom & Jerry"}]),
        # Heading text longer than 120 chars is truncated with an ellipsis.
        ("<h1>" + "A" * 130 + "</h1>", 1, [{"level": 1, "text": "A" * 120 + "…"}]),
        # Styled div counts as a paragraph slot.
        ('<div data-lo-style="Heading1">Hello</div>', 1, [{"level": 1, "text": "Hello"}]),
        # <br> inside paragraph separates text with whitespace.
        ('<p data-lo-style="Heading1">Hello<br>World</p>', 1, [{"level": 1, "text": "Hello World"}]),
        # Plain text without HTML tags: blank lines delimit paragraphs.
        ("Hello\n\nWorld", 2, []),
        ("Hello\nWorld", 1, []),
        # Ruby markup without math is stripped to base text.
        ("<ruby>漢字<rt>かんじ</rt></ruby>", 1, []),
        # Normalized HTML tags in prose stay text, not a heading block.
        ("<p>Intro</p>&lt;h2&gt;Sub&lt;/h2&gt;", 1, []),
        # Escapes inside TeX math keep their backslash while prose escapes expand.
        (r"<h1>Angle \(\theta + \nu\) x</h1>", 1, [{"level": 1, "text": r"Angle \(\theta + \nu\) x"}]),
        (r"<h1>A $\tau$ z</h1>", 1, [{"level": 1, "text": r"A $\tau$ z"}]),
        (r"<h1>Line\nTwo</h1>", 1, [{"level": 1, "text": "Line Two"}]),
        # Each line of a <pre> makes its own paragraph slot.
        ("<pre>l1\nl2</pre><p>c</p>", 3, []),
        ("<pre><code>l1\nl2\n</code></pre><p>c</p>", 3, []),
        (r"<pre>l1\nl2</pre><p>c</p>", 3, []),
    ],
)
def test_summarize_written_blocks_fixtures(html: str, expected_count: int, expected_headings: list[dict[str, Any]]) -> None:
    from plugin.writer.html_import_styles import summarize_written_blocks

    summary = summarize_written_blocks(html)
    assert summary["paragraph_count"] == expected_count
    assert summary["headings"] == expected_headings


def test_summarize_written_blocks_drops_specified_heading_styles():
    from plugin.writer.html_import_styles import summarize_written_blocks

    html = '<p data-lo-style="Heading1">One</p><p data-lo-style="Heading2">Two</p>'
    summary = summarize_written_blocks(html, drop_heading_styles={"Heading1"})
    assert summary["paragraph_count"] == 2
    assert summary["headings"] == [{"level": 2, "text": "Two"}]


def test_summarize_written_blocks_matches_extractor_slot_counts():
    """Verify summarize_written_blocks paragraph counts match _BlockLoStyleExtractor.records."""
    from plugin.writer.html_import_styles import _BlockLoStyleExtractor, summarize_written_blocks

    fixtures = [
        "<blockquote><p>Quote</p></blockquote>",
        "<ul><li>Item 1</li><li>Item 2</li></ul>",
        "<table><tr><td>Cell</td></tr></table><p>After</p>",
        '<p data-lo-style="Heading 10">Ten</p>',
    ]
    for html in fixtures:
        ex = _BlockLoStyleExtractor()
        ex.feed(html)
        ex.close()
        summary = summarize_written_blocks(html)
        assert summary["paragraph_count"] == len(ex.records), f"Mismatch for {html}"


def test_place_formulas_reports_every_attempt():
    import re as _re
    from plugin.writer import field_restore, html_import
    from plugin.writer.math.html_math_segment import MathSegment

    model = MagicMock()
    ctx = MagicMock()
    text_obj = MagicMock()

    formulas = [
        MathSegment(kind="tex", text="x+1", display_block=False),
        MathSegment(kind="tex", text="y=2", display_block=True),
        MathSegment(kind="math", text="<math display='block'><mi>z</mi></math>", display_block=True),
        MathSegment(kind="tex", text="w", display_block=False),
    ]
    cursors = [MagicMock(), MagicMock(), MagicMock()]
    for cur in cursors:
        cur.isEndOfParagraph.return_value = True
        cur.isStartOfParagraph.return_value = True
    token_re = _re.compile(r"\[\[WA-MATH:([a-zA-Z0-9]+):(\d+)\]\]")
    hits = [
        (cursors[0], token_re.match("[[WA-MATH:abc12345:0]]")),
        (cursors[1], token_re.match("[[WA-MATH:abc12345:1]]")),
        (cursors[2], token_re.match("[[WA-MATH:abc12345:2]]")),
    ]

    def fake_tex(ctx, text, *, display_block=False):
        if text == "x+1":
            return MagicMock(ok=True, starmath="x + 1", error_message=None)
        return MagicMock(ok=False, starmath=None, error_message="tex syntax error")

    def fake_mathml(ctx, text):
        return MagicMock(ok=True, starmath="z", error_message=None)

    with patch.object(field_restore, "find_tokens", return_value=hits), \
         patch.object(html_import, "convert_latex_to_starmath", side_effect=fake_tex), \
         patch.object(html_import, "convert_mathml_to_starmath", side_effect=fake_mathml), \
         patch.object(html_import, "insert_writer_math_formula") as mock_formula:
        attempts = html_import.place_formulas(model, ctx, text_obj, formulas, "abc12345")

    assert attempts == [
        {"kind": "tex", "display_block": False, "snippet": "x+1", "ok": True},
        {"kind": "tex", "display_block": True, "snippet": "y=2", "ok": False, "error": "tex syntax error"},
        {"kind": "mathml", "display_block": True, "snippet": "<math display='block'><mi>z</mi></math>", "ok": True},
        {"kind": "tex", "display_block": False, "snippet": "w", "ok": False, "error": "formula position lost in the HTML import"},
    ]
    assert mock_formula.call_count == 2
    cursors[1].getText.return_value.insertString.assert_called_once_with(
        cursors[1], "[Math import failed] y=2", False
    )


def test_mixed_inserters_report_math_and_preserve_returns():
    from plugin.writer import html_import

    model = MagicMock()
    model.getPropertyValue.return_value = False
    cursor = MagicMock()
    cursor.getText.return_value.getString.return_value = ""
    model.getText.return_value.getString.return_value = ""
    model.getText.return_value.createTextCursor.return_value = cursor
    text_range = MagicMock()
    text_range.getText.return_value = model.getText.return_value
    model.getText.return_value.createTextCursorByRange.return_value.getText.return_value = model.getText.return_value
    ctx = MagicMock()

    fake_attempt = [{"kind": "tex", "display_block": False, "snippet": "a", "ok": True}]

    def fake_place(mod, c, text_obj, formulas, nonce):
        return list(fake_attempt)

    # 1. replace_full_document returns WriteReport with math
    with patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch.object(html_import, "place_formulas", side_effect=fake_place):
        ret_full = html_replace.replace_full_document(model, ctx, r"<p>\(a\)</p>")
    assert ret_full.unapplied_para == []
    assert ret_full.math == fake_attempt

    # 2. insert_content_at_position(..., "end") returns WriteReport with math
    with patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch.object(html_import, "place_formulas", side_effect=fake_place):
        ret_end = html_insert.insert_content_at_position(model, ctx, r"<p>\(a\)</p>", "end")
    assert ret_end.unapplied_para == []
    assert ret_end.math == fake_attempt

    # 3. replace_single_range_with_content returns WriteReport with math
    with patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch.object(html_import, "place_formulas", side_effect=fake_place), \
         patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"):
        ret_range = html_replace.replace_single_range_with_content(
            model, text_range, r"<p>\(a\)</p>", ctx
        )
    assert ret_range.unapplied_para == []
    assert ret_range.math == fake_attempt


class TestWriterMathPreservation:
    def test_mixed_math_preservation(self):
        """Verify that \\nabla in TeX is preserved while \\n in HTML prose is expanded."""
        from plugin.writer import field_restore, html_import

        ctx = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        cursor.getText.return_value.getString.return_value = ""

        # r"\nabla" has 1 backslash, r"\n" has 1 backslash.
        test_content = r"<p>Equation: \[\nabla \cdot \mathbf{E}\]</p> and a newline: \nHello."

        def fake_find_tokens(text_obj, prefix, token_re, **_kwargs):
            if not prefix.startswith("[[WA-MATH:"):
                return []
            tok_cursor = MagicMock()
            tok_cursor.isEndOfParagraph.return_value = True
            tok_cursor.isStartOfParagraph.return_value = True
            return [(tok_cursor, token_re.match(prefix + "0]]"))]

        with patch.object(html_import, "insert_html_fragment_at_cursor") as mock_insert_html, \
             patch.object(field_restore, "find_tokens", side_effect=fake_find_tokens), \
             patch.object(html_import, "convert_latex_to_starmath") as mock_convert_tex, \
             patch.object(html_import, "insert_writer_math_formula"):
            mock_convert_tex.return_value = MagicMock(ok=True, starmath="mocked")

            html_import.insert_mixed_or_plain_html(model, ctx, cursor, test_content)

            imported_html = mock_insert_html.call_args[0][1]
            assert "\nHello." in imported_html
            assert "\\nHello." not in imported_html

            tex_chunk = mock_convert_tex.call_args[0][1]
            assert tex_chunk == r"\nabla \cdot \mathbf{E}"

    def test_brl_currency_never_becomes_a_formula(self):
        """End-to-end insert path: ``R$ 1.234,56`` pairs must not build a Math object.

        Regression for the Writer corruption where the text between two ``R$``
        amounts was swallowed into a formula (italic serif, spaces eaten).
        """
        from plugin.writer.html_import import insert_mixed_or_plain_html

        ctx = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        cursor.getText.return_value.getString.return_value = ""
        cursor.getText.return_value.createTextCursor.return_value.getString.return_value = ""

        content = (
            "<p>Requer a condena\u00e7\u00e3o em R$ 12.798,82, como montante "
            "indenizat\u00f3rio por ventura arbitrado, evitando-se, assim, o "
            "enriquecimento sem causa, al\u00e9m de R$ 500,00 de custas.</p>"
        )

        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor") as mock_insert_html:
            with patch("plugin.writer.html_import.convert_latex_to_starmath") as mock_convert_tex:
                with patch("plugin.writer.html_import.insert_writer_math_formula") as mock_formula:
                    insert_mixed_or_plain_html(model, ctx, cursor, content)

        mock_convert_tex.assert_not_called()
        mock_formula.assert_not_called()
        inserted = "".join(c[0][1] for c in mock_insert_html.call_args_list)
        assert "R$ 12.798,82" in inserted
        assert "R$ 500,00" in inserted
        assert "evitando-se, assim" in inserted

    def test_plain_html_expansion(self):
        """Verify that expansion still happens when no math is present."""
        from plugin.writer.html_import import insert_mixed_or_plain_html

        ctx = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        cursor.getText.return_value.getString.return_value = ""
        cursor.getText.return_value.createTextCursor.return_value.getString.return_value = ""

        test_content = "Line 1\\nLine 2"

        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor") as mock_insert_html:
            insert_mixed_or_plain_html(model, ctx, cursor, test_content)

            inserted_html = mock_insert_html.call_args[0][1]
            assert "Line 1" in inserted_html
            assert "Line 2" in inserted_html
            assert "Line 1\\n" not in inserted_html

    def test_apply_document_content_plain_text_expansion(self):
        """Verify that ApplyDocumentContent expands \\n for plain text."""
        from plugin.writer.apply_document_content import ApplyDocumentContent
        from plugin.writer.write_report import WriteReport

        tool = ApplyDocumentContent()
        ctx = MagicMock()
        ctx.doc = MagicMock()
        # The lock rule is True. Keep isLocked.return_value = False.
        ctx.doc.getUndoManager.return_value.isLocked.return_value = False
        ctx.ctx = MagicMock()
        ctx.services = MagicMock()

        # Plain text content (no markup)
        content = "Line 1\\nLine 2"

        with (
            patch("plugin.writer.html_replace.replace_full_document") as mock_replace,
            # doc.agent_edit_review_mode is read from live config by both modules; pin off for isolated runs without init_config.
            patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"),
            patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"),
        ):
            mock_replace.return_value = WriteReport()
            tool.execute(ctx, content=content, target="full_document")

            passed_content = mock_replace.call_args[0][2]
            assert passed_content == "Line 1\nLine 2"


def test_conversion():
    # 1. Plain text with single newlines
    inp = "Line 1\nLine 2"
    expected_body = "<p>Line 1<br>\nLine 2</p>"
    result = ensure_html_linebreaks(inp)
    assert expected_body in result
    assert "<!DOCTYPE html>" in result

    # 2. Plain text with double newlines
    inp = "Para 1\n\nPara 2"
    expected_body = "<p>Para 1</p>\n<p>Para 2</p>"
    result = ensure_html_linebreaks(inp)
    assert expected_body in result

    # 3. Text with basic HTML tags (should be untouched, but wrapped)
    inp = "<h1>Title</h1>\n<p>Body</p>"
    result = ensure_html_linebreaks(inp)
    assert inp in result

    # 4. Mix of single and double newlines
    inp = "Title\nSubtitle\n\nMain content\nMore content"
    expected_body = "<p>Title<br>\nSubtitle</p>\n<p>Main content<br>\nMore content</p>"
    result = ensure_html_linebreaks(inp)
    assert expected_body in result


def test_full_document_not_double_wrapped():
    # Docling + css-inline: single wrapper, body markup preserved (not nested <!DOCTYPE>).
    inp = (
        '<!DOCTYPE html><html style="font-family: Arial"><head></head>'
        '<body><h2 style="font-weight: bold">Title</h2><p>Body</p></body></html>'
    )
    result = ensure_html_linebreaks(inp)
    assert result.lower().count("<html>") == 1, result
    assert result.lower().count("<body>") == 1, result
    assert '<h2 style="font-weight: bold">Title</h2>' in result, result
    assert "<p>Body</p>" in result, result


def test_block_only_html_not_wrapped_in_p_or_br():
    for tag_sample in (
        "<table><tr><td>A</td></tr></table>",
        "<h4>T</h4>",
        "<dl><dt>A</dt><dd>B</dd></dl>",
        "<figure><figcaption>C</figcaption></figure>",
        "<address>A</address>",
        "<details><summary>S</summary>D</details>",
    ):
        res = ensure_html_linebreaks(tag_sample)
        assert "<!DOCTYPE html>" in res
        assert "<p>" not in res
        assert "<br>" not in res
        assert tag_sample in res


def test_ensure_html_linebreaks_closes_trailing_loose_content():
    assert "<p></p>" not in ensure_html_linebreaks("<p>a</p>tail")

    for open_tail in (
        "<p>a</p>tail",
        "<p>a</p>tail</div>",
        "<p>a</p><br>",
        "<dl><dd>tail</dd>",
        "<p>a</p><section>tail</section>",
    ):
        res = ensure_html_linebreaks(open_tail, close_open_tail=True)
        assert f"{open_tail}<p></p>" in res, res


def test_run_writer_mutation_with_optional_review_import_error():
    """LibrePy omits edit_review; helper must apply the mutation directly."""
    from unittest.mock import MagicMock

    from plugin.writer.html_import import run_writer_mutation_with_optional_review

    apply_fn = MagicMock(return_value="outcome")

    with (
        without_edit_review(),
        patch("plugin.writer.html_import.record_changes.is_recording_changes", side_effect=[False, True]),
    ):
        assert run_writer_mutation_with_optional_review(MagicMock(), MagicMock(), apply_fn) == ("outcome", False)
        assert run_writer_mutation_with_optional_review(MagicMock(), MagicMock(), apply_fn) == ("outcome", True)
    assert apply_fn.call_count == 2


def test_run_writer_mutation_with_optional_review_import_error_rolls_back():
    """LibrePy fallback wraps the write in UndoStepOrRollback so mid-write errors undo."""
    from unittest.mock import MagicMock

    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.html_import import run_writer_mutation_with_optional_review

    titles: list[str] = []
    um = MagicMock()
    um.isLocked.return_value = False
    um.isUndoPossible.side_effect = lambda: bool(titles)
    um.getAllUndoActionTitles.side_effect = lambda: tuple(titles)
    um.enterUndoContext.side_effect = lambda title: titles.insert(0, title)
    um.undo.side_effect = lambda: titles.pop(0)

    doc = MagicMock()
    doc.getUndoManager.return_value = um

    def failing_apply():
        raise ToolExecutionError("mid-write failure", code="WRITE_FAILED")

    with without_edit_review():
        with pytest.raises(ToolExecutionError) as exc_info:
            run_writer_mutation_with_optional_review(doc, MagicMock(), failing_apply)

    assert exc_info.value.code == "WRITE_FAILED"
    assert um.enterUndoContext.call_count == 1
    assert um.leaveUndoContext.call_count == 1
    assert um.undo.call_count == 1
    assert um.clearRedo.call_count == 1

    locked_um = MagicMock()
    locked_um.isLocked.return_value = True
    locked_doc = MagicMock()
    locked_doc.getUndoManager.return_value = locked_um
    never_called = MagicMock()

    with without_edit_review():
        with pytest.raises(ToolExecutionError) as locked_exc:
            run_writer_mutation_with_optional_review(locked_doc, MagicMock(), never_called)

    assert locked_exc.value.code == "UNDO_UNAVAILABLE"
    never_called.assert_not_called()


@contextmanager
def _capture_temp_buffer(content_holder):
    @contextmanager
    def fake_with_temp_buffer(content=None, ext=None):
        content_holder["content"] = content
        yield ("/tmp/fake.html", "file:///tmp/fake.html")

    with patch("plugin.writer.html_import.with_temp_buffer", side_effect=fake_with_temp_buffer):
        yield


def test_wrap_html_fragment_skips_full_document():
    full = "<html><head></head><body><p>Hi</p></body></html>"
    assert _wrap_html_fragment(full, extra_css="ignored") == full


def test_wraps_bare_fragment():
    cursor = MagicMock()
    holder = {}
    with _capture_temp_buffer(holder):
        insert_html_fragment_at_cursor(cursor, "<p>Hi</p>")
    assert "<!DOCTYPE html>" in holder["content"]
    assert "<p>Hi</p>" in holder["content"]
    cursor.insertDocumentFromURL.assert_called_once()


def test_extra_css_in_head():
    cursor = MagicMock()
    holder = {}
    css = "ul, ol { margin-left: 0.2cm; padding-left: 0.3cm; }"
    with _capture_temp_buffer(holder):
        insert_html_fragment_at_cursor(cursor, "<ul><li>x</li></ul>", extra_css=css)
    assert css in holder["content"]
    assert "<style>" in holder["content"]


def test_prewrapped_skips_rewrap():
    cursor = MagicMock()
    holder = {}
    prewrapped = "<html><body><b>Bold</b></body></html>"
    with _capture_temp_buffer(holder):
        insert_html_fragment_at_cursor(cursor, prewrapped, wrap=False)
    assert holder["content"] == prewrapped


def test_advances_cursor_when_advance_true():
    """The cursor continues right after the imported content, in its own text. Jumping to the
    BODY end sent later segments of a mid-document edit to the end (#46/#47) and raised
    RuntimeException for a cursor in a frame or cell (#52)."""
    cursor = MagicMock()
    parked = cursor.getText.return_value.createTextCursorByRange.return_value

    with _capture_temp_buffer({}):
        insert_html_fragment_at_cursor(cursor, "<p>Hi</p>", advance=True)

    cursor.getText.return_value.createTextCursorByRange.assert_called_once_with(cursor.getEnd())
    cursor.gotoRange.assert_called_once_with(parked.getStart(), False)


@pytest.mark.parametrize("brk", ["\n", "\r\n"])
def test_paragraph_break_helpers_handle_crlf(brk):
    from plugin.writer.html_import import (
        delete_preceding_break,
        drop_leftover_paragraph,
    )
    from plugin.writer.html_insert import without_trailing_break

    cur = MagicMock()
    cur.goLeft.return_value = True
    cur.getString.return_value = brk
    assert delete_preceding_break(cur) is True
    cur.setString.assert_called_once_with("")

    leftover = MagicMock()
    leftover.isStartOfParagraph.return_value = True
    leftover.getString.side_effect = ["", brk, brk]
    leftover.goLeft.return_value = False
    leftover.goRight.return_value = True
    following = leftover.getText.return_value.createTextCursorByRange.return_value
    following.getPropertyValue.side_effect = lambda name: MagicMock(value="NONE") if name == "BreakType" else ""
    drop_leftover_paragraph(leftover, merge_forward_after_table=True)
    leftover.setString.assert_called_once_with("")

    rng = MagicMock()
    text = MagicMock()
    rng.getText.return_value = text
    start = MagicMock()
    end = MagicMock()
    start.isStartOfParagraph.return_value = True
    end.isStartOfParagraph.return_value = True
    end.goLeft.return_value = True
    end.getString.return_value = brk
    text.createTextCursorByRange.side_effect = [start, end]
    assert without_trailing_break(rng) is start


def test_drop_leftover_paragraph_keeps_break_of_trailing_bare_content():
    from plugin.writer.html_import import drop_leftover_paragraph

    leftover_enum = MagicMock()
    leftover_enum.hasMoreElements.return_value = False

    leftover = MagicMock()
    leftover.isStartOfParagraph.return_value = False
    leftover.getString.side_effect = ["", "l"]
    leftover.goLeft.return_value = True
    leftover.createEnumeration.return_value = leftover_enum

    drop_leftover_paragraph(leftover, merge_forward_after_table=True)
    leftover.setString.assert_not_called()
    leftover.goRight.assert_not_called()


@pytest.mark.parametrize(
    "portion_type, should_drop",
    [
        ("Bookmark", True),
        ("SoftPageBreak", True),
        ("Redline", True),
        ("ReferenceMark", False),
        ("Frame", False),
    ],
)
def test_drop_leftover_paragraph_ignores_markers_but_keeps_real_objects(portion_type, should_drop):
    from plugin.writer.html_import import drop_leftover_paragraph

    portion = MagicMock()
    portion.getPropertyValue.return_value = portion_type
    para = MagicMock()
    para_enum = MagicMock()
    para_enum.hasMoreElements.side_effect = [True, False]
    para_enum.nextElement.return_value = portion
    para.createEnumeration.return_value = para_enum

    leftover_enum = MagicMock()
    leftover_enum.hasMoreElements.side_effect = [True, False]
    leftover_enum.nextElement.return_value = para

    leftover = MagicMock()
    leftover.getString.side_effect = ["", "\n"]
    leftover.createEnumeration.return_value = leftover_enum
    leftover.goLeft.return_value = True

    drop_leftover_paragraph(leftover, merge_forward_after_table=False)
    if should_drop:
        leftover.setString.assert_called_once_with("")
    else:
        leftover.setString.assert_not_called()


@pytest.mark.parametrize(("counts", "expected_added"), [([2, 2], 0), ([2, 3], 1)])
def test_insert_mixed_or_plain_html_reports_tables_added(counts, expected_added):
    from plugin.writer import html_import

    model = MagicMock()
    model.getTextTables.return_value.getCount.side_effect = counts
    cursor = MagicMock()
    with (
        patch.object(html_import, "insert_html_fragment_at_cursor"),
        patch.object(html_import, "drop_empty_paragraph_before_table"),
        patch.object(html_import, "finish_html_import"),
    ):
        rep = html_import.insert_mixed_or_plain_html(
            model, MagicMock(), cursor, "<table><tr><td>x</td></tr></table>", apply_styles=False
        )
    assert rep.tables_added == expected_added


def test_raise_if_no_table_added_and_table_count_disposed():
    from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
    from plugin.writer import html_import

    html_import.raise_if_no_table_added(None)
    html_import.raise_if_no_table_added(1)
    with pytest.raises(ToolExecutionError) as exc_info:
        html_import.raise_if_no_table_added(0)
    assert exc_info.value.code == "TABLE_INSERT_FAILED"

    model = MagicMock()
    model.getTextTables.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        html_import.table_count(model)


def test_insert_mixed_html_and_math_decodes_tex_entities():
    import re as _re
    from plugin.writer import field_restore, html_import
    from plugin.writer.math.html_math_segment import MathSegment
    from plugin.writer.math.math_mml_convert import MathConversionResult

    model = MagicMock()
    cursor = MagicMock()
    token_re = _re.compile(r"\[\[WA-MATH:([a-zA-Z0-9]+):(\d+)\]\]")
    hits = [(cursor, token_re.match("[[WA-MATH:n1:0]]"))]
    with (
        patch.object(field_restore, "find_tokens", return_value=hits),
        patch.object(html_import, "convert_latex_to_starmath", return_value=MathConversionResult(ok=True, starmath="a < b", error_message=None)) as conv,
        patch.object(html_import, "insert_writer_math_formula"),
    ):
        html_import.place_formulas(model, MagicMock(), MagicMock(), [MathSegment("tex", "a &lt; b", False)], "n1")
    assert conv.call_args.args[1] == "a < b"


def test_insert_mixed_html_and_math_failed_tex_fallback_decodes_entities():
    import re as _re
    from plugin.writer import field_restore, html_import
    from plugin.writer.math.html_math_segment import MathSegment
    from plugin.writer.math.math_mml_convert import MathConversionResult

    model = MagicMock()
    cursor = MagicMock()
    token_re = _re.compile(r"\[\[WA-MATH:([a-zA-Z0-9]+):(\d+)\]\]")
    hits = [(cursor, token_re.match("[[WA-MATH:n1:0]]"))]
    with (
        patch.object(field_restore, "find_tokens", return_value=hits),
        patch.object(
            html_import,
            "convert_latex_to_starmath",
            return_value=MathConversionResult(ok=False, starmath="", error_message="bad"),
        ),
    ):
        attempts = html_import.place_formulas(
            model, MagicMock(), MagicMock(), [MathSegment("tex", r"\badcmd{a} &lt; b", False)], "n1"
        )
    cursor.getText.return_value.insertString.assert_called_once_with(
        cursor, r"[Math import failed] \badcmd{a} < b", False
    )
    assert attempts[0]["snippet"] == r"\badcmd{a} < b"


def test_insert_html_fragment_at_cursor_errors():
    from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
    from plugin.writer import html_import

    cursor = MagicMock()
    cursor.insertDocumentFromURL.side_effect = RuntimeError("cannot insert file inside content controls")
    with pytest.raises(ToolExecutionError) as exc_info:
        html_import.insert_html_fragment_at_cursor(cursor, "<b>x</b>")
    assert exc_info.value.code == "MARKUP_IN_CONTROL"

    cursor.insertDocumentFromURL.side_effect = RuntimeError("broken html")
    with pytest.raises(ToolExecutionError) as exc_info:
        html_import.insert_html_fragment_at_cursor(cursor, "<b>x</b>")
    assert exc_info.value.code == "HTML_IMPORT_FAILED"

    class _DisposedError(Exception):
        pass

    _DisposedError.__name__ = "DisposedException"
    cursor.insertDocumentFromURL.side_effect = _DisposedError("gone")
    with pytest.raises(DocumentDisposedError):
        html_import.insert_html_fragment_at_cursor(cursor, "<b>x</b>")


def test_insert_html_fragment_finds_added_picture_without_comparing_every_pair():
    """Each getByIndex call returns a new wrapper, as PyUNO does; only the picture the import added is stored."""
    compared: list[int] = []

    class _Picture:
        def __init__(self, ident: int) -> None:
            self.ident = ident

        def __eq__(self, other: Any) -> bool:
            compared.append(self.ident)
            return self.ident == other.ident

        def __hash__(self) -> int:
            return hash(self.ident)

    idents = list(range(50))
    model = MagicMock()
    graphics = model.getGraphicObjects.return_value
    graphics.getCount.side_effect = lambda: len(idents)
    graphics.getByIndex.side_effect = lambda i: _Picture(idents[i])
    cursor = MagicMock()
    cursor.insertDocumentFromURL.side_effect = lambda *_args: idents.insert(10, 99)

    with (
        patch.object(html_import, "store_imported_pictures", side_effect=lambda _m, added, **_kw: [p.ident for p in added]),
        patch.object(html_import, "in_header_footer", return_value=False),
    ):
        assert insert_html_fragment_at_cursor(cursor, "<p>x</p>", model=model) == [99]
    assert len(compared) <= len(idents)


def test_split_nested_links_handles_inner_links_and_leaves_malformed_or_bookmarks():
    from plugin.writer.html_import import _split_nested_links

    one = '<p><a href="https://outer">before <a href="https://inner"><img src="x"/></a> after</a></p>'
    assert _split_nested_links(one) == (
        '<p><a href="https://outer">before </a><a href="https://inner"><img src="x"/></a><a href="https://outer"> after</a></p>'
    )

    two = '<p><a href="https://o">a <a href="https://i1">1</a> b <a href="https://i2">2</a> c</a></p>'
    assert _split_nested_links(two) == (
        '<p><a href="https://o">a </a><a href="https://i1">1</a><a href="https://o"> b </a>'
        '<a href="https://i2">2</a><a href="https://o"> c</a></p>'
    )

    unclosed = '<p><a href="https://o">before <a href="https://i">in</a> after</p>'
    assert _split_nested_links(unclosed) == unclosed

    bookmark = '<p><a name="bm">before <a href="https://i">in</a> after</a></p>'
    assert _split_nested_links(bookmark) == bookmark

    self_closed = '<p><a name="bm"/><a href="https://o">ok</a></p>'
    assert _split_nested_links(self_closed) == self_closed

    self_closed_inside = '<p><a href="https://o">a <a name="bm"/> b</a></p>'
    assert _split_nested_links(self_closed_inside) == self_closed_inside

    with_id = '<p><a href="https://o" id="x" name="n">before <a href="https://i">in</a> after</a></p>'
    assert _split_nested_links(with_id) == (
        '<p><a href="https://o" id="x" name="n">before </a><a href="https://i">in</a>'
        '<a href="https://o"> after</a></p>'
    )

    unquoted_slash = '<p><a href=https://o/>before <a href="https://i">in</a> after</a></p>'
    assert _split_nested_links(unquoted_slash) == (
        '<p><a href=https://o/>before </a><a href="https://i">in</a><a href=https://o/> after</a></p>'
    )

    non_anchor = '<p><a-b>before <a href="https://i">in</a> after</a-b></p>'
    assert _split_nested_links(non_anchor) == non_anchor

    quoted_id_text = '<p><a href="o" title="see id=5">a <a href="i">b</a> c</a></p>'
    assert _split_nested_links(quoted_id_text) == (
        '<p><a href="o" title="see id=5">a </a><a href="i">b</a><a href="o" title="see id=5"> c</a></p>'
    )


def test_html_to_plain_text_strips_export_list_labels():
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.html_import import html_to_plain_text

    exported = (
        '<ol><li><p class="P1" style="margin-left:0cm;">'
        '<span class="ListLabel_20_1" style="display:block;float:left;min-width:0.635cm;">(a)</span>'
        'First clause<span class="odfLiEnd"/>\xa0</p></li>'
        '<li><p class="P1" style="margin-left:0cm;">'
        '<span class="ListLabel_20_1" style="display:block;float:left;min-width:0.635cm;">(b)</span>'
        'Second clause<span class="odfLiEnd"/>\xa0</p></li></ol>'
    )
    assert html_to_plain_text(exported) == "First clause\nSecond clause"
    assert ApplyDocumentContent._replacement_plain(exported) == "First clause\nSecond clause"


def test_plain_text_if_markup_strips_export_annotation_spans():
    from plugin.writer.html_import import plain_text_if_markup

    exported = (
        '<p data-lo-style="Standard">The Buyer shall'
        '<span title="annotation" class="annotation_style_by_filter">'
        '<br/>[ANNOTATION:<br/><span title="dc:creator">BY \'Ana\'</span>'
        '<br/><span>NOTE: \'Check amount.\'</span>]</span>'
        ' pay the Price.</p>'
    )
    assert plain_text_if_markup(exported) == "The Buyer shall pay the Price."


def test_plain_text_if_markup_annotation_only_keeps_newlines_and_edges():
    from plugin.writer.html_import import plain_text_if_markup

    assert plain_text_if_markup('A\n<span title="annotation">note</span>B') == "A\nB"
    assert plain_text_if_markup('The Buyer shall <span title="annotation">x</span>') == "The Buyer shall "


def test_plain_text_if_markup_ignores_data_title_annotation():
    from plugin.writer.html_import import plain_text_if_markup

    assert plain_text_if_markup('<p>A<span data-title="annotation">B</span>C</p>') == "ABC"
    assert plain_text_if_markup('<p>A<span class="c" title="annotation">B</span>C</p>') == "AC"


def test_capture_and_clear_stamped_style_attrs_clears_only_differing_style_stamps():
    from plugin.writer.html_import import capture_absorb_style_stamp, clear_stamped_style_attrs

    class _State:
        def __init__(self, value: str) -> None:
            self.value = value

    class _Info:
        def __init__(self, names: set[str]) -> None:
            self._names = names

        def hasPropertyByName(self, prop: str) -> bool:
            return prop in self._names

    class _Style:
        def __init__(self, name: str, values: dict[str, Any], direct: set[str], parent: str = "", follow: str = "") -> None:
            self.name = name
            self._values = values
            self._direct = direct
            self._parent = parent
            self._follow = follow or name

        def getPropertySetInfo(self) -> _Info:
            return _Info(set(self._values))

        def getPropertyValue(self, prop: str) -> Any:
            if prop == "FollowStyle":
                return self._follow
            return self._values.get(prop)

        def getPropertyValues(self, props: Sequence[str]) -> tuple[Any, ...]:
            return tuple(self.getPropertyValue(p) for p in props)

        def getPropertyState(self, prop: str) -> _State:
            return _State("DIRECT_VALUE" if prop in self._direct else "DEFAULT_VALUE")

        def getPropertyStates(self, props: Sequence[str]) -> tuple[_State, ...]:
            return tuple(self.getPropertyState(p) for p in props)

        def getParentStyle(self) -> str:
            return self._parent

    class _Fam:
        def __init__(self, styles: dict[str, _Style]) -> None:
            self._styles = styles

        def getElementNames(self) -> tuple[str, ...]:
            return tuple(self._styles.keys())

        def getByName(self, name: str) -> _Style:
            return self._styles[name]

    base_vals: dict[str, Any] = {
        "CharHeight": 12.0,
        "CharHeightAsian": 12.0,
        "CharHeightComplex": 12.0,
        "CharPosture": "NONE",
        "CharPostureAsian": "NONE",
        "CharPostureComplex": "NONE",
        "CharColor": -1,
        "CharWeight": 100.0,
        "CharWeightAsian": 100.0,
        "CharWeightComplex": 100.0,
        "CharFontName": "Serif",
        "CharFontNameAsian": "Serif",
        "CharFontNameComplex": "Serif",
        "ParaAdjust": 0,
        "ParaTabStops": (),
        "ParaWidows": 2,
        "ParaOrphans": 2,
        "ParaKeepTogether": False,
        "ParaSplit": True,
        "ParaIsHyphenation": False,
        "ParaContextMargin": False,
    }
    lead = _Style(
        "Big Lead",
        {
            **base_vals,
            "CharHeight": 20.0,
            "CharPosture": "ITALIC",
            "CharColor": 0x336699,
            "ParaAdjust": 3,
            "ParaTabStops": ((3000, "LEFT"),),
            "ParaWidows": 4,
            "ParaOrphans": 3,
            "ParaKeepTogether": True,
            "ParaSplit": False,
            "ParaIsHyphenation": True,
            "ParaContextMargin": True,
        },
        {
            "CharHeight",
            "CharPosture",
            "CharColor",
            "ParaAdjust",
            "ParaTabStops",
            "ParaWidows",
            "ParaOrphans",
            "ParaKeepTogether",
            "ParaSplit",
            "ParaIsHyphenation",
            "ParaContextMargin",
        },
        parent="Standard",
        follow="Big Lead",
    )
    body = _Style("Text body", base_vals, set(), parent="Standard")
    std = _Style("Standard", base_vals, set())
    fam = _Fam({"Big Lead": lead, "Text body": body, "Standard": std})

    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.getStyleFamilies.return_value.getByName.return_value = fam

    # Cursor has ParaStyleName="Big Lead" and a direct CharColor override (must not be captured).
    cursor = MagicMock()
    cursor.getPropertyValue.return_value = "Big Lead"
    cursor.isEndOfParagraph.return_value = True
    cursor.getPropertySetInfo.return_value = _Info(set(base_vals))
    cursor.getPropertyStates.side_effect = lambda names: tuple(
        _State("DIRECT_VALUE" if n == "CharColor" else "DEFAULT_VALUE") for n in names
    )

    source_style, stamped = capture_absorb_style_stamp(model, cursor)
    assert source_style == "Big Lead"
    assert stamped == {
        "CharHeight": 20.0,
        "CharPosture": "ITALIC",
        "ParaAdjust": 3,
        "ParaTabStops": ((3000, "LEFT"),),
        "ParaWidows": 4,
        "ParaOrphans": 3,
        "ParaKeepTogether": True,
        "ParaSplit": False,
        "ParaIsHyphenation": True,
        "ParaContextMargin": True,
    }

    # Paragraph 1 has style "Big Lead" (same as source_style -> skipped without enumeration).
    # Paragraph 2 has style "Text body" with stamped CharHeight=20.0, ParaAdjust=3, ParaTabStops,
    # ParaWidows, ParaOrphans, ParaKeepTogether, ParaSplit, ParaIsHyphenation, ParaContextMargin,
    # plus an explicit CharPosture="OBLIQUE" (different from stamped "ITALIC") that must stay untouched.
    reset_props: list[str] = []

    class _Para:
        def __init__(self, vals: dict[str, Any], direct: set[str]) -> None:
            self._vals = vals
            self._direct = direct

        def getPropertySetInfo(self) -> _Info:
            return _Info(set(self._vals))

        def getPropertyValue(self, prop: str) -> Any:
            return self._vals.get(prop)

        def getPropertyValues(self, props: Sequence[str]) -> tuple[Any, ...]:
            return tuple(self.getPropertyValue(p) for p in props)

        def getPropertyState(self, prop: str) -> _State:
            return _State("DIRECT_VALUE" if prop in self._direct else "DEFAULT_VALUE")

        def getPropertyStates(self, props: Sequence[str]) -> tuple[_State, ...]:
            return tuple(self.getPropertyState(p) for p in props)

        def createEnumeration(self) -> Any:
            return MagicMock(hasMoreElements=lambda: False)

        def setPropertiesToDefault(self, names: tuple[str, ...]) -> None:
            reset_props.extend(names)

    para_body = _Para(
        {
            **base_vals,
            "CharHeight": 20.0,
            "CharPosture": "OBLIQUE",
            "ParaAdjust": 3,
            "ParaTabStops": ((3000, "LEFT"),),
            "ParaWidows": 4,
            "ParaOrphans": 3,
            "ParaKeepTogether": True,
            "ParaSplit": False,
            "ParaIsHyphenation": True,
            "ParaContextMargin": True,
        },
        {
            "CharHeight",
            "CharPosture",
            "ParaAdjust",
            "ParaTabStops",
            "ParaWidows",
            "ParaOrphans",
            "ParaKeepTogether",
            "ParaSplit",
            "ParaIsHyphenation",
            "ParaContextMargin",
        },
    )
    walk_cur = MagicMock()
    walk_cur.getPropertyValue.side_effect = ["Big Lead", "Text body"]
    walk_cur.gotoNextParagraph.side_effect = [True, False]
    para_cur = MagicMock()
    para_cur.createEnumeration.return_value = FakeUnoEnum([para_body])
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.side_effect = [walk_cur, para_cur]

    clear_stamped_style_attrs(model, text_obj, MagicMock(), None, source_style, stamped)
    assert set(reset_props) == {
        "CharHeight",
        "ParaAdjust",
        "ParaTabStops",
        "ParaWidows",
        "ParaOrphans",
        "ParaKeepTogether",
        "ParaSplit",
        "ParaIsHyphenation",
        "ParaContextMargin",
    }
    assert text_obj.createTextCursorByRange.call_count == 2


def test_clear_stamped_style_attrs_restores_direct_sibling_margin():
    from plugin.writer.html_import import clear_stamped_style_attrs

    class _State:
        def __init__(self, value: str) -> None:
            self.value = value

    class _Info:
        def __init__(self, names: set[str]) -> None:
            self._names = names

        def hasPropertyByName(self, prop: str) -> bool:
            return prop in self._names

    class _Style:
        def __init__(self, values: dict[str, Any]) -> None:
            self._values = values

        def getPropertyValue(self, prop: str) -> Any:
            return self._values.get(prop)

        def getPropertyValues(self, props: Sequence[str]) -> tuple[Any, ...]:
            return tuple(self.getPropertyValue(p) for p in props)

    class _Fam:
        def __init__(self, styles: dict[str, _Style]) -> None:
            self._styles = styles

        def getElementNames(self) -> tuple[str, ...]:
            return tuple(self._styles.keys())

        def getByName(self, name: str) -> _Style:
            return self._styles[name]

    reset_props: list[str] = []
    set_calls: list[tuple[str, Any]] = []

    class _Para:
        def __init__(self, vals: dict[str, Any], direct: set[str]) -> None:
            self._vals = vals
            self._direct = direct

        def getPropertySetInfo(self) -> _Info:
            return _Info(set(self._vals))

        def getPropertyValue(self, prop: str) -> Any:
            return self._vals.get(prop)

        def getPropertyValues(self, props: Sequence[str]) -> tuple[Any, ...]:
            return tuple(self.getPropertyValue(p) for p in props)

        def getPropertyState(self, prop: str) -> _State:
            return _State("DIRECT_VALUE" if prop in self._direct else "DEFAULT_VALUE")

        def getPropertyStates(self, props: Sequence[str]) -> tuple[_State, ...]:
            return tuple(self.getPropertyState(p) for p in props)

        def setPropertiesToDefault(self, names: tuple[str, ...]) -> None:
            reset_props.extend(names)

        def setPropertyValues(self, names: Sequence[str], values: Sequence[Any]) -> None:
            for prop, value in zip(names, values):
                set_calls.append((prop, value))

    h1 = _Style({"ParaTopMargin": 423, "ParaBottomMargin": 212})
    fam = _Fam({"Heading 1": h1})
    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.getStyleFamilies.return_value.getByName.return_value = fam

    para = _Para(
        {"ParaTopMargin": 0, "ParaBottomMargin": 900},
        {"ParaTopMargin", "ParaBottomMargin"},
    )
    walk_cur = MagicMock()
    walk_cur.getPropertyValue.side_effect = ["Heading 1"]
    walk_cur.gotoNextParagraph.side_effect = [False]
    para_cur = MagicMock()
    para_cur.createEnumeration.return_value = FakeUnoEnum([para])
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.side_effect = [walk_cur, para_cur]

    with patch.object(uno, "invoke", side_effect=lambda obj, method, args: getattr(obj, method)(*args)):
        clear_stamped_style_attrs(
            model,
            text_obj,
            MagicMock(),
            None,
            "Text body",
            {"ParaTopMargin": 0, "ParaBottomMargin": 247},
        )
    assert reset_props == ["ParaTopMargin"]
    assert set_calls == [("ParaBottomMargin", 900)]


def test_drop_leftover_paragraph_joins_at_char_frame_but_keeps_as_char_frame():
    from types import SimpleNamespace
    from plugin.writer.html_import import drop_leftover_paragraph, paragraph_has_non_text_portion
    from tests.testing_utils import FakeUnoEnum

    def _make_para(anchor_value):
        obj = MagicMock()
        obj.getPropertyValue.side_effect = lambda p: SimpleNamespace(value=anchor_value) if p == "AnchorType" else None
        portion = MagicMock()
        portion.getPropertyValue.side_effect = lambda p: "Frame" if p == "TextPortionType" else None
        portion.createContentEnumeration.side_effect = lambda _svc: FakeUnoEnum([obj])
        para = MagicMock()
        para.createEnumeration.side_effect = lambda: FakeUnoEnum([portion])
        return para

    at_char_para = _make_para("AT_CHARACTER")
    as_char_para = _make_para("AS_CHARACTER")

    assert not paragraph_has_non_text_portion(at_char_para, ignore_markers=True, ignore_at_char_frames=True)
    assert paragraph_has_non_text_portion(at_char_para, ignore_markers=True, ignore_at_char_frames=False)
    assert paragraph_has_non_text_portion(as_char_para, ignore_markers=True, ignore_at_char_frames=True)

    # drop_leftover_paragraph joins backward for AT_CHARACTER, and returns early for AS_CHARACTER.
    for para, expect_join in ((at_char_para, True), (as_char_para, False)):
        leftover = MagicMock()
        leftover.isStartOfParagraph.return_value = True
        leftover.getString.side_effect = ["", "\n"]
        leftover.goLeft.return_value = True
        leftover.createEnumeration.side_effect = lambda: FakeUnoEnum([para])
        drop_leftover_paragraph(leftover, merge_forward_after_table=False)
        if expect_join:
            leftover.setString.assert_called_once_with("")
        else:
            leftover.setString.assert_not_called()


def test_raise_if_import_tokens_left_catches_surviving_placeholder_token():
    import re
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import field_restore, html_import, html_import_prep, html_ruby
    from plugin.writer.math.html_math_segment import math_token_prefix

    nonce = "abc12345"

    def _host(token: str) -> MagicMock:
        text = MagicMock()
        text.getString.return_value = f"x {token} y"
        text.createEnumeration.side_effect = RuntimeError("enum broken")
        return text

    # Each owner helper's spelling must match the guard, including a kind the
    # guard does not name. Math is placed after the guard, so its token stays.
    tokens = [
        html_import_prep.empty_paragraph_token(nonce),
        html_import_prep.tab_token(nonce),
        html_import_prep.astral_token_prefix(nonce) + "2000b]]",
        html_ruby.ruby_token_prefix(nonce) + "0]]",
        html_import_prep.bookmark_start_token(nonce, 0),
        field_restore.field_token_prefix(nonce) + "page-number]]",
        f"[[WA-NEWKIND:{nonce}:0]]",
    ]
    for token in tokens:
        with pytest.raises(ToolExecutionError, match=re.escape(f"left placeholder token {token!r}")):
            html_import._raise_if_import_tokens_left(_host(token), nonce, model=None)

    html_import._raise_if_import_tokens_left(_host(math_token_prefix(nonce) + "0]]"), nonce, model=None)

    unreadable = MagicMock()
    unreadable.getString.side_effect = RuntimeError("unreadable")
    with pytest.raises(ToolExecutionError):
        html_import._raise_if_import_tokens_left(unreadable, nonce, model=None)

    clean = MagicMock()
    clean.getString.return_value = "clean"
    html_import._raise_if_import_tokens_left(clean, nonce, model=None)


def test_keep_deleted_inline_char_props_overlays_deleted_look():
    """Partial inline replace starts from the deleted run's look; HTML old_content leaves emphasis to neighbours."""
    neighbor = {
        "CharFontName": "Liberation Serif",
        "CharWeight": 150.0,
        "CharLocale": "en",
        "CharColor": 0x000000,
    }
    deleted = {
        "CharFontName": "DejaVu Sans",
        "CharHeight": 15.0,
        "CharColor": 0xFF0000,
        "CharHighlight": 0xFFFF00,
        "CharCaseMap": 4,
        "CharUnderline": 1,
        "CharWeight": 100.0,
        "CharPosture": 2,
        "CharStrikeout": 1,
        "CharStyleName": "Emphasis",
        "CharEscapement": 14000,
        "CharEscapementHeight": 58,
    }
    kept = html_import.keep_deleted_inline_char_props(neighbor, deleted, keep_deleted_emphasis=True)
    assert kept["CharFontName"] == "DejaVu Sans"
    assert kept["CharHeight"] == 15.0
    assert kept["CharColor"] == 0xFF0000
    assert kept["CharHighlight"] == 0xFFFF00
    assert kept["CharCaseMap"] == 4
    assert kept["CharUnderline"] == 1
    assert kept["CharPosture"] == 2
    assert kept["CharStrikeout"] == 1
    assert kept["CharStyleName"] == "Emphasis"
    assert kept["CharEscapement"] == 14000
    assert kept["CharEscapementHeight"] == 58
    assert kept["CharLocale"] == "en"

    tagged = html_import.keep_deleted_inline_char_props(neighbor, deleted, keep_deleted_emphasis=False)
    assert tagged["CharFontName"] == "DejaVu Sans"
    assert tagged["CharColor"] == 0xFF0000
    assert tagged["CharWeight"] == 150.0
    assert "CharUnderline" not in tagged
    assert "CharPosture" not in tagged
    assert "CharStrikeout" not in tagged
    assert "CharStyleName" not in tagged
    assert "CharEscapement" not in tagged
    assert "CharEscapementHeight" not in tagged

    mixed_esc = html_import.keep_deleted_inline_char_props(
        neighbor,
        {k: v for k, v in deleted.items() if k not in ("CharStyleName", "CharEscapement", "CharEscapementHeight")},
        keep_deleted_emphasis=True,
        mixed_names=("CharStyleName", "CharEscapement"),
    )
    assert "CharStyleName" not in mixed_esc
    assert "CharEscapement" not in mixed_esc
    assert "CharEscapementHeight" not in mixed_esc

    mixed_font = html_import.keep_deleted_inline_char_props(
        neighbor,
        {k: v for k, v in deleted.items() if k != "CharFontName"},
        keep_deleted_emphasis=True,
        mixed_names=("CharFontName",),
    )
    assert mixed_font["CharFontName"] == "Liberation Serif"
    assert mixed_font["CharColor"] == 0xFF0000

    # CharComplexColor never compares equal through PyUNO, so it looks mixed on
    # every multi-run phrase. A shared red must still win over the neighbour.
    still_red = html_import.keep_deleted_inline_char_props(
        neighbor,
        deleted,
        keep_deleted_emphasis=True,
        mixed_names=("CharComplexColor", "CharUnderline"),
    )
    assert still_red["CharColor"] == 0xFF0000
    assert still_red["CharWeight"] == 100.0

    # A mixed complex-script weight or height does not drop the shared western value.
    western_weight = html_import.keep_deleted_inline_char_props(
        neighbor,
        {**deleted, "CharWeight": 150.0, "CharWeightComplex": 150.0},
        keep_deleted_emphasis=True,
        mixed_names=("CharWeightComplex",),
    )
    assert western_weight["CharWeight"] == 150.0
    western_height = html_import.keep_deleted_inline_char_props(
        neighbor,
        {**deleted, "CharHeightComplex": 15.0},
        keep_deleted_emphasis=True,
        mixed_names=("CharHeightComplex",),
    )
    assert western_height["CharHeight"] == 15.0


def test_isolate_inline_import_cursor_exit_logs_left_failure_and_cleans_right_marker():
    """Cleanup failure on the left marker must not mask an active error or skip the right marker."""
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    right_mark = MagicMock()
    right_mark.getString.return_value = "\u200b"
    guard = html_import.IsolateInlineImportCursor(MagicMock(), MagicMock(), MagicMock())
    guard._mode = "bracket"
    guard._right_mark = right_mark

    with (
        patch("plugin.writer.html_import.insert_start_from_anchor", side_effect=RuntimeError("boom")),
        pytest.raises(ToolExecutionError),
        guard,
    ):
        raise ToolExecutionError("fail")

    right_mark.setString.assert_called_once_with("")


def test_isolate_marker_char_formatting_avoids_reset_attrs_and_clears_run_props():
    """Bracket-marker isolation writes differing values directly instead of calling setPropertiesToDefault."""
    direct = MagicMock(value="DIRECT_VALUE")
    default = MagicMock(value="DEFAULT_VALUE")

    span_vals: dict[str, object] = {
        "ParaStyleName": "Standard",
        "CharStyleName": "Emphasis",
        "CharStyleNames": ("Emphasis",),
        "CharFontName": "Courier New",
        "CharWeight": 150.0,
        "CharColor": 0xFF0000,
        "CharTransparence": 0,
        "CharComplexColor": object(),
        "CharHighlight": 0xFFFF00,
    }
    para_vals: dict[str, object] = {"CharFontName": "DejaVu Sans"}
    style_vals: dict[str, object] = {
        "CharFontName": "Liberation Serif",
        "CharWeight": 100.0,
        "CharColor": -1,
    }
    pool_defaults: dict[str, object] = {
        "CharStyleName": "",
        "CharFontName": "Liberation Serif",
        "CharWeight": 100.0,
        "CharColor": -1,
        "CharTransparence": 100,
        "CharComplexColor": None,
        "CharHighlight": -1,
    }
    names = list(pool_defaults)
    span_states = {n: direct for n in names}
    para_states = {n: (direct if n == "CharFontName" else default) for n in names}

    written: list[tuple[str, object]] = []
    span = MagicMock()
    span.getPropertySetInfo.return_value.getProperties.return_value = [
        MagicMock(Name=n, Attributes=0) for n in names
    ]
    span.getPropertyValue.side_effect = lambda n: span_vals[n]
    span.setPropertyValue.side_effect = lambda n, v: (written.append((n, v)), span_vals.__setitem__(n, v))
    span.getPropertyStates.side_effect = lambda ns: [span_states[n] for n in ns]
    span.getPropertyDefaults.side_effect = lambda ns: [pool_defaults[n] for n in ns]

    para = MagicMock()
    para.getPropertyStates.side_effect = lambda ns: [para_states[n] for n in ns]
    para.getPropertyValue.side_effect = lambda n: para_vals[n]
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = para
    span.createEnumeration.return_value = enum

    p_style = MagicMock()
    p_style.getPropertySetInfo.return_value.hasPropertyByName.side_effect = lambda n: n in style_vals
    p_style.getPropertyValue.side_effect = lambda n: style_vals[n]
    model = MagicMock()
    model.getStyleFamilies.return_value.getByName.return_value.getByName.return_value = p_style

    html_import._isolate_marker_char_formatting(model, span, {"CharColor": 0x0000FF, "CharTransparence": 0})

    span.setPropertiesToDefault.assert_not_called()
    span.setPropertyToDefault.assert_not_called()
    assert dict(written) == {
        "CharStyleName": "Standard",
        "CharFontName": "DejaVu Sans",
        "CharWeight": 100.0,
        "CharColor": 0x0000FF,
        "CharHighlight": -1,
    }


_PREP_FIXED_UUID_STR = "11223344-5566-7788-99aa-bbccddeeff00"

HTML_PREP_CORPUS: list[tuple[str, str]] = [
    ("plain_paragraphs", "<p>First</p><p>Second</p>"),
    ("plain_text_newlines", "Line 1\nLine 2"),
    ("empty_paragraph", "<p>\xa0</p>"),
    (
        "field_span",
        '<p>Page <span title="page-number"/> of <span title="page-count" data-numbering-type="ROMAN_UPPER"/></p>',
    ),
    ("ruby", "<p>前<ruby>漢字<rt>かんじ</rt></ruby>後</p>"),
    ("tab_br_escape", "<p>a\tb</p><p>a<br/>b</p><p>a<br/></p><p>a\\nb</p>"),
    ("astral", "<p>char \U0002000b end</p>"),
    (
        "bookmarks",
        '<p><a id="Pt1"/>point <a id="_Ref1"/>span<span data-lo-bookmark-end="_Ref1"/></p>',
    ),
    (
        "list_auto_id",
        '<ul><li data-lo-list-id="L1">Item 1</li><li data-lo-list-id="L1">Item 2</li></ul>',
    ),
    ("table", "<table><tr><td>Cell</td></tr></table>"),
    (
        "data_lo_blocks",
        '<p data-lo-style="Heading 1" data-lo-para="margin-left:1cm">Title</p>',
    ),
    ("tex", "<p>Formula $x^2$ here</p>"),
]

_HTML_SHELL = '<!DOCTYPE html>\n<html>\n<head>\n<meta charset="UTF-8">\n</head>\n<body>\n{body}\n</body>\n</html>'


def make_finish_capture(
    ruby_out: list[list[html_ruby.ImportRubySpan]],
    marked_out: list[tuple[bool, bool, bool]] | None = None,
) -> Callable[..., html_import.PlacedBookmarks]:
    def _capture(
        _model: Any,
        _text_obj: Any,
        prepped: html_import.PreparedImportHtml,
        **_kwargs: Any,
    ) -> html_import.PlacedBookmarks:
        ruby_out.append(list(prepped.ruby_spans))
        if marked_out is not None:
            marked_out.append((prepped.marked_empty, prepped.marked_tabs, prepped.marked_astral))
        return html_import.PlacedBookmarks([], {})

    return _capture

_INSERT_PREP_GOLDENS: dict[str, dict[str, object]] = {
    "plain_paragraphs": {
        "imported": _HTML_SHELL.format(body="<p>First</p><p>Second</p>"),
        "ruby_bases": [],
        "marked": (False, False, False),
        "formulas": 0,
        "records": [],
    },
    "plain_text_newlines": {
        "imported": _HTML_SHELL.format(body="<p>Line 1<br>\nLine 2</p>"),
        "ruby_bases": [],
        "marked": (False, False, False),
        "formulas": 0,
        "records": [],
    },
    "empty_paragraph": {
        "imported": _HTML_SHELL.format(body="<p>[[WA-EMPTY:11223344]]</p>"),
        "ruby_bases": [],
        "marked": (True, False, False),
        "formulas": 0,
        "records": [],
    },
    "field_span": {
        "imported": _HTML_SHELL.format(
            body="<p>Page [[WA-FIELD:11223344:page-number]] of [[WA-FIELD:11223344:page-count|numbering_type=ROMAN_UPPER]]</p>"
        ),
        "ruby_bases": [],
        "marked": (False, False, False),
        "formulas": 0,
        "records": [],
    },
    "ruby": {
        "imported": _HTML_SHELL.format(body="<p>前[[WA-RUBY:11223344:0]]漢字後</p>"),
        "ruby_bases": [("漢字", "かんじ")],
        "marked": (False, False, False),
        "formulas": 0,
        "records": [],
    },
    "tab_br_escape": {
        "imported": _HTML_SHELL.format(
            body="<p>a[[WA-TAB:11223344]]b</p><p>a<br/>b</p><p>a<br/>[[WA-EMPTY:11223344]]</p><p>a\nb</p>"
        ),
        "ruby_bases": [],
        "marked": (True, True, False),
        "formulas": 0,
        "records": [],
    },
    "astral": {
        "imported": _HTML_SHELL.format(body="<p>char [[WA-CHR:11223344:2000b]] end</p>"),
        "ruby_bases": [],
        "marked": (False, False, True),
        "formulas": 0,
        "records": [],
    },
    "bookmarks": {
        "imported": _HTML_SHELL.format(
            body='<p><a id="Pt1"/>point [[WA-BM:11223344:S:0]]span[[WA-BM:11223344:E:0]]</p>'
        ),
        "ruby_bases": [],
        "marked": (False, False, False),
        "formulas": 0,
        "records": [],
    },
    "list_auto_id": {
        "imported": _HTML_SHELL.format(body="<ul><li>Item 1</li><li>Item 2</li></ul>"),
        "ruby_bases": [],
        "marked": (False, False, False),
        "formulas": 0,
        "records": [(None, None, "L1"), (None, None, "L1")],
    },
    "table": {
        "imported": _HTML_SHELL.format(body="<table><tr><td>Cell</td></tr></table>"),
        "ruby_bases": [],
        "marked": (False, False, False),
        "formulas": 0,
        "records": [],
    },
    "data_lo_blocks": {
        "imported": _HTML_SHELL.format(body="<p>Title</p>"),
        "ruby_bases": [],
        "marked": (False, False, False),
        "formulas": 0,
        "records": [("Heading 1", "margin-left:1cm", None)],
    },
    "tex": {
        "imported": _HTML_SHELL.format(body="<p>Formula [[WA-MATH:11223344:0]] here</p>"),
        "ruby_bases": [],
        "marked": (False, False, False),
        "formulas": 1,
        "records": [],
    },
}


@pytest.mark.parametrize(("case_id", "html"), HTML_PREP_CORPUS, ids=[c[0] for c in HTML_PREP_CORPUS])
def test_insert_mixed_or_plain_html_prepared_html_unchanged(case_id: str, html: str) -> None:
    model = MagicMock()
    model.getBookmarks.return_value.hasByName.return_value = False
    model.getTextTables.return_value.getCount.side_effect = itertools.count()
    cursor = MagicMock()
    imported: list[str] = []
    finish_ruby: list[list[html_ruby.ImportRubySpan]] = []
    finish_marked: list[tuple[bool, bool, bool]] = []
    formula_calls: list[list[object]] = []
    style_records: list[tuple[object, object, object]] = []

    def _capture_formulas(*args: Any, **kwargs: Any) -> list[Any]:
        formula_calls.append(list(args[3]))
        return []

    def _capture_styles(
        _m: Any, _t: Any, _s: Any, recs: Sequence[html_import_styles.BlockRecord], **kwargs: Any
    ) -> list[str]:
        style_records.extend((r.style, r.para, r.list_id) for r in recs)
        return []

    with (
        patch.object(uuid, "uuid4", return_value=uuid.UUID(_PREP_FIXED_UUID_STR)),
        patch.object(html_import, "insert_html_fragment_at_cursor", side_effect=lambda c, s, **kw: imported.append(s) or []),
        patch.object(html_import, "drop_empty_paragraph_before_table"),
        patch.object(html_import, "finish_html_import", side_effect=make_finish_capture(finish_ruby, finish_marked)),
        patch.object(html_import, "place_formulas", side_effect=_capture_formulas),
        patch.object(html_import_styles, "apply_block_lo_styles", side_effect=_capture_styles),
    ):
        html_import.insert_mixed_or_plain_html(model, MagicMock(), cursor, html)

    golden = _INSERT_PREP_GOLDENS[case_id]
    assert imported == [golden["imported"]]
    assert [(s.base, s.reading) for s in finish_ruby[0]] == golden["ruby_bases"]
    assert finish_marked[0] == golden["marked"]
    assert len(formula_calls[0]) == golden["formulas"]
    assert style_records == golden["records"]


def test_prep_import_html_inline_matches_block_stage_off() -> None:
    sample = (
        '<b>a\tb</b> <span title="page-number"/> <ruby>漢字<rt>かんじ</rt></ruby> '
        'a<br/> b \U0002000b <a id="R1"/>x<span data-lo-bookmark-end="R1"/> $x^2$ a\\nb'
    )
    model = MagicMock()
    model.getBookmarks.return_value.hasByName.return_value = False
    with patch.object(uuid, "uuid4", return_value=uuid.UUID(_PREP_FIXED_UUID_STR)):
        prepped = html_import.prep_import_html(sample, model, blocks=False)

    assert prepped.html == (
        "<b>a[[WA-TAB:11223344]]b</b> [[WA-FIELD:11223344:page-number]] "
        "[[WA-RUBY:11223344:0]]漢字 a<br/>[[WA-EMPTY:11223344]] b "
        "[[WA-CHR:11223344:2000b]] [[WA-BM:11223344:S:0]]x[[WA-BM:11223344:E:0]] "
        "[[WA-MATH:11223344:0]] a\nb"
    )
    assert prepped.extracted.records == []
    assert prepped.extracted.skipped_para == []
    assert (prepped.marked_empty, prepped.marked_tabs, prepped.marked_astral) == (True, True, True)
    assert [(s.base, s.reading) for s in prepped.ruby_spans] == [("漢字", "かんじ")]
    assert len(prepped.formulas) == 1


def test_prep_import_html_records_dropped_datetimes() -> None:
    model = MagicMock()
    model.getBookmarks.return_value.hasByName.return_value = False
    html = '<p><span title="date" data-fixed="true" data-datetime="2024-03-24T10:00">3/24/24</span></p>'
    prepped = html_import.prep_import_html(html, model, blocks=False, math=False)
    assert prepped.dropped_datetimes == ["2024-03-24T10:00"]


@pytest.mark.parametrize(
    ("body", "keep_list", "expected"),
    [
        ("<ul><li>One</li><li>Two</li></ul>", False, True),
        ('<ol start="2"><li>Two</li></ol>', False, True),
        ("<div><!-- note --><ul><li>One</li></ul></div>", False, True),
        ("<blockquote><ol><li>One</li><li>Two</li></ol></blockquote>", False, True),
        ("<li>One</li><li>Two</li>", False, True),
        ('<a name="x"></a><ol><li>One</li></ol>', False, True),
        ("<UL><LI>Upper</LI></UL>", False, True),
        ("<menu><li>One</li></menu>", False, True),
        ("<ul><li></li></ul>", False, True),
        ("<ul><li>One</li></ul>", True, False),
        ("<ol><li>One</li></ol>", True, False),
        ("<ul></ul>", False, False),
        ("<dir><li>One</li></dir>", False, False),
        ("<p>Intro</p><ul><li>One</li></ul>", False, False),
        ("<strong>Hi</strong><ol><li>One</li></ol>", False, False),
        ("<!-- a -->text<!-- b --><ul><li>One</li></ul>", False, False),
        ("<table><tr><td><ul><li>Cell</li></ul></td></tr></table>", False, False),
        ('<table><tr><td>A</td></tr></table><p style="margin-left:2cm">After</p>', False, False),
        ('<table style="margin-left:2cm"><tr><td>A</td></tr></table>', False, False),
        ('<hr><p style="margin-left:2cm">After</p>', False, False),
        ('<hr style="margin-top:1cm">', False, False),
        ("<u>Underlined</u>", False, False),
        ('<p style="margin-left:2cm">Indented</p>', False, True),
        ('<p style="margin-left:2cm">Indented</p>', True, True),
        ('<p></p><p style="margin-left:2cm">Real</p>', False, True),
        ('<p title="a>b" style="margin-left:2cm">gt in attr</p>', False, True),
        ('<p style = "margin-left:2cm">spaced eq</p>', False, True),
        ('<h2 style="page-break-before:always">Head</h2>', False, True),
        ('<h2 style="break-before:page">Head</h2>', False, True),
        ('<div><p style="border:1pt solid #000">Box</p></div>', False, True),
        ('<p style="margin-left:2cm"></p>', False, False),
        ('<p style="text-align:center">Centered</p>', False, False),
        ('<p style="break-after:avoid">Ignored</p>', False, False),
        ('<p style="font-weight:bold">Char only</p>', False, False),
        ('<p>Plain</p><p style="margin-left:2cm">Second</p>', False, False),
    ],
)
def test_inject_leading_block_guard(body: str, keep_list: bool, expected: bool) -> None:
    extracted = html_import_styles.extract_block_lo_styles(body)
    guard_first = bool(extracted.records and extracted.records[0].filled and extracted.records[0].inline_para_props)
    wrapped = _HTML_SHELL.format(body=body)
    marker = "[[WA-BLOCK:deadbeef]]"
    res = html_import._inject_leading_block_guard(
        wrapped, marker, guard_first_block=guard_first, keep_list=keep_list
    )
    if expected:
        assert res is not None
        assert f"<body><p>{marker}</p>\n{body}" in res
    else:
        assert res is None


@pytest.mark.parametrize(
    ("content", "adds_nothing"),
    [
        ("", True),
        ("<p></p>", True),
        ("<!-- empty -->", True),
        ("<p><!-- x --></p>", True),
        ("<p> </p>", True),
        ("<p></p><p></p>", True),
        ("<div></div>", True),
        ("<h1></h1>", True),
        ('<p data-lo-style="Heading 1"></p>', True),
        ("<p>&nbsp;</p>", False),
        ("<p>\xa0</p>", False),
        ("<p>\t</p>", False),
        ("<p><br></p>", False),
        ("<hr>", False),
        ("<li></li>", False),
        ('<a id="bm"></a>', False),
        ("<p><img src='x'></p>", False),
        ("$$x$$", False),
        ("  <!-- c -->  ", False),
        ("<p>Hello</p>", False),
        ('<span title="page-number"/>', False),
        ("<Client>", False),
        ("<PARTY A>", False),
        ("<john@example.com>", False),
        ("<p><Client></p>", False),
        ("<b><Client></b>", False),
        ('<span id="bm"></span>', False),
        ('<p id="bm"></p>', False),
        ('<h2 id="bm"></h2>', False),
        ("<!-- costs $$ -->", True),
        ("<!-- <br> -->", True),
    ],
)
def test_content_adds_nothing(content: str, adds_nothing: bool) -> None:
    assert html_import.content_adds_nothing(content) is adds_nothing


def test_insert_mixed_or_plain_html_skips_content_that_adds_nothing() -> None:
    cursor = MagicMock()
    with patch.object(html_import, "insert_html_fragment_at_cursor") as mock_insert:
        report = html_import.insert_mixed_or_plain_html(
            MagicMock(), MagicMock(), cursor, "<p></p>"
        )
    assert report.added_content is False
    mock_insert.assert_not_called()


def test_mark_link_styles_tags_only_non_default_styled_links() -> None:
    html_in = (
        '<p>'
        '<a href="http://example.org/a" class="text-Plain_20_Link">one</a> '
        '<a href="http://example.org/b" class="text-Internet_20_link">two</a> '
        '<a href="http://example.org/c">three</a> '
        '<a href="http://example.org/d" class="text-Index_20_Link" target="_blank">four</a>'
        '</p>'
    )
    out, marks = html_import._mark_link_styles(html_in)

    assert len(marks) == 2
    by_suffix = {mark.style_suffix: (marker, mark.old_target) for marker, mark in marks.items()}
    assert set(by_suffix) == {"Plain_20_Link", "Index_20_Link"}

    plain_marker, plain_old = by_suffix["Plain_20_Link"]
    index_marker, index_old = by_suffix["Index_20_Link"]
    assert plain_old == ""
    assert index_old == "_blank"
    assert plain_marker.startswith("WA-LINK-")
    assert index_marker.startswith("WA-LINK-")
    assert plain_marker != index_marker

    assert f'<a href="http://example.org/a" class="text-Plain_20_Link" target="{plain_marker}">one</a>' in out
    assert '<a href="http://example.org/b" class="text-Internet_20_link">two</a>' in out
    assert '<a href="http://example.org/c">three</a>' in out
    assert f'<a href="http://example.org/d" class="text-Index_20_Link" target="{index_marker}">four</a>' in out
    assert 'target="_blank"' not in out


def test_mark_link_styles_handles_out_of_range_hex_and_gt_in_href() -> None:
    html_in = (
        '<p>'
        '<a href="http://e/" class="text-foo_facade_bar">one</a> '
        '<a class="text-Plain" href="http://e/?q=a>b">two</a>'
        '</p>'
    )
    out, marks = html_import._mark_link_styles(html_in)

    assert len(marks) == 2
    by_suffix = {mark.style_suffix: marker for marker, mark in marks.items()}
    assert set(by_suffix) == {"foo_facade_bar", "Plain"}
    assert f'<a href="http://e/" class="text-foo_facade_bar" target="{by_suffix["foo_facade_bar"]}">one</a>' in out
    assert f'<a class="text-Plain" href="http://e/?q=a>b" target="{by_suffix["Plain"]}">two</a>' in out
