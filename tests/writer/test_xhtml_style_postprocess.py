# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Pure pytest unit tests (no LibreOffice) for the XHTML style post-process pipeline.
# Fixtures mirror the real "XHTML Writer File" output captured from LibreOffice.
import pytest

from plugin.writer.xhtml_style_postprocess import (
    parse_fodt_autostyles,
    compact_lo_style_name,
    decode_lo_css_class_suffix,
    parse_style_block,
    xhtml_to_semantic_html,
)

# Faithful slice of real LO XHTML export (see docs/writer/html-style-model-plan.md, Phase 0).
# P1 = Standard + a bold child span; P2 = Standard + whole-paragraph center+red overrides.
REFERENCE_XHTML = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" lang="en-US">
<head>
<style>
    table { border-collapse:collapse; }
    h1, h2, h3, h4, h5, h6 { clear:both;}
    .paragraph-Caption{ font-size:12pt; font-family:'Liberation Serif'; writing-mode:horizontal-tb; direction:ltr;margin-top:0.0835in; margin-bottom:0.0835in; font-style:italic; }
    .paragraph-Heading_20_1{ font-size:18pt; margin-bottom:0.0835in; margin-top:0.1665in; font-family:'Liberation Sans'; writing-mode:horizontal-tb; direction:ltr;font-weight:bold; }
    .paragraph-P1{ font-size:12pt; font-family:'Liberation Serif'; writing-mode:horizontal-tb; direction:ltr;font-weight:normal; }
    .paragraph-P2{ font-size:12pt; font-family:'Liberation Serif'; writing-mode:horizontal-tb; direction:ltr;text-align:center ! important; color:#ff0000; }
    .paragraph-Standard{ font-size:12pt; font-family:'Liberation Serif'; writing-mode:horizontal-tb; direction:ltr;}
    .paragraph-Table_20_Contents{ font-size:12pt; font-family:'Liberation Serif'; writing-mode:horizontal-tb; direction:ltr;}
    .paragraph-Text_20_body{ font-size:12pt; font-family:'Liberation Serif'; writing-mode:horizontal-tb; direction:ltr;margin-top:0in; margin-bottom:0.0972in; line-height:115%; }
    .text-T1{ font-weight:bold; }
</style>
</head>
<body dir="ltr" style="max-width:8.2681in;">
<h1 class="paragraph-Heading_20_1"><a id="a__Big_Title"><span/></a>Big Title</h1>
<p class="paragraph-Caption">Figure 1 caption</p>
<p class="paragraph-Text_20_body">A normal text body paragraph.</p>
<p class="paragraph-P1">normal <span class="text-T1">BOLD</span> end</p>
<p class="paragraph-P2">centered red whole paragraph</p>
<p class="paragraph-Standard">plain standard tail</p>
<table border="0" class="table-Table1"><tr><td class="cell-Table1_A1">
<p class="paragraph-Table_20_Contents">MinerU</p>
</td><td class="cell-Table1_B1"><p class="paragraph-Table_20_Contents"> </p></td></tr></table>
<p class="paragraph-Standard"> </p></body>
</html>"""


# --- small helpers ---------------------------------------------------------

def test_decode_lo_css_class_suffix():
    assert decode_lo_css_class_suffix("Heading_20_1") == "Heading 1"
    assert decode_lo_css_class_suffix("Text_20_body") == "Text body"
    assert decode_lo_css_class_suffix("Table_20_Contents") == "Table Contents"
    assert decode_lo_css_class_suffix("Caption") == "Caption"
    assert decode_lo_css_class_suffix("Standard") == "Standard"
    assert decode_lo_css_class_suffix("Note_2019_s") == "Note\u2019s"
    assert decode_lo_css_class_suffix(b"") == ""
    assert decode_lo_css_class_suffix(None) == ""


def test_compact_lo_style_name():
    assert compact_lo_style_name("Heading 1") == "Heading1"
    assert compact_lo_style_name("Text body") == "Textbody"
    assert compact_lo_style_name("Standard") == "Standard"
    assert compact_lo_style_name(0) == ""
    assert compact_lo_style_name(None) == ""


def test_parse_style_block_extracts_class_declarations():
    raw, norm = parse_style_block(REFERENCE_XHTML)
    assert raw["text-T1"] == "font-weight:bold"
    assert "font-style:italic" in raw["paragraph-Caption"]
    # Fingerprint is order-independent; P1 (Standard + font-weight:normal) != Standard.
    assert norm["paragraph-P1"] != norm["paragraph-Standard"]


# --- full pipeline ---------------------------------------------------------

def test_named_styles_become_compact_data_lo_style():
    out = xhtml_to_semantic_html(REFERENCE_XHTML)
    assert 'data-lo-style="Heading1"' in out, out
    assert 'data-lo-style="Caption"' in out, out
    assert 'data-lo-style="Textbody"' in out, out
    assert 'data-lo-style="Standard"' in out, out


def test_char_override_inlined_no_synthetic_classes_leak():
    out = xhtml_to_semantic_html(REFERENCE_XHTML)
    assert "font-weight:bold" in out, out
    assert "paragraph-" not in out, out
    assert "text-T" not in out, out


def test_autostyle_paragraphs_omit_data_lo_style():
    """P1/P2 (Standard + direct overrides) don't fingerprint-match a named rule -> omitted.

    The write path treats a missing data-lo-style as the default body style, so this still
    round-trips for Standard. The char override (bold) survives via the inline span."""
    out = xhtml_to_semantic_html(REFERENCE_XHTML)
    # The "normal BOLD end" paragraph (P1) must carry no data-lo-style but keep the bold span.
    line = next(ln for ln in out.splitlines() if "BOLD" in ln)
    assert "data-lo-style" not in line, line
    assert "font-weight:bold" in line, line


def test_trailing_empty_paragraph_dropped():
    import re
    out = xhtml_to_semantic_html(REFERENCE_XHTML)
    # The trailing ghost <p ...> </p> LO appends is gone; the last real block is the table.
    assert out.rstrip().endswith("</table>"), out
    assert re.search(r"<p\b[^>]*>(?:\s|&nbsp;)*</p>\s*$", out) is None, out
    # The empty cell paragraph INSIDE the table is structural and legitimately kept.
    assert "MinerU" in out, out


def test_table_preserved_cell_classes_stripped():
    out = xhtml_to_semantic_html(REFERENCE_XHTML)
    assert "<table" in out, out
    assert "MinerU" in out, out
    # Order: heading before the table, the table, the standard tail before it.
    i_head = out.index('data-lo-style="Heading1"')
    i_table = out.lower().index("<table")
    assert i_head < i_table, out
    # No paragraph-* leaks from cells either.
    assert "paragraph-" not in out, out


# --- autostyle fingerprint resolution (positive + ambiguous) ---------------

_FINGERPRINT_XHTML = """<html><head><style>
.paragraph-Quotations{ margin-left:0.5in; font-style:italic; }
.paragraph-P7{ font-style:italic; margin-left:0.5in; }
</style></head><body>
<p class="paragraph-P7">quoted clause</p>
</body></html>"""


def test_autostyle_uniquely_matching_named_rule_resolves():
    """P7's CSS equals Quotations' (order-independent) -> resolve to that named token."""
    out = xhtml_to_semantic_html(_FINGERPRINT_XHTML)
    assert 'data-lo-style="Quotations"' in out, out


_AMBIGUOUS_XHTML = """<html><head><style>
.paragraph-Foo{ font-style:italic; }
.paragraph-Bar{ font-style:italic; }
.paragraph-P9{ font-style:italic; }
</style></head><body>
<p class="paragraph-P9">ambiguous</p>
</body></html>"""


def test_autostyle_ambiguous_match_omitted():
    """Two named rules share the autostyle's CSS -> omit (do not guess)."""
    out = xhtml_to_semantic_html(_AMBIGUOUS_XHTML)
    assert "data-lo-style" not in out, out
    assert "paragraph-" not in out, out


# --- Issue 1: whole-paragraph direct overrides are REPORTED (read-only), not applied ---

_FODT_OVERRIDES = """<office:document>
 <style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard">
  <style:text-properties fo:font-size="12pt" style:font-name="Times New Roman"/>
 </style:style>
 <style:style style:name="P2" style:family="paragraph" style:parent-style-name="Standard">
  <style:paragraph-properties fo:margin-left="3.25cm" fo:text-indent="0cm" fo:text-align="start"/>
 </style:style>
 <style:style style:name="Standard" style:family="paragraph">
  <style:paragraph-properties fo:margin-left="0cm"/>
 </style:style>
</office:document>"""


def test_extract_autostyle_overrides_reads_only_the_direct_values():
    """A flat-ODF automatic style lists exactly what was set on top of its parent."""
    out = parse_fodt_autostyles(_FODT_OVERRIDES)[1]
    assert out["P2"] == "margin-left:3.25cm; text-indent:0cm; text-align:left"  # ODF 'start' -> CSS
    assert out["P1"] == "font-family:Times New Roman; font-size:12pt"
    assert "Standard" not in out  # named styles are not overrides


def test_whole_paragraph_override_is_reported_from_the_fodt_map():
    """The paragraph geometry AND its hand-set font reach the agent via data-lo-para --
    without it an indented block quote is indistinguishable from body text."""
    out = xhtml_to_semantic_html(REFERENCE_XHTML, None, parse_fodt_autostyles(_FODT_OVERRIDES)[1])
    line = next(ln for ln in out.splitlines() if "centered red whole paragraph" in ln)
    assert 'data-lo-para="margin-left:3.25cm; text-indent:0cm; text-align:left"' in line, line
    body = next(ln for ln in out.splitlines() if "normal " in ln and "BOLD" in ln)
    assert 'data-lo-para="font-family:Times New Roman; font-size:12pt"' in body, body


def test_no_para_override_reported_without_the_fodt_map():
    """The XHTML rule for an autostyle is FLATTENED (base + override merged, and no rule is emitted
    for the base at all), so with no sidecar nothing is reported rather than a guess."""
    out = xhtml_to_semantic_html(REFERENCE_XHTML)
    assert "data-lo-para" not in out, out


# Issue-1-style FODT: P2 is center + red (matches REFERENCE_XHTML's "centered red" paragraph).
_FODT_CENTER_RED = """<office:document>
 <style:style style:name="P2" style:family="paragraph" style:parent-style-name="Standard">
  <style:paragraph-properties fo:text-align="center"/>
  <style:text-properties fo:color="#ff0000"/>
 </style:style>
</office:document>"""


def test_fodt_fo_color_appears_in_data_lo_para():
    """fo:color was missing from the override map, so paragraph-level red never appeared in
    data-lo-para (char spans could still show colour). Map it so Issue-1 center+red is honest."""
    overrides = parse_fodt_autostyles(_FODT_CENTER_RED)[1]
    assert overrides["P2"] == "text-align:center; color:#ff0000"
    out = xhtml_to_semantic_html(REFERENCE_XHTML, None, overrides)
    line = next(ln for ln in out.splitlines() if "centered red whole paragraph" in ln)
    assert 'data-lo-para="text-align:center; color:#ff0000"' in line, line


_FODT_QUOTED_FONT = """<office:document>
 <style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard">
  <style:text-properties style:font-name="Times &quot;Special&quot;"/>
 </style:style>
</office:document>"""


def test_quoted_font_name_emits_well_formed_data_lo_para():
    """ODF unescapes a font name containing \"; emit must html.escape(..., quote=True) or the
    quoted attribute closes early and the tag is not well-formed."""
    from html.parser import HTMLParser

    overrides = parse_fodt_autostyles(_FODT_QUOTED_FONT)[1]
    assert overrides["P1"] == 'font-family:Times "Special"'
    out = xhtml_to_semantic_html(REFERENCE_XHTML, None, overrides)
    line = next(ln for ln in out.splitlines() if "normal " in ln and "BOLD" in ln)
    assert "font-family:Times &quot;Special&quot;" in line, line

    class _AttrCatcher(HTMLParser):
        def __init__(self):
            super().__init__()
            self.para = None

        def handle_starttag(self, tag, attrs):
            if tag == "p" and self.para is None:
                for key, value in attrs:
                    if key == "data-lo-para":
                        self.para = value

    parser = _AttrCatcher()
    parser.feed(line)
    assert parser.para == 'font-family:Times "Special"', parser.para


def test_quoted_style_name_emits_well_formed_data_lo_style():
    inp = (
        "<html><head><style>.paragraph-A_22_B_22_{font-style:italic;}</style></head>"
        '<body><p class="paragraph-A_22_B_22_">x</p></body></html>'
    )
    out = xhtml_to_semantic_html(inp)
    assert 'data-lo-style="A&quot;B&quot;"' in out
    from plugin.writer.html_import_styles import extract_block_lo_styles
    assert extract_block_lo_styles(out)[1] == ['A"B"']


# --- Issue 2: token collision (two styles compacting to the same token) -------

_COLLISION_XHTML = """<html><head><style>
.paragraph-Heading_20_1{ font-size:18pt; font-weight:bold; }
.paragraph-Heading1{ font-size:14pt; color:#0000ff; }
</style></head><body>
<p class="paragraph-Heading_20_1">spaced heading</p>
<p class="paragraph-Heading1">literal heading</p>
</body></html>"""


def test_div_is_a_transparent_container_on_read():
    """`<div>` is not a styleable block (symmetric with the write path): a wrapper passes
    through and the inner <p> still gets its token. Guards the read/write div symmetry."""
    from plugin.writer.xhtml_style_postprocess import BLOCK_TAGS
    assert "div" not in BLOCK_TAGS
    xhtml = ('<html><head><style>.paragraph-Caption{ font-style:italic; }</style></head>'
             '<body><div><p class="paragraph-Caption">x</p></div></body></html>')
    out = xhtml_to_semantic_html(xhtml)
    assert '<div>' in out, out                       # wrapper preserved verbatim
    assert 'data-lo-style="Caption"' in out, out      # token landed on the <p>, not the <div>
    assert "data-lo-style" not in out.split("<p", 1)[0], out  # nothing on the <div> itself
    assert "paragraph-" not in out, out


def test_colliding_tokens_are_omitted_on_read():
    """`Heading 1` and a literal `Heading1` both compact to `Heading1` -> ambiguous -> omit both
    (the write path could not tell them apart). Issue 2 read side."""
    out = xhtml_to_semantic_html(_COLLISION_XHTML)
    assert "data-lo-style" not in out, out
    assert "paragraph-" not in out, out
    assert "spaced heading" in out and "literal heading" in out, out


# --- FODT autostyle-parent recovery (fixes the write->read round-trip wall) -----

_FODT = (
    "<office:automatic-styles>"
    '<style:style style:name="P1" style:family="paragraph" style:parent-style-name="Caption"/>'
    '<style:style style:name="P2" style:family="paragraph" style:parent-style-name="Text_20_body"/>'
    '<style:style style:name="T1" style:family="text"/>'
    "</office:automatic-styles>"
)


def test_extract_autostyle_parents_from_fodt():
    assert parse_fodt_autostyles(_FODT)[0] == {"P1": "Caption", "P2": "Text_20_body"}


# XHTML where P1 (a Caption-derived autostyle, as produced after a StarWriter import) carries
# extra direct char props, so its CSS matches NO named rule -> fingerprint fails (the wall).
_AUTOSTYLE_NO_NAMED_MATCH_XHTML = """<html><head><style>
.paragraph-P1{ font-size:12pt; background-color:transparent; text-decoration:none ! important; }
.paragraph-Standard{ font-size:12pt; }
</style></head><body>
<p class="paragraph-P1">just a caption</p>
</body></html>"""


def test_fodt_parent_recovers_name_when_fingerprint_fails():
    # Without the FODT map: the autostyle resolves to nothing (the round-trip wall).
    assert "data-lo-style" not in xhtml_to_semantic_html(_AUTOSTYLE_NO_NAMED_MATCH_XHTML)
    # With the FODT parent map: the real name is recovered as a compact token.
    out = xhtml_to_semantic_html(_AUTOSTYLE_NO_NAMED_MATCH_XHTML, {"P1": "Caption"})
    assert 'data-lo-style="Caption"' in out, out
    assert "paragraph-P1" not in out, out


def test_fodt_parent_encoded_name_is_decoded_and_compacted():
    out = xhtml_to_semantic_html(_AUTOSTYLE_NO_NAMED_MATCH_XHTML, {"P1": "Text_20_body"})
    assert 'data-lo-style="Textbody"' in out, out  # decode _20_ -> space, then compact


def test_paragraph_div_holding_a_frame_gets_its_style():
    """LibreOffice exports a paragraph that holds a frame (an image) as <div class="paragraph-X">.
    It is one Writer paragraph, so it gets data-lo-style like a <p>; the frame's own <div> stays."""
    xhtml = ('<html><head><style>.paragraph-Standard { }</style></head><body>'
             '<div class="paragraph-Standard"><div class="graphic-fr1" id="Assinatura">'
             '<img src=""/></div>Pelotas.</div><div style="margin:0">x</div></body></html>')
    out = xhtml_to_semantic_html(xhtml)
    assert '<div data-lo-style="Standard">' in out, out
    assert 'class="graphic-fr1" id="Assinatura"' in out, out
    assert '<div style="margin:0">' in out, out


def test_xhtml_has_paragraph_autostyle():
    from plugin.writer.xhtml_style_postprocess import xhtml_has_paragraph_autostyle

    assert xhtml_has_paragraph_autostyle("<body><p class='paragraph-P1'>text</p></body>") is True
    assert xhtml_has_paragraph_autostyle("<body><p class='paragraph-P12'>text</p></body>") is True
    assert xhtml_has_paragraph_autostyle("<body><p class='paragraph-Standard'>text</p></body>") is False
    assert xhtml_has_paragraph_autostyle("<body><p class='paragraph-Heading_20_1'>text</p></body>") is False
    assert xhtml_has_paragraph_autostyle("<body><p class='paragraph-P1extra'>text</p></body>") is False
    assert xhtml_has_paragraph_autostyle("<head><style>.paragraph-P1 { color: red; }</style></head><body><p>text</p></body>") is False


def test_parse_fodt_autostyles_text_align_depends_on_generator_version():
    def make_fodt(generator_xml: str) -> str:
        return (
            f'<office:document>{generator_xml}'
            '<office:automatic-styles>'
            '<style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard">'
            '<style:paragraph-properties fo:text-align="start"/>'
            '</style:style>'
            '</office:automatic-styles></office:document>'
        )

    _p, ov_268 = parse_fodt_autostyles(make_fodt("<meta:generator>LibreOffice/26.8.0.0</meta:generator>"))
    assert ov_268["P1"] == "text-align:start"

    _p, ov_252 = parse_fodt_autostyles(make_fodt("<meta:generator>LibreOffice/25.2.1.0</meta:generator>"))
    assert ov_252["P1"] == "text-align:left"

    _p, ov_none = parse_fodt_autostyles(make_fodt(""))
    assert ov_none["P1"] == "text-align:left"


def test_xhtml_to_semantic_html_drops_image_title_text():
    cases = [
        '<p><span id="Image1"><img alt="ti" src="data:image/png;base64,AA=="/>ti</span>abc</p>',
        '<div id="Image1"><img alt="ti" src="data:image/png;base64,AA=="/>ti</div><p>abc</p>',
        '<h1><span id="Image1"><p><img alt="ti" src="data:image/png;base64,AA=="/></p>ti</span>abc</h1>',
        '<p><span id="Image1"><img alt="a &lt;b&gt; &amp; &quot;q&quot;" src="data:image/png;base64,AA=="/>a &lt;b&gt; &amp; "q"</span></p>',
        '<p><span id="Image1"><img alt="two&#10;lines" src="data:image/png;base64,AA=="/>two\nlines</span></p>',
    ]
    for body in cases:
        out = xhtml_to_semantic_html(f"<html><body>{body}</body></html>")
        assert "<img" in out
        assert "ti</span>abc" not in out
        assert "ti</div>" not in out
        assert 'alt="' in out
        assert "two\nlines</span>" not in out
        assert '"q"</span>' not in out

    kept = xhtml_to_semantic_html(
        '<html><body><p><span id="Image1"><img alt="ti" src="data:image/png;base64,AA=="/>other</span></p></body></html>'
    )
    assert "other</span>" in kept


def test_expand_tracked_deletions_no_deletions_or_single_block():
    from plugin.writer.xhtml_style_postprocess import expand_tracked_deletions

    assert expand_tracked_deletions("<office:body><office:text><text:p>a</text:p></office:text></office:body>") is None

    single = (
        '<office:body><office:text><text:tracked-changes>'
        '<text:changed-region text:id="ct1"><text:deletion><text:p>x</text:p></text:deletion></text:changed-region>'
        '</text:tracked-changes>'
        '<text:p>a<text:change text:change-id="ct1"/>b</text:p></office:text></office:body>'
    )
    assert expand_tracked_deletions(single) is None


def test_expand_tracked_deletions_ignores_change_comment():
    from plugin.writer.xhtml_style_postprocess import expand_tracked_deletions

    # A tracked deletion with a comment, as WriterAgent's review edits write it.
    commented = (
        '<office:body><office:text><text:tracked-changes>'
        '<text:changed-region text:id="ct1"><text:deletion><office:change-info>'
        '<dc:creator>WriterAgent</dc:creator><dc:date>2026-11-27T10:00:00</dc:date>'
        '<text:p>wa-review:s1:0</text:p></office:change-info>'
        '<text:p>one two</text:p></text:deletion></text:changed-region>'
        '</text:tracked-changes>'
        '<text:p>Alpha <text:change text:change-id="ct1"/>uno dos three.</text:p></office:text></office:body>'
    )
    assert expand_tracked_deletions(commented) is None


@pytest.mark.parametrize("nested_xml", [
    '<office:annotation><text:p>comment</text:p></office:annotation>',
    '<text:note text:note-class="footnote"><text:note-body><text:p>fn</text:p></text:note-body></text:note>',
    '<draw:frame><draw:text-box><text:p>box</text:p></draw:text-box></draw:frame>',
])
def test_expand_tracked_deletions_ignores_nested_paragraphs(nested_xml: str):
    from plugin.writer.xhtml_style_postprocess import expand_tracked_deletions

    single = (
        '<office:body><office:text><text:tracked-changes>'
        f'<text:changed-region text:id="ct1"><text:deletion><text:p>struck{nested_xml}</text:p></text:deletion></text:changed-region>'
        '</text:tracked-changes>'
        '<text:p>Keep <text:change text:change-id="ct1"/>rest</text:p></office:text></office:body>'
    )
    assert expand_tracked_deletions(single) is None

    two = (
        '<office:body><office:text><text:tracked-changes>'
        f'<text:changed-region text:id="ct1"><text:deletion><text:p>a{nested_xml}</text:p><text:p>b</text:p></text:deletion></text:changed-region>'
        '</text:tracked-changes>'
        '<text:p>Keep <text:change text:change-id="ct1"/>rest</text:p></office:text></office:body>'
    )
    out = expand_tracked_deletions(two)
    assert out is not None
    assert out.split("</text:tracked-changes>", 1)[1] == "<text:p>Keep </text:p><text:p>rest</text:p></office:text></office:body>"


def test_expand_tracked_deletions_three_blocks_reopens_span():
    from plugin.writer.xhtml_style_postprocess import expand_tracked_deletions

    three = (
        '<office:body><office:text><text:tracked-changes>'
        '<text:changed-region text:id="ct1"><text:deletion>'
        '<text:p text:style-name="P1">d1</text:p>'
        '<text:h text:style-name="H1">d2</text:h>'
        '<text:p text:style-name="P2">d3</text:p>'
        '</text:deletion></text:changed-region>'
        '</text:tracked-changes>'
        '<text:p text:style-name="P1">Start <text:span text:style-name="T1"><text:change text:change-id="ct1"/>Tail</text:span></text:p>'
        '</office:text></office:body>'
    )
    out = expand_tracked_deletions(three)
    assert out is not None
    assert out.split("</text:tracked-changes>", 1)[1] == (
        '<text:p text:style-name="P1">Start <text:span text:style-name="T1"></text:span></text:p>'
        '<text:h text:style-name="H1">\ufdd0<text:span text:style-name="T1"></text:span></text:h>'
        '<text:p text:style-name="P2"><text:span text:style-name="T1">Tail</text:span></text:p>'
        '</office:text></office:body>'
    )


def test_expand_tracked_deletions_list_item_drops_start_value_and_xml_id():
    from plugin.writer.xhtml_style_postprocess import expand_tracked_deletions

    list_fodt = (
        '<office:body><office:text><text:tracked-changes>'
        '<text:changed-region text:id="ct1"><text:deletion>'
        '<text:p>d1</text:p><text:p xml:id="p2">d2</text:p>'
        '</text:deletion></text:changed-region>'
        '</text:tracked-changes>'
        '<text:list><text:list-item text:start-value="3" xml:id="li1"><text:p>One<text:change text:change-id="ct1"/>Two</text:p></text:list-item></text:list>'
        '</office:text></office:body>'
    )
    out = expand_tracked_deletions(list_fodt)
    assert out is not None
    assert out.split("</text:tracked-changes>", 1)[1] == (
        '<text:list><text:list-item text:start-value="3" xml:id="li1"><text:p>One</text:p></text:list-item>'
        '<text:list-item><text:p>Two</text:p></text:list-item></text:list></office:text></office:body>'
    )


def test_expand_tracked_deletions_deleted_heading_keeps_start_value():
    from plugin.writer.xhtml_style_postprocess import expand_tracked_deletions

    fodt = (
        '<office:body><office:text><text:tracked-changes>'
        '<text:changed-region text:id="ct1"><text:deletion>'
        '<text:p>d1</text:p><text:h text:style-name="H1" text:start-value="5" xml:id="h5">d2</text:h>'
        '</text:deletion></text:changed-region>'
        '</text:tracked-changes>'
        '<text:p>Start <text:change text:change-id="ct1"/>Heading</text:p>'
        '</office:text></office:body>'
    )
    out = expand_tracked_deletions(fodt)
    assert out is not None
    assert out.split("</text:tracked-changes>", 1)[1] == (
        '<text:p>Start </text:p>'
        '<text:h text:style-name="H1" text:start-value="5">Heading</text:h>'
        '</office:text></office:body>'
    )


def test_expand_tracked_deletions_table_ignored_adjacent_changes_and_successor_format():
    from plugin.writer.xhtml_style_postprocess import expand_tracked_deletions

    fodt = (
        '<office:body><office:text><text:tracked-changes>'
        '<text:changed-region text:id="ct1"><text:format-change/><text:deletion>'
        '<text:p>d1</text:p><table:table><table:table-row><table:table-cell><text:p>cell</text:p></table:table-cell></table:table-row></table:table><text:p>d2</text:p>'
        '</text:deletion></text:changed-region>'
        '<text:changed-region text:id="ct2"><text:deletion>'
        '<text:p>e1</text:p><text:p>e2</text:p>'
        '</text:deletion></text:changed-region>'
        '</text:tracked-changes>'
        '<text:p>A<text:change text:change-id="ct1"/>B<text:change text:change-id="ct2"/>C</text:p>'
        '</office:text></office:body>'
    )
    out = expand_tracked_deletions(fodt)
    assert out is not None
    assert out.split("</text:tracked-changes>", 1)[1] == (
        '<text:p>A</text:p><text:p>B</text:p><text:p>C</text:p></office:text></office:body>'
    )


@pytest.mark.parametrize(
    "deletion, body, expected_body",
    [
        pytest.param(
            "<text:p>BB</text:p>",
            '<text:p><text:change text:change-id="ct1"/></text:p>',
            '<text:p>\ufdd0<text:change text:change-id="ct1"/></text:p>',
            id="single_block_whole_paragraph",
        ),
        pytest.param(
            "<text:p>BB</text:p><text:p/>",
            '<text:p><text:change text:change-id="ct1"/></text:p>',
            "<text:p>\ufdd0</text:p><text:p></text:p>",
            id="struck_then_real_blank",
        ),
        pytest.param(
            "<text:p/><text:p/>",
            '<text:p>BB<text:change text:change-id="ct1"/></text:p>',
            "<text:p>BB</text:p><text:p>\ufdd0</text:p>",
            id="backspace_on_blank",
        ),
        pytest.param(
            "<text:p>BB</text:p>",
            '<text:p><text:change text:change-id="ct1"/><draw:frame/></text:p>',
            None,
            id="live_draw_frame_unmarked",
        ),
        pytest.param(
            "<text:p>cell</text:p>",
            '<table:table><table:table-row><table:table-cell><text:p><text:change text:change-id="ct1"/></text:p></table:table-cell></table:table-row></table:table>',
            '<table:table><table:table-row><table:table-cell><text:p>\ufdd0<text:change text:change-id="ct1"/></text:p></table:table-cell></table:table-row></table:table>',
            id="struck_table_cell_paragraph",
        ),
        pytest.param(
            "<text:h>H1</text:h>",
            '<text:h><text:change text:change-id="ct1"/></text:h>',
            '<text:h>\ufdd0<text:change text:change-id="ct1"/></text:h>',
            id="whole_heading",
        ),
        pytest.param(
            '<text:p>S1</text:p><text:p><text:a xlink:href="#H|outline">S2</text:a></text:p><text:p>E</text:p>',
            '<text:p><text:a xlink:href="#H|outline"><text:change text:change-id="ct1"/>Live</text:a></text:p>',
            '<text:p>\ufdd0<text:a xlink:href="#H|outline"></text:a></text:p><text:p>\ufdd0<text:a xlink:href="#H|outline"></text:a></text:p><text:p><text:a xlink:href="#H|outline">Live</text:a></text:p>',
            id="struck_link_keeps_mark_outside_anchor",
        ),
    ],
)
def test_expand_tracked_deletions_marks_wholly_struck_blocks(deletion: str, body: str, expected_body: str | None):
    from plugin.writer.xhtml_style_postprocess import expand_tracked_deletions

    fodt = (
        "<office:body><office:text><text:tracked-changes>"
        f'<text:changed-region text:id="ct1"><text:deletion>{deletion}</text:deletion></text:changed-region>'
        f"</text:tracked-changes>{body}</office:text></office:body>"
    )
    out = expand_tracked_deletions(fodt)
    if expected_body is None:
        assert out is None
    else:
        assert out is not None
        assert out.split("</text:tracked-changes>", 1)[1] == f"{expected_body}</office:text></office:body>"


def test_expand_tracked_deletions_partial_deletion_in_live_link_keeps_single_anchor():
    from plugin.writer.xhtml_style_postprocess import expand_tracked_deletions

    fodt = (
        "<office:body><office:text><text:tracked-changes>"
        '<text:changed-region text:id="ct1"><text:deletion><text:p>BB</text:p></text:deletion></text:changed-region>'
        '<text:changed-region text:id="ct2"><text:deletion><text:p>dead </text:p></text:deletion></text:changed-region>'
        "</text:tracked-changes>"
        '<text:p><text:change text:change-id="ct1"/></text:p>'
        '<text:p><text:a xlink:href="#H|outline">Click <text:change text:change-id="ct2"/>here</text:a></text:p>'
        "</office:text></office:body>"
    )
    out = expand_tracked_deletions(fodt)
    assert out is not None
    body = out.split("</text:tracked-changes>", 1)[1]
    assert body == (
        '<text:p>\ufdd0<text:change text:change-id="ct1"/></text:p>'
        '<text:p><text:a xlink:href="#H|outline">Click <text:change text:change-id="ct2"/>here</text:a></text:p>'
        "</office:text></office:body>"
    )


def test_xhtml_to_semantic_html_deleted_mark():
    from plugin.writer.xhtml_style_postprocess import DELETED_MARK, xhtml_to_semantic_html

    raw_xhtml = (
        "<html><body>"
        '<p class="paragraph-Standard">Live</p>'
        f'<p class="paragraph-Standard">{DELETED_MARK}</p>'
        f'<h1 class="paragraph-Heading_20_1">{DELETED_MARK}</h1>'
        f'<ul><li><p class="paragraph-Standard">{DELETED_MARK}</p></li></ul>'
        f'<ul><li><p class="paragraph-Standard">KeptItem</p></li><li><p class="paragraph-Standard">{DELETED_MARK}</p></li></ul>'
        f'<table><tr><td><p class="paragraph-Standard">{DELETED_MARK}</p></td></tr></table>'
        f'<p class="paragraph-Standard">{DELETED_MARK}</p>'
        '<p class="paragraph-Standard">\xa0</p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(raw_xhtml)
    assert DELETED_MARK not in out
    assert "data-lo-deleted" not in out
    assert out == (
        '<p data-lo-style="Standard">Live</p>'
        '<ul><li><p data-lo-style="Standard">KeptItem</p></li></ul>'
        '<table><tr><td></td></tr></table>'
    )


def test_xhtml_to_semantic_html_drops_frame_titles_and_keeps_following_text():
    raw_xhtml = (
        "<html><body>"
        '<p>Before <span id="Frame1" class="frame">'
        "<!--Next 'div' was a 'draw:text-box'.-->"
        '<div id="Frame1_box"><p>Box text</p></div>'
        "SpanFrameTitle</span> After</p>"
        '<div id="Frame2" class="frame">'
        "<!--Next 'div' was a 'draw:text-box'.-->"
        '<div><p>Outer <span id="Inner" class="frame">'
        "<!--Next 'div' was a 'draw:text-box'.-->"
        "<div><p>Inner</p></div>InnerTitle</span></p></div>"
        "Outer&amp;Title</div>"
        "<p>Real trailing text</p>"
        "</body></html>"
    )
    out = xhtml_to_semantic_html(raw_xhtml)
    assert "SpanFrameTitle" not in out
    assert "InnerTitle" not in out
    assert "Outer&amp;Title" not in out
    assert "Outer&Title" not in out
    assert "Before" in out and "After" in out
    assert "Box text" in out and "Inner" in out
    assert "Real trailing text" in out


def test_xhtml_to_semantic_html_para_div_keeps_text_and_self_closing_box_drops_title():
    para_div = (
        '<div class="paragraph-P1"><div id="F" class="frame">'
        "<!--Next 'div' was a 'draw:text-box'.-->"
        "<div>box</div>TITLE</div>real text</div>"
    )
    out1 = xhtml_to_semantic_html(para_div)
    assert "TITLE" not in out1
    assert "real text" in out1

    self_closing = (
        '<div id="F"><!--Next \'div\' was a \'draw:text-box\'.--><div/>TITLE</div>'
        '<p>After <span class="text-T1">kept</span></p>'
    )
    out2 = xhtml_to_semantic_html(self_closing)
    assert "TITLE" not in out2
    assert "kept" in out2


def test_show_hidden_sections_strips_display_none_and_condition():
    from plugin.writer.xhtml_style_postprocess import show_hidden_sections

    fodt = (
        '<office:body><office:text>'
        '<text:section text:name="S1" text:display="none"><text:p>a</text:p></text:section>'
        '<text:section text:display="condition" text:name="S2"><text:p>b</text:p></text:section>'
        '<text:p text:display="none">keep</text:p>'
        '</office:text></office:body>'
    )
    out = show_hidden_sections(fodt)
    assert '<text:section text:name="S1"><text:p>a</text:p></text:section>' in out
    assert '<text:section text:name="S2"><text:p>b</text:p></text:section>' in out
    assert '<text:p text:display="none">keep</text:p>' in out

    plain = '<office:body><text:section text:name="V"><text:p>v</text:p></text:section></office:body>'
    assert show_hidden_sections(plain) == plain


def test_simplify_drawings_rewrites_shapes_and_drops_empty_or_ole():
    from plugin.writer.xhtml_style_postprocess import DELETED_MARK, expand_tracked_deletions, simplify_drawings

    plain = '<office:body><text:p>Hi</text:p></office:body>'
    assert simplify_drawings(plain) is plain

    fodt = (
        '<office:body><office:text>'
        '<text:p><draw:rect draw:name="R1"><svg:title>T1</svg:title><svg:desc>D1</svg:desc>'
        '<text:p>Body</text:p></draw:rect>'
        '<draw:ellipse draw:name="E1"><svg:title>Empty</svg:title><text:p> </text:p></draw:ellipse>'
        '<draw:a xlink:href="https://x"><draw:line draw:name="L1"/></draw:a>'
        '</text:p>'
        '<text:p><draw:frame draw:name="Object1">'
        '<draw:object><office:document><office:body><draw:object/></office:body></office:document></draw:object>'
        '<draw:image xlink:href="data:;base64,AAA"/></draw:frame>'
        '<draw:frame draw:name="Math1"><draw:object><math xmlns="http://www.w3.org/1998/Math/MathML"/></draw:object></draw:frame>'
        '<draw:frame draw:name="Link1"><draw:object xlink:href="https://obj.example"/></draw:frame>'
        '</text:p>'
        '</office:text></office:body>'
    )
    out = simplify_drawings(fodt)
    assert '<draw:frame draw:name="R1"><draw:text-box><text:p>Body</text:p></draw:text-box></draw:frame>' in out
    assert "T1" not in out and "D1" not in out
    assert "E1" not in out and "L1" not in out and "<draw:a" not in out
    assert "office:document" not in out
    assert '<draw:image xlink:href="data:;base64,AAA"/>' in out
    assert '<math xmlns="http://www.w3.org/1998/Math/MathML"/>' in out
    assert '<draw:object xlink:href="https://obj.example"/>' in out

    # A struck paragraph holding only an empty shape gets DELETED_MARK when simplify_drawings runs first.
    struck = (
        '<office:body><office:text>'
        '<text:tracked-changes><text:changed-region text:id="ct1"><text:deletion><text:p/></text:deletion></text:changed-region></text:tracked-changes>'
        '<text:p><text:change text:change-id="ct1"/><draw:rect draw:name="R2"><text:p> </text:p></draw:rect></text:p>'
        '</office:text></office:body>'
    )
    expanded = expand_tracked_deletions(simplify_drawings(struck))
    assert expanded is not None and DELETED_MARK in expanded


def test_xhtml_to_semantic_html_drops_field_breaks_and_normalizes_following_nbsp():
    xhtml = (
        '<html><body>'
        '<p>Page <span title="page-number">1</span>\n\xa0of <span title="page-count">3</span>\n/'
        '<span title="date">today</span>\n\xa0<span title="time">now</span>\n\xa0</p>'
        '<p><span class="text-T1">plain</span>\nkept</p>'
        '</body></html>'
    )
    out = xhtml_to_semantic_html(xhtml)
    assert (
        '<p>Page <span title="page-number">1</span> of <span title="page-count">3</span>/'
        '<span title="date">today</span> <span title="time">now</span>\xa0</p>'
    ) in out
    assert '<span>plain</span>\nkept' in out


def test_drop_tracked_changes_keeps_body_markers_and_insertions():
    from plugin.writer.xhtml_style_postprocess import drop_tracked_changes

    fodt = (
        "<office:document>"
        "<office:automatic-styles>"
        "<style:master-page><style:header>"
        "<text:tracked-changes>"
        '<text:changed-region text:id="ct0"><text:deletion><text:p>hdr gone</text:p></text:deletion></text:changed-region>'
        "</text:tracked-changes>"
        '<text:p><text:change text:change-id="ct0"/>hdr kept</text:p>'
        "</style:header></style:master-page>"
        "</office:automatic-styles>"
        "<office:body><office:text>"
        "<text:tracked-changes>"
        '<text:changed-region text:id="ct1"><text:deletion><text:p>body gone</text:p></text:deletion></text:changed-region>'
        '<text:changed-region text:id="ct2"><text:insertion/></text:changed-region>'
        "</text:tracked-changes>"
        '<text:p><text:change text:change-id="ct1"/>'
        '<text:change-start text:change-id="ct2"/>added text<text:change-end text:change-id="ct2"/></text:p>'
        "</office:text></office:body>"
        "</office:document>"
    )
    out = drop_tracked_changes(fodt)
    assert "<text:tracked-changes" not in out
    assert "hdr gone" not in out
    assert "body gone" not in out
    assert "hdr kept" in out
    assert '<text:change text:change-id="ct0"/>' in out
    assert '<text:change text:change-id="ct1"/>' in out
    assert '<text:change-start text:change-id="ct2"/>added text<text:change-end text:change-id="ct2"/>' in out


def test_space_after_inline_frame_is_plain_space():
    from plugin.writer.xhtml_style_postprocess import xhtml_to_semantic_html

    out = xhtml_to_semantic_html(
        '<html><body><p><span id="Logo"><img src="data:image/png;base64,AA=="/></span>\xa0Acme</p></body></html>'
    )
    assert "</span> Acme</p>" in out

    mid = xhtml_to_semantic_html(
        '<html><body><p>text <span id="Logo"><img src="data:image/png;base64,AA=="/></span>\xa0x</p></body></html>'
    )
    assert "</span> x</p>" in mid

    for body in (
        '<p><span id="Logo"><img src="data:image/png;base64,AA=="/></span>\xa0&amp; Co</p>',
        '<p><span id="Logo"><img src="data:image/png;base64,AA=="/></span>\xa0 two</p>',
        '<div id="Logo"><img src="data:image/png;base64,AA=="/></div>\xa0X',
    ):
        kept = xhtml_to_semantic_html(f"<html><body>{body}</body></html>")
        assert "\xa0" in kept, kept


def test_xhtml_to_semantic_html_maps_exported_tab_run_to_tab():
    from plugin.writer.xhtml_style_postprocess import xhtml_to_semantic_html

    tab8 = "\xa0 " * 4
    raw = (
        f'<html><body>'
        f'<p><span>Name:{tab8}Alice</span></p>'
        f'<p><span>Col1{tab8}{tab8}Col3</span></p>'
        f'<p><span>TabSpace{tab8} end</span></p>'
        f'<p>Nine spaces: a {tab8}b</p>'
        f'<p>Span boundary: a <b>{tab8}b</b></p>'
        f'<p>Odd nine: a{tab8}\xa0b</p>'
        f'<p>{tab8}Leading eight</p>'
        f'<p title="{tab8}">Attr untouched</p>'
        f'</body></html>'
    )
    out = xhtml_to_semantic_html(raw)
    assert "<p><span>Name:\tAlice</span></p>" in out
    assert "<p><span>Col1\t\tCol3</span></p>" in out
    assert "<p><span>TabSpace\t end</span></p>" in out
    assert f"Nine spaces: a {tab8}b" in out
    assert f"Span boundary: a <b>{tab8}b</b>" in out
    assert f"Odd nine: a{tab8}\xa0b" in out
    # Without sidecar (or when has_tabs=True), paragraph-start 8*k spaces share the tab bytes.
    assert "<p>\tLeading eight</p>" in out
    assert f'title="{tab8}"' in out

    # When the sidecar confirms the document has no <text:tab>, 8 leading spaces stay spaces.
    no_tabs = xhtml_to_semantic_html(f"<html><body><p>{tab8}Leading eight</p></body></html>", has_tabs=False)
    assert no_tabs == f"<p>{tab8}Leading eight</p>"


def test_parse_fodt_list_restarts_tracks_continue_vs_restart():
    from plugin.writer.xhtml_style_postprocess import parse_fodt_list_restarts, xhtml_to_semantic_html

    fodt = (
        "<office:document><office:body><office:text>"
        '<text:list text:style-name="WWNum1">'
        "<text:list-item><text:p>a</text:p></text:list-item>"
        "<text:list-item><text:p>b</text:p></text:list-item>"
        "</text:list>"
        "<text:p>Sep</text:p>"
        '<text:list text:continue-numbering="true" text:style-name="WWNum1">'
        "<text:list-item><text:p>c</text:p></text:list-item>"
        "</text:list>"
        "<text:p>Sep2</text:p>"
        '<text:list text:continue-numbering="true" text:style-name="WWNum1">'
        '<text:list-item text:start-value="1"><text:p>restart</text:p></text:list-item>'
        "</text:list>"
        "<text:p>Sep3</text:p>"
        '<text:list text:style-name="WWNum1">'
        "<text:list-item><text:p>separate</text:p></text:list-item>"
        "</text:list>"
        "<table:table><table:table-row><table:table-cell>"
        '<text:list text:style-name="WWNum1"><text:list-item text:start-value="1"><text:p>cell</text:p></text:list-item></text:list>'
        "</table:table-cell></table:table-row></table:table>"
        "</office:text></office:body></office:document>"
    )
    restarts = parse_fodt_list_restarts(fodt)
    assert restarts == {3: 1, 4: 1}

    xhtml = (
        "<html><body>"
        '<ol><li><p class="P1">a</p></li><li><p class="P1">b</p></li></ol>'
        "<p>Sep</p>"
        '<ol><li><p class="P1">c</p></li></ol>'
        "<p>Sep2</p>"
        '<ol><li><p class="P1">restart</p></li></ol>'
        "<p>Sep3</p>"
        '<ol><li><p class="P1">separate</p></li></ol>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml, autostyle_list_styles={"P1": "WWNum1"}, list_restarts=restarts)
    assert '<ol><li><p class="P1" data-lo-list="WWNum1">c</p></li></ol>' in out
    assert '<ol><li data-lo-list-restart="1"><p class="P1" data-lo-list="WWNum1">restart</p></li></ol>' in out
    assert '<ol><li data-lo-list-restart="1"><p class="P1" data-lo-list="WWNum1">separate</p></li></ol>' in out


def test_parse_fodt_list_styles_and_emit_data_lo_list():
    from plugin.writer.xhtml_style_postprocess import parse_fodt_list_styles, xhtml_to_semantic_html

    fodt = (
        "<office:document>"
        "<office:styles>"
        '<style:style style:name="Heading_20_1" style:family="paragraph" style:list-style-name="Outline"/>'
        "</office:styles>"
        "<office:automatic-styles>"
        '<style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard" style:list-style-name="WWNum1"/>'
        '<style:style style:name="P2" style:family="paragraph" style:parent-style-name="Standard" style:list-style-name="List_20_1"/>'
        '<style:style style:name="P3" style:family="paragraph" style:parent-style-name="Standard" style:list-style-name="L1"/>'
        '<text:list-style style:name="L1"/>'
        "</office:automatic-styles>"
        "</office:document>"
    )
    list_map = parse_fodt_list_styles(fodt)
    assert list_map == {"P1": "WWNum1", "P2": "List 1", "P3": ""}

    xhtml = (
        "<html><body>"
        '<ol><li><p class="P1" style="margin-left:0cm;">Alpha</p></li></ol>'
        '<ul><li><p class="P2" style="margin-left:0cm;">Bullet</p></li></ul>'
        '<ol><li><p class="P3" style="margin-left:0cm;">Auto</p></li></ol>'
        '<p class="P1">Not in list</p>'
        '<table><tr><td><ol><li><p class="P1">In table</p></li></ol></td></tr></table>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml, autostyle_list_styles=list_map)
    assert '<p class="P1" style="margin-left:0cm;" data-lo-list="WWNum1">Alpha</p>' in out
    assert '<p class="P2" style="margin-left:0cm;" data-lo-list="List 1">Bullet</p>' in out
    assert '<p class="P3" style="margin-left:0cm;">Auto</p>' in out
    assert '<p class="P1">Not in list</p>' in out
    assert '<p class="P1">In table</p>' in out


def test_list_paragraph_ids_emit_data_lo_list_id():
    from plugin.writer.xhtml_style_postprocess import parse_fodt_list_restarts, xhtml_to_semantic_html

    fodt = (
        "<office:document><office:body><office:text>"
        '<text:list text:style-name="WWNum1">'
        "<text:list-item><text:p>A1</text:p></text:list-item>"
        "</text:list>"
        "<text:p>Sep</text:p>"
        '<text:list text:style-name="WWNum1">'
        "<text:list-item><text:p>B1</text:p><text:p>B1b</text:p></text:list-item>"
        "<text:list-item><text:p>B2</text:p>"
        '<text:list><text:list-item><text:p>B2.1</text:p></text:list-item></text:list>'
        "</text:list-item>"
        "</text:list>"
        "</office:text></office:body></office:document>"
    )
    restarts = parse_fodt_list_restarts(fodt)
    xhtml = (
        "<html><body>"
        '<ol><li><p class="P1">A1</p></li></ol>'
        "<p>Sep</p>"
        '<ol>'
        '<li><p class="P1">B1</p><p class="P1">B1b</p></li>'
        '<li><p class="P1">B2</p><ol><li><p class="P1">B2.1</p></li></ol></li>'
        "</ol>"
        '<table><tr><td><ol><li><p class="P1">Table item</p></li></ol></td></tr></table>'
        "</body></html>"
    )
    list_paragraphs = [
        ("WWNum1", None),
        ("WWNum1", "listB"),
        ("WWNum1", "listB"),
        ("WWNum1", "listB"),
        ("WWNum1", "listB"),
    ]
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_list_styles={"P1": "WWNum1"},
        list_restarts=restarts,
        list_paragraphs=list_paragraphs,
    )
    assert '<ol><li><p class="P1" data-lo-list="WWNum1">A1</p></li></ol>' in out
    assert (
        '<ol><li data-lo-list-restart="1">'
        '<p class="P1" data-lo-list="WWNum1" data-lo-list-id="listB">B1</p>'
        '<p class="P1" data-lo-list="WWNum1" data-lo-list-id="listB">B1b</p></li>'
    ) in out
    assert '<p class="P1" data-lo-list="WWNum1" data-lo-list-id="listB">B2</p>' in out
    assert '<p class="P1" data-lo-list="WWNum1" data-lo-list-id="listB">B2.1</p>' in out
    assert '<p class="P1">Table item</p>' in out


def test_list_paragraph_ids_dropped_when_misaligned():
    from plugin.writer.xhtml_style_postprocess import xhtml_to_semantic_html

    xhtml = (
        "<html><body>"
        '<ol><li><p class="P1">One</p></li><li><p class="P1">Two</p></li></ol>'
        "</body></html>"
    )
    baseline = xhtml_to_semantic_html(xhtml, autostyle_list_styles={"P1": "WWNum1"})
    assert "data-lo-list-id" not in baseline

    too_few = xhtml_to_semantic_html(
        xhtml,
        autostyle_list_styles={"P1": "WWNum1"},
        list_paragraphs=[("WWNum1", "listB")],
    )
    assert too_few == baseline

    style_mismatch = xhtml_to_semantic_html(
        xhtml,
        autostyle_list_styles={"P1": "WWNum1"},
        list_paragraphs=[("WWNum1", "listB"), ("WWNum2", "listB")],
    )
    assert style_mismatch == baseline


def test_list_item_paragraph_gets_style_and_para_tokens():
    from plugin.writer.xhtml_style_postprocess import xhtml_to_semantic_html

    xhtml = (
        "<html><body>"
        '<ol>'
        '<li><p class="P2">Autostyle item</p></li>'
        '<li><p class="Clause_20_Num">Named item</p></li>'
        "</ol>"
        '<table><tr><td><ol><li><p class="P2">Table item</p></li></ol></td></tr></table>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_parents={"P2": "List_20_Paragraph"},
        autostyle_overrides={"P2": "text-align:justify"},
    )
    assert '<p class="P2" data-lo-style="ListParagraph" data-lo-para="text-align:justify">Autostyle item</p>' in out
    assert '<p class="Clause_20_Num" data-lo-style="ClauseNum">Named item</p>' in out
    assert '<p class="P2">Table item</p>' in out


def test_css_class_suffix_dot_and_unicode_escapes():
    xhtml = (
        "<html><head><style>"
        ".paragraph-Heading_20_1{ font-weight:bold; }"
        ".paragraph-Heading_20_1_1_1{ font-weight:bold; }"
        ".paragraph-Clause_Num{ margin-left:1cm; }"
        ".paragraph-Note_2019_s{ font-style:italic; }"
        ".paragraph-A_5f_B{ color:#111111; }"
        "</style></head><body>"
        '<h1 class="paragraph-Heading_20_1">Title</h1>'
        '<p class="paragraph-Heading_20_1_1_1">Numeric dots</p>'
        '<p class="paragraph-Clause_Num">Dotted</p>'
        '<ol><li><p class="Clause_Num">List dotted</p></li></ol>'
        '<p class="paragraph-Note_2019_s">Curly</p>'
        '<p class="paragraph-A_5f_B">Underscore</p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml)
    assert '<h1 data-lo-style="Heading1">Title</h1>' in out
    assert '<p data-lo-style="Heading1.1.1">Numeric dots</p>' in out
    assert '<p data-lo-style="Clause.Num">Dotted</p>' in out
    assert '<p class="Clause_Num" data-lo-style="Clause.Num">List dotted</p>' in out
    assert '<p data-lo-style="Note\u2019s">Curly</p>' in out
    assert '<p data-lo-style="A_B">Underscore</p>' in out


def test_autostyle_list_paragraph_inherits_parent_list_style():
    xhtml = (
        "<html><body>"
        '<ol><li><p class="P1">Inherited</p></li></ol>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_parents={"P1": "Clause.Num"},
        autostyle_list_styles={"Clause.Num": "Numbering 123"},
        list_paragraphs=[("Numbering 123", "listA")],
    )
    assert 'data-lo-style="Clause.Num"' in out
    assert 'data-lo-list="Numbering 123"' in out
    assert 'data-lo-list-id="listA"' in out


def test_autostyle_with_own_automatic_list_does_not_inherit_parent_list_style():
    from plugin.writer.xhtml_style_postprocess import parse_fodt_list_styles

    fodt = (
        "<office:document>"
        "<office:styles>"
        '<style:style style:name="Clause.Num" style:family="paragraph" style:list-style-name="Numbering_20_123"/>'
        "</office:styles>"
        "<office:automatic-styles>"
        '<style:style style:name="P1" style:family="paragraph" style:parent-style-name="Clause.Num" style:list-style-name="L1"/>'
        '<text:list-style style:name="L1"/>'
        "</office:automatic-styles>"
        "</office:document>"
    )
    list_map = parse_fodt_list_styles(fodt)
    out = xhtml_to_semantic_html(
        '<html><body><ul><li><p class="P1">Direct bullets</p></li></ul></body></html>',
        autostyle_parents={"P1": "Clause.Num"},
        autostyle_list_styles=list_map,
    )
    assert 'data-lo-style="Clause.Num"' in out
    assert "data-lo-list" not in out


def test_list_div_direct_child_of_li_counted_not_frame_wrapper():
    xhtml = (
        "<html><head><style>"
        ".paragraph-Framecontents{ font-size:10pt; }"
        "</style></head><body>"
        "<ol>"
        '<li><div class="P2"><div class="graphic-fr1">'
        '<div class="box"><p class="paragraph-Framecontents">Box</p></div>'
        "</div>Item with image</div></li>"
        '<li><p class="P2">Second item</p></li>'
        "</ol>"
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_parents={"P2": "Standard"},
        autostyle_list_styles={"P2": "Numbering 123"},
        list_paragraphs=[("Numbering 123", "listA"), ("Numbering 123", "listA")],
    )
    assert '<div class="P2" data-lo-style="Standard" data-lo-list="Numbering 123" data-lo-list-id="listA">' in out
    assert '<p data-lo-style="Framecontents">Box</p>' in out
    assert '<p class="P2" data-lo-style="Standard" data-lo-list="Numbering 123" data-lo-list-id="listA">Second item</p>' in out


def test_decode_lo_css_class_suffix_joins_surrogate_pairs():
    decoded = decode_lo_css_class_suffix("A_d83d__de00_B")
    assert decoded == "A\U0001f600B"
    assert len(decoded) == 3
    decoded.encode("utf-8")

    cjk_ext_b = decode_lo_css_class_suffix("A_d840__dc0b_B")
    assert cjk_ext_b == "A\U0002000bB"
    assert len(cjk_ext_b) == 3

    pair_run = decode_lo_css_class_suffix("_D83D__DE00__d83d__de01_")
    assert pair_run == "\U0001f600\U0001f601"

    # An unpaired surrogate escape must not produce a lone surrogate or U+FFFD.
    unpaired = decode_lo_css_class_suffix("A_d83d_B")
    assert unpaired == "A_d83d_B"
    unpaired.encode("utf-8")


def test_xhtml_to_semantic_html_astral_style_name_emits_valid_utf8_token():
    xhtml = (
        "<html><head><style>"
        ".paragraph-A_d83d__de00_B{ margin-left:0.5in; }"
        ".paragraph-A__d83d__de00_B{ margin-left:0.5in; }"
        ".paragraph-A_d83d_B{ margin-left:0.5in; }"
        "</style></head><body>"
        '<p class="paragraph-A_d83d__de00_B">Emoji style.</p>'
        '<p class="paragraph-A__d83d__de00_B">Dotted emoji style.</p>'
        '<p class="paragraph-A_d83d_B">Hex lookalike style.</p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml)
    out.encode("utf-8")
    assert 'data-lo-style="A\U0001f600B"' in out, out
    assert 'data-lo-style="A.\U0001f600B"' in out, out
    assert 'data-lo-style="A.d83d.B"' in out, out


def test_parse_fodt_bookmark_ranges_and_semantic_emission():
    from plugin.writer.xhtml_style_postprocess import (
        BookmarkRangeSpec,
        parse_fodt_bookmark_ranges,
        xhtml_has_user_bookmark,
        xhtml_to_semantic_html,
    )

    fodt = (
        "<office:document><office:body><office:text>"
        '<text:h text:style-name="Heading_20_1" text:outline-level="1">'
        '<text:bookmark-start text:name="__RefHeading___Toc1"/>'
        '<text:bookmark-start text:name="_Ref777"/>'
        "Payment terms"
        '<text:bookmark-end text:name="__RefHeading___Toc1"/>'
        '<text:bookmark-end text:name="_Ref777"/>'
        "</text:h>"
        '<text:p>Alpha <text:bookmark-start text:name="RangeMark"/>beta '
        '<text:span text:style-name="T1">gamma</text:span>'
        '<text:bookmark-end text:name="RangeMark"/> delta.</text:p>'
        '<text:p><text:bookmark text:name="PointOnly"/>Point para.</text:p>'
        '<text:p>Start <text:bookmark-start text:name="MultiPara"/>line one</text:p>'
        '<text:p>line two<text:bookmark-end text:name="MultiPara"/> tail.</text:p>'
        '<text:p><text:bookmark-start text:name="A &amp; B"/>one '
        '<text:bookmark-start text:name="Overlap"/>two'
        '<text:bookmark-end text:name="A &amp; B"/> three'
        '<text:bookmark-end text:name="Overlap"/></text:p>'
        "</office:text></office:body></office:document>"
    )
    ranges = parse_fodt_bookmark_ranges(fodt)
    assert ranges == {
        "__RefHeading___Toc1": BookmarkRangeSpec(0, 13, True),
        "_Ref777": BookmarkRangeSpec(0, 13, True),
        "RangeMark": BookmarkRangeSpec(0, 10, False),
        "MultiPara": BookmarkRangeSpec(1, 8, False),
        "A & B": BookmarkRangeSpec(0, 7, False),
        "Overlap": BookmarkRangeSpec(0, 9, True),
    }

    xhtml = (
        "<html><body>"
        '<h1 class="paragraph-Heading_20_1"><a id="a__Payment_terms"><span/></a>'
        '<a id="__RefHeading___Toc1"/><a id="_Ref777"/>Payment terms</h1>'
        '<p>Alpha <a id="RangeMark"/>beta <span style="font-weight:bold;">gamma</span> delta.</p>'
        '<p><a id="PointOnly"/>Point para.</p>'
        '<p>Start <a id="MultiPara"/>line one</p>'
        "<p>line two tail.</p>"
        '<p><a id="A &amp; B"/>one <a id="Overlap"/>two three</p>'
        "</body></html>"
    )
    assert xhtml_has_user_bookmark(xhtml) is True
    assert xhtml_has_user_bookmark('<html><body><h1><a id="a__Title"><span/></a>Title</h1></body></html>') is False

    out = xhtml_to_semantic_html(xhtml, bookmark_ranges=ranges)
    assert (
        '<a id="__RefHeading___Toc1"/><a id="_Ref777"/>Payment terms'
        '<span data-lo-bookmark-end="_Ref777"/><span data-lo-bookmark-end="__RefHeading___Toc1"/></h1>'
    ) in out, out
    assert (
        '<p>Alpha <a id="RangeMark"/>beta <span style="font-weight:bold;">gamma'
        '<span data-lo-bookmark-end="RangeMark"/></span> delta.</p>'
    ) in out, out
    assert '<p><a id="PointOnly"/>Point para.</p>' in out, out
    assert 'data-lo-bookmark-end="PointOnly"' not in out, out
    assert (
        '<p>Start <a id="MultiPara"/>line one</p>'
        '<p>line two<span data-lo-bookmark-end="MultiPara"/> tail.</p>'
    ) in out, out
    assert (
        '<p><a id="A &amp; B"/>one <a id="Overlap"/>two'
        '<span data-lo-bookmark-end="A &amp; B"/> three'
        '<span data-lo-bookmark-end="Overlap"/></p>'
    ) in out, out


def test_bookmark_ranges_skip_list_labels_and_place_end_before_odf_li_end():
    from plugin.writer.xhtml_style_postprocess import (
        parse_fodt_bookmark_ranges,
        xhtml_to_semantic_html,
    )

    fodt = (
        "<office:document><office:body><office:text>"
        '<text:list><text:list-item><text:h text:outline-level="1">'
        '<text:bookmark-start text:name="_RefList"/>Services'
        '<text:bookmark-end text:name="_RefList"/></text:h>'
        "</text:list-item></text:list>"
        "</office:text></office:body></office:document>"
    )
    xhtml = (
        "<html><body><ol><li>"
        '<h1 class="P1"><span style="display:block;float:left;min-width:0.7cm;">2.</span>'
        '<a id="a_2__Services"><a id="_RefList"/>Services</a>'
        '<span class="odfLiEnd"/>\xa0</h1>'
        "</li></ol></body></html>"
    )
    out = xhtml_to_semantic_html(xhtml, bookmark_ranges=parse_fodt_bookmark_ranges(fodt))
    assert '<span data-lo-bookmark-end="_RefList"/><span class="odfLiEnd"/>' in out, out


def test_bookmark_ranges_across_and_ending_in_deleted_paragraphs():
    from plugin.writer.xhtml_style_postprocess import (
        DELETED_MARK,
        parse_fodt_bookmark_ranges,
        xhtml_to_semantic_html,
    )

    # A range bookmark spanning a struck middle paragraph must end on the third paragraph
    # (not spill onto the fourth), and one ending inside a struck paragraph rescues its end
    # marker onto the preceding live paragraph.
    fodt = (
        "<office:document><office:body><office:text>"
        '<text:p><text:bookmark-start text:name="Across"/>Clause one.</text:p>'
        f"<text:p>{DELETED_MARK}</text:p>"
        '<text:p>Clause three.<text:bookmark-end text:name="Across"/></text:p>'
        "<text:p>Next clause.</text:p>"
        '<text:p><text:bookmark-start text:name="EndsInDel"/>Live lead.</text:p>'
        f'<text:p>{DELETED_MARK}<text:bookmark-end text:name="EndsInDel"/></text:p>'
        "<text:p>After deleted.</text:p>"
        "<text:list>"
        '<text:list-item><text:p><text:bookmark-start text:name="EndsInDelLi"/>Item one.</text:p></text:list-item>'
        f'<text:list-item><text:p>{DELETED_MARK}<text:bookmark-end text:name="EndsInDelLi"/></text:p></text:list-item>'
        "</text:list>"
        "</office:text></office:body></office:document>"
    )
    xhtml = (
        "<html><body>"
        '<p><a id="Across"/>Clause one.</p>'
        f"<p>{DELETED_MARK}</p>"
        "<p>Clause three.</p>"
        "<p>Next clause.</p>"
        '<p><a id="EndsInDel"/>Live lead.</p>'
        f"<p>{DELETED_MARK}</p>"
        "<p>After deleted.</p>"
        "<ol>"
        '<li><p><a id="EndsInDelLi"/>Item one.</p></li>'
        f"<li><p>{DELETED_MARK}</p></li>"
        "</ol>"
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml, bookmark_ranges=parse_fodt_bookmark_ranges(fodt))
    assert (
        '<p><a id="Across"/>Clause one.</p>'
        '<p>Clause three.<span data-lo-bookmark-end="Across"/></p>'
        "<p>Next clause.</p>"
    ) in out, out
    assert (
        '<p><a id="EndsInDel"/>Live lead.<span data-lo-bookmark-end="EndsInDel"/></p>'
        "<p>After deleted.</p>"
    ) in out, out
    # Ending inside a wholly struck list item rescues the end marker onto the prior item's
    # paragraph AND still drops the emptied <li> without leaving an empty <li></li>.
    assert (
        '<ol><li><p><a id="EndsInDelLi"/>Item one.<span data-lo-bookmark-end="EndsInDelLi"/></p></li></ol>'
    ) in out, out


def test_bookmark_ranges_mid_paragraph_with_tabs_and_line_breaks():
    from plugin.writer.xhtml_style_postprocess import (
        parse_fodt_bookmark_ranges,
        xhtml_to_semantic_html,
    )

    fodt = (
        "<office:document><office:body><office:text>"
        '<text:p><text:bookmark-start text:name="TabPos"/>Supplier<text:tab/>'
        'shall deliver<text:bookmark-end text:name="TabPos"/> the Goods.</text:p>'
        '<text:p><text:bookmark-start text:name="TabNbsp"/>Supplier<text:tab/>'
        'shall deliver<text:bookmark-end text:name="TabNbsp"/> the Goods.</text:p>'
        '<text:p><text:bookmark-start text:name="TabZero"/>Supplier<text:tab/>'
        'shall deliver<text:bookmark-end text:name="TabZero"/> the Goods.</text:p>'
        '<text:p><text:bookmark-start text:name="BrMark"/>Line 1<text:line-break/>'
        'Line 2<text:bookmark-end text:name="BrMark"/> tail.</text:p>'
        "</office:text></office:body></office:document>"
    )
    # Match body.xsl:546-590: 1-2 tab stops emit position:absolute span + \n, >=3 stops emit
    # <span>&#160;...</span> + \n, 0 stops emit four "\xa0 " pairs, and <br/> is followed by \n.
    zero_tab = "\xa0 " * 4
    xhtml = (
        "<html><body>"
        '<p><a id="TabPos"/>Supplier<span style="position:absolute;left:3cm;">shall deliver the Goods.</span>\n</p>'
        '<p><a id="TabNbsp"/>Supplier<span>&#160;shall deliver the Goods.</span>\n</p>'
        f'<p><a id="TabZero"/>Supplier{zero_tab}shall deliver the Goods.</p>'
        '<p><a id="BrMark"/>Line 1<br/>\nLine 2 tail.</p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml, bookmark_ranges=parse_fodt_bookmark_ranges(fodt))
    assert (
        '<a id="TabPos"/>Supplier<span style="position:absolute;left:3cm;">shall deliver'
        '<span data-lo-bookmark-end="TabPos"/> the Goods.</span>'
    ) in out, out
    assert (
        '<a id="TabNbsp"/>Supplier<span>&#160;shall deliver'
        '<span data-lo-bookmark-end="TabNbsp"/> the Goods.</span>'
    ) in out, out
    assert (
        '<a id="TabZero"/>Supplier\tshall deliver<span data-lo-bookmark-end="TabZero"/> the Goods.'
    ) in out, out
    assert (
        '<a id="BrMark"/>Line 1<br/>\nLine 2<span data-lo-bookmark-end="BrMark"/> tail.'
    ) in out, out
