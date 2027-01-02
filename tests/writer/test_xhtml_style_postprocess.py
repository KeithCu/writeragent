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
    build_xhtml_id_map,
    compact_lo_style_name,
    encode_css_style_suffix,
    encode_odf_style_name,
    encode_xhtml_id,
    parse_fodt_autostyles,
    parse_fodt_list_styles,
    parse_fodt_outline_numbered_styles,
    parse_fodt_para_line_through,
    parse_fodt_space_runs,
    parse_fodt_text_case,
    parse_fodt_text_fonts,
    parse_fodt_text_line_through_sets,
    parse_style_block,
    xhtml_has_text_autostyle,
    xhtml_to_semantic_html,
)

_REF_STYLES = ("Caption", "Heading 1", "Standard", "Table Contents", "Text body")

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

def test_encode_odf_style_name_and_css_suffix():
    assert encode_odf_style_name("Heading 1") == "Heading_20_1"
    assert encode_odf_style_name("Text body") == "Text_20_body"
    assert encode_odf_style_name("Table Contents") == "Table_20_Contents"
    assert encode_odf_style_name("Caption") == "Caption"
    assert encode_odf_style_name("Standard") == "Standard"
    assert encode_odf_style_name("Note\u2019s") == "Note_2019_s"
    assert encode_odf_style_name("1Clause") == "_31_Clause"
    assert encode_odf_style_name("A_B") == "A_5f_B"
    assert encode_odf_style_name("Art.25.Text") == "Art.25.Text"
    assert encode_css_style_suffix("Art.25.Text") == "Art_25_Text"
    assert encode_css_style_suffix("Art%Text") == "Art_25_Text"
    assert encode_css_style_suffix("Heading 1.1.1") == "Heading_20_1_1_1"
    assert encode_odf_style_name("Titre Été") == "Titre_20_Été"
    assert encode_odf_style_name("Clause·Num") == "Clause·Num"
    assert encode_odf_style_name("正文样式") == "正文样式"
    assert encode_odf_style_name("Заголовок") == "Заголовок"
    assert encode_odf_style_name("A\U0001f600B") == "A_d83d__de00_B"
    assert encode_odf_style_name("A\U0002000bB") == "A_d840__dc0b_B"
    assert encode_odf_style_name("A\ud83dB") == "A_d83d_B"
    assert encode_odf_style_name(b"") == ""  # type: ignore[arg-type]
    assert encode_odf_style_name(None) == ""  # type: ignore[arg-type]


def test_encode_xhtml_id_and_map():
    assert encode_xhtml_id("Picture 1") == "Picture_1"
    assert encode_xhtml_id("1.Logo (a)") == "a_1_Logo__a_"
    assert encode_xhtml_id("0Lead") == "0Lead"
    assert encode_xhtml_id("9Lead") == "a_9Lead"
    assert encode_xhtml_id("Ünïcode 图") == "_n_code__"
    assert encode_xhtml_id('Logo & "Co" <1>') == "Logo____Co___1_"
    assert encode_xhtml_id("it's") == "it_s"
    assert encode_xhtml_id("Séc7") == "S_c7"
    assert encode_xhtml_id("Sec.One") == "Sec_One"
    assert encode_xhtml_id("") == ""

    id_map = build_xhtml_id_map(["Picture 1", "Ünïcode 图", "Pic 1", "Pic_1"])
    assert id_map["Picture_1"] == ["Picture 1"]
    assert id_map["Picture 1"] == ["Picture 1"]
    # Both current LO sanitize-id and legacy translate forms resolve to the real name.
    assert id_map["_n_code__"] == ["Ünïcode 图"]
    assert id_map["Ünïcode_图"] == ["Ünïcode 图"]
    # Colliding names stay listed together so callers refuse instead of guessing.
    assert id_map["Pic_1"] == ["Pic 1", "Pic_1"]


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
    out = xhtml_to_semantic_html(REFERENCE_XHTML, paragraph_styles=_REF_STYLES)
    assert 'data-lo-style="Heading1"' in out, out
    assert 'data-lo-style="Caption"' in out, out
    assert 'data-lo-style="Textbody"' in out, out
    assert 'data-lo-style="Standard"' in out, out


def test_char_override_inlined_no_synthetic_classes_leak():
    out = xhtml_to_semantic_html(REFERENCE_XHTML, paragraph_styles=_REF_STYLES)
    assert "font-weight:bold" in out, out
    assert "paragraph-" not in out, out
    assert "text-T" not in out, out


def test_autostyle_paragraphs_omit_data_lo_style():
    """P1/P2 (Standard + direct overrides) don't fingerprint-match a named rule -> omitted.

    The write path treats a missing data-lo-style as the default body style, so this still
    round-trips for Standard. The char override (bold) survives via the inline span."""
    out = xhtml_to_semantic_html(REFERENCE_XHTML, paragraph_styles=_REF_STYLES)
    # The "normal BOLD end" paragraph (P1) must carry no data-lo-style but keep the bold span.
    line = next(ln for ln in out.splitlines() if "BOLD" in ln)
    assert "data-lo-style" not in line, line
    assert "font-weight:bold" in line, line


def test_trailing_empty_paragraph_dropped():
    import re
    out = xhtml_to_semantic_html(REFERENCE_XHTML, paragraph_styles=_REF_STYLES)
    # The trailing ghost <p ...> </p> LO appends is gone; the last real block is the table.
    assert out.rstrip().endswith("</table>"), out
    assert re.search(r"<p\b[^>]*>(?:\s|&nbsp;)*</p>\s*$", out) is None, out
    # The empty cell paragraph INSIDE the table is structural and legitimately kept.
    assert "MinerU" in out, out


def test_table_preserved_cell_classes_stripped():
    out = xhtml_to_semantic_html(REFERENCE_XHTML, paragraph_styles=_REF_STYLES)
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
    out = xhtml_to_semantic_html(_FINGERPRINT_XHTML, paragraph_styles=["Quotations"])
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
    out = xhtml_to_semantic_html(_AMBIGUOUS_XHTML, paragraph_styles=["Foo", "Bar"])
    assert "data-lo-style" not in out, out
    assert "paragraph-" not in out, out


# --- Issue 1: whole-paragraph direct overrides are REPORTED (read-only), not applied ---

_FODT_OVERRIDES = """<office:document>
 <office:styles>
  <style:style style:name="Standard" style:family="paragraph">
   <style:paragraph-properties fo:margin-left="0cm"/>
  </style:style>
 </office:styles>
 <office:automatic-styles>
  <style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard">
   <style:text-properties fo:font-size="12pt" style:font-name="Times New Roman"/>
  </style:style>
  <style:style style:name="P2" style:family="paragraph" style:parent-style-name="Standard">
   <style:paragraph-properties fo:margin-left="3.25cm" fo:text-indent="0cm" fo:text-align="start"/>
  </style:style>
 </office:automatic-styles>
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
    out = xhtml_to_semantic_html(
        REFERENCE_XHTML, None, parse_fodt_autostyles(_FODT_OVERRIDES)[1], paragraph_styles=_REF_STYLES
    )
    line = next(ln for ln in out.splitlines() if "centered red whole paragraph" in ln)
    assert 'data-lo-para="margin-left:3.25cm; text-indent:0cm; text-align:left"' in line, line
    body = next(ln for ln in out.splitlines() if "normal " in ln and "BOLD" in ln)
    assert 'data-lo-para="font-family:Times New Roman; font-size:12pt"' in body, body


def test_no_para_override_reported_without_the_fodt_map():
    """The XHTML rule for an autostyle is FLATTENED (base + override merged, and no rule is emitted
    for the base at all), so with no sidecar nothing is reported rather than a guess."""
    out = xhtml_to_semantic_html(REFERENCE_XHTML, paragraph_styles=_REF_STYLES)
    assert "data-lo-para" not in out, out


# Issue-1-style FODT: P2 is center + red (matches REFERENCE_XHTML's "centered red" paragraph).
_FODT_CENTER_RED = """<office:document>
 <office:automatic-styles>
  <style:style style:name="P2" style:family="paragraph" style:parent-style-name="Standard">
   <style:paragraph-properties fo:text-align="center"/>
   <style:text-properties fo:color="#ff0000"/>
  </style:style>
 </office:automatic-styles>
</office:document>"""


def test_fodt_fo_color_appears_in_data_lo_para():
    """fo:color was missing from the override map, so paragraph-level red never appeared in
    data-lo-para (char spans could still show colour). Map it so Issue-1 center+red is honest."""
    overrides = parse_fodt_autostyles(_FODT_CENTER_RED)[1]
    assert overrides["P2"] == "text-align:center; color:#ff0000"
    out = xhtml_to_semantic_html(REFERENCE_XHTML, None, overrides, paragraph_styles=_REF_STYLES)
    line = next(ln for ln in out.splitlines() if "centered red whole paragraph" in ln)
    assert 'data-lo-para="text-align:center; color:#ff0000"' in line, line


def test_fodt_underline_and_letter_spacing_appear_in_data_lo_para():
    """Any underline kind reads as ``underline``; ``none`` sets no underline."""
    fodt = """<office:document><office:automatic-styles>
  <style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard">
   <style:text-properties style:text-underline-style="wave" fo:letter-spacing="0.0071in"/>
  </style:style>
  <style:style style:name="P2" style:family="paragraph" style:parent-style-name="Standard">
   <style:text-properties style:text-underline-style="none" fo:color="#ff0000"/>
  </style:style>
 </office:automatic-styles></office:document>"""
    overrides = parse_fodt_autostyles(fodt)[1]
    assert overrides["P1"] == "letter-spacing:0.0071in; text-decoration:underline"
    assert overrides["P2"] == "color:#ff0000"


_FODT_QUOTED_FONT = """<office:document>
 <office:automatic-styles>
  <style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard">
   <style:text-properties style:font-name="Times &quot;Special&quot;"/>
  </style:style>
 </office:automatic-styles>
</office:document>"""


def test_quoted_font_name_emits_well_formed_data_lo_para():
    """ODF unescapes a font name containing \"; emit must html.escape(..., quote=True) or the
    quoted attribute closes early and the tag is not well-formed."""
    from html.parser import HTMLParser

    overrides = parse_fodt_autostyles(_FODT_QUOTED_FONT)[1]
    assert overrides["P1"] == 'font-family:Times "Special"'
    out = xhtml_to_semantic_html(REFERENCE_XHTML, None, overrides, paragraph_styles=_REF_STYLES)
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
    out = xhtml_to_semantic_html(inp, paragraph_styles=['A"B"'])
    assert 'data-lo-style="A&quot;B&quot;"' in out
    from plugin.writer.html_import_styles import extract_block_lo_styles
    assert [r.style for r in extract_block_lo_styles(out).records] == ['A"B"']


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
    out = xhtml_to_semantic_html(xhtml, paragraph_styles=["Caption"])
    assert '<div>' in out, out                       # wrapper preserved verbatim
    assert 'data-lo-style="Caption"' in out, out      # token landed on the <p>, not the <div>
    assert "data-lo-style" not in out.split("<p", 1)[0], out  # nothing on the <div> itself
    assert "paragraph-" not in out, out


def test_colliding_tokens_emit_exact_names_on_read():
    """`Heading 1` and a literal `Heading1` both compact to `Heading1`, so read emits their
    exact UNO names (even when one style is unused) and both round-trip cleanly."""
    out = xhtml_to_semantic_html(_COLLISION_XHTML, paragraph_styles=["Heading 1", "Heading1"])
    assert '<p data-lo-style="Heading 1">spaced heading</p>' in out, out
    assert '<p data-lo-style="Heading1">literal heading</p>' in out, out
    assert "paragraph-" not in out, out

    # Unused colliding style in the document's ParagraphStyles still forces exact name on Heading 1.
    only_h1 = (
        '<html><head><style>.paragraph-Heading_20_1{ font-weight:bold; }</style></head>'
        '<body><h1 class="paragraph-Heading_20_1">Definitions</h1></body></html>'
    )
    out_unused = xhtml_to_semantic_html(only_h1, paragraph_styles=["Heading 1", "Heading1"])
    assert '<h1 data-lo-style="Heading 1">Definitions</h1>' in out_unused, out_unused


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
    assert "data-lo-style" not in xhtml_to_semantic_html(
        _AUTOSTYLE_NO_NAMED_MATCH_XHTML, paragraph_styles=["Standard", "Caption"]
    )
    # With the FODT parent map: the real name is recovered as a compact token.
    out = xhtml_to_semantic_html(
        _AUTOSTYLE_NO_NAMED_MATCH_XHTML, {"P1": "Caption"}, paragraph_styles=["Standard", "Caption"]
    )
    assert 'data-lo-style="Caption"' in out, out
    assert "paragraph-P1" not in out, out


def test_fodt_parent_encoded_name_is_decoded_and_compacted():
    out = xhtml_to_semantic_html(
        _AUTOSTYLE_NO_NAMED_MATCH_XHTML, {"P1": "Text_20_body"}, paragraph_styles=["Standard", "Text body"]
    )
    assert 'data-lo-style="Textbody"' in out, out


def test_paragraph_div_holding_a_frame_gets_its_style():
    """LibreOffice exports a paragraph that holds a frame (an image) as <div class="paragraph-X">.
    It is one Writer paragraph, so it gets data-lo-style like a <p>; the frame's own <div> stays."""
    xhtml = ('<html><head><style>.paragraph-Standard { }</style></head><body>'
             '<div class="paragraph-Standard"><div class="graphic-fr1" id="Assinatura">'
             '<img src=""/></div>Pelotas.</div><div style="margin:0">x</div></body></html>')
    out = xhtml_to_semantic_html(xhtml, paragraph_styles=["Standard"])
    assert '<div data-lo-style="Standard">' in out, out
    assert 'class="graphic-fr1" id="Assinatura"' in out, out
    assert '<div style="margin:0">' in out, out


def test_xhtml_has_paragraph_autostyle():
    from plugin.writer.xhtml_style_postprocess import xhtml_has_paragraph_autostyle

    assert xhtml_has_paragraph_autostyle("<body><p class='paragraph-P1'>text</p></body>") is True
    assert xhtml_has_paragraph_autostyle("<body><p class='paragraph-P12'>text</p></body>") is True
    assert xhtml_has_paragraph_autostyle("<body><p class='P1_borderStart'>text</p></body>") is True
    assert xhtml_has_paragraph_autostyle("<body><p class='P2_borderSides'>text</p></body>") is True
    assert xhtml_has_paragraph_autostyle("<body><p class='P3_borderEnd'>text</p></body>") is True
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
        '<text:p><text:change text:change-id="ct1"/>rest</text:p></office:text></office:body>'
    )
    out = expand_tracked_deletions(two)
    assert out is not None
    assert out.split("</text:tracked-changes>", 1)[1] == "<text:p>\ufdd0</text:p><text:p>rest</text:p></office:text></office:body>"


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
        '<text:p text:style-name="P1"><text:span text:style-name="T1"><text:change text:change-id="ct1"/>Tail</text:span></text:p>'
        '</office:text></office:body>'
    )
    out = expand_tracked_deletions(three)
    assert out is not None
    assert out.split("</text:tracked-changes>", 1)[1] == (
        '<text:p text:style-name="P1">\ufdd0<text:span text:style-name="T1"></text:span></text:p>'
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
        '<text:list><text:list-item text:start-value="3" xml:id="li1"><text:p><text:change text:change-id="ct1"/>Two</text:p></text:list-item></text:list>'
        '</office:text></office:body>'
    )
    out = expand_tracked_deletions(list_fodt)
    assert out is not None
    assert out.split("</text:tracked-changes>", 1)[1] == (
        '<text:list><text:list-item text:start-value="3" xml:id="li1"><text:p>\ufdd0</text:p></text:list-item>'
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
        '<text:p><text:change text:change-id="ct1"/>Heading</text:p>'
        '</office:text></office:body>'
    )
    out = expand_tracked_deletions(fodt)
    assert out is not None
    assert out.split("</text:tracked-changes>", 1)[1] == (
        '<text:p>\ufdd0</text:p>'
        '<text:h text:style-name="H1" text:start-value="5">Heading</text:h>'
        '</office:text></office:body>'
    )


def test_expand_tracked_deletions_table_ignored_and_live_lead_stays_joined():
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
        '<text:p><text:change text:change-id="ct1"/>B<text:change text:change-id="ct2"/>C</text:p>'
        '</office:text></office:body>'
    )
    out = expand_tracked_deletions(fodt)
    assert out is not None
    assert out.split("</text:tracked-changes>", 1)[1] == (
        '<text:p>\ufdd0</text:p><text:p>B<text:change text:change-id="ct2"/>C</text:p></office:text></office:body>'
    )

    cross_list = (
        '<office:body><office:text><text:tracked-changes>'
        '<text:changed-region text:id="ct1"><text:deletion>'
        '<text:p>tailA</text:p><text:p>headB</text:p>'
        '</text:deletion></text:changed-region>'
        '</text:tracked-changes>'
        '<text:list><text:list-item><text:p>Alpha crossA<text:change text:change-id="ct1"/>Alpha crossB</text:p></text:list-item></text:list>'
        '</office:text></office:body>'
    )
    assert expand_tracked_deletions(cross_list) is None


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
            None,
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
    out = xhtml_to_semantic_html(raw_xhtml, paragraph_styles=["Standard", "Heading 1"])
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


def test_simplify_drawings_rewrites_custom_shape_text_and_drops_empty():
    from plugin.writer.xhtml_style_postprocess import DELETED_MARK, expand_tracked_deletions, simplify_drawings

    fodt = (
        '<office:body><office:text>'
        '<text:p>Before<draw:custom-shape draw:name="MyBox" text:anchor-type="char">'
        '<svg:title>BoxTitle</svg:title>'
        '<text:p>Inside box</text:p>'
        '<draw:enhanced-geometry draw:type="ooxml-rect">'
        '<draw:equation draw:name="f0" draw:formula="logwidth/2"/>'
        '</draw:enhanced-geometry>'
        '</draw:custom-shape></text:p>'
        '<text:p><draw:custom-shape draw:name="EmptyBox">'
        '<text:p> </text:p>'
        '<draw:enhanced-geometry draw:type="non-primitive"/>'
        '</draw:custom-shape></text:p>'
        '<text:p><draw:g draw:name="Group1"><draw:custom-shape draw:name="Inner">'
        '<text:p>Grouped</text:p></draw:custom-shape></draw:g></text:p>'
        '</office:text></office:body>'
    )
    out = simplify_drawings(fodt)
    assert (
        '<draw:frame draw:name="MyBox" text:anchor-type="char">'
        '<draw:text-box><text:p>Inside box</text:p></draw:text-box></draw:frame>'
    ) in out
    assert "BoxTitle" not in out
    assert "enhanced-geometry" not in out
    assert "EmptyBox" not in out
    assert '<draw:g draw:name="Group1">' in out
    assert "Grouped" in out

    struck = (
        '<office:body><office:text>'
        '<text:tracked-changes><text:changed-region text:id="ct1"><text:deletion><text:p/></text:deletion></text:changed-region></text:tracked-changes>'
        '<text:p><text:change text:change-id="ct1"/>'
        '<draw:custom-shape draw:name="StruckEmpty"><text:p> </text:p>'
        '<draw:enhanced-geometry draw:type="non-primitive"/></draw:custom-shape></text:p>'
        '<text:p>Live<draw:custom-shape draw:name="StruckBox">'
        '<text:p>Kept</text:p>'
        '<draw:enhanced-geometry draw:type="ooxml-rect"/></draw:custom-shape>'
        '<text:change-end text:change-id="ct1"/></text:p>'
        '</office:text></office:body>'
    )
    expanded = expand_tracked_deletions(simplify_drawings(struck))
    assert expanded is not None and DELETED_MARK in expanded
    assert '<draw:frame draw:name="StruckBox">' in expanded
    assert "Kept" in expanded
    assert "StruckEmpty" not in expanded


def test_simplify_drawings_leaves_out_unnamed_repeated_and_nested_custom_shapes():
    from plugin.writer.xhtml_style_postprocess import simplify_drawings

    unnamed = (
        '<office:body><office:text>'
        '<text:p>Before<draw:custom-shape text:anchor-type="paragraph">'
        '<text:p>In shape</text:p>'
        '<draw:enhanced-geometry draw:type="ooxml-rect"/>'
        '</draw:custom-shape></text:p>'
        '</office:text></office:body>'
    )
    unnamed_out = simplify_drawings(unnamed)
    assert "In shape" not in unnamed_out
    assert "draw:custom-shape" not in unnamed_out
    assert "<draw:frame" not in unnamed_out

    repeated = (
        '<office:body><office:text>'
        '<text:p><draw:custom-shape draw:name="Text Box 1">'
        '<text:p>Box one</text:p>'
        '<draw:enhanced-geometry draw:type="ooxml-rect"/>'
        '</draw:custom-shape></text:p>'
        '<text:p><draw:custom-shape draw:name="Text Box 1">'
        '<text:p>Box two</text:p>'
        '<draw:enhanced-geometry draw:type="ooxml-rect"/>'
        '</draw:custom-shape></text:p>'
        '</office:text></office:body>'
    )
    repeated_out = simplify_drawings(repeated)
    assert "Box one" not in repeated_out and "Box two" not in repeated_out
    assert "<draw:frame" not in repeated_out

    collide = (
        '<office:body><office:text>'
        '<text:p><draw:frame draw:name="MyBox"><draw:text-box>'
        '<text:p>Frame text</text:p></draw:text-box></draw:frame>'
        '<draw:custom-shape draw:name="MyBox">'
        '<text:p>Shape text</text:p>'
        '<draw:enhanced-geometry draw:type="ooxml-rect"/>'
        '</draw:custom-shape></text:p>'
        '</office:text></office:body>'
    )
    collide_out = simplify_drawings(collide)
    assert "Frame text" in collide_out
    assert "Shape text" not in collide_out
    assert '<draw:frame draw:name="MyBox">' in collide_out

    nested = (
        '<office:body><office:text>'
        '<text:p><draw:frame draw:name="Outer"><draw:text-box>'
        '<text:p>Frame text</text:p>'
        '<draw:custom-shape draw:name="InnerShape">'
        '<text:p>Shape text</text:p>'
        '<draw:enhanced-geometry draw:type="ooxml-rect"/>'
        '</draw:custom-shape>'
        '</draw:text-box></draw:frame></text:p>'
        '</office:text></office:body>'
    )
    nested_out = simplify_drawings(nested)
    assert "Frame text" in nested_out
    assert "Shape text" not in nested_out
    assert "InnerShape" not in nested_out
    assert '<draw:frame draw:name="Outer">' in nested_out


def test_simplify_drawings_keeps_table_text_in_custom_shape():
    from plugin.writer.xhtml_style_postprocess import simplify_drawings

    table = (
        '<loext:table><loext:table-row>'
        '<loext:table-cell><text:p>CellA</text:p></loext:table-cell>'
        '</loext:table-row></loext:table>'
    )
    middle = (
        '<office:body><office:text><text:p>'
        '<draw:custom-shape draw:name="MyBox">'
        '<text:p>Top line</text:p>'
        f'{table}'
        '<text:p>Bottom line</text:p>'
        '<draw:enhanced-geometry draw:type="ooxml-rect"/>'
        '</draw:custom-shape></text:p></office:text></office:body>'
    )
    middle_out = simplify_drawings(middle)
    assert '<draw:frame draw:name="MyBox"><draw:text-box>' in middle_out
    assert "Top line" in middle_out and "CellA" in middle_out and "Bottom line" in middle_out
    assert "enhanced-geometry" not in middle_out

    first = (
        '<office:body><office:text><text:p>'
        '<draw:custom-shape draw:name="MyBox">'
        f'{table}'
        '<text:p>Bottom line</text:p>'
        '<draw:enhanced-geometry draw:type="ooxml-rect"/>'
        '</draw:custom-shape></text:p></office:text></office:body>'
    )
    first_out = simplify_drawings(first)
    assert '<draw:frame draw:name="MyBox"><draw:text-box>' in first_out
    assert "<draw:text-box><loext:table>" in first_out
    assert "CellA" in first_out and "Bottom line" in first_out
    assert "enhanced-geometry" not in first_out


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


def test_drop_field_breaks_handles_styled_wrapper_spans():
    from plugin.writer.xhtml_style_postprocess import _drop_field_breaks

    assert (
        _drop_field_breaks(
            '<span class="text-T1"><span title="page-number"/>\n</span><span class="text-T1">\xa0tail</span>'
        )
        == '<span class="text-T1"><span title="page-number"/></span><span class="text-T1"> tail</span>'
    )
    assert (
        _drop_field_breaks(
            '<span class="text-T1"><span title="date">1/1/27</span>\n</span>\xa0after'
        )
        == '<span class="text-T1"><span title="date">1/1/27</span></span> after'
    )
    assert (
        _drop_field_breaks(
            '<span title="page-number"/>\n<span class="text-T1">\xa0tail</span>'
        )
        == '<span title="page-number"/><span class="text-T1"> tail</span>'
    )
    # Do not swallow a following field span or alter an nbsp before &, tag, or another nbsp.
    assert (
        _drop_field_breaks(
            '<span class="text-T1"><span title="date">today</span>\n</span><span title="time">now</span>'
        )
        == '<span class="text-T1"><span title="date">today</span></span><span title="time">now</span>'
    )
    assert (
        _drop_field_breaks(
            '<span class="text-T1"><span title="page-number"/>\n</span><span class="text-T1">\xa0&amp; more</span>'
        )
        == '<span class="text-T1"><span title="page-number"/></span><span class="text-T1">\xa0&amp; more</span>'
    )
    assert (
        _drop_field_breaks(
            '<span class="text-T1"><span title="page-number"/>\n</span><span class="text-T1">\xa0\xa0tail</span>'
        )
        == '<span class="text-T1"><span title="page-number"/></span><span class="text-T1">\xa0\xa0tail</span>'
    )
    assert (
        _drop_field_breaks(
            '<span class="text-T1"><span title="time">now</span>\n</span>\xa0</p>'
        )
        == '<span class="text-T1"><span title="time">now</span></span>\xa0</p>'
    )
    # When the sidecar flags a real nbsp after a field, keep wrapper-separated nbsp intact
    # while still normalizing unstyled fields.
    assert (
        _drop_field_breaks(
            '<span class="text-T1"><span title="page-number"/>\n</span><span class="text-T1">\xa0tail</span>',
            keep_wrapped_nbsp=True,
        )
        == '<span class="text-T1"><span title="page-number"/></span><span class="text-T1">\xa0tail</span>'
    )
    assert (
        _drop_field_breaks(
            '<span title="page-number"/>\n\xa0tail',
            keep_wrapped_nbsp=True,
        )
        == '<span title="page-number"/> tail'
    )


def test_has_field_nbsp():
    from plugin.writer.xhtml_style_postprocess import has_field_nbsp

    assert has_field_nbsp(
        '<text:span text:style-name="T1"><text:page-number style:num-format="A"/>'
        '</text:span><text:span text:style-name="T1">\xa0tail</text:span>'
    )
    assert has_field_nbsp(
        '<text:span text:style-name="T1"><text:date>1/1/27</text:date>'
        '</text:span><text:span text:style-name="T1">\xa0tail</text:span>'
    )
    assert has_field_nbsp(
        '<text:span text:style-name="T1"><text:page-number style:num-format="A"/>'
        '</text:span><text:change-end text:change-id="ct1"/>'
        '<text:span text:style-name="T1">\xa0tail</text:span>'
    )
    assert not has_field_nbsp(
        '<text:span text:style-name="T1"><text:page-number style:num-format="A"/>'
        '</text:span><text:span text:style-name="T1"><text:s/>tail</text:span>'
    )
    assert not has_field_nbsp(
        '<text:span text:style-name="T1">plain</text:span>\xa0tail'
    )
    assert not has_field_nbsp('Section<text:change-end text:change-id="ct1"/>\xa04')
    assert not has_field_nbsp('Section<text:change text:change-id="ct1"/>\xa04')
    assert not has_field_nbsp('<text:note text:note-class="footnote"></text:note>\xa0tail')
    assert not has_field_nbsp('<text:bookmark-ref text:ref-name="b">1</text:bookmark-ref>\xa0tail')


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

    math_mid = xhtml_to_semantic_html(
        '<html><body><p>word <span id="Obj1"><math><mi>x</mi></math> </span>\xa0tail.</p></body></html>'
    )
    assert "</math> </span> tail.</p>" in math_mid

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
        f'<p>Term{tab8}3</p>'
        f'<h1>{tab8}Heading tab</h1>'
        f'<ul><li><p>{tab8}List tab</p></li></ul>'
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
    # Direct non-list <p> text skips paragraph-start 8*k spaces, while mid-paragraph index tabs still restore.
    assert f"<p>{tab8}Leading eight</p>" in out
    assert "<p>Term\t3</p>" in out
    assert "<h1>\tHeading tab</h1>" in out
    assert "<ul><li><p>\tList tab</p></li></ul>" in out
    assert f'title="{tab8}"' in out

    # When has_tabs=False, 8 leading spaces in headings, spans, and lists also stay spaces.
    no_tabs = xhtml_to_semantic_html(
        f"<html><body><h1>{tab8}Leading</h1><p><span>{tab8}Span</span></p></body></html>",
        has_tabs=False,
    )
    assert no_tabs == f"<h1>{tab8}Leading</h1><p><span>{tab8}Span</span></p>"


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
    out = xhtml_to_semantic_html(
        xhtml, autostyle_list_styles={"P1": "WWNum1"}, list_restarts=restarts, paragraph_styles=["Standard"]
    )
    assert '<ol><li><p data-lo-list="WWNum1">c</p></li></ol>' in out
    assert '<ol><li data-lo-list-restart="1"><p data-lo-list="WWNum1">restart</p></li></ol>' in out
    assert '<ol><li data-lo-list-restart="1"><p data-lo-list="WWNum1">separate</p></li></ol>' in out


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
    list_map = parse_fodt_list_styles(fodt, numbering_styles=["WWNum1", "List 1"])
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
    out = xhtml_to_semantic_html(xhtml, autostyle_list_styles=list_map, paragraph_styles=["Standard"])
    assert '<p data-lo-list="WWNum1">Alpha</p>' in out
    assert '<p data-lo-list="List 1">Bullet</p>' in out
    assert '<p>Auto</p>' in out
    assert '<p class="P1">Not in list</p>' in out
    assert '<p class="P1">In table</p>' in out


def test_list_paragraph_ids_emit_data_lo_list_id():
    from plugin.writer.xhtml_style_postprocess import (
        ListParagraphMeta,
        parse_fodt_list_restarts,
        xhtml_to_semantic_html,
    )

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
        ListParagraphMeta("WWNum1", None, 0, True),
        ListParagraphMeta("WWNum1", "listB", 0, True),
        ListParagraphMeta("WWNum1", "listB", 0, False),
        ListParagraphMeta("WWNum1", "listB", 0, True),
        ListParagraphMeta("WWNum1", "listB", 1, True),
    ]
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_list_styles={"P1": "WWNum1"},
        list_restarts=restarts,
        list_paragraphs=list_paragraphs,
        paragraph_styles=["Standard"],
    )
    assert '<ol><li><p data-lo-list="WWNum1">A1</p></li></ol>' in out
    assert (
        '<ol><li data-lo-list-restart="1">'
        '<p data-lo-list="WWNum1" data-lo-list-id="listB">B1</p>'
        '<p data-lo-list="WWNum1" data-lo-list-id="listB" data-lo-list-unnumbered="true">B1b</p></li>'
    ) in out
    assert '<p data-lo-list="WWNum1" data-lo-list-id="listB">B2</p>' in out
    assert '<p data-lo-list="WWNum1" data-lo-list-id="listB" data-lo-list-level="1">B2.1</p>' in out
    assert '<p class="P1">Table item</p>' in out


def test_list_paragraph_ids_dropped_when_misaligned():
    from plugin.writer.xhtml_style_postprocess import ListParagraphMeta, xhtml_to_semantic_html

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
        list_paragraphs=[ListParagraphMeta("WWNum1", "listB", 1, True)],
    )
    assert too_few == baseline

    style_mismatch = xhtml_to_semantic_html(
        xhtml,
        autostyle_list_styles={"P1": "WWNum1"},
        list_paragraphs=[
            ListParagraphMeta("WWNum1", "listB", 0, True),
            ListParagraphMeta("WWNum2", "listB", 1, True),
        ],
    )
    assert style_mismatch == baseline

    auto_vs_named_mismatch = xhtml_to_semantic_html(
        xhtml,
        autostyle_list_styles={"P1": "WWNum1"},
        list_paragraphs=[
            ListParagraphMeta("WWNum1", "listB", 0, True),
            ListParagraphMeta("", "listAuto", 0, True),
        ],
    )
    assert auto_vs_named_mismatch == baseline

    # Unmapped sidecar style (list_style is None) accepts a live named style not seen in the
    # sidecar map so level/id metadata are not dropped across the whole document, while a
    # known sidecar style in an unmapped slot still trips alignment.
    unmapped_xhtml = (
        "<html><body>"
        '<ol><li><p class="P1">Mapped</p></li>'
        '<li><p class="P2">Unmapped</p></li></ol>'
        "</body></html>"
    )
    kept = xhtml_to_semantic_html(
        unmapped_xhtml,
        autostyle_list_styles={"P1": "WWNum1"},
        list_paragraphs=[
            ListParagraphMeta("WWNum1", "listB", 0, True),
            ListParagraphMeta("WWNumUnmapped", "listU", 1, True),
        ],
    )
    assert 'data-lo-list="WWNumUnmapped" data-lo-list-id="listU" data-lo-list-level="1">Unmapped</p>' in kept

    known_in_unmapped = xhtml_to_semantic_html(
        unmapped_xhtml,
        autostyle_list_styles={"P1": "WWNum1"},
        list_paragraphs=[
            ListParagraphMeta("WWNum1", "listB", 0, True),
            ListParagraphMeta("WWNum1", "listB", 1, True),
        ],
    )
    assert "data-lo-list-id" not in known_in_unmapped
    assert "data-lo-list-level" not in known_in_unmapped


def test_misaligned_list_fallback_keeps_unnumbered_markers_on_named_lists():
    from plugin.writer.xhtml_style_postprocess import ListParagraphMeta, xhtml_to_semantic_html

    xhtml = (
        "<html><body><ol>"
        '<li><p class="paragraph-P1">Lead unnum</p></li>'
        '<li><p class="P1" style="margin-left:0cm;">One</p>'
        '<p class="P1" style="margin-left:0cm;">Mid unnum</p></li>'
        '<li><p class="P1" style="margin-left:0cm;">Two</p></li>'
        "</ol>"
        '<ol><li><p class="P2" style="margin-left:0.6cm;">Footnote item</p></li></ol>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_list_styles={"P1": "WWNum1", "P2": "WWNum1"},
        list_paragraphs=[
            ListParagraphMeta("WWNum1", None, 0, False),
            ListParagraphMeta("WWNum1", None, 0, True),
            ListParagraphMeta("WWNum1", None, 0, False),
            ListParagraphMeta("WWNum1", None, 0, True),
        ],
    )
    assert '<p data-lo-list="WWNum1" data-lo-list-unnumbered="true">Lead unnum</p>' in out, out
    assert '<p data-lo-list="WWNum1">One</p>' in out, out
    assert '<p data-lo-list="WWNum1" data-lo-list-unnumbered="true">Mid unnum</p>' in out, out
    assert '<p data-lo-list="WWNum1">Two</p>' in out, out
    assert '<p data-lo-list="WWNum1">Footnote item</p>' in out, out

    # Automatic lists (no data-lo-list) stay free of bare data-lo-list-unnumbered when misaligned
    # so a bare <p> write-back does not strip their automatic numbering rule.
    auto_out = xhtml_to_semantic_html(
        xhtml,
        autostyle_list_styles={"P1": "", "P2": ""},
        list_paragraphs=[ListParagraphMeta("", "listAuto", 0, True)],
    )
    assert "data-lo-list-unnumbered" not in auto_out, auto_out


def test_automatic_list_emits_id_level_unnumbered_and_strips_list_indent():
    from plugin.writer.xhtml_style_postprocess import ListParagraphMeta, xhtml_to_semantic_html

    xhtml = (
        "<html><body>"
        "<ol>"
        '<li><p class="P1" style="margin-left:0.7521cm;">Lead-in</p></li>'
        '<li><p class="P1" style="margin-left:0.7521cm;">Top</p>'
        '<ol><li><p class="P1" style="margin-right:1.25cm;">Sub</p></li></ol></li>'
        "</ol>"
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_parents={"P1": "Text_20_body"},
        autostyle_list_styles={"P1": ""},
        list_paragraphs=[
            ListParagraphMeta("", "listAuto9", 0, False),
            ListParagraphMeta("", "listAuto9", 0, True),
            ListParagraphMeta("", "listAuto9", 1, True),
        ],
        paragraph_styles=["Text body"],
    )
    assert " style=" not in out
    assert "data-lo-list=" not in out
    assert '<p data-lo-style="Textbody" data-lo-list-id="listAuto9" data-lo-list-unnumbered="true">Lead-in</p>' in out
    assert '<p data-lo-style="Textbody" data-lo-list-id="listAuto9">Top</p>' in out
    assert '<p data-lo-style="Textbody" data-lo-list-id="listAuto9" data-lo-list-level="1">Sub</p>' in out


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
        paragraph_styles=["List Paragraph", "Clause Num"],
    )
    assert '<p data-lo-style="ListParagraph" data-lo-para="text-align:justify">Autostyle item</p>' in out
    assert '<p data-lo-style="ClauseNum">Named item</p>' in out
    assert '<p class="P2">Table item</p>' in out


def test_css_class_suffix_dot_and_unicode_escapes():
    styles = ["Heading 1", "Heading 1.1.1", "Clause.Num", "Note\u2019s", "A_B"]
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
    out = xhtml_to_semantic_html(xhtml, paragraph_styles=styles)
    assert '<h1 data-lo-style="Heading1">Title</h1>' in out
    assert '<p data-lo-style="Heading1.1.1">Numeric dots</p>' in out
    assert '<p data-lo-style="Clause.Num">Dotted</p>' in out
    assert '<p data-lo-style="Clause.Num">List dotted</p>' in out
    assert '<p data-lo-style="Note\u2019s">Curly</p>' in out
    assert '<p data-lo-style="A_B">Underscore</p>' in out


def test_autostyle_list_paragraph_inherits_parent_list_style():
    from plugin.writer.xhtml_style_postprocess import ListParagraphMeta

    xhtml = (
        "<html><body>"
        '<ol><li><p class="P1">Inherited</p></li></ol>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_parents={"P1": "Clause.Num"},
        autostyle_list_styles={"Clause.Num": "Numbering 123"},
        list_paragraphs=[ListParagraphMeta("Numbering 123", "listA")],
        paragraph_styles=["Clause.Num"],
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
    list_map = parse_fodt_list_styles(fodt, numbering_styles=["Numbering 123"])
    out = xhtml_to_semantic_html(
        '<html><body><ul><li><p class="P1">Direct bullets</p></li></ul></body></html>',
        autostyle_parents={"P1": "Clause.Num"},
        autostyle_list_styles=list_map,
        paragraph_styles=["Clause.Num"],
    )
    assert 'data-lo-style="Clause.Num"' in out
    assert "data-lo-list" not in out


def test_non_list_autostyle_suppressing_numbered_parent_emits_unnumbered():
    from plugin.writer.xhtml_style_postprocess import parse_fodt_list_styles, xhtml_to_semantic_html

    fodt = (
        "<office:document>"
        "<office:styles>"
        '<style:style style:name="Clause.Num" style:family="paragraph" style:list-style-name="Numbering_20_123"/>'
        '<style:style style:name="Standard" style:family="paragraph"/>'
        "</office:styles>"
        "<office:automatic-styles>"
        '<style:style style:name="P1" style:family="paragraph" style:parent-style-name="Clause.Num" style:list-style-name=""/>'
        '<style:style style:name="P2" style:family="paragraph" style:parent-style-name="Standard" style:list-style-name=""/>'
        "</office:automatic-styles>"
        "</office:document>"
    )
    list_map = parse_fodt_list_styles(fodt, numbering_styles=["Numbering 123"])
    out = xhtml_to_semantic_html(
        '<html><body><p class="paragraph-P1">Off</p><p class="paragraph-P2">Plain</p></body></html>',
        autostyle_parents={"P1": "Clause.Num", "P2": "Standard"},
        autostyle_list_styles=list_map,
        paragraph_styles=["Clause.Num", "Standard"],
    )
    assert '<p data-lo-style="Clause.Num" data-lo-list-unnumbered="true">Off</p>' in out
    assert '<p data-lo-style="Standard">Plain</p>' in out


def test_outline_numbered_parent_unnumbered_heading_emits_unnumbered():
    fodt = (
        "<office:document>"
        "<office:styles>"
        '<style:style style:name="Heading_20_1" style:family="paragraph" '
        'style:parent-style-name="Standard" style:default-outline-level="1" style:class="chapter"/>'
        '<style:style style:name="Clause_20_Head" style:family="paragraph" '
        'style:parent-style-name="Standard" style:list-style-name="" style:default-outline-level="2"/>'
        '<style:style style:name="Body_20_Text" style:family="paragraph" '
        'style:parent-style-name="Standard" style:default-outline-level=""/>'
        '<style:style style:name="Standard" style:family="paragraph" style:class="text"/>'
        "</office:styles>"
        "<office:automatic-styles>"
        '<style:style style:name="P2" style:family="paragraph" '
        'style:parent-style-name="Heading_20_1" style:list-style-name=""/>'
        '<style:style style:name="P1" style:family="paragraph" '
        'style:parent-style-name="Standard" style:list-style-name=""/>'
        '<style:style style:name="P3" style:family="paragraph" '
        'style:parent-style-name="Clause_20_Head" style:list-style-name=""/>'
        '<style:style style:name="P4" style:family="paragraph" '
        'style:parent-style-name="Body_20_Text" style:list-style-name=""/>'
        "</office:automatic-styles>"
        "</office:document>"
    )
    outline_styles = parse_fodt_outline_numbered_styles(fodt)
    assert outline_styles == {"Heading_20_1"}
    parents, _overrides = parse_fodt_autostyles(fodt)
    list_map = parse_fodt_list_styles(fodt, numbering_styles=[])
    out = xhtml_to_semantic_html(
        '<html><body>'
        '<h1 class="paragraph-P2"><a id="a__Off"><span class="heading_numbering"/></a>Off</h1>'
        '<h2 class="paragraph-P1"><a id="a__Plain"><span class="heading_numbering"/></a>Plain</h2>'
        '<h2 class="paragraph-P3"><a id="a__Clause"><span class="heading_numbering"/></a>Clause</h2>'
        '<p class="paragraph-P4">Body</p>'
        "</body></html>",
        autostyle_parents=parents,
        autostyle_list_styles=list_map,
        outline_numbered_styles=outline_styles,
        paragraph_styles=["Heading 1", "Standard", "Clause Head", "Body Text"],
    )
    assert '<h1 data-lo-style="Heading1" data-lo-list-unnumbered="true">' in out
    assert out.count("data-lo-list-unnumbered") == 1
    assert '<h2 data-lo-style="Standard">' in out
    assert '<h2 data-lo-style="ClauseHead">' in out
    assert '<p data-lo-style="BodyText">Body</p>' in out


def test_list_paragraph_meta_restart_fallback_avoids_duplicates():
    from plugin.writer.xhtml_style_postprocess import ListParagraphMeta, xhtml_to_semantic_html

    xhtml = (
        "<html><body><ol>"
        '<li><p class="P1">First</p></li>'
        '<li><p class="P1">Second</p></li>'
        "</ol></body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_parents={"P1": "Standard"},
        autostyle_list_styles={"P1": "Numbering 123"},
        list_restarts={1: 5},
        list_paragraphs=[
            ListParagraphMeta("Numbering 123", None, 0, True, restart=1),
            ListParagraphMeta("Numbering 123", None, 0, True, restart=1),
        ],
        paragraph_styles=["Standard"],
    )
    assert '<p data-lo-style="Standard" data-lo-list="Numbering 123" data-lo-list-restart="1">First</p>' in out
    assert '<li data-lo-list-restart="5"><p data-lo-style="Standard" data-lo-list="Numbering 123">Second</p></li>' in out


def test_list_div_direct_child_of_li_counted_not_frame_wrapper():
    from plugin.writer.xhtml_style_postprocess import ListParagraphMeta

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
        list_paragraphs=[
            ListParagraphMeta("Numbering 123", "listA"),
            ListParagraphMeta("Numbering 123", "listA"),
        ],
        paragraph_styles=["Standard", "Framecontents"],
    )
    assert '<div data-lo-style="Standard" data-lo-list="Numbering 123" data-lo-list-id="listA">' in out
    assert '<p data-lo-style="Framecontents">Box</p>' in out
    assert '<p data-lo-style="Standard" data-lo-list="Numbering 123" data-lo-list-id="listA">Second item</p>' in out


def test_xhtml_to_semantic_html_astral_style_name_emits_valid_utf8_token():
    styles = ["A\U0001f600B", "A.\U0001f600B", "A.d83d.B", "A\U0002000bB"]
    xhtml = (
        "<html><head><style>"
        ".paragraph-A_d83d__de00_B{ margin-left:0.5in; }"
        ".paragraph-A__d83d__de00_B{ margin-left:0.5in; }"
        ".paragraph-A_d83d_B{ margin-left:0.5in; }"
        ".paragraph-A_d840__dc0b_B{ margin-left:0.5in; }"
        "</style></head><body>"
        '<p class="paragraph-A_d83d__de00_B">Emoji style.</p>'
        '<p class="paragraph-A__d83d__de00_B">Dotted emoji style.</p>'
        '<p class="paragraph-A_d83d_B">Hex lookalike style.</p>'
        '<p class="paragraph-A_d840__dc0b_B">CJK Ext B style.</p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml, paragraph_styles=styles)
    out.encode("utf-8")
    assert 'data-lo-style="A\U0001f600B"' in out, out
    assert 'data-lo-style="A.\U0001f600B"' in out, out
    assert 'data-lo-style="A.d83d.B"' in out, out
    assert 'data-lo-style="A\U0002000bB"' in out, out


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
        '<a id="TabPos"/>Supplier\tshall deliver<span data-lo-bookmark-end="TabPos"/> the Goods.'
    ) in out, out
    assert (
        '<a id="TabNbsp"/>Supplier\tshall deliver<span data-lo-bookmark-end="TabNbsp"/> the Goods.'
    ) in out, out
    assert (
        '<a id="TabZero"/>Supplier\tshall deliver<span data-lo-bookmark-end="TabZero"/> the Goods.'
    ) in out, out
    assert (
        '<a id="BrMark"/>Line 1<br/>\nLine 2<span data-lo-bookmark-end="BrMark"/> tail.'
    ) in out, out


def test_xhtml_to_semantic_html_restores_tab_handling_shapes_b_and_c():
    tab8 = "\xa0 " * 4
    xhtml = (
        "<html><head><style>.text-T1{ font-weight:bold; }</style></head><body>"
        '<p class="paragraph-Standard">Name:<span>\xa0Value</span>\n\n\n</p>'
        '<p class="paragraph-Header">Acme LLP<span>\xa0Draft</span>\n<span>\xa0Page 1</span>\n\n\n\n</p>'
        '<p class="paragraph-Standard">Left<span style="position:absolute;left:4.001cm;">Mid</span>\n'
        '<span style="position:absolute;left:3.001cm;text-align:right;">Right</span>\n\n\n\n</p>'
        '<p class="paragraph-Standard">Double<span style="position:absolute;left:4cm;"/>\n'
        '<span style="position:absolute;left:3cm;">End</span>\n\n\n</p>'
        '<p class="paragraph-Standard"><span>&#160;</span>\n</p>'
        '<p class="paragraph-Standard">Line1<br/>\nLine2<span>\xa0AfterBr</span>\n<br/>\n<span>\xa0AfterBr2</span>\n\n\n\n</p>'
        f'<p class="paragraph-Standard">{tab8}eight<span>\xa0tabbed</span>\n\n\n</p>'
        f'<p class="paragraph-Standard">Mix<span>\xa0<span class="text-T1">bold{tab8}inner</span></span>\n\n\n</p>'
        '<table><tr><td><p class="paragraph-Table_20_Contents">a<span>\xa0b</span>\n\n\n</p></td></tr></table>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml, paragraph_styles=["Standard", "Header", "Table Contents"])
    assert '<p data-lo-style="Standard">Name:\tValue</p>' in out, out
    assert '<p data-lo-style="Header">Acme LLP\tDraft\tPage 1</p>' in out, out
    assert '<p data-lo-style="Standard">Left\tMid\tRight</p>' in out, out
    assert '<p data-lo-style="Standard">Double\t\tEnd</p>' in out, out
    assert '<p data-lo-style="Standard">\t</p>' in out, out
    assert '<p data-lo-style="Standard">Line1<br/>Line2\tAfterBr<br/>\tAfterBr2</p>' in out, out
    assert f'<p data-lo-style="Standard">{tab8}eight\ttabbed</p>' in out, out
    assert '<p data-lo-style="Standard">Mix\t<span style="font-weight:bold">bold\tinner</span></p>' in out, out
    assert "<td><p>a\tb</p></td>" in out, out


def test_xhtml_to_semantic_html_does_not_treat_non_tab_position_absolute_span_as_tab():
    xhtml = (
        "<html><body>"
        '<p class="paragraph-Standard">Lead'
        '<span style="position:absolute;left:3cm;font-weight:bold">bold</span></p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml, paragraph_styles=["Standard"])
    assert "\t" not in out, out
    assert "Lead" in out and "bold" in out, out


def test_xhtml_to_semantic_html_escapes_literal_backslashes_and_keeps_trailing_empties():
    xhtml = (
        "<html><body>"
        '<p class="paragraph-Standard">C:\\new\\table.txt and C:\\Users\\Alice</p>'
        '<p class="paragraph-Standard">write \\(x\\) and \\[y\\] inline</p>'
        '<p class="paragraph-Standard"><math xmlns="http://www.w3.org/1998/Math/MathML"><mtext>\\new</mtext></math></p>'
        '<p class="paragraph-Standard">\xa0</p>'
        '<p class="paragraph-Standard">\xa0</p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml, paragraph_styles=["Standard"])
    assert "C:&#92;new&#92;table.txt and C:\\Users\\Alice" in out, out
    assert "write &#92;(x\\) and &#92;[y\\] inline" in out, out
    assert "<mtext>\\new</mtext>" in out, out
    assert out.count('<p data-lo-style="Standard">\xa0</p>') == 2, out

    # A blank document (sole empty <p>) still returns empty string; a tab-only paragraph stays.
    assert xhtml_to_semantic_html('<html><body><p class="paragraph-Standard">\xa0</p></body></html>') == ""
    assert (
        xhtml_to_semantic_html(
            '<html><body><p class="paragraph-Standard"><span>\xa0</span>\n</p></body></html>',
            paragraph_styles=["Standard"],
        )
        == '<p data-lo-style="Standard">\t</p>'
    )


def test_merged_border_classes_resolve_named_and_auto_styles():
    # PARAGRAPH-05: adjacent bordered paragraphs use bare <style>_borderStart/Sides/End.
    xhtml = (
        "<html><body>"
        '<p class="Boxed_20_Note_borderStart">One</p>'
        '<p class="Boxed_20_Note_borderSides">Two</p>'
        '<p class="P1_borderEnd">Three</p>'
        '<table><tr><td><p class="Boxed_20_Note_borderStart">Cell</p></td></tr></table>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_parents={"P1": "Boxed_20_Note"},
        autostyle_overrides={"P1": "margin-left:0.5in"},
        paragraph_styles=["Boxed Note", "Standard"],
    )
    assert '<p data-lo-style="BoxedNote">One</p>' in out, out
    assert '<p data-lo-style="BoxedNote">Two</p>' in out, out
    assert '<p data-lo-style="BoxedNote" data-lo-para="margin-left:0.5in">Three</p>' in out, out
    assert "<td><p>Cell</p></td>" in out, out
    assert "_border" not in out, out


def test_non_ascii_paragraph_and_char_styles_resolve_and_inline_css():
    # PARAGRAPH-07 + CHARACTER-01 (part): non-ASCII letters in CSS rules and classes.
    styles = ["Titre", "Titre Été", "Clé Titre", "Überschrift Anhang", "Clause·Num", "正文样式", "Заголовок"]
    xhtml = (
        "<html><head><style>"
        ".paragraph-Titre{ margin-left:1cm; }"
        ".paragraph-Titre_20_Été{ margin-left:2cm; }"
        ".paragraph-Clé_20_Titre{ margin-left:1cm; }"
        ".paragraph-Überschrift_20_Anhang{ margin-left:1cm; }"
        ".paragraph-Clause·Num{ margin-left:1cm; }"
        ".paragraph-正文样式{ margin-left:1cm; }"
        ".paragraph-Заголовок{ margin-left:1cm; }"
        ".text-Définition{ font-weight:bold; }"
        "</style></head><body>"
        '<p class="paragraph-Titre">A</p>'
        '<p class="paragraph-Titre_20_Été">B <span class="text-Définition">term</span></p>'
        '<p class="paragraph-Clé_20_Titre">C</p>'
        '<p class="paragraph-Überschrift_20_Anhang">D</p>'
        '<p class="paragraph-Clause·Num">E</p>'
        '<p class="paragraph-正文样式">F</p>'
        '<p class="paragraph-Заголовок">G</p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(xhtml, paragraph_styles=styles)
    assert '<p data-lo-style="Titre">A</p>' in out, out
    assert '<p data-lo-style="TitreÉté">B <span style="font-weight:bold">term</span></p>' in out, out
    assert '<p data-lo-style="CléTitre">C</p>' in out, out
    assert '<p data-lo-style="ÜberschriftAnhang">D</p>' in out, out
    assert '<p data-lo-style="Clause·Num">E</p>' in out, out
    assert '<p data-lo-style="正文样式">F</p>' in out, out
    assert '<p data-lo-style="Заголовок">G</p>' in out, out
    assert "paragraph-" not in out, out
    assert "text-Définition" not in out, out


def test_hex_lookalike_style_names_and_fodt_disambiguation():
    # PARAGRAPH-08: Art.25.Text and Sec.2B.x resolve directly; colliding Art.25.Text + Art%Text disambiguates via FODT.
    from plugin.writer.xhtml_style_postprocess import (
        ambiguous_css_style_odf_names,
        parse_fodt_ambiguous_para_styles,
    )

    xhtml_single = (
        '<html><body><p class="paragraph-Art_25_Text">A</p>'
        '<p class="paragraph-Sec_2B_x">B</p></body></html>'
    )
    out_single = xhtml_to_semantic_html(xhtml_single, paragraph_styles=["Art.25.Text", "Sec.2B.x"])
    assert '<p data-lo-style="Art.25.Text">A</p>' in out_single, out_single
    assert '<p data-lo-style="Sec.2B.x">B</p>' in out_single, out_single

    pair = ["Art.25.Text", "Art%Text"]
    ambig = ambiguous_css_style_odf_names(pair)
    assert ambig == {"Art_25_Text": {"Art.25.Text", "Art_25_Text"}}
    fodt = (
        "<office:document><office:body><office:text>"
        '<text:p text:style-name="Art.25.Text">One</text:p>'
        '<text:p text:style-name="Art_25_Text">Two</text:p>'
        "</office:text></office:body></office:document>"
    )
    fodt_ambig = parse_fodt_ambiguous_para_styles(fodt, ambig)
    xhtml_pair = (
        '<html><body><p class="paragraph-Art_25_Text">One</p>'
        '<p class="paragraph-Art_25_Text">Two</p></body></html>'
    )
    out_pair = xhtml_to_semantic_html(xhtml_pair, paragraph_styles=pair, fodt_ambiguous_styles=fodt_ambig)
    assert '<p data-lo-style="Art.25.Text">One</p>' in out_pair, out_pair
    assert '<p data-lo-style="Art%Text">Two</p>' in out_pair, out_pair


@pytest.mark.parametrize("art_pct_first", [False, True])
def test_colliding_css_styles_keep_own_list_style_in_both_fodt_orders(art_pct_first: bool):
    from plugin.writer.xhtml_style_postprocess import (
        ambiguous_css_style_odf_names,
        parse_fodt_ambiguous_para_styles,
        parse_fodt_list_styles,
    )

    pair = ["Art.25.Text", "Art%Text"]
    style_dot = '<style:style style:name="Art.25.Text" style:family="paragraph" style:list-style-name="ListA"/>'
    style_pct = '<style:style style:name="Art_25_Text" style:family="paragraph" style:list-style-name="ListB"/>'
    styles_xml = (style_pct + style_dot) if art_pct_first else (style_dot + style_pct)
    fodt = (
        f"<office:document><office:styles>{styles_xml}</office:styles>"
        "<office:body><office:text><text:list>"
        '<text:list-item><text:p text:style-name="Art_25_Text">One</text:p></text:list-item>'
        '<text:list-item><text:p text:style-name="Art.25.Text">Two</text:p></text:list-item>'
        "</text:list></office:text></office:body></office:document>"
    )
    xhtml = (
        "<html><body><ol>"
        '<li><p class="paragraph-Art_25_Text">One</p></li>'
        '<li><p class="paragraph-Art_25_Text">Two</p></li>'
        "</ol></body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_list_styles=parse_fodt_list_styles(fodt, numbering_styles=["ListA", "ListB"]),
        paragraph_styles=pair,
        fodt_ambiguous_styles=parse_fodt_ambiguous_para_styles(
            fodt, ambiguous_css_style_odf_names(pair)
        ),
    )
    assert '<p data-lo-style="Art%Text" data-lo-list="ListB">One</p>' in out, out
    assert '<p data-lo-style="Art.25.Text" data-lo-list="ListA">Two</p>' in out, out


def test_named_style_p1_not_mistaken_for_autostyle():
    # PARAGRAPH-09: named P1 in <office:styles> must not appear in parse_fodt_autostyles or get data-lo-para.
    fodt = (
        "<office:document>"
        "<office:styles>"
        '<style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard">'
        '<style:paragraph-properties fo:margin-left="0.5902in"/>'
        "</style:style>"
        "</office:styles>"
        "<office:automatic-styles>"
        '<style:style style:name="P2" style:family="paragraph" style:parent-style-name="Text_20_body">'
        '<style:paragraph-properties fo:margin-left="0.2756in"/>'
        "</style:style>"
        "</office:automatic-styles>"
        "</office:document>"
    )
    parents, overrides = parse_fodt_autostyles(fodt)
    assert "P1" not in parents and "P1" not in overrides
    assert parents == {"P2": "Text_20_body"}
    assert overrides == {"P2": "margin-left:0.2756in"}

    xhtml = (
        '<html><body><p class="paragraph-P1">Named P1</p>'
        '<p class="paragraph-P2">Auto P2</p></body></html>'
    )
    out = xhtml_to_semantic_html(
        xhtml, parents, overrides, paragraph_styles=["Standard", "Text body", "P1"]
    )
    assert '<p data-lo-style="P1">Named P1</p>' in out, out
    assert '<p data-lo-style="Textbody" data-lo-para="margin-left:0.2756in">Auto P2</p>' in out, out


def test_section_div_ids_and_bookmark_hrefs_restored_from_name_maps():
    # PAGE-07 + NOTES-07 (link half): restore mangled section ids and bookmark-ref hrefs.
    from plugin.writer.xhtml_style_postprocess import parse_fodt_section_names

    xhtml = (
        "<html><body>"
        '<div class="section-Sect1" id="Sec_One"><p class="paragraph-Standard">A</p></div>'
        '<div class="section-Sect2" id="Sec__2_"><p class="paragraph-Standard">B</p></div>'
        '<div class="section-Sect3" id="Sec___Co"><p class="paragraph-Standard">C</p></div>'
        '<div class="section-Sect4" id="a_6Sec"><p class="paragraph-Standard">D</p></div>'
        '<div class="section-Sect5" id="S_c7"><p class="paragraph-Standard">E</p></div>'
        '<p class="paragraph-Standard">'
        '<a href="#Signature_Block">Sig</a> '
        '<a href="#Clause_4_a_">Cl</a> '
        '<a href="#a_9Lead">Lead</a>'
        "</p>"
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        paragraph_styles=["Standard"],
        section_names=["Sec.One", "Sec (2)", "Sec & Co", "6Sec", "Séc7"],
        bookmark_names=["Signature Block", "Clause.4(a)", "9Lead"],
    )
    assert '<div class="section-Sect1" id="Sec.One">' in out, out
    assert '<div class="section-Sect2" id="Sec (2)">' in out, out
    assert '<div class="section-Sect3" id="Sec &amp; Co">' in out, out
    assert '<div class="section-Sect4" id="6Sec">' in out, out
    assert '<div class="section-Sect5" id="Séc7">' in out, out
    assert '<a href="#Signature Block">Sig</a>' in out, out
    assert '<a href="#Clause.4(a)">Cl</a>' in out, out
    assert '<a href="#9Lead">Lead</a>' in out, out

    # Colliding section ids (Sec.One beside Sec_One) disambiguate via FODT section sequence.
    fodt_sec = (
        "<office:document><office:body><office:text>"
        '<text:section text:name="Sec.One"><text:p>1</text:p></text:section>'
        '<text:section text:name="Sec_One"><text:p>2</text:p></text:section>'
        "</office:text></office:body></office:document>"
    )
    xhtml_sec = (
        '<html><body>'
        '<div class="section-Sect1" id="Sec_One"><p>1</p></div>'
        '<div class="section-Sect2" id="Sec_One"><p>2</p></div>'
        "</body></html>"
    )
    out_sec = xhtml_to_semantic_html(
        xhtml_sec,
        section_names=["Sec.One", "Sec_One"],
        fodt_sections=parse_fodt_section_names(fodt_sec),
    )
    assert '<div class="section-Sect1" id="Sec.One">' in out_sec, out_sec
    assert '<div class="section-Sect2" id="Sec_One">' in out_sec, out_sec


def test_outline_link_a_prefix_not_rewritten_to_bookmark():
    out = xhtml_to_semantic_html(
        '<html><body><p><a href="#a_1_Intro">1 Intro</a> and <a href="#a_9Lead">Lead</a></p></body></html>',
        bookmark_names=["1 Intro", "9Lead"],
    )
    assert 'href="#a_1_Intro"' in out, out
    assert 'href="#9Lead"' in out, out


def test_missing_paragraph_styles_does_not_guess_tokens():
    """Without a UNO ParagraphStyles list, no paragraph class is guessed as a named style."""
    xhtml = (
        "<html><head><style>.paragraph-P1{ font-size:12pt; }.paragraph-Standard{ font-size:12pt; }</style></head>"
        '<body><p class="paragraph-P1">auto</p><p class="paragraph-Standard">std</p></body></html>'
    )
    out = xhtml_to_semantic_html(xhtml)
    assert "data-lo-style" not in out, out
    assert "paragraph-" not in out, out


def test_fodt_text_line_through_inlined_across_css_variants():
    fodt = """<office:document>
 <office:automatic-styles>
  <style:style style:name="T1" style:family="text">
   <style:text-properties style:text-line-through-style="solid"/>
  </style:style>
  <style:style style:name="T2" style:family="text">
   <style:text-properties style:text-line-through-style="solid" style:text-underline-style="solid"/>
  </style:style>
  <style:style style:name="T3" style:family="text">
   <style:text-properties style:text-line-through-style="none"/>
  </style:style>
 </office:automatic-styles>
</office:document>"""
    lt = parse_fodt_text_line_through_sets(fodt)[0]
    assert lt == {"T1", "T2"}

    xhtml = (
        "<html><head><style>"
        ".text-T1{ }"
        ".text-T2{ text-decoration:underline; color:#ff0000; }"
        ".text-T4{ text-decoration:none ! important; }"
        "</style></head>"
        '<body><p><span class="text-T1">a</span>'
        '<span class="text-T2">b</span>'
        '<span class="text-T4">c</span></p></body></html>'
    )
    assert xhtml_has_text_autostyle(xhtml) is True
    assert xhtml_has_text_autostyle("<p>plain</p>") is False
    out = xhtml_to_semantic_html(xhtml, text_line_through=lt | {"T4"})
    assert '<span style="text-decoration:line-through">a</span>' in out, out
    assert '<span style="text-decoration:underline line-through; color:#ff0000">b</span>' in out, out
    assert '<span style="text-decoration:line-through">c</span>' in out, out


def test_fodt_named_character_style_line_through_inlined():
    fodt = """<office:document>
 <office:styles>
  <style:style style:name="Strike_20_Char" style:family="text">
   <style:text-properties style:text-line-through-style="solid"/>
  </style:style>
  <style:style style:name="Strike.Dot" style:family="text">
   <style:text-properties style:text-line-through-style="solid"/>
  </style:style>
  <style:style style:name="Child_20_Strike" style:family="text" style:parent-style-name="Strike_20_Char"/>
  <style:style style:name="Unstruck_20_Child" style:family="text" style:parent-style-name="Strike_20_Char">
   <style:text-properties style:text-line-through-style="none"/>
  </style:style>
 </office:styles>
 <office:automatic-styles>
  <style:style style:name="T1" style:family="text" style:parent-style-name="Strike_20_Char"/>
 </office:automatic-styles>
</office:document>"""
    lt = parse_fodt_text_line_through_sets(fodt)[0]
    assert {"Strike_20_Char", "Strike_Dot", "Child_20_Strike", "T1"} <= lt
    assert "Unstruck_20_Child" not in lt

    xhtml = (
        "<html><head><style></style></head>"
        '<body><p><span class="text-Strike_20_Char">a</span>'
        '<span class="text-Strike_Dot">b</span>'
        '<span class="text-Child_20_Strike">c</span>'
        '<span class="text-Unstruck_20_Child">d</span>'
        '<span class="text-T1">e</span></p></body></html>'
    )
    assert xhtml_has_text_autostyle(xhtml) is True
    assert xhtml_has_text_autostyle('<p style="text-align:center">plain</p>') is False
    out = xhtml_to_semantic_html(xhtml, text_line_through=lt)
    assert '<span style="text-decoration:line-through">a</span>' in out, out
    assert '<span style="text-decoration:line-through">b</span>' in out, out
    assert '<span style="text-decoration:line-through">c</span>' in out, out
    assert "<span>d</span>" in out, out
    assert '<span style="text-decoration:line-through">e</span>' in out, out


def test_fodt_inherited_no_line_through_on_character_style():
    fodt = """<office:document>
 <office:styles>
  <style:style style:name="Clear" style:family="text">
   <style:text-properties style:text-line-through-style="none"/>
  </style:style>
  <style:style style:name="Child" style:family="text" style:parent-style-name="Clear"/>
 </office:styles>
 <office:automatic-styles>
  <style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard">
   <style:text-properties style:text-line-through-style="solid"/>
  </style:style>
 </office:automatic-styles>
</office:document>"""
    text_lt, text_no_lt = parse_fodt_text_line_through_sets(fodt)
    assert "Child" in text_no_lt
    para_lt = parse_fodt_para_line_through(fodt)

    xhtml = (
        "<html><head><style></style></head>"
        '<body><p class="paragraph-P1">a <span class="text-Child">kid</span></p></body></html>'
    )
    out = xhtml_to_semantic_html(
        xhtml,
        text_line_through=text_lt,
        text_no_line_through=text_no_lt,
        para_line_through=para_lt,
    )
    assert '<span style="text-decoration:none">kid</span>' in out, out


def test_fodt_no_line_through_preserves_other_decoration():
    xhtml = (
        "<html><head><style>.text-T1 { text-decoration:underline; }</style></head>"
        '<body><p class="paragraph-P1">a <span class="text-T1">ul</span></p></body></html>'
    )
    out = xhtml_to_semantic_html(
        xhtml,
        text_no_line_through={"T1"},
        para_line_through={"P1"},
    )
    assert '<span style="text-decoration:none; text-decoration:underline">ul</span>' in out, out


def test_fodt_para_autostyle_line_through_inlined():
    fodt = """<office:document>
 <office:styles>
  <style:style style:name="StrikePara" style:family="paragraph" style:parent-style-name="Standard">
   <style:text-properties style:text-line-through-style="solid"/>
  </style:style>
 </office:styles>
 <office:automatic-styles>
  <style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard">
   <style:text-properties style:text-line-through-style="solid"/>
  </style:style>
  <style:style style:name="P2" style:family="paragraph" style:parent-style-name="StrikePara"/>
  <style:style style:name="P3" style:family="paragraph" style:parent-style-name="StrikePara">
   <style:text-properties style:text-line-through-style="none"/>
  </style:style>
  <style:style style:name="T2" style:family="text">
   <style:text-properties style:text-line-through-style="none"/>
  </style:style>
 </office:automatic-styles>
</office:document>"""
    plt = parse_fodt_para_line_through(fodt)
    assert plt == {"P1", "P2", "StrikePara"}
    text_lt, text_no_lt = parse_fodt_text_line_through_sets(fodt)
    assert text_no_lt == {"T2"}

    xhtml = (
        "<html><head><style></style></head>"
        "<body>"
        '<p class="paragraph-P1">whole <span class="text-T2">live</span> struck</p>'
        '<ol><li><p class="P2" style="margin-left:0cm;">list</p></li></ol>'
        '<table><tr><td><p class="paragraph-P1">cell</p></td></tr></table>'
        '<p class="paragraph-P3">live <span class="text-T2">plain</span></p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        autostyle_parents={"P1": "Standard", "P2": "StrikePara", "P3": "StrikePara"},
        text_line_through=text_lt,
        text_no_line_through=text_no_lt,
        para_line_through=plt,
        paragraph_styles=["Standard", "StrikePara"],
    )
    assert (
        '<p style="text-decoration:line-through" data-lo-style="Standard">'
        'whole <span style="text-decoration:none">live</span> struck</p>'
    ) in out, out
    assert '<p style="text-decoration:line-through" data-lo-style="StrikePara">list</p>' in out, out
    assert '<p style="text-decoration:line-through">cell</p>' in out, out
    assert '<p data-lo-style="StrikePara">live <span>plain</span></p>' in out, out


def test_fodt_named_para_line_through_resets_child_span():
    fodt = """<office:document>
 <office:styles>
  <style:style style:name="StrikePara" style:family="paragraph" style:parent-style-name="Standard">
   <style:text-properties style:text-line-through-style="solid"/>
  </style:style>
 </office:styles>
 <office:automatic-styles>
  <style:style style:name="T2" style:family="text">
   <style:text-properties style:text-line-through-style="none"/>
  </style:style>
 </office:automatic-styles>
</office:document>"""
    plt = parse_fodt_para_line_through(fodt)
    text_lt, text_no_lt = parse_fodt_text_line_through_sets(fodt)
    xhtml = (
        "<html><head><style></style></head>"
        '<body><p class="paragraph-StrikePara">b <span class="text-T2">kid</span></p></body></html>'
    )
    out = xhtml_to_semantic_html(
        xhtml,
        text_line_through=text_lt,
        text_no_line_through=text_no_lt,
        para_line_through=plt,
        paragraph_styles=["Standard", "StrikePara"],
    )
    assert '<p data-lo-style="StrikePara">b <span style="text-decoration:none">kid</span></p>' in out, out


def test_fodt_struck_span_resets_child_span_and_ends_on_close():
    fodt = """<office:document>
 <office:styles>
  <style:style style:name="Struck" style:family="text">
   <style:text-properties style:text-line-through-style="solid"/>
  </style:style>
 </office:styles>
 <office:automatic-styles>
  <style:style style:name="T1" style:family="text">
   <style:text-properties style:text-line-through-style="none"/>
  </style:style>
 </office:automatic-styles>
</office:document>"""
    text_lt, text_no_lt = parse_fodt_text_line_through_sets(fodt)
    xhtml = (
        "<html><head><style></style></head>"
        '<body><p><span class="text-Struck">a <span class="text-T1">plain</span></span>'
        ' <span class="text-T1">after</span></p></body></html>'
    )
    out = xhtml_to_semantic_html(
        xhtml,
        text_line_through=text_lt,
        text_no_line_through=text_no_lt,
    )
    assert (
        '<span style="text-decoration:line-through">a <span style="text-decoration:none">plain</span></span>'
        ' <span>after</span>'
    ) in out, out


def test_fodt_no_line_through_restates_enclosing_underline():
    xhtml = (
        "<html><head><style>"
        ".paragraph-UnderPara { text-decoration:underline; }"
        ".text-StruckUnder { text-decoration:underline; }"
        ".text-Link { text-decoration:underline; }"
        ".text-Clear { text-decoration:none ! important; }"
        "</style></head><body>"
        '<p class="paragraph-P1"><span class="text-Struck"><span class="text-T1">para</span></span></p>'
        '<p class="paragraph-UnderPara"><span class="text-Struck"><span class="text-T1">named</span></span>'
        ' <span class="text-Struck"><span class="text-Clear">cleared</span></span></p>'
        '<p><span class="text-StruckUnder"><span class="text-T1">span</span></span>'
        ' <span class="text-T1">after</span></p>'
        '<p><a href="https://example.com/" class="text-Link">'
        '<span class="text-Struck"><span class="text-T1">link</span></span></a>'
        ' <span class="text-Struck"><span class="text-T1">outside</span></span></p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        text_line_through={"Struck", "StruckUnder"},
        text_no_line_through={"T1", "Clear"},
        para_line_through={"P1"},
        paragraph_styles=["UnderPara"],
    )
    restated = '<span style="text-decoration:none; text-decoration:underline">'
    assert restated + "named</span>" in out, out
    assert '<span style="text-decoration:none">cleared</span>' in out, out
    assert restated + "span</span></span> <span>after</span>" in out, out
    assert restated + "link</span></span></a>" in out, out
    assert '<span style="text-decoration:none">outside</span>' in out, out
    assert '<span style="text-decoration:none">para</span>' in out, out


def test_fodt_no_line_through_respects_underline_reset():
    xhtml = (
        "<html><head><style>"
        ".paragraph-UnderPara { text-decoration:underline; }"
        ".text-Under { text-decoration:underline; }"
        ".text-Over { text-decoration:overline; }"
        ".text-Clear { text-decoration:none ! important; }"
        "</style></head><body>"
        '<p class="paragraph-UnderPara">'
        '<span class="text-Clear"><span class="text-Struck"><span class="text-T1">reset</span></span></span>'
        ' <span class="text-Struck"><span class="text-T1">after</span></span>'
        ' <span class="text-Over"><span class="text-Struck"><span class="text-T1">over</span></span></span></p>'
        '<p class="paragraph-UnderPara"><a href="https://example.com/" class="text-Clear">'
        '<span class="text-Struck"><span class="text-T1">plain link</span></span></a></p>'
        '<p><a href="https://example.com/" class="text-Under"><span class="text-Clear">'
        '<span class="text-Struck"><span class="text-T1">link</span></span></span></a></p>'
        '<p><a href="https://example.com/" class="text-Under">see '
        '<span class="text-Clear"><span class="text-Struck"><span class="text-T1">part</span></span></span></a></p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(
        xhtml,
        text_line_through={"Struck"},
        text_no_line_through={"T1"},
        paragraph_styles=["UnderPara"],
    )
    restated = '<span style="text-decoration:none; text-decoration:underline">'
    assert '<span style="text-decoration:none">reset</span>' in out, out
    assert restated + "after</span>" in out, out
    assert restated + "over</span>" in out, out
    assert '<span style="text-decoration:none">plain link</span>' in out, out
    assert restated + "link</span>" in out, out
    assert '<span style="text-decoration:none">part</span>' in out, out


def test_fodt_paragraph_background_vs_text_highlight():
    fodt = """<office:document>
 <office:automatic-styles>
  <style:style style:name="P1" style:family="paragraph" style:parent-style-name="Standard">
   <style:text-properties fo:background-color="#ffff00"/>
  </style:style>
  <style:style style:name="P2" style:family="paragraph" style:parent-style-name="Standard">
   <style:paragraph-properties fo:background-color="#ffffcc"/>
  </style:style>
 </office:automatic-styles>
</office:document>"""
    parents, overrides = parse_fodt_autostyles(fodt)
    assert overrides["P1"] == "char-background:#ffff00"
    assert overrides["P2"] == "background-color:#ffffcc"

    xhtml = (
        '<html><body>'
        '<p class="paragraph-P1">Highlighted</p>'
        '<p class="paragraph-P1">Shaded</p>'
        '<p class="paragraph-P2">ParaFill</p>'
        '</body></html>'
    )
    out = xhtml_to_semantic_html(
        xhtml,
        parents,
        overrides,
        paragraph_styles=["Standard"],
        para_char_bg_kinds=[(True, "#ffff00"), (False, "#ffff00")],
    )
    assert 'data-lo-para="highlight:#ffff00">Highlighted</p>' in out, out
    assert 'data-lo-para="char-background:#ffff00">Shaded</p>' in out, out
    assert 'data-lo-para="background-color:#ffffcc">ParaFill</p>' in out, out


def test_fodt_text_frame_paragraph_does_not_consume_body_highlight():
    xhtml = (
        '<html><body>'
        '<p class="paragraph-P3">Before <span id="Frame1" class="frame">'
        '<!--Next \'div\' was a \'draw:text-box\'.-->'
        '<div id="Frame1_box"><p class="paragraph-P2">Frame shaded</p></div>'
        '</span></p>'
        '<p class="paragraph-P1">Body highlighted</p>'
        '</body></html>'
    )
    out = xhtml_to_semantic_html(
        xhtml,
        {"P1": "Standard", "P2": "Framecontents"},
        {"P1": "char-background:#ffff00", "P2": "char-background:#ffff00"},
        paragraph_styles=["Standard", "Framecontents"],
        para_char_bg_kinds=[(True, "#ffff00")],
    )
    assert 'data-lo-para="highlight:#ffff00">Body highlighted</p>' in out, out
    assert 'data-lo-para="char-background:#ffff00">Frame shaded</p>' in out, out


def test_relabel_export_heading_numbers_takes_live_labels():
    from plugin.writer.xhtml_style_postprocess import (
        EXPORT_HEADING_ANCHOR_RE,
        HeadingLabel,
        relabel_export_heading_numbers,
    )

    xhtml = "".join((
        '<h3><a id="a_1_0_1_Subsection_One"><span>1.0.1</span></a>Subsection One</h3>',
        '<h2><a id="a__Section_Alpha"><span/></a>Section Alpha</h2>',
        '<h1><a id="a_2_Chapter_Two"><span>2</span></a>Chapter Two</h1>',
        '<h2><a id="a_I_1_Interpretation_rules"><span>I.1</span></a>Interpretation rules</h2>',
        '<h2 data-lo-style="Standard"><a id="a_2_2_Plain_outline"><span>2.2</span></a>Plain outline</h2>',
        '<h2><a id="a__Range_Heading"><span/></a>Range Heading</h2>',
        '<h1><a id="a_4_Tabinside"><span class="heading_numbering">4</span></a>Tab\tinside</h1>',
        '<h1><a id="a_2_Fees1note_body"><span class="heading_numbering">2</span></a>Fees</h1>',
    ))
    live = [
        HeadingLabel(3, "1.1.1", "Subsection One"),
        HeadingLabel(2, "", "Section Alpha"),
        HeadingLabel(1, "7", "Chapter Two"),
        HeadingLabel(2, "1.1", "Interpretation rules"),
        HeadingLabel(2, "", "Plain outline"),
        HeadingLabel(2, "3.1", "Range Heading"),
        HeadingLabel(1, "9", "Tab\tinside"),
        HeadingLabel(1, "Article II.", "Fees1"),
    ]
    out = relabel_export_heading_numbers(xhtml, live)
    matches = list(EXPORT_HEADING_ANCHOR_RE.finditer(out))
    assert len(matches) == len(live)

    expected = [
        ("1.1.1", "a_1_1_1_Subsection_One", "<span"),
        ("", "a__Section_Alpha", "<span"),
        ("7", "a_7_Chapter_Two", "<span"),
        ("1.1", "a_1_1_Interpretation_rules", "<span"),
        ("", "a__Plain_outline", "<span"),
        ("3.1", "a_3_1_Range_Heading", "<span"),
        ("9", "a_9_Tabinside", '<span class="heading_numbering"'),
        ("Article II.", "a_Article_II__Fees1note_body", '<span class="heading_numbering"'),
    ]
    for m, (exp_label, exp_id, exp_span) in zip(matches, expected, strict=True):
        assert (m["label"] or "") == exp_label
        assert m["id"] == exp_id
        assert m["span"] == exp_span


def test_relabel_export_heading_numbers_matches_non_ascii_visible_text():
    from plugin.writer.xhtml_style_postprocess import (
        HeadingLabel,
        relabel_export_heading_numbers,
    )

    xhtml = (
        '<h1 class="P1"><a id="a_2_________"><span>2</span></a>Введение</h1>'
        '<h1 class="P1"><a id="a_3_________________"><span>3</span></a>Ελληνικά — τέλος</h1>'
    )
    live = [
        HeadingLabel(1, "7", "Введение"),
        HeadingLabel(1, "8", "Ελληνικά — τέλος"),
    ]
    out = relabel_export_heading_numbers(xhtml, live)
    assert out == (
        '<h1 class="P1"><a id="a_7_________"><span>7</span></a>Введение</h1>'
        '<h1 class="P1"><a id="a_8_________________"><span>8</span></a>Ελληνικά — τέλος</h1>'
    )


def test_relabel_export_heading_numbers_never_shows_an_unmatched_number():
    from plugin.writer.xhtml_style_postprocess import (
        HeadingLabel,
        relabel_export_heading_numbers,
    )

    # Frame heading anchor with no live counterpart gets an empty span without shifting later headings;
    # a live tab-only heading is excluded without shifting.
    xhtml = (
        '<h1><a id="a_1_Frame_headingChapter_One"><span>1</span></a>'
        '<span class="frame"><div><h2><a id="a_0_1_Frame_heading"><span>0.1</span></a>Frame heading</h2></div></span>'
        'Chapter One</h1>'
        '<h1><a id="a_4_After_Tab"><span>4</span></a>After Tab</h1>'
    )
    live = [
        HeadingLabel(1, "1", "Chapter One"),
        HeadingLabel(1, "8", "\t"),
        HeadingLabel(1, "9", "After Tab"),
    ]
    out = relabel_export_heading_numbers(xhtml, live)
    assert '<a id="a_1_Frame_headingChapter_One"><span>1</span></a>' in out
    assert '<a id="a__Frame_heading"><span/></a>' in out
    assert '<a id="a_9_After_Tab"><span>9</span></a>' in out

    # A stray live heading matching no remaining anchor is skipped so later headings stay labelled,
    # and an unmatched live label is never placed on an unrelated anchor.
    shifted_xhtml = (
        '<h1><a id="a_1_Alpha"><span>1</span></a>Alpha</h1>'
        '<h1><a id="a_2_Beta"><span>2</span></a>Beta</h1>'
    )
    resynced_out = relabel_export_heading_numbers(
        shifted_xhtml,
        [HeadingLabel(1, "99", "Ghost"), HeadingLabel(1, "1", "Alpha"), HeadingLabel(1, "2", "Beta")],
    )
    assert resynced_out == (
        '<h1><a id="a_1_Alpha"><span>1</span></a>Alpha</h1>'
        '<h1><a id="a_2_Beta"><span>2</span></a>Beta</h1>'
    )
    unmatched_out = relabel_export_heading_numbers(shifted_xhtml, [HeadingLabel(1, "99", "Ghost")])
    assert unmatched_out == (
        '<h1><a id="a__Alpha"><span/></a>Alpha</h1>'
        '<h1><a id="a__Beta"><span/></a>Beta</h1>'
    )

    # Look-ahead pauses when live[idx] matches a later anchor: a frame heading whose text
    # contains a later heading's word ("Heading" in "Frame heading") does not steal that label.
    frame_collision_xhtml = (
        '<h2><a id="a_0_1_Frame_heading"><span>0.1</span></a>Frame heading</h2>'
        '<h2><a id="a_1_1_Section_Alpha"><span>1.1</span></a>Section Alpha</h2>'
        '<h2><a id="a_1_2_Heading"><span>1.2</span></a>Heading</h2>'
    )
    frame_collision_out = relabel_export_heading_numbers(
        frame_collision_xhtml,
        [HeadingLabel(2, "1.1", "Section Alpha"), HeadingLabel(2, "1.2", "Heading")],
    )
    assert frame_collision_out == (
        '<h2><a id="a__Frame_heading"><span/></a>Frame heading</h2>'
        '<h2><a id="a_1_1_Section_Alpha"><span>1.1</span></a>Section Alpha</h2>'
        '<h2><a id="a_1_2_Heading"><span>1.2</span></a>Heading</h2>'
    )

    # A list-heading look-alike whose span text does not match the anchor id prefix stays untouched.
    lookalike = '<h1><a id="a_2__Services"><span class="T1">Services</span></a></h1>'
    assert relabel_export_heading_numbers(lookalike, [HeadingLabel(1, "2.", "Services")]) == lookalike

    # A substring-only match yields to a later exact match at the same level
    # (e.g. a frame/footnote heading "Payment Terms Table" before body "Payment Terms").
    substring_yield_xhtml = (
        '<h2><a id="a_1_Payment_Terms_Table"><span>1</span></a>Payment Terms Table</h2>'
        '<h2><a id="a_2_Payment_Terms"><span>2</span></a>Payment Terms</h2>'
    )
    substring_yield_out = relabel_export_heading_numbers(
        substring_yield_xhtml,
        [HeadingLabel(2, "1.2", "Payment Terms")],
    )
    assert substring_yield_out == (
        '<h2><a id="a__Payment_Terms_Table"><span/></a>Payment Terms Table</h2>'
        '<h2><a id="a_1_2_Payment_Terms"><span>1.2</span></a>Payment Terms</h2>'
    )

    # A stray containment-only live heading yields to a later exact live heading.
    exact_live_out = relabel_export_heading_numbers(
        '<h2><a id="a_1_Payment_Terms_Table"><span>1</span></a>Payment Terms Table</h2>',
        [HeadingLabel(2, "1.1", "Payment Terms"), HeadingLabel(2, "1.2", "Payment Terms Table")],
    )
    assert exact_live_out == (
        '<h2><a id="a_1_2_Payment_Terms_Table"><span>1.2</span></a>Payment Terms Table</h2>'
    )

    # A body heading whose id fold includes an anchored non-heading frame still consumes
    # when a later duplicate-title heading is already backed by its own live entry.
    duplicate_title_xhtml = (
        '<h1><a id="a_1_NoteIntroduction"><span>1</span></a><span class="frame">Note</span>Introduction</h1>'
        '<h1><a id="a_2_Introduction"><span>2</span></a>Introduction</h1>'
    )
    duplicate_title_out = relabel_export_heading_numbers(
        duplicate_title_xhtml,
        [HeadingLabel(1, "1", "Introduction"), HeadingLabel(1, "2", "Introduction")],
    )
    assert duplicate_title_out == (
        '<h1><a id="a_1_NoteIntroduction"><span>1</span></a><span class="frame">Note</span>Introduction</h1>'
        '<h1><a id="a_2_Introduction"><span>2</span></a>Introduction</h1>'
    )


def test_relabel_export_heading_numbers_list_style_headings():
    from plugin.writer.html_import_prep import (
        strip_export_heading_numbers,
        strip_export_list_labels,
    )
    from plugin.writer.xhtml_style_postprocess import (
        HeadingLabel,
        relabel_export_heading_numbers,
    )

    # body.xsl:2636-2685 list-numbered headings carry a float label span before <a id="a_...">;
    # relabel rewrites both the float span and the anchor id, blanks unmatched frame headings,
    # keeps list and outline headings from cross-matching, and supports levels > 6.
    xhtml = (
        '<ol><li>'
        '<h1 class="P1" style="margin-left:0cm;">'
        '<span class="ListLabel_20_1" style="display:block;float:left;min-width:0cm;">Article I.</span>'
        '<a id="a_Article_I__Services">Services</a><span class="odfLiEnd"/>\xa0</h1>'
        '<ol><li>'
        '<h2 class="P2" style="margin-left:0cm;">'
        '<span class="ListLabel_20_2" style="display:block;float:left;min-width:0cm;">1.2</span>'
        '<a id="a_1_2_Meaning_of_terms">Meaning of terms</a><span class="odfLiEnd"/>\xa0</h2>'
        '</li><li>'
        '<h2 class="P2" style="margin-left:0cm;">'
        '<span style="display:block;float:left;min-width:0cm;"><!-- \xa0 --></span>'
        '<a id="a__Empty_Filter_Label">Empty Filter Label</a><span class="odfLiEnd"/>\xa0</h2>'
        '</li><li>'
        '<h2 class="P2" style="margin-left:0cm;">'
        '<span style="display:block;float:left;min-width:0cm;"> 1.</span>'
        '<a id="a__1__Leading_Space">Leading Space</a><span class="odfLiEnd"/>\xa0</h2>'
        '</li></ol></li></ol>'
        '<h1><a id="a_9_Services"><span>9</span></a>Services</h1>'
        '<h1 class="P1" style="margin-left:0cm;">'
        '<span style="display:block;float:left;min-width:0cm;">1.</span>'
        '<a id="a_1__Frame_List_Heading">Frame List Heading</a><span class="odfLiEnd"/>\xa0</h1>'
        '<h1 class="P1" style="margin-left:0cm;">'
        '<span style="display:block;float:left;min-width:0cm;">2.</span>'
        '<a id="a_2__________">Введение</a><span class="odfLiEnd"/>\xa0</h1>'
        '<h7 class="P7" style="margin-left:0cm;">'
        '<span style="display:block;float:left;min-width:0cm;">1.</span>'
        '<a id="a_1__Deep_Heading">Deep Heading</a><span class="odfLiEnd"/>\xa0</h7>'
    )
    live = [
        HeadingLabel(1, "Article II.", "Services", is_list=True),
        HeadingLabel(2, "1.1", "Meaning of terms", is_list=True),
        HeadingLabel(2, "A.", "Empty Filter Label", is_list=True),
        HeadingLabel(2, "(a)", "Leading Space", is_list=True),
        HeadingLabel(1, "3", "Services", is_list=False),
        HeadingLabel(1, "", "Введение", is_list=True),
        HeadingLabel(7, "1.1.1.1.1.1.1", "Deep Heading", is_list=True),
    ]
    out = relabel_export_heading_numbers(xhtml, live)

    assert '>Article II.</span><a id="a_Article_II__Services">Services</a>' in out, out
    assert '>1.1</span><a id="a_1_1_Meaning_of_terms">Meaning of terms</a>' in out, out
    assert '>A.</span><a id="a_A__Empty_Filter_Label">Empty Filter Label</a>' in out, out
    assert '>(a)</span><a id="a__a__Leading_Space">Leading Space</a>' in out, out
    assert '<h1><a id="a_3_Services"><span>3</span></a>Services</h1>' in out, out
    assert 'min-width:0cm;"/><a id="a__Frame_List_Heading">Frame List Heading</a>' in out, out
    assert 'min-width:0cm;"/><a id="a__________">Введение</a>' in out, out
    assert '>1.1.1.1.1.1.1</span><a id="a_1_1_1_1_1_1_1_Deep_Heading">Deep Heading</a>' in out, out

    # Every relabelled list heading (including h7-h10) strips cleanly on write-back.
    cleaned = strip_export_list_labels(strip_export_heading_numbers(out))
    assert 'id="a_' not in cleaned, cleaned
    assert "display:block;float:" not in cleaned, cleaned
    assert "Article II." not in cleaned and "Services" in cleaned, cleaned
    assert "1.1.1.1.1.1.1" not in cleaned and "Deep Heading" in cleaned, cleaned


def test_relabelled_read_strips_like_the_filter_read():
    from plugin.writer.html_import_prep import strip_export_heading_numbers
    from plugin.writer.xhtml_style_postprocess import (
        HeadingLabel,
        relabel_export_heading_numbers,
    )

    raw_numbered = '<h1><a id="a_1_Definitions"><span class="heading_numbering">1</span></a>Definitions</h1>'
    raw_empty = '<h1><a id="a__Definitions"><span/></a>Definitions</h1>'
    labels = ("Article III.", "1.1", 'Art. "3" <x> & y', "Article\xa0I.", "Статья 1.", "第1章", "")
    for raw in (raw_numbered, raw_empty):
        expected = strip_export_heading_numbers(raw)
        for label in labels:
            relabelled = relabel_export_heading_numbers(raw, [HeadingLabel(1, label, "Definitions")])
            stripped = strip_export_heading_numbers(relabelled)
            assert stripped == expected, (label, relabelled, stripped)
            assert 'id="a_' not in stripped, (label, stripped)


def test_export_list_label_re_many_comments_does_not_hang():
    from plugin.writer.xhtml_style_postprocess import (
        EXPORT_LIST_HEADING_ANCHOR_RE,
        EXPORT_LIST_LABEL_RE,
        export_list_label_text,
    )

    span_prefix = '<span style="display:block;float:left;min-width:1cm">'
    unclosed = span_prefix + "<!--x-->" * 40 + "<b>"
    assert EXPORT_LIST_LABEL_RE.search(unclosed) is None

    unclosed_heading = "<h1>" + span_prefix + "<!--x-->" * 40 + '<a id="a_1_X">X</a></h1>'
    assert EXPORT_LIST_HEADING_ANCHOR_RE.search(unclosed_heading) is None

    m = EXPORT_LIST_LABEL_RE.search(span_prefix + "1.<!-- c --></span>")
    assert m is not None
    assert export_list_label_text(m["label"]) == "1."


def test_html_passthrough_parser_preserves_bare_entity_text():
    from plugin.writer.xhtml_style_postprocess import HtmlPassthroughParser

    for sample, expected in (
        ("<p>AT&T\tInc.</p>", "AT&T\tInc."),
        ("<p>AT&amp;T &amp &#65 &#65; &#x41 &#x41;</p>", "AT&amp;T &amp &#65 &#65; &#x41 &#x41;"),
        ("<p>line1\nAT&T</p>\n<p>M&A &lt;B&gt;</p>", "line1\nAT&T\nM&A &lt;B&gt;"),
    ):
        parser = HtmlPassthroughParser()
        parser.feed(sample)
        parser.close()
        assert parser.result() == expected, sample

    chunked = HtmlPassthroughParser()
    for chunk in ("<p>line1\n", "AT&", "T\tInc.</p>"):
        chunked.feed(chunk)
    chunked.close()
    assert chunked.result() == "line1\nAT&T\tInc."


def test_parse_fodt_text_case_reads_own_and_inherited_values():
    def style(name: str, family: str, attrs: str, parent: str = "") -> str:
        parent_attr = f' style:parent-style-name="{parent}"' if parent else ""
        return f'<style:style style:name="{name}" style:family="{family}"{parent_attr}><style:text-properties {attrs}/></style:style>'

    small = 'fo:font-variant="small-caps" fo:text-transform="none"'
    upper = 'fo:font-variant="normal" fo:text-transform="uppercase"'
    off = 'fo:font-variant="normal" fo:text-transform="none"'
    fodt = (
        "<office:styles>"
        + style("Small_20_Term", "text", small)
        + style("Loud", "paragraph", upper)
        + "</office:styles><office:automatic-styles>"
        + style("T1", "text", 'fo:color="#ff0000"', "Small_20_Term")
        + style("T2", "text", upper)
        + style("T3", "text", off)
        + style("T4", "text", 'fo:color="#ff0000"')
        + style("P1", "paragraph", small)
        + style("P2", "paragraph", 'fo:color="#ff0000"', "Loud")
        + "</office:automatic-styles>"
    )
    spans, paras = parse_fodt_text_case(fodt)
    assert spans == {
        "Small_20_Term": "font-variant:small-caps",
        "T1": "font-variant:small-caps",
        "T2": "text-transform:uppercase",
        # A run that switches its paragraph style's capitals off.
        "T3": "text-transform:none",
    }
    # P2 takes its capitals from the style that data-lo-style names.
    assert paras == {"P1": "font-variant:small-caps"}
    assert parse_fodt_text_case(fodt.replace("fo:font-variant", "x").replace("fo:text-transform", "y")) == ({}, {})


def test_parse_fodt_text_case_reads_underline_kinds():
    def style(name: str, family: str, attrs: str, parent: str = "") -> str:
        parent_attr = f' style:parent-style-name="{parent}"' if parent else ""
        return f'<style:style style:name="{name}" style:family="{family}"{parent_attr}><style:text-properties {attrs}/></style:style>'

    fodt = (
        "<office:styles>"
        + style("SmallCap", "text", 'fo:font-variant="small-caps"')
        + style("Dbl", "text", 'style:text-underline-style="solid" style:text-underline-type="double"')
        + "</office:styles><office:automatic-styles>"
        + style("T1", "text", 'style:text-underline-style="solid" style:text-underline-type="double" style:text-underline-width="auto"')
        + style("T2", "text", 'style:text-underline-style="solid" style:text-underline-width="bold"', "SmallCap")
        + style("T3", "text", 'style:text-underline-style="solid" style:text-underline-width="auto"')
        + style("T4", "text", 'style:text-underline-style="wave" style:text-underline-width="bold"')
        + style("T5", "text", 'style:text-underline-style="dotted"')
        + style("T6", "text", 'style:text-underline-style="dash"')
        + style("Sgl", "text", 'style:text-underline-style="solid" style:text-underline-width="auto"', "Dbl")
        + style("DblColor", "text", 'fo:color="#ff0000"', "Dbl")
        + style("P1", "paragraph", 'style:text-underline-style="solid" style:text-underline-width="bold"')
        + style("P2", "paragraph", 'text:display="none"')
        + "</office:automatic-styles>"
    )
    spans, paras = parse_fodt_text_case(fodt)
    assert spans == {
        "SmallCap": "font-variant:small-caps",
        "Dbl": "text-decoration-style:double",
        "T1": "text-decoration-style:double",
        "T2": "font-variant:small-caps; text-decoration-thickness:2px",
        "T4": "text-decoration-style:wavy; text-decoration-thickness:2px",
        "T5": "text-decoration-style:dotted",
        "T6": "text-decoration-style:dashed",
        # Sgl explicitly sets a plain underline, so it stops inheriting Dbl; DblColor sets none, so it inherits.
        "DblColor": "text-decoration-style:double",
    }
    assert paras == {"P1": "text-decoration-thickness:2px", "P2": "display:none"}


def test_space_runs_tell_tabs_from_long_spaces():
    """The XHTML export writes a tab and 8 spaces alike; the text in front, from the flat ODF, tells which it was."""
    fodt = (
        "<office:text>"
        "<text:p>Signed <text:span><text:tab/></text:span>Date</text:p>"
        '<text:p>R&amp;D  <text:span><text:s text:c="2"/><text:tab/><text:tab/></text:span>Lead</text:p>'
        '<text:p>Amount <text:s text:c="8"/>due</text:p>'
        '<text:p>Seller <text:span><text:tab/></text:span> <text:s text:c="8"/>Buyer</text:p>'
        '<text:h><text:s text:c="8"/>Indented</text:h>'
        "<text:list><text:list-item><text:p>Item <text:tab/>note</text:p></text:list-item></text:list>"
        "<text:p>One<text:note><text:note-body><text:p>Aside <text:tab/></text:p></text:note-body></text:note> <text:tab/></text:p>"
        "</office:text>"
    )
    runs = parse_fodt_space_runs(fodt)
    assert runs.tabs == {"Signed", "R&D", "R&D\t", "Item", "One", "Seller"}
    assert runs.spaces == {"Amount", "", "Seller\t"}

    tab8 = "\xa0 " * 4
    raw = (
        f"<html><body><p>Signed <span class=\"text-T1\">{tab8}</span>Date</p>"
        f"<p>R&amp;D <span class=\"text-T1\">\xa0 {tab8}{tab8}</span>Lead</p>"
        f"<p>Amount {tab8}due</p>"
        f'<p>Seller <span class="text-T1">{tab8}</span> {tab8}Buyer</p>'
        f"<h1>{tab8}Indented</h1>"
        f'<ul><li><p><span style="display:block;float:left;min-width:0.635cm">1.</span>Item {tab8}note'
        '<span class="odfLiEnd"/>\xa0</p></li></ul></body></html>'
    )
    out = xhtml_to_semantic_html(raw, space_runs=runs)
    assert "<p>Signed <span>\t</span>Date</p>" in out
    assert "<span>\xa0 \t\t</span>Lead</p>" in out
    assert f"<p>Amount {tab8}due</p>" in out
    assert f"<p>Seller <span>\t</span> {tab8}Buyer</p>" in out
    assert f"<h1>{tab8}Indented</h1>" in out
    assert "Item \tnote" in out


def test_space_runs_spaces_then_tab_guard_carry_and_count():
    """Paragraph-start runs stay spaces, spaces carry across spans to a tab, and extra spaces do not match as extra tabs."""
    fodt = (
        "<office:text>"
        '<text:p text:style-name="P1"><text:s text:c="8"/><text:tab/>Item</text:p>'
        '<text:p text:style-name="P1"><text:s text:c="16"/>Sub item</text:p>'
        '<text:p text:style-name="P1">N<text:span text:style-name="T1">ame <text:s text:c="8"/></text:span>'
        '<text:span text:style-name="T1"><text:tab/>Date</text:span></text:p>'
        '<text:p text:style-name="P1"><text:span text:style-name="T1">Label <text:s text:c="8"/><text:tab/>a</text:span></text:p>'
        '<text:p text:style-name="P1"><text:span text:style-name="T1">Label <text:s text:c="24"/>x</text:span></text:p>'
        "</office:text>"
    )
    runs = parse_fodt_space_runs(fodt)
    tab8 = "\xa0 " * 4
    raw = (
        "<html><head><style>.text-T1{font-weight:bold;}</style></head><body>"
        f'<p class="paragraph-P1">{tab8}{tab8}Sub item</p>'
        f'<p class="paragraph-P1">N<span class="text-T1">ame {tab8}</span><span class="text-T1">{tab8}Date</span></p>'
        f'<p class="paragraph-P1"><span class="text-T1">Label {tab8}{tab8}a</span></p>'
        f'<p class="paragraph-P1"><span class="text-T1">Label {tab8}{tab8}{tab8}x</span></p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(raw, has_tabs=True, space_runs=runs)
    assert f"<p>{tab8}{tab8}Sub item</p>" in out
    assert f'<p>N<span style="font-weight:bold">ame {tab8}</span><span style="font-weight:bold">\tDate</span></p>' in out
    assert f'<p><span style="font-weight:bold">Label {tab8}\ta</span></p>' in out
    assert f'<p><span style="font-weight:bold">Label {tab8}{tab8}{tab8}x</span></p>' in out


def test_parse_fodt_text_fonts_escapes_attribute_quotes_and_keeps_single_quotes():
    """Font names written into style attributes escape quotes and ampersands while keeping LO's single quotes."""
    fodt = (
        "<office:automatic-styles>"
        '<style:style style:name="T1" style:family="text">'
        '<style:text-properties fo:font-family="A&quot;B&amp;C"/></style:style>'
        '<style:style style:name="T2" style:family="text">'
        '<style:text-properties fo:font-family="\'Segoe UI Symbol\'"/></style:style>'
        '<style:style style:name="T3" style:family="text">'
        '<style:text-properties style:font-name="Arial" fo:font-family="Arial"/></style:style>'
        "</office:automatic-styles>"
    )
    fonts = parse_fodt_text_fonts(fodt)
    assert fonts == {"T1": "font-family:A&quot;B&amp;C", "T2": "font-family:'Segoe UI Symbol'"}
    raw = (
        "<html><head><style>.text-T1{font-weight:bold;}</style></head><body>"
        '<p class="paragraph-P1"><span class="text-T1">x</span><span class="text-T2">\u2610</span></p>'
        "</body></html>"
    )
    out = xhtml_to_semantic_html(raw, text_fonts=fonts)
    assert '<span style="font-weight:bold; font-family:A&quot;B&amp;C">x</span>' in out
    assert '<span style="font-family:\'Segoe UI Symbol\'">\u2610</span>' in out


def test_blank_paragraph_without_the_export_filler_gets_one():
    """A blank paragraph that starts a page has a ``text:soft-page-break`` child, so the export writes ``<p/>``."""
    out = xhtml_to_semantic_html('<html><body><p>One</p><p class="paragraph-P1"/><p><a id="Mark"/></p><p>Two</p></body></html>')
    assert out.count("\xa0</p>") == 2, out
    assert '<a id="Mark"/>\xa0</p>' in out
    assert "<p>One</p>" in out
    assert "<p>Two</p>" in out


def test_table_cell_paragraph_shows_the_text_formatting_set_on_it():
    """The cell has no data-lo-para, and the font goes by its family name, not by the name of its font face."""
    fodt = (
        '<office:font-face-decls><style:font-face style:name="Arial1" svg:font-family="Arial" style:font-pitch="variable"/>'
        '</office:font-face-decls><office:automatic-styles><style:style style:name="P1" style:family="paragraph"'
        ' style:parent-style-name="Standard"><style:paragraph-properties fo:text-align="center"/><style:text-properties'
        ' fo:color="#ffffff" style:font-name="Arial1" fo:font-weight="bold"/></style:style></office:automatic-styles>'
    )
    parents, overrides = parse_fodt_autostyles(fodt)
    raw = (
        '<html><body><p class="paragraph-P1">Body</p><table><tr><td><p class="paragraph-P1">Order</p>'
        '<ul><li><p class="P1" style="margin-left:1cm;">Item</p></li></ul></td></tr></table></body></html>'
    )
    out = xhtml_to_semantic_html(raw, parents, overrides, paragraph_styles=["Standard"])
    css = "font-family:Arial; font-weight:bold; color:#ffffff"
    assert f'data-lo-para="text-align:center; {css}">Body</p>' in out
    assert f'<p style="{css}">Order</p>' in out
    assert f'style="margin-left:1cm; {css}">Item</p>' in out
