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
"""Unit tests for plugin.framework.html_stripper."""

from __future__ import annotations


from plugin.framework.deal_shim import DEAL_MAX_HTML_CHUNK
from plugin.framework.html_stripper import (
    StreamingHTMLStripper,
    html_to_search_text,
    mask_prose_angle_brackets,
    strip_html_tags,
    text_has_real_html_tag,
)


def test_strip_html_tags_simple():
    text = "<p>Hello <strong>World</strong>!</p>"
    assert strip_html_tags(text) == "Hello World!"


def test_strip_html_tags_unicode():
    text = "<p>café — naïve</p>"
    assert strip_html_tags(text) == "café — naïve"


def test_strip_html_tags_math_comparison():
    # "3 < 5" should not be treated as HTML tag
    assert strip_html_tags("3 < 5") == "3 < 5"
    text = "If 3 < 5 and y > 2, then <p>success</p>."
    assert strip_html_tags(text) == "If 3 < 5 and y > 2, then success."


def test_strip_html_tags_unquoted_url_slash_still_drops_script_body():
    # A trailing slash inside an unquoted attribute is not an empty element.
    # A trailing slash in an unquoted src must not be treated as ``<script/>``,
    # or the script body survives stripping.
    assert strip_html_tags("<script src=https://cdn.example.com/>alert(1)</script>ok") == "ok"
    assert strip_html_tags("<script/>alert(1)") == "alert(1)"
    assert strip_html_tags("<script />alert(1)") == "alert(1)"


def test_strip_html_tags_drops_script_and_style_bodies():
    # Script and style element text must be removed with the tags, not left in output.
    assert strip_html_tags("<script>alert(1)</script><p>ok</p>") == "ok"
    assert strip_html_tags("<style>p > b { color: red }</style><p>ok</p>") == "ok"
    assert strip_html_tags("<SCRIPT>alert(1)</SCRIPT>ok") == "ok"


def test_unclosed_script_does_not_swallow_the_rest():
    # An unclosed ``<script>`` token must not swallow the rest of the reply,
    # including text that arrives after streaming ends.
    assert strip_html_tags("See <script> for details") == "See  for details"
    assert strip_html_tags("use a <script> tag.\n\nKeep this.") == "use a  tag.\n\nKeep this."
    tail = "y" * 40
    body = "x" * 300
    result = strip_html_tags("<script>" + body + tail)
    assert result.endswith(tail)
    assert "x" * 40 in result


def test_strip_html_tags_quoted_gt_does_not_end_tag():
    # A ``>`` inside a quoted attribute must not end the tag and leak following text.
    assert strip_html_tags('<img alt="a>b" src="x">tail') == "tail"
    assert strip_html_tags("<img alt='a>b' src='x'>tail") == "tail"


def test_strip_html_tags_unescapes_entities():
    assert strip_html_tags("a &amp; b") == "a & b"
    assert strip_html_tags("<p>3 &lt; 5</p>") == "3 < 5"
    assert strip_html_tags("&lt;b&gt;bold&lt;/b&gt;") == "<b>bold</b>"
    assert strip_html_tags("&#60;p&#62;3 &#60; 5&#60;/p&#62;") == "<p>3 < 5</p>"
    assert strip_html_tags("&#x3c;p&#x3e;3 &#x3c; 5&#x3c;/p&#x3e;") == "<p>3 < 5</p>"


def test_streaming_html_stripper_holds_split_entity():
    stripper = StreamingHTMLStripper()
    assert stripper.feed("a &am") == "a "
    assert stripper.feed("p; b") + stripper.finalize() == "& b"


def test_strip_html_tags_newline_after_entity():
    """An ampersand entity or token followed by a newline must preserve the newline."""
    assert strip_html_tags("Hello &\nWorld") == "Hello &\nWorld"
    assert strip_html_tags("Hello &amp;\nWorld") == "Hello &\nWorld"
    assert strip_html_tags("a & b\nc") == "a & b\nc"

    # Streaming API must also preserve the newline
    stripper = StreamingHTMLStripper()
    assert stripper.feed("Hello &\n") + stripper.feed("World") + stripper.finalize() == "Hello &\nWorld"

    stripper2 = StreamingHTMLStripper()
    assert stripper2.feed("Hello &amp") + stripper2.feed(";\n") + stripper2.finalize() == "Hello &\n"


def test_streaming_html_stripper_chunks():
    stripper = StreamingHTMLStripper()
    chunks = [
        "Hello ",
        "<st",
        "rong",
        ">Wo",
        "rld</",
        "strong",
        ">!",
    ]
    cleaned = [stripper.feed(c) for c in chunks]
    assert "".join(cleaned) == "Hello World!"


def test_streaming_html_stripper_incomplete_math():
    stripper = StreamingHTMLStripper()
    chunks = [
        "x < ",
        " 5",
    ]
    cleaned = [stripper.feed(c) for c in chunks]
    assert "".join(cleaned) == "x <  5"


def test_streaming_html_stripper_incomplete_non_tag():
    # If we stream "a <b" and it never closes, finalize() should release it.
    stripper = StreamingHTMLStripper()
    assert stripper.feed("a <b") == "a "
    assert stripper.finalize() == "<b"


def test_streaming_html_stripper_safety_cap():
    stripper = StreamingHTMLStripper()
    # A `<` followed by a massive string without `>` should be flushed
    chunk1 = "<" + "a" * 260
    cleaned1 = stripper.feed(chunk1)
    # The cap is 256, so it will exceed and flush
    assert len(cleaned1) > 250


def test_strip_html_tags_incomplete_non_tag():
    # Synchronous utility should automatically finalize and return "a <b"
    assert strip_html_tags("a <b") == "a <b"


def test_streaming_html_stripper_feed_over_deal_max_chunk():
    """A single feed() larger than DEAL_MAX_HTML_CHUNK must not PreContract.

    A single ``feed()`` larger than ``DEAL_MAX_HTML_CHUNK`` would violate the
    debug ``@deal.pre`` on slice size if the sidebar passed whole assistant
    chunks through unchanged.
    """
    body = "Hello <b>" + ("x" * (DEAL_MAX_HTML_CHUNK + 10)) + "</b> world"
    stripper = StreamingHTMLStripper()
    out = stripper.feed(body) + stripper.finalize()
    assert out == "Hello " + ("x" * (DEAL_MAX_HTML_CHUNK + 10)) + " world"
    assert out == strip_html_tags(body)


def test_generic_and_autolink_tokens_are_not_stripped():
    """A letter after ``<`` is not enough to delete the token.

    Tokens like ``<String>``, ``<https://…>``, and ``<user@host>`` are prose,
    not HTML tags. Stripping them like ``<b>`` drops real angle-bracket text;
    streaming chunks must match the whole-string result.
    """
    samples = (
        "Use List<String> here",
        "Write <user@example.com> today",
        "See <https://example.com/a>",
        "Map<String, Integer> values",
        "See <script> List<String>",
    )
    expected = {
        "See <script> List<String>": "See  List<String>",
    }
    for sample in samples:
        want = expected.get(sample, sample)
        assert strip_html_tags(sample) == want
        stripper = StreamingHTMLStripper()
        streamed = "".join(stripper.feed(sample[i : i + 3]) for i in range(0, len(sample), 3))
        assert streamed + stripper.finalize() == want


def test_element_named_prose_tokens_are_not_stripped():
    """A known element name glued to a non-delimiter is prose.

    Element-name detection must not stop at ``@`` or ``,`` and delete names from
    ``_HTML_ELEMENTS`` inside prose like ``<a@b.com>``. Whole-string and
    small streaming chunks must agree; real tags in the same string still drop.
    """
    samples = (
        "<a@b.com>",
        "Mail <a@b.com> today",
        "<b, c>",
        "See <b, c> now",
        "<em@x>",
        "Keep <em@x> please",
        "<A@b.com>",
        "<B, c>",
        "<EM@x>",
        "<user@example.com>",
        "Mail <a@b.com> then <b>bold</b> and <em@x>",
        "See <b, c> plus <i>italic</i>.",
        '<a href="https://example.com">link</a> <a@b.com>',
        "<b >spaced</b> <b, c>",
        "<em>real</em> <em@x>",
        "<a/> <a@b.com>",
        "<br/> <em@x>",
        "<script>alert(1)</script><em@x>",
    )
    expected = {
        "Mail <a@b.com> then <b>bold</b> and <em@x>": "Mail <a@b.com> then bold and <em@x>",
        "See <b, c> plus <i>italic</i>.": "See <b, c> plus italic.",
        '<a href="https://example.com">link</a> <a@b.com>': "link <a@b.com>",
        "<b >spaced</b> <b, c>": "spaced <b, c>",
        "<em>real</em> <em@x>": "real <em@x>",
        "<a/> <a@b.com>": " <a@b.com>",
        "<br/> <em@x>": " <em@x>",
        "<script>alert(1)</script><em@x>": "<em@x>",
    }
    for sample in samples:
        want = expected.get(sample, sample)
        assert strip_html_tags(sample) == want
        stripper = StreamingHTMLStripper()
        streamed = "".join(stripper.feed(sample[i : i + 3]) for i in range(0, len(sample), 3))
        assert streamed + stripper.finalize() == want


def test_formatting_and_script_tags_are_still_stripped():
    assert strip_html_tags("<b>bold</b>") == "bold"
    assert strip_html_tags("<i>italic</i>") == "italic"
    assert strip_html_tags("<em>z</em>") == "z"
    assert strip_html_tags("<!-- secret -->ok") == "ok"
    assert strip_html_tags("a<widget/>b") == "ab"
    assert strip_html_tags('<notatag alt="a>b">keep') == '<notatag alt="a>b">keep'


def test_streaming_html_stripper_feed_tag_spans_deal_slice():
    """A tag that starts at the last char of one deal slice must still strip."""
    # '<' is the last char of the first _DEAL_MAX_HTML_CHUNK slice.
    text = ("a" * (DEAL_MAX_HTML_CHUNK - 1)) + "<b>z</b>"
    stripper = StreamingHTMLStripper()
    assert stripper.feed(text) + stripper.finalize() == ("a" * (DEAL_MAX_HTML_CHUNK - 1)) + "z"


def test_strip_html_tags_fast_path():
    assert strip_html_tags("plain text here") == "plain text here"


def test_html_to_search_text_paragraphs_and_breaks():
    from plugin.framework.html_stripper import html_to_search_text

    assert html_to_search_text("<p>a</p><p>b</p>") == "a\nb"
    assert html_to_search_text("a<br>b") == "a\nb"
    assert html_to_search_text("a<br/>b") == "a\nb"
    assert html_to_search_text("a<br><br>b") == "a\n\nb"
    assert html_to_search_text("<h1>Title</h1><p>Body</p>") == "Title\nBody"
    assert html_to_search_text("<ul><li>Item 1</li><li>Item 2</li></ul>") == "Item 1\nItem 2"


def test_html_to_search_text_intra_paragraph_newline_collapses():
    from plugin.framework.html_stripper import html_to_search_text

    assert html_to_search_text("<p>a\n  b</p>") == "a b"
    assert html_to_search_text("<p>  word1   \t\n  word2  </p>") == "word1 word2"


def test_html_to_search_text_discard_elements():
    assert html_to_search_text("<script>alert(1)</script>hello") == "hello"
    assert html_to_search_text("<style>body { color: red; }</style>world") == "world"
    assert html_to_search_text("<head><title>Page</title></head><p>body</p>") == "body"


def test_html_to_search_text_drops_discard_bodies_through_close_tag():
    assert html_to_search_text("<script>if (a < b) {}</script>hello") == "hello"
    assert html_to_search_text("<style>" + "a{color:red}" * 30 + "</style>world") == "world"
    assert html_to_search_text("<script>x\n\ny</script>hi") == "hi"
    assert html_to_search_text('<script>if(a<b"){}</script>hello') == "hello"
    assert html_to_search_text("<head><title>T</title><style>" + "x{}" * 100 + "</style></head><p>body</p>") == "body"
    # A prefix-matching tag name such as </header> must not close <head>.
    assert html_to_search_text("pre<head>x</header>y</head>z") == "prez"
    # Unclosed style/head bodies end at <body> (and style also at </head>), matching LO.
    assert html_to_search_text("<style>" + "x" * 300 + "<body>hello</body>") == "hello"
    assert html_to_search_text("<head><title>T</title><body><p>hello</p>") == "hello"
    assert html_to_search_text("<style>x</head><p>hi</p>") == "hi"
    # Space after '/' does not close a raw-text script body in LO's GetNextRawToken.
    assert html_to_search_text("<script>x</ script>y") == ""
    # Head boundaries are parsed tags, not text inside attributes or script bodies.
    assert html_to_search_text('<head><meta content="<body>"></head><p>visible</p>') == "visible"
    assert html_to_search_text('<head><script>x="</head>"</script></head><p>visible</p>') == "visible"
    # A style body that ends at </head> or <body> also ends the head.
    assert html_to_search_text("<head><style>x</head><p>visible</p>") == "visible"
    assert html_to_search_text("<head><style>x<body><p>visible</p>") == "visible"
    # The end tag is scanned with quoted attributes.
    assert html_to_search_text('<style>x<body title="a>b"><p>visible</p>') == "visible"
    assert html_to_search_text('<style>x</style title="a>b"><p>visible</p>') == "visible"
    # An incomplete end tag drops the rest of the text, as LibreOffice does.
    assert html_to_search_text("<p>a</p><script>x</script") == "a"
    assert html_to_search_text("<p>a</p><script>x</script<p>visible</p>") == "a"


def test_html_to_search_text_quoted_attributes_and_entities():
    from plugin.framework.html_stripper import html_to_search_text

    assert html_to_search_text('<img alt="a>b">text') == "text"
    assert html_to_search_text('<a href="https://example.com?q=1&amp;x=2">link</a>') == "link"
    assert html_to_search_text("a &amp; b &lt; c &gt; d &quot; e") == 'a & b < c > d " e'
    assert html_to_search_text("a &incomplete entity") == "a &incomplete entity"


def test_html_to_search_text_ruby_left_for_caller():
    from plugin.framework.html_stripper import html_to_search_text

    # Ruby stripping (<rt>/<rp>) is done by strip_ruby / ruby_placeholders in caller.
    assert html_to_search_text("<ruby>漢字<rt>かんじ</rt></ruby>") == "漢字かんじ"


def test_hypothesis_html_to_search_text_always_returns_string():
    from hypothesis import given, settings
    from hypothesis import strategies as st
    from plugin.framework.html_stripper import html_to_search_text

    @given(text=st.text(max_size=200))
    @settings(max_examples=50)
    def prop(text: str) -> None:
        res = html_to_search_text(text)
        assert isinstance(res, str)

    prop()


def test_escape_prose_angle_brackets():
    from plugin.framework.html_stripper import escape_prose_angle_brackets

    assert escape_prose_angle_brackets("<p>List<String> and 2 < 3</p>") == "<p>List&lt;String&gt; and 2 &lt; 3</p>"
    assert escape_prose_angle_brackets("<b>x</b>") == "<b>x</b>"
    assert escape_prose_angle_brackets("<td>A</td>") == "<td>A</td>"
    assert escape_prose_angle_brackets("&lt;p&gt;hello&lt;/p&gt;") == "&lt;p&gt;hello&lt;/p&gt;"
    assert escape_prose_angle_brackets("<spanish>hi</spanish>") == "&lt;spanish&gt;hi&lt;/spanish&gt;"
    assert escape_prose_angle_brackets("<p>List<String> 2 < 3 AT&T</p>") == "<p>List&lt;String&gt; 2 &lt; 3 AT&T</p>"
    assert escape_prose_angle_brackets('<span title="page-number"/>') == '<span title="page-number"/>'
    assert escape_prose_angle_brackets("<!-- comment -->") == "<!-- comment -->"
    assert escape_prose_angle_brackets("2 < 3") == "2 &lt; 3"
    assert escape_prose_angle_brackets("4 > 1") == "4 > 1"
    assert escape_prose_angle_brackets("") == ""


def test_mask_prose_angle_brackets():
    for sample, expected in (
        ("<pre>for (int i=0; i<n; ++i)\n    sum += i;</pre>", "<pre>for (int i=0; i_n; ++i)\n    sum += i;</pre>"),
        ("<pre>Usage:\n<file></pre><p>c</p>", "<pre>Usage:\n_file_</pre><p>c</p>"),
        ("<pre>Map<String,\nInteger> m;</pre>", "<pre>Map_String,\nInteger_ m;</pre>"),
        ("<b>x</b>", "<b>x</b>"),
        ("", ""),
    ):
        masked = mask_prose_angle_brackets(sample)
        assert masked == expected
        assert len(masked) == len(sample)


class TestTextHasRealHtmlTag:
    """Real tags, not every ``<Letter…>`` token."""

    def test_generic_url_and_email_are_not_tags(self):
        assert text_has_real_html_tag("Use List<String> here") is False
        assert text_has_real_html_tag("Write <user@example.com> today") is False
        assert text_has_real_html_tag("See <https://example.com/a>") is False
        assert text_has_real_html_tag("3 < 5") is False
        assert text_has_real_html_tag("<prevent>") is False

    def test_formatting_script_and_declarations_are_tags(self):
        assert text_has_real_html_tag("<b>bold</b>") is True
        assert text_has_real_html_tag("<i>italic</i>") is True
        assert text_has_real_html_tag("<script>alert(1)</script>") is True
        assert text_has_real_html_tag("<p>Hi</p>") is True
        assert text_has_real_html_tag("<!-- note -->") is True
        assert text_has_real_html_tag("<br/>") is True
        assert text_has_real_html_tag("<widget/>") is True


def test_escape_prose_angle_brackets_keeps_long_attribute_values():
    from plugin.framework.html_stripper import escape_prose_angle_brackets

    img = f'<p>x <img alt="" src="data:image/png;base64,{"A" * 4000}" style="width:2cm"/> y</p>'
    href = f'<p><a href="https://e.com/?q={"a" * 400}">link</a></p>'
    lo_para = f'<p data-lo-para=\'{{"k": "{"v" * 400}"}}\'>t</p>'
    assert escape_prose_angle_brackets(img) == img
    assert escape_prose_angle_brackets(href) == href
    assert escape_prose_angle_brackets(lo_para) == lo_para

    non_element = f'x <foo "{"a" * 300}"> tail'
    assert escape_prose_angle_brackets(non_element).startswith('x &lt;foo "')

    raw_lt = f'He said <b "{"z" * 300} <p>next</p>'
    assert escape_prose_angle_brackets(raw_lt).startswith('He said &lt;b "')


def test_html_to_search_text_skips_long_attribute_values():
    from plugin.framework.html_stripper import html_to_search_text

    img_html = f'<p>Pic <img src="data:image/png;base64,{"A" * 3000}"/> end</p>'
    href_html = f'<p>See <a href="https://e.com/?q={"a" * 300}">the link</a></p>'
    assert html_to_search_text(img_html) == "Pic end"
    assert html_to_search_text(href_html) == "See the link"


def test_streaming_stripper_and_markup_detection_handle_long_quoted_values():
    from plugin.writer.html_import import content_has_markup

    bare_img = f'<img src="data:image/png;base64,{"A" * 3000}"/>'
    assert content_has_markup(bare_img) is True
    assert strip_html_tags(f"Before {bare_img} after") == "Before  after"

    stripper = StreamingHTMLStripper()
    emitted = stripper.feed(f'He said <b "{"z" * 300} <p>next</p>')
    assert emitted.startswith('He said <b "')
    assert "next" in emitted + stripper.finalize()


def test_html_comments_with_markup_stay_whole():
    from plugin.framework.html_stripper import (
        escape_prose_angle_brackets,
        html_to_search_text,
        strip_html_comments_and_raw_bodies,
    )

    samples = [
        "<!-- <br> -->",
        "Hello <!-- <br> --> world",
        "Hello <!-- don't <br> > --> world",
        "<!---->",
        f"<!-- {'x' * 300} <br> -->ok",
    ]
    for sample in samples:
        assert escape_prose_angle_brackets(sample) == sample
    assert escape_prose_angle_brackets("<!-- unclosed <br>") == "&lt;!-- unclosed <br>"
    assert html_to_search_text("Hello <!-- <br> --> world") == "Hello world"
    assert strip_html_comments_and_raw_bodies("<!-- <br> -->") == ""
    assert strip_html_comments_and_raw_bodies("<!-- <script> -->Hello") == "Hello"
    assert strip_html_comments_and_raw_bodies("<script>'<!--'</script>Hello") == "<script></script>Hello"
    assert strip_html_comments_and_raw_bodies("<style>p{color:red}</style>") == "<style></style>"
    assert strip_html_comments_and_raw_bodies("  <!-- c -->  ") == "    "
    assert strip_html_comments_and_raw_bodies("<!--> Hello <!-- x -->") == " Hello "
    assert text_has_real_html_tag("<!-- don't -->") is True
    assert text_has_real_html_tag("Hello <!-- x <b>bold</b>") is True
    assert text_has_real_html_tag("Use a <!--> b <i>it</i>") is True
    assert text_has_real_html_tag('He typed <" and <b>left</b>') is True
    assert text_has_real_html_tag("a <' b <b>bold</b>") is True
    s = StreamingHTMLStripper()
    emitted = [s.feed(part) for part in ("Start <!-- ", "x" * 300, " end.")]
    assert "".join(emitted) == "Start <!-- " + "x" * 300 + " end."
    assert s.finalize() == ""
