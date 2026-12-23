# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# get_content embeds the paragraph style model in the HTML: each named-style block
# carries a COMPACT data-lo-style token (no spaces: "Heading1"), direct char overrides are
# inlined as style="..." (no synthetic classes leak), and synthetic autostyle paragraphs are
# omitted (write treats a missing token as the default body style). Read path = XHTML Writer
# File filter + pure string post-process; write path resolves compact tokens -> UNO names.
# See docs/writer/html-style-model-plan.md.
import uno  # noqa: F401
from com.sun.star.awt import Size
from com.sun.star.table import BorderLine2
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_PARAGRAPH

from plugin.doc.text_helpers import iter_elements
from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import logo_32_path, native_writer_tool_context, with_native_doc
from plugin.writer.apply_document_content import ApplyDocumentContent
import plugin.writer.html_export as fmt
from tests.writer.doc_builders import accept_all_changes, body_paragraphs, reject_all_changes
from tests.writer.roundtrip import roundtrip


def _para_style_names(doc):
    return [para.getPropertyValue("ParaStyleName") for para in body_paragraphs(doc.getText())]


# --- Read path: named styles -> compact data-lo-style tokens ---------------

@native_test
@with_native_doc("writer")
def test_read_named_styles_emit_compact_tokens_uno(ctx, doc):
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    text.insertString(cur, "Big Title", False)
    text.insertControlCharacter(cur, 0, False)  # PARAGRAPH_BREAK
    cur.setPropertyValue("ParaStyleName", "Caption")
    text.insertString(cur, "Figure 1 caption", False)
    text.insertControlCharacter(cur, 0, False)  # PARAGRAPH_BREAK
    cur.setPropertyValue("ParaStyleName", "Standard")
    cur.setPropertyValue("CharColor", -1)
    text.insertString(cur, "normal ", False)
    cur.setPropertyValue("CharColor", 0xFF0000)
    text.insertString(cur, "RED", False)
    cur.setPropertyValue("CharColor", -1)
    text.insertString(cur, " end", False)

    content = fmt.document_to_content(doc, ctx, scope="full")

    # Named styles surfaced as COMPACT (space-free) tokens.
    assert 'data-lo-style="Heading1"' in content, content
    assert 'data-lo-style="Caption"' in content, content
    # Direct char override inlined; no synthetic classes leak.
    assert "ff0000" in content.lower(), content
    assert "text-T" not in content, content
    assert "paragraph-" not in content, content


@native_test
@with_native_doc("writer")
@roundtrip
def test_read_order_survives_table_uno(ctx, doc):
    """A table between two paragraphs must not desync style assignment, and cells must not leak."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Heading 2")
    text.insertString(cur, "Before table", False)
    text.insertControlCharacter(cur, 0, False)  # PARAGRAPH_BREAK

    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(2, 2)
    text.insertTextContent(cur, table, False)

    cur.gotoEnd(False)
    cur.setPropertyValue("ParaStyleName", "Caption")
    text.insertString(cur, "After table", False)

    content = fmt.document_to_content(doc, ctx, scope="full")

    assert 'data-lo-style="Heading2"' in content, content
    assert 'data-lo-style="Caption"' in content, content
    i_before = content.index('data-lo-style="Heading2"')
    i_table = content.lower().index("<table")
    i_after = content.index('data-lo-style="Caption"')
    assert i_before < i_table < i_after, "table desynced data-lo-style ordering: %s" % content
    assert "paragraph-" not in content, content


# --- Write path: apply_content honors compact data-lo-style -------

@native_test
@with_native_doc("writer")
def test_write_compact_token_applies_uno(ctx, doc):
    """Compact tokens drive the paragraph style; 'Heading2' resolves to UNO 'Heading 2'."""
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="full_document",
        content='<p data-lo-style="Caption">cap</p>\n<p data-lo-style="Heading2">head</p>')
    assert res.get("status") == "ok", res
    names = _para_style_names(doc)
    assert "Caption" in names, names
    assert "Heading 2" in names, names


@native_test
@with_native_doc("writer")
def test_write_compact_heading1_resolves_to_spaced_uno(ctx, doc):
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="full_document",
        content='<p data-lo-style="Heading1">title</p>')
    assert res.get("status") == "ok", res
    text = doc.getText()
    assert text.createTextCursorByRange(text.getStart()).getPropertyValue("ParaStyleName") == "Heading 1", \
        _para_style_names(doc)


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_compact_textbody_resolves_to_spaced_uno(ctx, doc):
    """Regression: the compact token 'Textbody' (LO name 'Text body', lowercase b) must resolve
    to the real UNO 'Text body' — NOT fall back to Standard. Guards the prompt/code contract."""
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="full_document",
        content='<p data-lo-style="Textbody">body text</p>')
    assert res.get("status") == "ok", res
    text = doc.getText()
    assert text.createTextCursorByRange(text.getStart()).getPropertyValue("ParaStyleName") == "Text body", \
        _para_style_names(doc)


@native_test
@with_native_doc("writer")
def test_write_spaced_form_still_works_uno(ctx, doc):
    """Back-compat: an agent that passes the spaced UNO name still resolves correctly."""
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="full_document",
        content='<p data-lo-style="Heading 1">title</p>')
    assert res.get("status") == "ok", res
    text = doc.getText()
    assert text.createTextCursorByRange(text.getStart()).getPropertyValue("ParaStyleName") == "Heading 1", \
        _para_style_names(doc)


@native_test
@with_native_doc("writer")
def test_write_preserves_inline_override_uno(ctx, doc):
    """Applying the named style must not wipe the inline char override the import laid down."""
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="full_document",
        content='<p data-lo-style="Heading1">title <span style="color: #ff0000">red</span></p>')
    assert res.get("status") == "ok", res
    text = doc.getText()
    assert text.createTextCursorByRange(text.getStart()).getPropertyValue("ParaStyleName") == "Heading 1", \
        _para_style_names(doc)
    found_red = False
    for para in body_paragraphs(text):
        pe = para.createEnumeration()
        while enum_has_more(pe):
            portion = pe.nextElement()
            try:
                if int(portion.getPropertyValue("CharColor")) == 0xFF0000:
                    found_red = True
            except Exception:
                pass
    assert found_red, "inline red override was lost after applying data-lo-style"


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_unknown_token_falls_back_to_standard_uno(ctx, doc):
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="full_document",
        content='<p data-lo-style="NoSuchStyleXYZ">x</p>')
    assert res.get("status") == "ok", res
    assert "Standard" in _para_style_names(doc), _para_style_names(doc)
    warnings = res.get("warnings") or []
    assert any(
        w.get("code") == "STYLE_NOT_FOUND" and "NoSuchStyleXYZ" in w.get("message", "")
        for w in warnings
    ), warnings


@native_test
@with_native_doc("writer")
@roundtrip
def test_read_write_round_trip_uno(ctx, doc):
    """Read a styled doc -> semantic content (compact tokens) -> write it back -> styles preserved."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    text.insertString(cur, "Title", False)
    text.insertControlCharacter(cur, 0, False)  # PARAGRAPH_BREAK
    cur.setPropertyValue("ParaStyleName", "Caption")
    text.insertString(cur, "Cap", False)

    content = fmt.document_to_content(doc, ctx, scope="full")
    assert 'data-lo-style="Heading1"' in content, content  # compact token round-trips
    res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), target="full_document", content=content)
    assert res.get("status") == "ok", res
    names = _para_style_names(doc)
    assert "Heading 1" in names, names
    assert "Caption" in names, names


@native_test
@with_native_doc("writer")
def test_write_div_wrapper_does_not_desync_styles_uno(ctx, doc):
    """A <div> is a transparent container: it must not consume a positional style slot, so an
    off-contract wrapper does not shift styles onto the wrong paragraphs."""
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="full_document",
        content='<div><p data-lo-style="Heading1">first</p><p data-lo-style="Caption">second</p></div>')
    assert res.get("status") == "ok", res
    text = doc.getText()
    pairs = [(el.getPropertyValue("ParaStyleName"), el.getString()) for el in body_paragraphs(text)]
    by_text = {t: s for s, t in pairs}
    assert by_text.get("first") == "Heading 1", pairs
    assert by_text.get("second") == "Caption", pairs


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_ambiguous_token_falls_back_to_standard_uno(ctx, doc):
    """Exact name wins when 'Heading 1' and literal 'Heading1' coexist (so both round-trip
    after read emits exact names), while a space-free token with no exact match ('AB' for
    'A B' and 'A  B') is still ambiguous and fails safe to 'Standard'."""
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    created = []
    for name in ("Heading1", "A B", "A  B"):
        if not fam.hasByName(name):
            st = doc.createInstance("com.sun.star.style.ParagraphStyle")
            fam.insertByName(name, st)
            created.append(name)
    try:
        res_exact = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="full_document",
            content='<h1 data-lo-style="Heading 1">h</h1><p data-lo-style="Heading1">lit</p>')
        assert res_exact.get("status") == "ok", res_exact
        assert _para_pairs(doc) == [("Heading 1", "h"), ("Heading1", "lit")]

        res_ambig = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="full_document",
            content='<p data-lo-style="AB">x</p>')
        assert res_ambig.get("status") == "ok", res_ambig
        text = doc.getText()
        applied = text.createTextCursorByRange(text.getStart()).getPropertyValue("ParaStyleName")
        assert applied == "Standard", "ambiguous token resolved to %r instead of Standard" % applied
        warnings = res_ambig.get("warnings") or []
        assert any(
            w.get("code") == "AMBIGUOUS_NAME"
            and "'A B'" in w.get("message", "")
            and "'A  B'" in w.get("message", "")
            for w in warnings
        ), warnings
    finally:
        for name in created:
            if fam.hasByName(name):
                fam.removeByName(name)


@native_test
@with_native_doc("writer")
def test_write_data_lo_style_with_math_uno(ctx, doc):
    """A compact token must apply even when the paragraph contains math (math import branch)."""
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="full_document",
        content='<p data-lo-style="Heading1">Equation \\(x^2\\) here</p>')
    assert res.get("status") == "ok", res
    text = doc.getText()
    assert text.createTextCursorByRange(text.getStart()).getPropertyValue("ParaStyleName") == "Heading 1", \
        _para_style_names(doc)


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_then_read_recovers_token_via_fodt_uno(ctx, doc):
    """THE round-trip proof: writing a paragraph makes the StarWriter import stamp direct char
    props, so on re-export the paragraph is an autostyle whose XHTML CSS matches no named rule
    (the wall). The flat-ODF parent map recovers the real style name on re-read."""
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="full_document",
        content='<p data-lo-style="Caption">just a caption</p>')
    assert res.get("status") == "ok", res
    content = fmt.document_to_content(doc, ctx, scope="full")
    # The token survives only through the flat-ODF parent map.
    assert 'data-lo-style="Caption"' in content, content
    assert "paragraph-" not in content, content


def _para_pairs(doc):
    return [(p.getPropertyValue("ParaStyleName"), p.getString()) for p in body_paragraphs(doc.getText())]


def _para_by_text(doc, needle):
    """Return the com.sun.star.text.Paragraph whose text contains *needle* (first match)."""
    for p in body_paragraphs(doc.getText()):
        if needle in p.getString():
            return p
    raise AssertionError("no paragraph containing %r" % needle)


@native_test
@with_native_doc("writer")
def test_write_blank_beginning_applies_heading1_uno(ctx, doc):
    """Blank doc + target=beginning + styled HTML → first para is Heading 1."""
    text = doc.getText()
    text.setString("")
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="beginning",
        content=['<p data-lo-style="Heading1">Intro</p>', '<p>body</p>'])
    assert res.get("status") == "ok", res
    pairs = _para_pairs(doc)
    assert pairs, pairs
    assert pairs[0][0] == "Heading 1", pairs
    assert "Intro" in pairs[0][1], pairs
    assert any(t.strip() == "body" or t == "body" for _, t in pairs), pairs


@native_test
@with_native_doc("writer")
def test_write_beginning_styles_new_heading_keeps_existing_body_uno(ctx, doc):
    """target=beginning: new Heading1 is styled; existing body text + ParaStyleName unchanged."""
    text = doc.getText()
    text.setString("Existing body text")
    _baseline = text.createTextCursor()
    _baseline.gotoStart(False)
    _baseline.gotoEnd(True)
    # Prefer Text body when present; fall back to Standard (both are default body styles).
    try:
        _baseline.setPropertyValue("ParaStyleName", "Text body")
    except Exception:
        _baseline.setPropertyValue("ParaStyleName", "Standard")
    body_style = _baseline.getPropertyValue("ParaStyleName")
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="beginning",
        content=['<p data-lo-style="Heading1">Title</p>'])
    assert res.get("status") == "ok", res
    pairs = _para_pairs(doc)
    title = next(((s, t) for s, t in pairs if "Title" in t), None)
    assert title is not None and title[0] == "Heading 1", pairs
    existing = next(((s, t) for s, t in pairs if t.startswith("Existing body text")), None)
    assert existing is not None, pairs
    assert existing[0] == body_style, pairs
    assert existing[1] == "Existing body text", pairs


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_end_styles_new_paras_keeps_existing_body_uno(ctx, doc):
    """target=end: append styled blocks after existing content; neighbor style/text unchanged."""
    text = doc.getText()
    text.setString("Existing line")
    _baseline = text.createTextCursor()
    _baseline.gotoStart(False)
    _baseline.gotoEnd(True)
    _baseline.setPropertyValue("ParaStyleName", "Standard")
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="end",
        content=['<p data-lo-style="Caption">CAPX para</p>', '<p data-lo-style="Heading2">HEADX para</p>'])
    assert res.get("status") == "ok", res
    pairs = _para_pairs(doc)
    existing = next(((s, t) for s, t in pairs if t.startswith("Existing line")), None)
    assert existing is not None, pairs
    assert existing[0] == "Standard", pairs
    assert existing[1] == "Existing line", pairs
    cap = next(((s, t) for s, t in pairs if "CAPX" in t), None)
    head = next(((s, t) for s, t in pairs if "HEADX" in t), None)
    assert cap is not None and cap[0] == "Caption", pairs
    assert head is not None and head[0] == "Heading 2", pairs


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_search_does_not_restyle_surrounding_text_uno(ctx, doc):
    """target=search: a partial replace leaves neighbor text in the host paragraph, so data-lo-style
    is skipped and the tool warns. Surrounding text stays Standard."""
    text = doc.getText()
    text.setString("MARKER tail")
    _baseline = text.createTextCursor()
    _baseline.gotoStart(False)
    _baseline.gotoEnd(True)
    _baseline.setPropertyValue("ParaStyleName", "Standard")
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="search", old_content="MARKER",
        content=['<p data-lo-style="Caption">CAPX</p>', '<p data-lo-style="Heading2">HEADX</p>'])
    assert res.get("status") == "ok", res
    assert "warning" not in res
    assert "warnings" in res
    assert res["warnings"][0]["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert "apply_style(target='search', old_content=...)" in res["warnings"][0]["message"]
    assert "apply_style(target='search', old_content=...)" in res["message"]
    pairs = _para_pairs(doc)
    # Nothing got restyled to Caption/Heading 2 (styles are not applied on partial search).
    assert all(s not in ("Caption", "Heading 2") for s, _ in pairs), pairs
    # The content was still inserted and tail is still present.
    assert any("CAPX" in t for _, t in pairs), pairs
    assert any("tail" in t for _, t in pairs), pairs


def _setup_three_paragraphs(doc, *, select_middle: bool = False):
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    for idx, label in enumerate(("Keep before", "Replace me", "Keep after")):
        if idx > 0:
            text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(cur, label, False)
    if select_middle:
        # Select the middle paragraph without including the following break
        cur.gotoStart(False)
        cur.gotoNextParagraph(False)
        cur.gotoStartOfParagraph(False)
        cur.gotoEndOfParagraph(True)
        doc.getCurrentController().select(cur)


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_search_whole_paragraph_applies_heading2_uno(ctx, doc):
    """Whole-paragraph search replace: Heading 2 applies; neighbor paragraphs stay Standard."""
    _setup_three_paragraphs(doc)

    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="search", old_content="Replace me",
        content='<p data-lo-style="Heading2">New heading</p>')
    assert res.get("status") == "ok", res
    assert "warning" not in res, res.get("warning")
    pairs = _para_pairs(doc)
    before = next(((s, t) for s, t in pairs if "Keep before" in t), None)
    new_head = next(((s, t) for s, t in pairs if "New heading" in t), None)
    after = next(((s, t) for s, t in pairs if "Keep after" in t), None)
    assert before is not None and before[0] == "Standard", pairs
    assert new_head is not None and new_head[0] == "Heading 2", pairs
    assert after is not None and after[0] == "Standard", pairs


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_search_whole_paragraph_applies_data_lo_para_uno(ctx, doc):
    """Whole-paragraph search replace applies data-lo-para properties to the inserted paragraph."""
    _setup_three_paragraphs(doc)

    content = '<p data-lo-para="margin-left:2cm; text-align:center; background-color:#ffe4c4; font-size:17pt">New para</p>'
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="search", old_content="Replace me", content=content
    )
    assert res.get("status") == "ok", res
    assert "warnings" not in res, res
    run = next(iter_elements(_para_by_text(doc, "New para").createEnumeration()))
    assert run.getPropertyValue("CharHeight") == 17.0

    assert [t for _, t in _para_pairs(doc)] == ["Keep before", "New para", "Keep after"]

    p1 = _para_by_text(doc, "Keep before")
    p2 = _para_by_text(doc, "New para")
    p3 = _para_by_text(doc, "Keep after")

    # LibreOffice 26.2+ default is START (5), not LEFT (0) (sw/source/core/bastyp/init.cxx);
    # checking property state proves no direct override was applied to neighbor paragraphs.
    for neighbour in (p1, p3):
        assert neighbour.getPropertyValue("ParaLeftMargin") == 0
        assert neighbour.getPropertyState("ParaAdjust").value == "DEFAULT_VALUE"
        assert neighbour.getPropertyValue("FillStyle").value == "NONE"

    assert p2.getPropertyValue("ParaLeftMargin") == 2000
    assert p2.getPropertyValue("ParaAdjust") == 3
    assert p2.getPropertyState("ParaAdjust").value == "DIRECT_VALUE"
    assert p2.getPropertyValue("FillStyle").value == "SOLID"
    assert p2.getPropertyValue("FillColor") == 0xFFE4C4


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_selection_whole_paragraph_applies_heading2_uno(ctx, doc):
    """Whole-paragraph selection replace: Heading 2 applies; neighbor paragraphs stay Standard."""
    _setup_three_paragraphs(doc, select_middle=True)

    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="selection",
        content='<p data-lo-style="Heading2">New heading</p>')
    assert res.get("status") == "ok", res
    assert "warning" not in res, res.get("warning")
    pairs = _para_pairs(doc)
    before = next(((s, t) for s, t in pairs if "Keep before" in t), None)
    new_head = next(((s, t) for s, t in pairs if "New heading" in t), None)
    after = next(((s, t) for s, t in pairs if "Keep after" in t), None)
    assert before is not None and before[0] == "Standard", pairs
    assert new_head is not None and new_head[0] == "Heading 2", pairs
    assert after is not None and after[0] == "Standard", pairs


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_selection_whole_paragraph_applies_data_lo_para_uno(ctx, doc):
    """Whole-paragraph selection replace applies data-lo-para properties to the inserted paragraph."""
    _setup_three_paragraphs(doc, select_middle=True)

    content = '<p data-lo-para="margin-left:2cm; text-align:center; background-color:#ffe4c4; font-size:17pt">New para</p>'
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="selection", content=content
    )
    assert res.get("status") == "ok", res
    assert "warnings" not in res, res
    run = next(iter_elements(_para_by_text(doc, "New para").createEnumeration()))
    assert run.getPropertyValue("CharHeight") == 17.0

    assert [t for _, t in _para_pairs(doc)] == ["Keep before", "New para", "Keep after"]

    p1 = _para_by_text(doc, "Keep before")
    p2 = _para_by_text(doc, "New para")
    p3 = _para_by_text(doc, "Keep after")

    # LibreOffice 26.2+ default is START (5), not LEFT (0) (sw/source/core/bastyp/init.cxx);
    # checking property state proves no direct override was applied to neighbor paragraphs.
    for neighbour in (p1, p3):
        assert neighbour.getPropertyValue("ParaLeftMargin") == 0
        assert neighbour.getPropertyState("ParaAdjust").value == "DEFAULT_VALUE"
        assert neighbour.getPropertyValue("FillStyle").value == "NONE"

    assert p2.getPropertyValue("ParaLeftMargin") == 2000
    assert p2.getPropertyValue("ParaAdjust") == 3
    assert p2.getPropertyState("ParaAdjust").value == "DIRECT_VALUE"
    assert p2.getPropertyValue("FillStyle").value == "SOLID"
    assert p2.getPropertyValue("FillColor") == 0xFFE4C4


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_selection_partial_paragraph_warns_and_skips_style_uno(ctx, doc):
    """Partial selection replace: style skipped and warning returned; neighbor stays Standard."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "MARKER tail", False)

    # Select only "MARKER"
    cur.gotoStart(False)
    cur.goRight(len("MARKER"), True)
    doc.getCurrentController().select(cur)

    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="selection",
        content='<p data-lo-style="Heading2">New heading</p>')
    assert res.get("status") == "ok", res
    assert "warning" not in res
    assert "warnings" in res
    assert res["warnings"][0]["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert "apply_style(target='search', old_content=...)" in res["warnings"][0]["message"]
    assert "apply_style(target='search', old_content=...)" in res["message"]
    pairs = _para_pairs(doc)
    assert all(s != "Heading 2" for s, _ in pairs), pairs
    assert any("tail" in t for _, t in pairs), pairs


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_search_partial_match_skips_data_lo_para_uno(ctx, doc):
    """Partial search match skips data-lo-para, warns all names, and leaves margin 0."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Replace me tail", False)

    content = '<p data-lo-para="margin-left:2cm; text-align:center; background-color:#ffe4c4">New para</p>'
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="search", old_content="Replace me", content=content
    )
    assert res.get("status") == "ok", res
    assert "warnings" in res
    codes = [w["code"] for w in res["warnings"]]
    assert "STYLE_IGNORED_PARTIAL_MATCH" not in codes
    assert res["warnings"] == [
        {
            "code": "PARA_IGNORED_PARTIAL_MATCH",
            "message": "data-lo-para property 'margin-left' was not applied because the replaced range does not cover a whole paragraph",
        },
        {
            "code": "PARA_IGNORED_PARTIAL_MATCH",
            "message": "data-lo-para property 'text-align' was not applied because the replaced range does not cover a whole paragraph",
        },
        {
            "code": "PARA_IGNORED_PARTIAL_MATCH",
            "message": "data-lo-para property 'background-color' was not applied because the replaced range does not cover a whole paragraph",
        },
    ]

    enum = doc.getText().createEnumeration()
    p = enum.nextElement()
    assert p.getPropertyValue("ParaLeftMargin") == 0


@native_test
@with_native_doc("writer")
def test_write_search_partial_match_warns_data_lo_list_only_uno(ctx, doc):
    """Partial search match with only data-lo-list emits STYLE_IGNORED_PARTIAL_MATCH."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "MARKER tail", False)

    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="MARKER",
        content='<ol><li data-lo-list="Numbering 123">Item</li></ol>',
    )
    assert res.get("status") == "ok", res
    assert "warnings" in res
    diag = res["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert "data-lo-list='Numbering 123'" in diag["message"]
    assert "style_format_text" in diag["message"]
    assert "NumberingStyleName" in diag["message"]
    assert "apply_style" not in diag["message"]
    assert "data-lo-list='Numbering 123'" in res["message"]
    assert "suggested_call" not in diag


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_search_whole_paragraph_recording_applies_style_uno(ctx, doc):
    """Whole-paragraph search replace while RecordChanges is True applies data-lo-style and data-lo-para."""
    text = doc.getText()

    def _seed():
        doc.setPropertyValue("RecordChanges", False)
        text.setString("")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(cur, "Keep before", False)
        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(cur, "Replace me", False)
        text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", "Standard")
        text.insertString(cur, "Keep after", False)

    def _para_props(needle):
        p = _para_by_text(doc, needle)
        return (
            p.getPropertyValue("ParaLeftMargin"),
            p.getPropertyValue("ParaAdjust"),
            p.getPropertyValue("FillColor"),
        )

    content = (
        '<p data-lo-style="Heading2" '
        'data-lo-para="margin-left:2cm; text-align:center; background-color:#ffe4c4">New heading</p>'
    )
    _seed()
    seed_before = _para_props("Keep before")
    seed_mid = _para_props("Replace me")
    seed_after = _para_props("Keep after")

    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="search", old_content="Replace me",
            content=content)
        assert res.get("status") == "ok", res
        assert not res.get("warnings"), res
        rl_types = []
        e = doc.getRedlines().createEnumeration()
        while enum_has_more(e):
            rl_types.append(str(e.nextElement().getPropertyValue("RedlineType")))
        assert set(rl_types) == {"Insert", "Delete"}, rl_types
    finally:
        doc.setPropertyValue("RecordChanges", False)

    accept_all_changes(doc, ctx)

    pairs = _para_pairs(doc)
    assert pairs == [
        ("Standard", "Keep before"),
        ("Heading 2", "New heading"),
        ("Standard", "Keep after"),
    ], pairs
    p2 = _para_by_text(doc, "New heading")
    assert p2.getPropertyValue("ParaAdjust") == 3
    assert 1990 <= p2.getPropertyValue("ParaLeftMargin") <= 2010
    assert p2.getPropertyValue("FillColor") == 0xFFE4C4
    assert _para_props("Keep before") == seed_before
    assert _para_props("Keep after") == seed_after

    _seed()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="search", old_content="Replace me",
            content=content)
        assert res.get("status") == "ok", res
    finally:
        doc.setPropertyValue("RecordChanges", False)

    reject_all_changes(doc, ctx)
    assert _para_pairs(doc) == [
        ("Standard", "Keep before"),
        ("Standard", "Replace me"),
        ("Standard", "Keep after"),
    ]
    assert _para_props("Keep before") == seed_before
    assert _para_props("Replace me") == seed_mid
    assert _para_props("Keep after") == seed_after


@native_test
@with_native_doc("writer")
@roundtrip
def test_write_search_all_matches_mixed_whole_and_partial_uno(ctx, doc):
    """all_matches with one whole-paragraph and one partial match applies style only to whole."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Keep before", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Target", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Target tail", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Keep after", False)

    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx), target="search", old_content="Target", all_matches=True,
        content='<p data-lo-style="Heading2">Replacement</p>')
    assert res.get("status") == "ok", res
    assert res.get("replaced_count") == 2, res
    assert "warning" not in res
    assert "warnings" in res
    assert res["warnings"][0]["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert "1 of 2 matches" in res["warnings"][0]["message"]
    assert "1 of 2 matches" in res["message"]

    pairs = _para_pairs(doc)
    before = next(((s, t) for s, t in pairs if "Keep before" in t), None)
    after = next(((s, t) for s, t in pairs if "Keep after" in t), None)
    tail_para = next(((s, t) for s, t in pairs if "tail" in t), None)

    assert before is not None and before[0] == "Standard", pairs
    assert after is not None and after[0] == "Standard", pairs
    # Neighbor text in the partial match paragraph stays Standard (not Heading 2)
    assert tail_para is not None and tail_para[0] == "Standard", pairs
    # Whole-paragraph match was styled Heading 2
    assert any(s == "Heading 2" and "Replacement" in t for s, t in pairs), pairs
    # Exactly one paragraph got Heading 2 (the whole-paragraph match, not the partial one)
    assert sum(1 for s, _ in pairs if s == "Heading 2") == 1, pairs
    assert any("tail" in t for _, t in pairs), pairs


@native_test
@with_native_doc("writer")
@roundtrip
def test_partial_match_suggested_call_replay_uno(ctx, doc):
    """Replaying suggested_call from partial match restyles the host paragraph while neighbors keep styles."""
    from plugin.writer.style_apply import ApplyStyle

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Keep before", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Prefix TARGET Suffix", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Keep after", False)

    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        target="search",
        old_content="TARGET",
        content='<p data-lo-style="Heading2">Replacement</p>',
    )
    assert res.get("status") == "ok", res
    assert "warnings" in res
    assert "warning" not in res
    diag = res["warnings"][0]
    assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
    assert diag["matches_skipped"] == 1
    assert diag["matches_total"] == 1
    assert "suggested_call" in diag
    suggested = diag["suggested_call"]
    assert suggested["tool"] == "apply_style"
    assert suggested["arguments"]["target"] == "search"
    assert suggested["arguments"]["old_content"] == "Replacement"
    assert suggested["arguments"]["style"] == "Heading 2"
    assert suggested["arguments"]["case_sensitive"] is True
    from tests.framework.suggested_call_access import assert_valid_suggested_call
    assert_valid_suggested_call(suggested)

    # Replay the suggested call against LibreOffice
    style_res = ApplyStyle().execute(native_writer_tool_context(doc, ctx), **suggested["arguments"])
    assert style_res.get("status") == "ok", style_res

    # Host paragraph is restyled to Heading 2, while neighbouring paragraphs remain Standard
    pairs = _para_pairs(doc)
    before = next(((s, t) for s, t in pairs if "Keep before" in t), None)
    host = next(((s, t) for s, t in pairs if "Replacement" in t), None)
    after = next(((s, t) for s, t in pairs if "Keep after" in t), None)
    assert before is not None and before[0] == "Standard", pairs
    assert host is not None and host[0] == "Heading 2", pairs
    assert after is not None and after[0] == "Standard", pairs


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_partial_match_suggested_call_replay_recorded_uno(ctx, doc):
    """Partial-match suggested_call works while recording and Reject All restores the document."""
    from plugin.writer.style_apply import ApplyStyle

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Keep before", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Prefix TARGET Suffix", False)
    text.insertControlCharacter(cur, 0, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Keep after", False)

    originals = _para_pairs(doc)
    try:
        doc.setPropertyValue("RecordChanges", True)
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="TARGET",
            content='<p data-lo-style="Heading2">Replacement</p>',
        )
        assert res.get("status") == "ok", res
        diag = res["warnings"][0]
        assert diag["code"] == "STYLE_IGNORED_PARTIAL_MATCH"
        assert "suggested_call" in diag
        suggested = diag["suggested_call"]

        style_res = ApplyStyle().execute(native_writer_tool_context(doc, ctx), **suggested["arguments"])
        assert style_res.get("status") == "ok", style_res
        assert style_res.get("tracked") is True

        pairs = _para_pairs(doc)
        host = next(((s, t) for s, t in pairs if "Replacement" in t), None)
        assert host is not None and host[0] == "Heading 2", pairs

        reject_all_changes(doc, ctx)
        assert _para_pairs(doc) == originals
        assert doc.getRedlines().getCount() == 0
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_full_document_write_with_nbsp_block_keeps_following_styles_uno(ctx, doc):
    html = (
        '<p data-lo-style="Standard">A</p>'
        '<p data-lo-style="Standard">\xa0</p>'
        '<p data-lo-style="Quotations">B</p>'
        '<p data-lo-style="Standard">C</p>'
    )
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        content=html,
        target="full_document",
    )
    assert res["status"] == "ok", res
    assert _para_style_names(doc) == ["Standard", "Standard", "Quotations", "Standard"]


@native_test
@with_native_doc("writer")
@roundtrip
def test_full_document_write_with_empty_block_keeps_following_styles_uno(ctx, doc):
    html = (
        '<p data-lo-style="Standard">A</p>'
        '<p data-lo-style="Textbody"></p>'
        '<h1 data-lo-style="Heading1">H</h1>'
        '<p data-lo-style="Quotations">Q</p>'
        '<p data-lo-style="Standard">Z</p>'
    )
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        content=html,
        target="full_document",
    )
    assert res["status"] == "ok", res
    assert _para_pairs(doc) == [
        ("Standard", "A"),
        ("Heading 1", "H"),
        ("Quotations", "Q"),
        ("Standard", "Z"),
    ]


@native_test
@with_native_doc("writer")
def test_plain_round_trip_with_hr_and_nested_list_keeps_styles_uno(ctx, doc):
    """Plain import and round-trip of HTML with <hr> and a nested list keeps every paragraph's style."""
    html = (
        '<p data-lo-style="Heading1">Title</p>'
        '<hr>'
        '<p data-lo-style="Textbody">Intro</p>'
        '<ul>'
        '<li data-lo-style="Textbody">Outer'
        '<ul><li data-lo-style="Quotations">Inner</li></ul>'
        '</li>'
        '</ul>'
        '<p data-lo-style="Heading2">After</p>'
    )
    res = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        content=html,
        target="full_document",
    )
    assert res["status"] == "ok", res
    expected = [
        ("Heading 1", "Title"),
        ("Horizontal Line", ""),
        ("Text body", "Intro"),
        ("Text body", "Outer"),
        ("Quotations", "Inner"),
        ("Heading 2", "After"),
    ]
    assert _para_pairs(doc) == expected

    exported = fmt.document_to_content(doc, ctx, scope="full")
    res2 = ApplyDocumentContent().execute(
        native_writer_tool_context(doc, ctx),
        content=exported,
        target="full_document",
    )
    assert res2["status"] == "ok", res2
    pairs = _para_pairs(doc)
    assert pairs == expected, (pairs, exported)


@native_test
@with_native_doc("writer")
@roundtrip
def test_hr_in_empty_container_and_blockquote_table_keep_styles_uno(ctx, doc):
    """<hr> in an empty block and <table> in a blockquote/list must not shift following styles."""
    html_hr = (
        '<p><hr></p>'
        '<blockquote><hr><p data-lo-style="Quotations">q</p></blockquote>'
        '<h1 data-lo-style="Heading1">After</h1>'
    )
    res = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), content=html_hr, target="full_document")
    assert res["status"] == "ok", res
    assert _para_pairs(doc) == [
        ("Horizontal Line", ""),
        ("Horizontal Line", ""),
        ("Quotations", "q"),
        ("Heading 1", "After"),
    ]

    html_table = (
        '<blockquote><table><tr><td>cell</td></tr></table>'
        '<p data-lo-style="Quotations">x</p></blockquote>'
        '<h1 data-lo-style="Heading1">After</h1>'
    )
    res2 = ApplyDocumentContent().execute(native_writer_tool_context(doc, ctx), content=html_table, target="full_document")
    assert res2["status"] == "ok", res2
    assert _para_pairs(doc) == [
        ("Quotations", "x"),
        ("Heading 1", "After"),
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_astral_style_name_round_trip_and_lone_surrogate_intake_uno(ctx, doc):
    """Astral paragraph style name round-trips without lone surrogates, and tool intake rejects lone surrogates before UNO."""
    import json
    from plugin.framework.tool import ToolRegistry

    style_name = "A\U0001f600B"
    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    style = doc.createInstance("com.sun.star.style.ParagraphStyle")
    style.setParentStyle("Standard")
    style.setPropertyValue("ParaLeftMargin", 1500)
    fam.insertByName(style_name, style)

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Alpha plain.", False)
    text.insertControlCharacter(cur, 0, False)  # PARAGRAPH_BREAK
    cur.setPropertyValue("ParaStyleName", style_name)
    text.insertString(cur, "Bravo styled.", False)

    exported = fmt.document_to_content(doc, ctx, scope="full")
    exported.encode("utf-8")
    assert f'data-lo-style="{style_name}"' in exported, ascii(exported)

    reg = ToolRegistry(services=None)
    reg.register(ApplyDocumentContent())
    tctx = native_writer_tool_context(doc, ctx)

    # Full write-back (W1) resolves the astral style name without crashing PyUNO.
    res_full = reg.execute("apply_content", tctx, target="full_document", content=exported)
    assert res_full["status"] == "ok", res_full
    assert _para_pairs(doc) == [("Standard", "Alpha plain."), (style_name, "Bravo styled.")]

    # Search write-back (W2) of the astral block also preserves the style.
    block = next(line for line in exported.splitlines() if "Bravo styled." in line)
    res_search = reg.execute("apply_content", tctx, target="search", old_content="Bravo styled.", content=block)
    assert res_search["status"] == "ok", res_search
    assert _para_pairs(doc) == [("Standard", "Alpha plain."), (style_name, "Bravo styled.")]

    # A lone surrogate from JSON (cut-off emoji escape) is rejected at intake before reaching UNO.
    bad = json.loads('"Hello \\ud83d world"')
    res_bad = reg.execute("apply_content", tctx, target="search", old_content="Bravo", content=bad)
    assert res_bad["status"] == "error", res_bad
    assert res_bad["code"] == "VALIDATION_ERROR", res_bad
    assert "U+D83D" in res_bad["message"], res_bad
    assert _para_pairs(doc) == [("Standard", "Alpha plain."), (style_name, "Bravo styled.")]


def _insert_named_picture(doc, ctx, cursor, name: str, anchor=AT_PARAGRAPH, width: int = 1500, height: int = 1000):
    gp = ctx.ServiceManager.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
    pv = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
    pv.Name = "URL"
    pv.Value = uno.systemPathToFileUrl(str(logo_32_path()))
    pic = doc.createInstance("com.sun.star.text.TextGraphicObject")
    pic.Graphic = gp.queryGraphic((pv,))
    pic.AnchorType = anchor
    pic.setSize(Size(width, height))
    pic.setName(name)
    doc.getText().insertTextContent(cursor, pic, False)
    return pic


@native_test
@with_native_doc("writer", reuse=False)
def test_picture_1_and_colliding_picture_names_roundtrip_uno(ctx, doc):
    """FRAMES-03 + FRAMES-04: Word 'Picture 1' round-trips; colliding 'Pic 1' + 'Pic_1' refuses cleanly."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    text.insertString(cur, "Intro paragraph.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Host ", False)
    _insert_named_picture(doc, ctx, cur, "Picture 1", anchor=AS_CHARACTER, width=1200, height=1200)
    text.insertString(cur, " paragraph.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Tail paragraph.", False)

    exported = fmt.document_to_content(doc, ctx, scope="full", include_images=False)
    assert 'id="Picture_1"' in exported, exported

    tctx = native_writer_tool_context(doc, ctx)
    res_w1 = ApplyDocumentContent().execute(tctx, target="full_document", content=exported)
    assert res_w1.get("status") == "ok", res_w1
    graphics = doc.getGraphicObjects()
    assert list(graphics.getElementNames()) == ["Picture 1"], list(graphics.getElementNames())

    # FRAMES-04: adding a colliding pair ('Pic 1' beside 'Pic_1') must refuse instead of swapping pictures.
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Collision host.", False)
    _insert_named_picture(doc, ctx, cur, "Pic 1", anchor=AT_PARAGRAPH, width=1000, height=1000)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Collision tail.", False)
    _insert_named_picture(doc, ctx, cur, "Pic_1", anchor=AT_PARAGRAPH, width=2000, height=500)

    exported_col = fmt.document_to_content(doc, ctx, scope="full", include_images=False)
    res_col = ApplyDocumentContent().execute(tctx, target="full_document", content=exported_col)
    assert res_col.get("status") == "error", res_col
    assert "'Pic 1'" in res_col["message"] and "'Pic_1'" in res_col["message"], res_col
    assert sorted(doc.getGraphicObjects().getElementNames()) == ["Pic 1", "Pic_1", "Picture 1"]


@native_test
@with_native_doc("writer", reuse=False)
def test_name_map_paragraph_styles_roundtrip_uno(ctx, doc):
    """PARAGRAPH-03/05/07/08/09 + CHARACTER-01 (part): style names resolve through the filter map."""
    pfam = doc.getStyleFamilies().getByName("ParagraphStyles")

    def _mk_pstyle(name: str, parent: str = "Standard", margin: int = 1500, bordered: bool = False):
        st = doc.createInstance("com.sun.star.style.ParagraphStyle")
        st.setParentStyle(parent)
        st.setPropertyValue("ParaLeftMargin", margin)
        if bordered:
            line = BorderLine2()
            line.LineWidth = 35
            for side in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder"):
                st.setPropertyValue(side, line)
        pfam.insertByName(name, st)

    # Unused Heading1 alongside built-in Heading 1 (PARAGRAPH-03)
    _mk_pstyle("Heading1", margin=1000)
    # Bordered style on adjacent paragraphs (PARAGRAPH-05)
    _mk_pstyle("Boxed Note", "Text body", margin=1200, bordered=True)
    # Non-ASCII style beside its ASCII prefix (PARAGRAPH-07)
    _mk_pstyle("Titre", margin=1400)
    _mk_pstyle("Titre Été", margin=2200)
    # Hex-lookalike dotted style beside the %-style it shares a CSS suffix with (PARAGRAPH-08)
    _mk_pstyle("Art.25.Text", margin=1600)
    _mk_pstyle("Art%Text", margin=2400)
    # Named style P1 (PARAGRAPH-09)
    _mk_pstyle("P1", margin=1800)

    # Non-ASCII character style (CHARACTER-01 part)
    cfam = doc.getStyleFamilies().getByName("CharacterStyles")
    cst = doc.createInstance("com.sun.star.style.CharacterStyle")
    cst.setPropertyValue("CharWeight", 150.0)
    cfam.insertByName("Définition", cst)

    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)

    rows = [
        ("Heading 1", "Chapter One"),
        ("Boxed Note", "Boxed first."),
        ("Boxed Note", "Boxed second."),
        ("Titre", "Ascii prefix."),
        ("Titre Été", "Non ascii styled."),
        ("Art.25.Text", "Dotted hex."),
        ("Art%Text", "Percent hex."),
        ("P1", "Named P1 para."),
    ]
    for idx, (style_name, para_text) in enumerate(rows):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", style_name)
        text.insertString(cur, para_text, False)
    # Apply non-ASCII character style to "styled" in the Titre Été paragraph.
    target_para = _para_by_text(doc, "Non ascii styled.")
    c = text.createTextCursorByRange(target_para.getStart())
    c.goRight(len("Non ascii "), False)
    c.goRight(len("styled"), True)
    c.setPropertyValue("CharStyleName", "Définition")

    exported = fmt.document_to_content(doc, ctx, scope="full")
    assert 'data-lo-style="Heading 1"' in exported, exported
    assert 'data-lo-style="BoxedNote"' in exported, exported
    assert "_border" not in exported, exported
    assert 'data-lo-style="TitreÉté"' in exported, exported
    assert "paragraph-Titre" not in exported, exported
    assert 'data-lo-style="Art.25.Text"' in exported, exported
    assert 'data-lo-style="Art%Text"' in exported, exported
    assert 'data-lo-style="P1"' in exported, exported
    assert 'font-weight:bold' in exported, exported

    tctx = native_writer_tool_context(doc, ctx)
    res = ApplyDocumentContent().execute(tctx, target="full_document", content=exported)
    assert res.get("status") == "ok", res
    assert _para_pairs(doc) == rows
    assert _para_by_text(doc, "Chapter One").getPropertyValue("OutlineLevel") == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_name_map_sections_and_bookmark_xrefs_roundtrip_uno(ctx, doc):
    """PAGE-07 + NOTES-07 (link half): section ids and bookmark cross-reference hrefs keep real names."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    text.insertString(cur, "Intro paragraph.", False)

    sec_names = ["Sec.One", "Sec (2)", "Sec & Co", "6Sec", "Séc7", "Sec_One"]
    for sname in sec_names:
        cur.gotoEnd(False)
        text.insertControlCharacter(cur, 0, False)
        sec_start = cur.getEnd()
        text.insertString(cur, f"Body of {sname}.", False)
        sec_cur = text.createTextCursorByRange(sec_start)
        sec_cur.gotoRange(cur.getEnd(), True)
        sec = doc.createInstance("com.sun.star.text.TextSection")
        sec.setName(sname)
        text.insertTextContent(sec_cur, sec, True)

    # Bookmark cross-references with spaces and leading digits (NOTES-07 link half).
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Target paragraph.", False)
    bm_para = _para_by_text(doc, "Target paragraph.")
    for bm_name in ("Signature Block", "9Lead"):
        bm = doc.createInstance("com.sun.star.text.Bookmark")
        bm.setName(bm_name)
        bc = text.createTextCursorByRange(bm_para.getStart())
        bc.gotoEndOfParagraph(True)
        text.insertTextContent(bc, bm, True)

    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "See ", False)
    for idx, bm_name in enumerate(("Signature Block", "9Lead")):
        if idx:
            text.insertString(cur, " and ", False)
        ref = doc.createInstance("com.sun.star.text.textfield.GetReference")
        ref.setPropertyValue("SourceName", bm_name)
        ref.setPropertyValue("ReferenceFieldSource", 2)  # BOOKMARK
        ref.setPropertyValue("ReferenceFieldPart", 2)  # TEXT
        text.insertTextContent(cur, ref, False)
    doc.getTextFields().refresh()

    exported = fmt.document_to_content(doc, ctx, scope="full")
    for sname in sec_names:
        escaped = sname.replace("&", "&amp;")
        assert f'id="{escaped}"' in exported, (sname, exported)
    assert 'href="#Signature Block"' in exported, exported
    assert 'href="#9Lead"' in exported, exported

    tctx = native_writer_tool_context(doc, ctx)
    # Clear the source doc first: untracked full_document refuses range bookmarks and GetReference fields.
    text.setString("")
    res = ApplyDocumentContent().execute(tctx, target="full_document", content=exported)
    assert res.get("status") == "ok", res
    warnings = res.get("warnings") or []
    assert not any(w.get("code") == "LINK_TARGET_NOT_FOUND" for w in warnings), warnings
    assert sorted(doc.getTextSections().getElementNames()) == sorted(sec_names), (
        list(doc.getTextSections().getElementNames()),
        exported,
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_write_unknown_data_lo_list_is_warned_uno(ctx, doc):
    """Unknown data-lo-list emits STYLE_NOT_FOUND while a real numbering style applies with no warning."""
    tctx = native_writer_tool_context(doc, ctx)
    doc.getText().setString("Intro.")

    res = ApplyDocumentContent().execute(
        tctx,
        target="end",
        content='<ol><li><p data-lo-list="NoSuchList">z</p></li></ol>',
    )
    assert res.get("status") == "ok", res
    warnings = res.get("warnings") or []
    assert any(
        w.get("code") == "STYLE_NOT_FOUND" and "data-lo-list='NoSuchList'" in w.get("message", "")
        for w in warnings
    ), warnings
    para_z = _para_by_text(doc, "z")
    assert para_z.getPropertyValue("NumberingStyleName") != "NoSuchList"

    ctrl = ApplyDocumentContent().execute(
        tctx,
        target="end",
        content='<ol><li><p data-lo-list="Numbering 123">ok-item</p></li></ol>',
    )
    assert ctrl.get("status") == "ok", ctrl
    assert not (ctrl.get("warnings") or []), ctrl
    para_ok = _para_by_text(doc, "ok-item")
    assert para_ok.getPropertyValue("NumberingStyleName") == "Numbering 123"
