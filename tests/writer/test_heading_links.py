# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Tests for plugin.writer.heading_links."""

from __future__ import annotations

from plugin.writer import heading_links


def test_resolve_heading_links_exact_match_and_quote_preservation() -> None:
    """Exact heading matches rewrite to |outline with the original quote character and HTML escape."""
    content = '<p><a href="#Section &amp; Notes">Link 1</a> <a href=\'#Section &amp; Notes\'>Link 2</a></p>'
    headings = ["Section & Notes"]
    rewritten, diags = heading_links.resolve_heading_links(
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
    rewritten, diags = heading_links.resolve_heading_links(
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
    rewritten, diags = heading_links.resolve_heading_links(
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
    rewritten, diags = heading_links.resolve_heading_links(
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
    rewritten, diags = heading_links.resolve_heading_links(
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
    rewritten, diags = heading_links.resolve_heading_links(
        content,
        headings,
        is_bookmark=lambda _name: False,
    )
    assert rewritten == content
    assert len(diags) == 1
    assert diags[0]["code"] == heading_links.LINK_TARGET_NOT_FOUND
    assert diags[0]["link_target"] == "#missing"


def test_resolve_heading_links_entity_in_id_exempted() -> None:
    """id attribute containing entities matches decoded fragment without warning."""
    content = '<h2 id="a&amp;b">Title</h2><p><a href="#a&amp;b">Link</a></p>'
    rewritten, diags = heading_links.resolve_heading_links(
        content,
        [],
        is_bookmark=lambda _name: False,
    )
    assert diags == []
    assert rewritten == content


def test_resolve_heading_links_data_id_not_matched_as_id() -> None:
    """data-id or data-name attributes are not mistaken for target id/name."""
    content = '<p data-id="target" data-name="target"><a href="#target">Link</a></p>'
    rewritten, diags = heading_links.resolve_heading_links(
        content,
        [],
        is_bookmark=lambda _name: False,
    )
    assert rewritten == content
    assert len(diags) == 1
    assert diags[0]["code"] == heading_links.LINK_TARGET_NOT_FOUND
    assert diags[0]["link_target"] == "#target"


def test_resolve_heading_links_deduplicates_encoded_and_plain_fragment() -> None:
    """Distinct encoded representations of the same target fragment deduplicate to one warning."""
    content = '<p><a href="#My%20Heading">Link 1</a> and <a href="#My Heading">Link 2</a></p>'
    rewritten, diags = heading_links.resolve_heading_links(
        content,
        [],
        is_bookmark=lambda _name: False,
    )
    assert rewritten == content
    assert len(diags) == 1
    assert diags[0]["link_target"] == "#My Heading"


def test_resolve_heading_links_case_insensitive_unique_match():
    from plugin.writer.heading_links import resolve_heading_links

    out, diags = resolve_heading_links(
        '<p><a href="#getting started">go</a></p>',
        ["Getting Started"],
        is_bookmark=lambda _name: False,
    )
    assert out == '<p><a href="#Getting Started|outline">go</a></p>'
    assert diags == []


def test_resolve_heading_links_export_anchor_id():
    from plugin.writer.heading_links import resolve_heading_links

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
    from plugin.writer.heading_links import resolve_heading_links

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
    from plugin.writer.heading_links import resolve_heading_links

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
    from plugin.writer.heading_links import resolve_heading_links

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
    from plugin.writer.heading_links import resolve_heading_links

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
    from plugin.writer.heading_links import resolve_heading_links

    _out, diags = resolve_heading_links(
        '<p><a href="#Getting Startd">go</a></p>',
        ["Getting Started"],
        is_bookmark=lambda _name: False,
    )
    assert len(diags) == 1
    assert 'Closest headings: "Getting Started"' in diags[0]["message"]


def test_resolve_heading_links_caps_closest_heading_suggestions():
    from plugin.writer.heading_links import resolve_heading_links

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
    from plugin.writer.heading_links import resolve_heading_links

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
