# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Tests for plugin.writer.html_import_prep."""

from __future__ import annotations

import pytest

def test_strip_export_heading_numbers():
    from plugin.writer.html_import_prep import strip_export_heading_numbers

    stripped_cases = [
        ('<h1 data-lo-style="Heading1"><a id="a_1__Definitions"><span class="heading_numbering">1.</span></a>Definitions</h1>',
         '<h1 data-lo-style="Heading1">Definitions</h1>'),
        ('<h2><a id="a_1_1__Section_Alpha"><span>1.1.</span></a>Section Alpha</h2>',
         '<h2>Section Alpha</h2>'),
        ('<h1><a id="a__Plain_Heading"><span/></a>Plain Heading</h1>',
         '<h1>Plain Heading</h1>'),
        ('<h1><a id="a__0123abcd"><span/></a>Long Heading</h1>',
         '<h1>Long Heading</h1>'),
        ('<h3><a id="a__0123abcd"><span class="heading_numbering">(b)</span></a>Long Heading</h3>',
         '<h3>Long Heading</h3>'),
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
        '<h3><a id="a__0123abcd"><span>Budget</span></a></h3>',
    ]
    for raw in kept_cases:
        assert strip_export_heading_numbers(raw) == raw


def test_strip_export_list_labels():
    from plugin.writer.html_import_prep import strip_export_list_labels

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
    from plugin.writer.html_import_prep import empty_paragraph_token, mark_empty_paragraphs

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


def test_mark_inline_tabs_marks_text_tabs_and_skips_html_indentation():
    from plugin.writer.html_import_prep import mark_inline_tabs, tab_token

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
    from plugin.writer.html_import_prep import strip_export_heading_numbers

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
    from plugin.writer.html_import_prep import (
        BookmarkRangeTarget,
        bookmark_end_token,
        bookmark_start_token,
        prepare_bookmarks_for_import,
    )
    from plugin.writer.write_report import WriteReport, attach_write_report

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

    # Track Changes on: a complete marker pair for a bookmark still on struck text is tokenized
    # with struck=True so the recorded write can place it on the marker span.
    struck_prep = prepare_bookmarks_for_import(
        '<p><a id="StruckRef"/>Clause<span data-lo-bookmark-end="StruckRef"/> and <a id="Elsewhere"/>x</p>',
        "n4",
        is_existing_bookmark=lambda name: name in {"StruckRef", "Elsewhere"},
        struck_bookmarks=frozenset({"StruckRef"}),
    )
    assert struck_prep.html == (
        f"<p>{bookmark_start_token('n4', 0)}Clause{bookmark_end_token('n4', 0)} and x</p>"
    )
    assert struck_prep.ranges == [BookmarkRangeTarget(0, "StruckRef", True)]
    assert struck_prep.dropped_duplicates == ["Elsewhere"]

    # Paired open/close form for a struck bookmark also yields a struck range target.
    struck_paired = prepare_bookmarks_for_import(
        '<p><a id="StruckRef"></a>x<span data-lo-bookmark-end="StruckRef"/></p>',
        "n4p",
        is_existing_bookmark=lambda name: name == "StruckRef",
        struck_bookmarks=frozenset({"StruckRef"}),
    )
    assert struck_paired.html == f"<p>{bookmark_start_token('n4p', 0)}x{bookmark_end_token('n4p', 0)}</p>"
    assert struck_paired.ranges == [BookmarkRangeTarget(0, "StruckRef", True)]
    assert struck_paired.dropped_duplicates == []

    # Lone struck start with no end is stripped silently (no range, no duplicate warning).
    struck_lone = prepare_bookmarks_for_import(
        '<p><a id="StruckPoint"/>x</p>',
        "n4l",
        is_existing_bookmark=lambda name: name == "StruckPoint",
        struck_bookmarks=frozenset({"StruckPoint"}),
    )
    assert struck_lone.html == "<p>x</p>"
    assert struck_lone.ranges == []
    assert struck_lone.dropped_duplicates == []

    # A second struck pair for the same name is stripped, its end span dropped, and warned as duplicate.
    struck_repeat = prepare_bookmarks_for_import(
        '<p><a id="StruckRef"/>first<span data-lo-bookmark-end="StruckRef"/></p>'
        '<p><a id="StruckRef"/>second<span data-lo-bookmark-end="StruckRef"/></p>',
        "n4r",
        is_existing_bookmark=lambda name: name == "StruckRef",
        struck_bookmarks=frozenset({"StruckRef"}),
    )
    assert struck_repeat.html == (
        f"<p>{bookmark_start_token('n4r', 0)}first{bookmark_end_token('n4r', 0)}</p>"
        "<p>second</p>"
    )
    assert struck_repeat.ranges == [BookmarkRangeTarget(0, "StruckRef", True)]
    assert struck_repeat.dropped_duplicates == ["StruckRef"]

    # End span before start produces no range and strips the struck start silently.
    struck_rev = prepare_bookmarks_for_import(
        '<p><span data-lo-bookmark-end="StruckRef"/>x<a id="StruckRef"/>y</p>',
        "n4v",
        is_existing_bookmark=lambda name: name == "StruckRef",
        struck_bookmarks=frozenset({"StruckRef"}),
    )
    assert struck_rev.html == "<p>xy</p>"
    assert struck_rev.ranges == []
    assert struck_rev.dropped_duplicates == []

    # Struck bookmark whose original was already removed (e.g. pending agent insertion cleared) is imported.
    reimported_prep = prepare_bookmarks_for_import(
        '<p><a id="Gone"/>x<span data-lo-bookmark-end="Gone"/></p>',
        "n4a",
        is_existing_bookmark=lambda name: False,
        struck_bookmarks=frozenset({"Gone"}),
    )
    assert reimported_prep.ranges == [BookmarkRangeTarget(0, "Gone", False)]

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


def test_ruby_placeholders_before_mark_astral_keeps_real_base():
    from plugin.writer.html_import_prep import astral_token_prefix, mark_astral_control_chars
    from plugin.writer.html_ruby import ImportRubySpan, ruby_placeholders, ruby_token_prefix

    html = "<p><ruby>\U0002000b<rt>じょう</rt></ruby></p>"
    after_ruby, spans = ruby_placeholders(html, "n1")
    after_astral, marked = mark_astral_control_chars(after_ruby, "n1")
    assert marked is True
    assert spans == [ImportRubySpan("\U0002000b", "じょう", 0)]
    assert after_astral == f"<p>{ruby_token_prefix('n1')}0]]{astral_token_prefix('n1')}2000b]]</p>"


def test_mark_astral_control_chars_preserves_low_control_planes_only():
    from plugin.writer.html_import_prep import astral_token_prefix, mark_astral_control_chars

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
    from plugin.writer.html_import_prep import empty_paragraph_token, hold_line_breaks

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


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[see <b>x</b>]", None),
        ("[1] <b>x</b>", None),
        ("[TODO] <p>x</p>", None),
        ('["Note"] see <b>x</b>', None),
        ('["quoted" <b>x</b>]', None),
        ('["<p>a</p>", "<p>b</p>"]', ["<p>a</p>", "<p>b</p>"]),
        ("['<p>a</p>']", ["<p>a</p>"]),
        ('["<p>a</p>", ]', ["<p>a</p>"]),
        ('["<p>a</p>"', ["<p>a</p>"]),
        ('["<p>a\nb</p>"]', ["<p>a\nb</p>"]),
        ('["<p class="x">a</p>"]', ['<p class="x">a</p>']),
        ('["<p>a</p>", null]', ["<p>a</p>", None]),
    ],
)
def test_parse_html_fragment_list(text: str, expected: list[object] | None) -> None:
    from plugin.writer.html_import_prep import parse_html_fragment_list

    assert parse_html_fragment_list(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('["$465,000"]', ["$465,000"]),
        ('["$310,000"]', ["$310,000"]),
        ('["21.5%"]', ["21.5%"]),
        ('["a", "b"]', ["a", "b"]),
        ('  ["x"]  ', ["x"]),
        ('["Line one\nstill one", "a\tb"]', ["Line one\nstill one", "a\tb"]),
        ("['a', 'b']", None),
        ("[TODO]", None),
        ("[see note]", None),
        ("[1, 2]", None),
        ('["a", 1]', None),
        ("[]", None),
        (r'["\u003cp\u003ea\u003c/p\u003e"]', ["<p>a</p>"]),
        (r'["$\frac{1}{2}$"]', [r"$\frac{1}{2}$"]),
        pytest.param("[" * 100_000 + '"a"' + "]" * 100_000, None, id="deeply-nested"),
        ('["unclosed]', None),
        ('["a"] trailing', None),
        ('{"a": "b"}', None),
        ("plain text", None),
    ],
)
def test_parse_plain_string_list(text: str, expected: list[str] | None) -> None:
    from plugin.writer.html_import_prep import parse_plain_string_list

    assert parse_plain_string_list(text) == expected


def test_tag_dropped_css_wraps_only_raised_and_lowered_spans():
    from plugin.writer.html_import_prep import tag_dropped_css

    raw = (
        '<p>10<span style="vertical-align:super; font-size:58%">t<span style="color:red">h</span></span> R&D &amp;<br/>'
        '<span style="font-size:8pt; vertical-align: sub">2</span><span class="x"/><span>plain</span></p>'
    )
    assert tag_dropped_css(raw, "n1") == (
        '<p>10<sup><span style="vertical-align:super; font-size:58%">t<span style="color:red">h</span></span>[[WA-ESC:n1:e58:2]]</sup> R&D &amp;<br/>'
        '<sub><span style="font-size:8pt; vertical-align: sub">2</span></sub><span class="x"/><span>plain</span></p>',
        True,
    )
    baseline = '<p><span style="vertical-align:baseline">x</span></p>'
    assert tag_dropped_css(baseline, "n1") == (baseline, False)


def test_tag_dropped_css_names_a_size_only_for_text_it_can_count():
    from plugin.writer.html_import_prep import tag_dropped_css

    for content, expected_len in (("b<br/>c", 3), (" 1", 2), ("1 ", 2), (" ", 1), ("a\tb", 3)):
        out, marked = tag_dropped_css(f'<p>a<span style="vertical-align:super; font-size:58%">{content}</span></p>', "n1")
        assert marked and f"[[WA-ESC:n1:e58:{expected_len}]]</sup>" in out, (content, out)
    # A leading space at block start or after another space is dropped by StarWriter, so leave it out of the count.
    assert "[[WA-ESC:n1:e58:1]]</sup>" in tag_dropped_css('<p><span style="vertical-align:super; font-size:58%"> 1</span></p>', "n1")[0]
    assert "[[WA-ESC:n1:e58:1]]</sup>" in tag_dropped_css('<p>a <span style="vertical-align:super; font-size:58%"> 1</span></p>', "n1")[0]
    for content in ("a  b", "[[WA-TAB:n1]]"):
        out, marked = tag_dropped_css(f'<p>a<span style="vertical-align:super; font-size:58%">{content}</span></p>', "n1")
        assert not marked and out.count("<sup>") == out.count("</sup>") == 1, out
    for size in ("0%", "150%", "8pt"):
        assert not tag_dropped_css(f'<p><span style="vertical-align:super; font-size:{size}">1</span></p>', "n1")[1], size
    assert "[[WA-ESC:n1:e58:1]]</sup>" in tag_dropped_css('<P><SPAN STYLE="VERTICAL-ALIGN: SUPER; FONT-SIZE: 58%">x</SPAN></P>', "n1")[0]
    unclosed = tag_dropped_css('<p><span style="vertical-align:super">x</p><p>next</p>', "n1")[0]
    assert unclosed.endswith("x</sup></p><p>next</p>"), unclosed


def test_tag_dropped_css_marks_hidden_text_underline_kinds_and_blocks():
    from plugin.writer.html_import_prep import tag_dropped_css

    hidden = '<p>Shown <span style="display:none">secret</span> words.</p>'
    assert tag_dropped_css(hidden, "n1") == (
        '<p>Shown <span style="display:none">secret</span>[[WA-ESC:n1:h:6]] words.</p>',
        True,
    )
    double = '<p><span style="text-decoration:underline; text-decoration-style:double">reason</span></p>'
    assert tag_dropped_css(double, "n1") == (
        '<p><span style="text-decoration:underline; text-decoration-style:double">reason</span>[[WA-ESC:n1:u2:6]]</p>',
        True,
    )
    both = '<p><span style="display:none; text-decoration:underline; text-decoration-style:double">both</span></p>'
    assert tag_dropped_css(both, "n1") == (
        '<p><span style="display:none; text-decoration:underline; text-decoration-style:double">both</span>[[WA-ESC:n1:h,u2:4]]</p>',
        True,
    )
    block = '<h1 style="text-decoration:underline; text-decoration-thickness:2px">PARTIES:</h1>'
    assert tag_dropped_css(block, "n1") == (
        '<h1 style="text-decoration:underline">PARTIES:[[WA-ESC:n1:u12:8]]</h1>',
        True,
    )
    nested = '<p style="text-decoration:underline; text-decoration-style:double">a<span style="display:none">b</span>c</p>'
    assert tag_dropped_css(nested, "n1") == (
        '<p style="text-decoration:underline; text-decoration-style:double">a<span style="display:none">b</span>[[WA-ESC:n1:h:1]]c[[WA-ESC:n1:u2:3]]</p>',
        True,
    )
    unstruck_double = '<p><span style="text-decoration:none; text-decoration:underline; text-decoration-style:double">waived</span></p>'
    assert tag_dropped_css(unstruck_double, "n1") == (
        '<p><span style="text-decoration:none; text-decoration:underline; text-decoration-style:double">waived</span>[[WA-ESC:n1:u2:6]]</p>',
        True,
    )
    plain_in_thick = '<p style="text-decoration:underline; text-decoration-thickness:2px">a <span style="text-decoration:underline">b</span> c</p>'
    assert tag_dropped_css(plain_in_thick, "n1") == (
        '<p style="text-decoration:underline">a <span style="text-decoration:underline">b</span>[[WA-ESC:n1:u1:1]] c[[WA-ESC:n1:u12:5]]</p>',
        True,
    )
    visible_in_hidden = '<p style="display:none">Top of <span style="display:true">Form</span> now</p>'
    assert tag_dropped_css(visible_in_hidden, "n1") == (
        '<p style="display:none">Top of <span style="display:true">Form</span>[[WA-ESC:n1:v:4]] now[[WA-ESC:n1:h:15]]</p>',
        True,
    )
    # Thickness below the bold threshold still gets stripped so StarWriter cannot read it as text-indent.
    assert tag_dropped_css('<p><span style="text-decoration:underline; text-decoration-thickness:1px">ok</span></p>', "n1") == (
        '<p><span style="text-decoration:underline">ok</span></p>',
        False,
    )
    sup_in_hidden = '<p style="display:none">This 25<span style="vertical-align:super; font-size:58%">th</span> Day</p>'
    assert tag_dropped_css(sup_in_hidden, "n1") == (
        '<p style="display:none">This 25<sup><span style="vertical-align:super; font-size:58%">th</span>[[WA-ESC:n1:e58:2]]</sup> Day[[WA-ESC:n1:h:13]]</p>',
        True,
    )
    # Spaces split across a tag still collapse on import, so refuse to mark them.
    for split_space in (
        '<p>Z<span style="display:none">a <b> b</b></span> y</p>',
        '<p>Z<span style="display:none">a<br> <b> b</b></span> y</p>',
    ):
        assert tag_dropped_css(split_space, "n1") == (split_space, False), split_space
    # Quoted '>' inside an attribute is not counted as text.
    quoted_gt = '<p>Zq<span style="display:none">a<a title="x>y" href="http://e.com">bc</a></span> y</p>'
    assert tag_dropped_css(quoted_gt, "n1") == (
        '<p>Zq<span style="display:none">a<a title="x>y" href="http://e.com">bc</a></span>[[WA-ESC:n1:h:3]] y</p>',
        True,
    )
    # Bare link inside a double-underlined paragraph gets u1 so it keeps its single underline.
    link_in_double = '<p style="text-decoration:underline; text-decoration-style:double">See <a href="http://e.com">site</a> now</p>'
    assert tag_dropped_css(link_in_double, "n1") == (
        '<p style="text-decoration:underline; text-decoration-style:double">See <a href="http://e.com">site</a>[[WA-ESC:n1:u1:4]] now[[WA-ESC:n1:u2:12]]</p>',
        True,
    )
    # display:none!important without a space still marks hidden text.
    bang_hidden = '<p>Z<span style="display:none!important">ab</span></p>'
    assert tag_dropped_css(bang_hidden, "n1") == (
        '<p>Z<span style="display:none!important">ab</span>[[WA-ESC:n1:h:2]]</p>',
        True,
    )
    # A trailing space inside a marked span drops the one space right after the token.
    both_spaces = '<p>A <span style="text-decoration:underline; text-decoration-style:double">ab </span> cd</p>'
    assert tag_dropped_css(both_spaces, "n1") == (
        '<p>A <span style="text-decoration:underline; text-decoration-style:double">ab </span>[[WA-ESC:n1:u2:3]]cd</p>',
        True,
    )
    for plain in (
        '<p><span style="text-decoration:underline">ok</span></p>',
        '<p><span style="text-decoration:underline; text-decoration-style:solid">ok</span></p>',
        '<p><span style="text-decoration:line-through; text-decoration-style:wavy">ok</span></p>',
        '<p style="display:block">ok</p>',
    ):
        assert tag_dropped_css(plain, "n1") == (plain, False), plain


def test_tag_dropped_css_marks_text_transform_none_and_nested_case():
    from plugin.writer.html_import_prep import tag_dropped_css

    none = '<p style="text-transform:none">Hello world</p>'
    assert tag_dropped_css(none, "n1") == (
        '<p style="text-transform:none">Hello world[[WA-ESC:n1:n:11]]</p>',
        True,
    )
    nested = (
        '<p style="text-transform:none">Hello <span style="font-variant:small-caps">World</span>'
        ' and <span style="text-transform:uppercase">Now</span></p>'
    )
    assert tag_dropped_css(nested, "n1") == (
        '<p style="text-transform:none">Hello <span style="font-variant:small-caps">World</span>'
        '[[WA-ESC:n1:c4:5]] and <span style="text-transform:uppercase">Now</span>'
        '[[WA-ESC:n1:c1:3]][[WA-ESC:n1:n:19]]</p>',
        True,
    )
    last_none = '<p style="text-transform:uppercase; text-transform:none">Plain</p>'
    assert tag_dropped_css(last_none, "n1") == (
        '<p style="text-transform:uppercase; text-transform:none">Plain[[WA-ESC:n1:n:5]]</p>',
        True,
    )
    # StarWriter already applies uppercase, so a paragraph that is not set back to none needs no token.
    upper = '<p style="text-transform:uppercase">Caps</p>'
    assert tag_dropped_css(upper, "n1") == (upper, False)
    nested_inner = (
        '<p style="text-transform:none">a <span style="font-variant:small-caps">Small '
        '<span style="text-transform:uppercase">up</span></span> b</p>'
    )
    assert tag_dropped_css(nested_inner, "n1") == (
        '<p style="text-transform:none">a <span style="font-variant:small-caps">Small '
        '<span style="text-transform:uppercase">up</span>[[WA-ESC:n1:c1:2]]</span>'
        '[[WA-ESC:n1:c4:8]] b[[WA-ESC:n1:n:12]]</p>',
        True,
    )
    # Small caps and text-transform:none are separate properties; small caps must stay.
    same_tag = '<p>x <span style="font-variant:small-caps; text-transform:none">Small</span> y</p>'
    assert tag_dropped_css(same_tag, "n1") == (same_tag, False)
    inline_case = (
        '<p style="text-transform:none">a <b style="text-transform:uppercase">Bold</b> '
        '<a href="http://x.y/" style="font-variant:small-caps">link</a> z</p>'
    )
    assert tag_dropped_css(inline_case, "n1") == (
        '<p style="text-transform:none">a <b style="text-transform:uppercase">Bold</b>'
        '[[WA-ESC:n1:c1:4]] <a href="http://x.y/" style="font-variant:small-caps">link</a>'
        '[[WA-ESC:n1:c4:4]] z[[WA-ESC:n1:n:13]]</p>',
        True,
    )


def test_tag_dropped_css_drops_only_white_space_that_import_collapses():
    from plugin.writer.html_import_prep import tag_dropped_css

    span, token = '<span style="display:none">a </span>', "[[WA-ESC:n1:h:2]]"
    for after, expected in (
        ("&amp; b", "&amp; b"),
        ("&#38; b", "&#38; b"),
        ("<br/> b", "<br/> b"),
        (" b", "b"),
        ("<b> b</b>", "<b>b</b>"),
        ("  b", "b"),
        ("\n b", "b"),
        ("\n\t\tb", "b"),
        ("\tb", "\tb"),
        (" <b> b</b>", "<b>b</b>"),
        ("<code> b</code>", "<code>b</code>"),
        ("<del> b</del>", "<del>b</del>"),
        ("</p><p> b", "</p><p> b"),
    ):
        assert tag_dropped_css(f"<p>{span}{after}</p>", "n1")[0] == f"<p>{span}{token}{expected}</p>", after
    assert tag_dropped_css(f"<pre>{span} b</pre>", "n1")[0] == f"<pre>{span}{token} b</pre>"
    assert (
        tag_dropped_css('<p>Z <code>x</code><span style="display:none"> b</span> y</p>', "n1")[0]
        == '<p>Z <code>x</code><span style="display:none"> b</span>[[WA-ESC:n1:h:2]] y</p>'
    )
    long_href = "http://x.org/?" + "q" * 1000
    assert (
        tag_dropped_css(f'<p>{span}<a href="{long_href}"> b</a></p>', "n1")[0]
        == f'<p>{span}{token}<a href="{long_href}">b</a></p>'
    )


def test_hold_run_starts_marks_only_formatted_runs_that_start_with_a_space_or_punctuation():
    from plugin.writer.html_import_prep import empty_paragraph_token, hold_run_starts

    tok = empty_paragraph_token("n1")
    out, held = hold_run_starts(
        '<p>\u201cA\u201d <b>\u201cB</b> <span style="color:red"> \u2013 C</span><span style="x">D\u201d</span><i> E</i></p>', "n1"
    )
    assert held
    assert out == (
        f'<p>\u201cA\u201d <b>{tok}\u201cB</b> <span style="color:red"> {tok}\u2013 C</span><span style="x">D\u201d</span><i>{tok} E</i></p>'
    )
    for dropped_space in ('<p style="x"> A</p>', '<p>A <b> B</b></p>', '<p><b> </b></p>', '<li style="x"> <p>A</p></li>'):
        assert hold_run_starts(dropped_space, "n1") == (dropped_space, False)
    for behind_bookmark in ('<p>x<a id="m"/><b>\u201cB</b></p>', '<p>x<a id="m"></a><i><b>\u201cB</b></i></p>'):
        assert hold_run_starts(behind_bookmark, "n1") == (behind_bookmark, False)
    assert hold_run_starts('<p><span style="font-family:Segoe UI Symbol">\u2610</span> Yes</p>', "n1") == (
        f'<p><span style="font-family:Segoe UI Symbol">{tok}\u2610</span> Yes</p>',
        True,
    )
    for ch in "\u20ac\u2122\u2116":
        assert hold_run_starts(f"<b>{ch}5</b>", "n1") == (f"<b>{tok}{ch}5</b>", True), ch


def test_normalize_css_page_breaks():
    from plugin.writer.html_import_prep import normalize_css_page_breaks

    assert normalize_css_page_breaks('<p style="break-before: page">A</p>') == (
        '<p style="page-break-before:always">A</p>'
    )
    assert normalize_css_page_breaks('<h2 style="margin-left:2cm; break-after:page">B</h2>') == (
        '<h2 style="margin-left:2cm; page-break-after:always">B</h2>'
    )
    assert normalize_css_page_breaks("<p style='BREAK-BEFORE : PAGE'>C</p>") == (
        "<p style='page-break-before:always'>C</p>"
    )
    assert normalize_css_page_breaks('<p style = "break-before:page">S</p>') == (
        '<p style = "page-break-before:always">S</p>'
    )
    assert normalize_css_page_breaks("<p style=break-before:page>A</p>") == (
        "<p style=page-break-before:always>A</p>"
    )
    # Prose text, non-style attributes, URLs inside style, legacy syntax, and non-page values stay untouched.
    prose = "<p>Use break-before: page and break-after: page in CSS.</p>"
    assert normalize_css_page_breaks(prose) == prose
    alt_attr = """<img alt="Use style='break-before:page'" src="x">"""
    assert normalize_css_page_breaks(alt_attr) == alt_attr
    assert normalize_css_page_breaks(
        """<p style="background-image:url('https://e.invalid/break-before:page');break-after:page">x</p>"""
    ) == """<p style="background-image:url('https://e.invalid/break-before:page');page-break-after:always">x</p>"""
    legacy = '<p style="page-break-before: always; break-before: avoid-page">D</p>'
    assert normalize_css_page_breaks(legacy) == legacy
