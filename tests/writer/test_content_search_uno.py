# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Integration tests for native regex-based and chaining-based content searches.
import uno  # noqa: F401

from plugin.testing_runner import native_test
from plugin.writer.search import find_first_range, find_all_ranges
from plugin.tests.testing_utils import with_native_doc


@native_test
@with_native_doc("writer")
def test_search_multi_paragraph_body_uno(ctx, doc):
    """Verify that multi-paragraph search succeeds using chaining in the body."""
    text = doc.getText()
    cursor = text.createTextCursor()

    text.insertString(cursor, "First paragraph of the test.\nSecond paragraph of the test.", False)

    found = find_first_range(doc, "First paragraph of the test.\nSecond paragraph of the test.")
    assert found is not None
    assert "First paragraph" in found.getString()
    assert "Second paragraph" in found.getString()


@native_test
@with_native_doc("writer")
def test_search_exotic_space_in_cell_uno(ctx, doc):
    """Verify that search finds exotic space matches inside a table cell."""
    text = doc.getText()
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    text.insertTextContent(text.createTextCursor(), tbl, False)

    cell = tbl.getCellByName("A1")
    cell.setString("Hello\u00a0World")

    found = find_first_range(doc, "Hello World")
    assert found is not None
    assert found.getString() == "Hello\u00a0World"


@native_test
@with_native_doc("writer")
def test_search_quotes_and_dashes_uno(ctx, doc):
    """Verify that lenient search equates straight and curly quotes and dash variants."""
    text = doc.getText()
    cursor = text.createTextCursor()
    text.insertString(cursor, "It’s a–b", False)

    found = find_first_range(doc, "It's a-b")
    assert found is not None
    assert found.getString() == "It’s a–b"


@native_test
@with_native_doc("writer")
def test_search_multi_paragraph_in_frame_uno(ctx, doc):
    """Verify that search finds multi-paragraph matches inside a text frame."""
    text = doc.getText()
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    text.insertTextContent(text.createTextCursor(), frame, False)

    frame_text = frame.getText()
    fc = frame_text.createTextCursor()
    frame_text.insertString(fc, "Inside Frame Para 1.\nInside Frame Para 2.", False)

    found = find_first_range(doc, "Inside Frame Para 1.\nInside Frame Para 2.")
    assert found is not None
    assert "Para 1" in found.getString()
    assert "Para 2" in found.getString()


@native_test
@with_native_doc("writer")
def test_search_real_paragraph_break_body_uno(ctx, doc):
    """Multi-paragraph chaining with real paragraph breaks (multiple XText paragraphs)."""
    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)

    text.insertString(cursor, "First Paragraph (Real).", False)
    text.insertControlCharacter(cursor, 0, False)  # PARAGRAPH_BREAK
    text.insertString(cursor, "Second Paragraph (Real).", False)

    found = find_first_range(doc, "First Paragraph (Real).\nSecond Paragraph (Real).")
    assert found is not None
    assert "First Paragraph (Real)" in found.getString()
    assert "Second Paragraph (Real)" in found.getString()


@native_test
@with_native_doc("writer")
def test_search_newline_collapsed_artifact_uno(ctx, doc):
    """HTML wrap artifact: old_content has \\n but document has a normal space on one line."""
    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    text.insertString(cursor, "foo bar", False)

    found = find_first_range(doc, "foo\nbar")
    assert found is not None
    assert found.getString() == "foo bar"


@native_test
@with_native_doc("writer")
def test_search_case_insensitive_uno(ctx, doc):
    """LO regex case-insensitive pass matches mixed-case document text."""
    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    needle = "UNIQUE_CI_HELLO world"
    text.insertString(cursor, needle, False)

    found = find_first_range(doc, "unique_ci_hello world")
    assert found is not None, "case-insensitive search should find mixed-case text"
    assert found.getString().lower() == needle.lower(), (
        "expected %r, got %r" % (needle, found.getString())
    )


@native_test
@with_native_doc("writer")
def test_search_middle_anchor_chaining_uno(ctx, doc):
    """Chaining with anchor on a middle paragraph (backward + forward verification)."""
    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)

    text.insertString(cursor, "Alpha line.", False)
    text.insertControlCharacter(cursor, 0, False)  # PARAGRAPH_BREAK
    text.insertString(cursor, "Middle anchor text.", False)
    text.insertControlCharacter(cursor, 0, False)  # PARAGRAPH_BREAK
    text.insertString(cursor, "Omega line.", False)

    found = find_first_range(doc, "Alpha line.\nMiddle anchor text.\nOmega line.")
    assert found is not None
    assert "Alpha line" in found.getString()
    assert "Middle anchor" in found.getString()
    assert "Omega line" in found.getString()


@native_test
@with_native_doc("writer")
def test_search_all_matches_uno(ctx, doc):
    """all_matches returns every LO regex hit in document order."""
    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    text.insertString(cursor, "needle here. Another needle there.", False)

    ranges = find_all_ranges(doc, "needle")
    assert len(ranges) == 2
    texts = [r.getString() for r in ranges]
    assert texts == ["needle", "needle"]


@native_test
@with_native_doc("writer")
def test_search_all_matches_multi_paragraph_chaining_uno(ctx, doc):
    """all_matches with paragraph chaining finds multiple cross-paragraph occurrences."""
    text = doc.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)

    for _ in range(2):
        text.insertString(cursor, "Block start.", False)
        text.insertControlCharacter(cursor, 0, False)  # PARAGRAPH_BREAK
        text.insertString(cursor, "Block end.", False)
        text.insertControlCharacter(cursor, 0, False)  # PARAGRAPH_BREAK

    ranges = find_all_ranges(doc, "Block start.\nBlock end.")
    assert len(ranges) == 2
    for r in ranges:
        assert "Block start" in r.getString()
        assert "Block end" in r.getString()


@native_test
@with_native_doc("writer")
def test_search_replace_long_needle_in_table_cell_uno(ctx, doc):
    """A long needle inside a table cell must not be blocked by the body oversized check."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.tests.testing_utils import native_writer_tool_context

    text = doc.getText()
    cursor = text.createTextCursor()
    # A short body paragraph of ~90 chars above the table.
    text.insertString(cursor, "Short document header paragraph describing the contents below for reference purposes only.\n", False)

    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    text.insertTextContent(text.createTextCursor(), tbl, False)

    long_cell_text = (
        "This is a relatively long sentence sitting inside a table cell that exceeds "
        "one hundred characters in length and should be safely replaced."
    )
    assert len(long_cell_text) >= 120

    cell = tbl.getCellByName("A1")
    cell.setString(long_cell_text)

    tool_ctx = native_writer_tool_context(doc, ctx)
    res = ApplyDocumentContent().execute(
        tool_ctx,
        target="search",
        old_content=long_cell_text,
        content=["Replacement cell sentence."],
    )
    assert res.get("status") == "ok", res
    assert res.get("replaced_count") == 1
    assert "Replacement cell sentence." in cell.getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_edge_space_needle_and_block_write_back_uno(ctx, doc):
    """WHITESPACE-01, -02, -10: edge spaces bound matches, don't split blocks, and don't double exotic spaces."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.tests.testing_utils import native_writer_tool_context
    from tests.writer.doc_builders import body_paragraphs, reset_body

    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    # WHITESPACE-01: padded needle matches bounded word, not substring inside 'office' or 'this'
    reset_body(doc, ctx, "The office of the clerk KEY.")
    res = tool.execute(tctx, target="search", old_content=" of ", content=" for ")
    assert res["status"] == "ok", res
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["The office for the clerk KEY."]

    reset_body(doc, ctx, "So is this: it is so.")
    res_all = tool.execute(tctx, target="search", old_content=" is ", content=" was ", all_matches=True)
    assert res_all["status"] == "ok", res_all
    assert res_all["replaced_count"] == 2
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["So was this: it was so."]

    # Edge spaces act as match context on deletion and stray-space replacement (never glue words)
    reset_body(doc, ctx, "Primeiro paragrafo inteiro.")
    res_del = tool.execute(tctx, target="search", old_content=" paragrafo ", content="")
    assert res_del["status"] == "ok", res_del
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["Primeiro inteiro."]

    res_stray = tool.execute(tctx, target="search", old_content="Primeiro ", content="Um")
    assert res_stray["status"] == "ok", res_stray
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["Um inteiro."]

    # WHITESPACE-02: paragraph with trailing/leading space written back as block HTML does not split
    reset_body(doc, ctx, "Alpha before.", "KEY trail ", "Omega after.")
    res_block = tool.execute(
        tctx,
        target="search",
        old_content="KEY trail ",
        content='<p data-lo-style="Standard">NEW trail </p>',
    )
    assert res_block["status"] == "ok", res_block
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["Alpha before.", "NEW trail ", "Omega after."]

    # Trimmed/HTML old_content against paragraph with trailing space also grows to full paragraph
    reset_body(doc, ctx, "Alpha before.", "KEY trail ", "Omega after.")
    res_trimmed = tool.execute(
        tctx,
        target="search",
        old_content='<p data-lo-style="Standard">KEY trail </p>',
        content='<p data-lo-style="Standard">NEW trail </p>',
    )
    assert res_trimmed["status"] == "ok", res_trimmed
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["Alpha before.", "NEW trail ", "Omega after."]

    # WHITESPACE-10: exotic edge spaces (U+202F) are not doubled
    reset_body(doc, ctx, "Alpha before.", "prix\u202f: 10\u202f\u20ac KEY", "Omega after.")
    res_nnbsp = tool.execute(tctx, target="search", old_content="\u202f: 10\u202f", content="\u202f: 12\u202f")
    assert res_nnbsp["status"] == "ok", res_nnbsp
    assert [p.getString() for p in body_paragraphs(doc.getText())] == [
        "Alpha before.",
        "prix\u202f: 12\u202f\u20ac KEY",
        "Omega after.",
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_lenient_match_preserves_document_characters_uno(ctx, doc):
    """ADDRESSING-04: lenient match writes only the model's old_content->content diff."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.tests.testing_utils import native_writer_tool_context
    from tests.writer.doc_builders import body_paragraphs, reset_body

    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    reset_body(
        doc,
        ctx,
        "\u201cSupplier\u201d means Acme\u2019s parent, 2020\u20132021.",
        "Pay 10\xa0km or 5\u202f% of it.",
        "The SUPPLIER shall pay the Buyer.",
        "Name:\tJohn Smith",
        "Rate:  5 percent  per year",
        "The con\xadtract and the docu\xadment are binding.",
    )

    # Identity on folded quotes makes no edit
    res_id = tool.execute(
        tctx,
        target="search",
        old_content='"Supplier" means Acme\'s parent, 2020-2021.',
        content='"Supplier" means Acme\'s parent, 2020-2021.',
    )
    assert res_id["status"] == "ok" and res_id["replaced_count"] == 0, res_id

    # Edit on curly quotes + en dash keeps curly quotes and en dash
    assert tool.execute(
        tctx,
        target="search",
        old_content='"Supplier" means Acme\'s parent, 2020-2021.',
        content='"Supplier" means Beta\'s parent, 2020-2021.',
    )["status"] == "ok"

    # NBSP + narrow NBSP kept
    assert tool.execute(
        tctx,
        target="search",
        old_content="Pay 10 km or 5 % of it.",
        content="Pay 10 km or 6 % of it.",
    )["status"] == "ok"

    # Case kept on untouched word
    assert tool.execute(
        tctx,
        target="search",
        old_content="The Supplier shall pay the Buyer.",
        content="The Supplier shall pay the Seller.",
    )["status"] == "ok"

    # Tab kept
    assert tool.execute(
        tctx,
        target="search",
        old_content="Name: John Smith",
        content="Name: Jane Smith",
    )["status"] == "ok"

    # Double spaces kept
    assert tool.execute(
        tctx,
        target="search",
        old_content="Rate: 5 percent per year",
        content="Rate: 6 percent per year",
    )["status"] == "ok"

    # Soft hyphens kept
    assert tool.execute(
        tctx,
        target="search",
        old_content="The contract and the document are binding.",
        content="The contract and the document are final.",
    )["status"] == "ok"

    assert [p.getString() for p in body_paragraphs(doc.getText())] == [
        "\u201cSupplier\u201d means Beta\u2019s parent, 2020\u20132021.",
        "Pay 10\xa0km or 6\u202f% of it.",
        "The SUPPLIER shall pay the Seller.",
        "Name:\tJane Smith",
        "Rate:  6 percent  per year",
        "The con\xadtract and the docu\xadment are final.",
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_soft_hyphen_multiparagraph_spaces_entities_and_nfc_uno(ctx, doc):
    """WHITESPACE-11, -15, -16 & ADDRESSING-12, -13: soft hyphens, space runs/tabs, entities, NFC/NFD."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.tests.testing_utils import native_writer_tool_context
    from tests.writer.doc_builders import body_paragraphs, reset_body

    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    # WHITESPACE-11: needle containing soft hyphen matches document text
    reset_body(doc, ctx, "Alpha before.", "co\xadoperate KEY term", "Omega after.")
    res_shy = tool.execute(tctx, target="search", old_content="co\xadoperate KEY", content="X")
    assert res_shy["status"] == "ok", res_shy
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["Alpha before.", "X term", "Omega after."]

    # WHITESPACE-15: multi-paragraph needle with double space and tab matches
    reset_body(doc, ctx, "Alpha before.", "a  b KEY term", "Omega after.")
    res_dbl = tool.execute(tctx, target="search", old_content="Alpha before.\na  b KEY term", content="X")
    assert res_dbl["status"] == "ok", res_dbl
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["X", "Omega after."]

    reset_body(doc, ctx, "Alpha before.", "Name:\tKEY", "Omega after.")
    res_tab = tool.execute(tctx, target="search", old_content="Alpha before.\nName:\tKEY", content="X")
    assert res_tab["status"] == "ok", res_tab
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["X", "Omega after."]

    # WHITESPACE-16 & ADDRESSING-13: entity-escaped needles match literal chars
    reset_body(doc, ctx, "Fees for R&D and press <u> then.")
    assert tool.execute(tctx, target="search", old_content="R&amp;D", content="R&amp;D work")["status"] == "ok"
    assert tool.execute(tctx, target="search", old_content="press &lt;u&gt; then", content="hit &lt;u&gt; then")["status"] == "ok"
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["Fees for R&D work and hit <u> then."]

    # ADDRESSING-12: NFC/NFD cross-matching
    reset_body(doc, ctx, "caf\xe9 and re\u0301sume\u0301 here.")
    assert tool.execute(tctx, target="search", old_content="cafe\u0301 and", content="tea and")["status"] == "ok"
    assert tool.execute(tctx, target="search", old_content="r\xe9sum\xe9 here", content="CV here")["status"] == "ok"
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["tea and CV here."]


@native_test
@with_native_doc("writer", reuse=False)
def test_overlapping_anchors_do_not_jump_to_later_occurrence_uno(ctx, doc):
    """ADDRESSING-05: overlapping start/end anchors close on the same sentence or refuse with ANCHOR_OVERLAP."""
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.tests.testing_utils import native_writer_tool_context
    from tests.writer.doc_builders import body_paragraphs, reset_body

    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)

    paras = [
        "1. Definitions",
        "The Supplier shall deliver the Goods.",
        "The Buyer shall pay the Price.",
        "2. Payment",
        "The Buyer shall pay the Price within thirty days.",
        "Late: the Supplier must deliver the Goods.",
        "End of agreement.",
    ]
    reset_body(doc, ctx, *paras)
    res = tool.execute(
        tctx,
        target="search",
        start_anchor="The Supplier shall deliver",
        end_anchor="deliver the Goods.",
        content="The Vendor ships.",
    )
    assert res["status"] == "ok", res
    got = [p.getString() for p in body_paragraphs(doc.getText())]
    assert len(got) == 7, got
    assert got[1] == "The Vendor ships."
    assert got[3] == "2. Payment"
    assert got[5] == "Late: the Supplier must deliver the Goods."

    # Strictly contained end_anchor refuses with ANCHOR_OVERLAP instead of jumping ahead
    res_ov = tool.execute(
        tctx,
        target="search",
        start_anchor="The Buyer shall pay the Price within",
        end_anchor="Buyer",
        content="X",
    )
    assert res_ov["status"] == "error", res_ov
    assert res_ov["code"] == "ANCHOR_OVERLAP", res_ov
    assert [p.getString() for p in body_paragraphs(doc.getText())] == got

    # Edge spaces in start_anchor/end_anchor act as match bounds (skip 'of' inside 'office')
    reset_body(doc, ctx, "The office of the clerk.")
    res_edge_anc = tool.execute(
        tctx,
        target="search",
        start_anchor=" of ",
        end_anchor=" clerk",
        content=" for the manager",
    )
    assert res_edge_anc["status"] == "ok", res_edge_anc
    assert [p.getString() for p in body_paragraphs(doc.getText())] == ["The office for the manager."]


@native_test
@with_native_doc("writer", reuse=False)
def test_apply_content_number_and_formula_cells_persist_on_reload_uno(ctx, doc):
    """apply_content search replace on VALUE/FORMULA cells clears value/formula so edits survive .odt reload."""
    import os
    import tempfile
    from plugin.framework.uno_context import create_property_value
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc.setPropertyValue("RecordChanges", False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    doc.getText().insertTextContent(doc.getText().getStart(), tbl, False)
    tbl.getCellByName("A1").setString("Price")
    tbl.getCellByName("B1").setString("Double")
    tbl.getCellByName("A2").setValue(1234.5)
    tbl.getCellByName("B2").setFormula("<A2>*2")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    r1 = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="1234.5", content="1300"
    )
    assert r1["status"] == "ok", r1
    r2 = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="2469", content="2600"
    )
    assert r2["status"] == "ok", r2

    fd, path = tempfile.mkstemp(suffix=".odt")
    os.close(fd)
    desktop = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    try:
        doc.storeToURL(uno.systemPathToFileUrl(path), ())
        reloaded = desktop.loadComponentFromURL(
            uno.systemPathToFileUrl(path),
            "_blank",
            0,
            (create_property_value("Hidden", True),),
        )
        try:
            rtbl = reloaded.getTextTables().getByIndex(0)
            assert rtbl.getCellByName("A2").getString() == "1300"
            assert rtbl.getCellByName("B2").getString() == "2600"
        finally:
            TestingFactory.close_doc(reloaded)
    finally:
        os.remove(path)


@native_test
@with_native_doc("writer", reuse=False)
def test_apply_content_refuses_value_cell_with_comment_uno(ctx, doc):
    """apply_content on a VALUE cell holding a comment refuses before mutating and keeps the comment."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent

    doc.setPropertyValue("RecordChanges", False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    doc.getText().insertTextContent(doc.getText().getStart(), tbl, False)
    a1 = tbl.getCellByName("A1")
    a1.setValue(1234.5)
    ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
    ann.setPropertyValue("Author", "Alice")
    ann.setPropertyValue("Content", "Check fee")
    a1.insertTextContent(a1.getStart(), ann, False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    refused = ApplyDocumentContent().execute(
        tool_ctx, target="search", old_content="1234.5", content="1300"
    )
    assert refused["status"] == "error", refused
    assert refused["code"] == "OBJECT_IN_REPLACE_RANGE", refused
    assert "Alice" in refused["message"], refused
    assert a1.getValue() == 1234.5
    assert doc.getTextFields().createEnumeration().hasMoreElements()


@native_test
@with_native_doc("writer")
def test_inline_unknown_tags_preserve_text_uno(ctx, doc):
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.tests.testing_utils import native_writer_tool_context
    from tests.writer.doc_builders import body_paragraphs, reset_body

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    reset_body(doc, ctx, "The quick brown fox jumps over the lazy dog.")
    res = tool.execute(tctx, target="search", old_content="quick", content="<mark>quick</mark>")
    assert res["status"] == "ok", res
    assert [p.getString() for p in body_paragraphs(doc.getText())] == [
        "The quick brown fox jumps over the lazy dog."
    ]

    res_nested = tool.execute(tctx, target="search", old_content="brown", content="<b><abbr>brown</abbr></b>")
    assert res_nested["status"] == "ok", res_nested
    assert [p.getString() for p in body_paragraphs(doc.getText())] == [
        "The quick brown fox jumps over the lazy dog."
    ]

    res_after = tool.execute(tctx, target="search", old_content="The", position="after", content=" <time>very</time>")
    assert res_after["status"] == "ok", res_after
    got_after = [p.getString() for p in body_paragraphs(doc.getText())]
    assert got_after == [
        "The very quick brown fox jumps over the lazy dog."
    ], got_after


@native_test
@with_native_doc("writer", reuse=False)
def test_search_matches_paragraphs_with_non_text_objects_and_line_breaks_uno(ctx, doc):
    """ADDRESSING-12: literal search and anchor spans match paragraphs holding objects or line breaks."""
    from com.sun.star.text.ControlCharacter import LINE_BREAK, PARAGRAPH_BREAK
    from com.sun.star.text.TextContentAnchorType import AS_CHARACTER
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from tests.writer.doc_builders import body_paragraphs, insert_named_table, reset_body

    tool = ApplyDocumentContent()
    tctx = native_writer_tool_context(doc, ctx)
    text = doc.getText()

    # 1. Paragraph with inline Math object: getString() matches both single-paragraph and multi-paragraph,
    #    preserving the embedded formula, while multi-paragraph still refuses crossing a table.
    reset_body(doc, ctx, "HOST math  end.", "Follow up.")
    paras = body_paragraphs(text)
    cur = text.createTextCursorByRange(paras[0].getStart())
    cur.goRight(10, False)
    math_obj = doc.createInstance("com.sun.star.text.TextEmbeddedObject")
    math_obj.setPropertyValue("CLSID", "078B7ABA-54FC-457F-8551-6147e776a997")
    math_obj.setPropertyValue("AnchorType", AS_CHARACTER)
    text.insertTextContent(cur, math_obj, False)
    math_obj.getEmbeddedObject().setPropertyValue("Formula", "x + y")

    res_math = tool.execute(
        tctx,
        target="search",
        old_content=paras[0].getString(),
        content='<p data-lo-style="Standard">HOST math <span id="Object1">$x + y$</span> end.</p>',
    )
    assert res_math["status"] == "ok", res_math
    assert doc.getEmbeddedObjects().getCount() == 1

    paras = body_paragraphs(text)
    res_chain = tool.execute(
        tctx,
        target="search",
        old_content=f"{paras[0].getString()}\n{paras[1].getString()}",
        content='<p data-lo-style="Standard">HOST math <span id="Object1">$x + y$</span> end.</p><p data-lo-style="Standard">Follow up edited.</p>',
    )
    assert res_chain["status"] == "ok", res_chain
    assert body_paragraphs(text)[1].getString() == "Follow up edited."

    insert_named_table(doc, "StopTbl", 1, 1, {"A1": "Cell"}, at=body_paragraphs(text)[1].getStart())
    paras = body_paragraphs(text)
    res_tbl = tool.execute(
        tctx,
        target="search",
        old_content=f"{paras[0].getString()}\nFollow up edited.",
        content="Blocked",
    )
    assert res_tbl["code"] == "OLD_CONTENT_NOT_FOUND", res_tbl

    # 2. Footnote paragraph: matched by getString() (hits OBJECT_IN_REPLACE_RANGE for HTML and
    #    OBJECT_IN_ANCHOR_RANGE for anchors instead of OLD_CONTENT_NOT_FOUND/ANCHOR_END_NOT_FOUND),
    #    a typo inside the footnote reports closest_match from the shared XText haystack, and a
    #    plain whole-paragraph diff preserves the footnote in place.
    reset_body(doc, ctx, "Start para.", "HOST note end.", "Tail para.")
    paras = body_paragraphs(text)
    fn = doc.createInstance("com.sun.star.text.Footnote")
    fn_cur = text.createTextCursorByRange(paras[1].getStart())
    fn_cur.goRight(9, False)
    text.insertTextContent(fn_cur, fn, False)
    fn.getText().setString("Note body.")

    fn_str = paras[1].getString()
    res_fn_html = tool.execute(tctx, target="search", old_content=fn_str, content="<p>Replaced</p>")
    assert res_fn_html["code"] == "OBJECT_IN_REPLACE_RANGE", res_fn_html

    res_fn_anchor = tool.execute(
        tctx, target="search", start_anchor="Start para.", end_anchor=fn_str, content="<p>Replaced</p>"
    )
    assert res_fn_anchor["code"] == "OBJECT_IN_ANCHOR_RANGE", res_fn_anchor

    res_fn_miss = tool.execute(tctx, target="search", old_content="Note bdy.", content="Fixed")
    assert res_fn_miss["code"] == "OLD_CONTENT_NOT_FOUND", res_fn_miss
    assert "Note body" in res_fn_miss.get("closest_match", ""), res_fn_miss

    res_fn_plain = tool.execute(
        tctx, target="search", old_content=fn_str, content=fn_str.replace("HOST", "HOSTx")
    )
    assert res_fn_plain["status"] == "ok", res_fn_plain
    assert doc.getFootnotes().getCount() == 1
    assert "HOSTx" in body_paragraphs(text)[1].getString()

    # 3. Indivisible non-text portion boundary + skipping an identical object-bearing end_anchor
    #    before start_anchor: stopping inside a User field presentation is rejected, while matching
    #    the whole field hits OBJECT_IN_REPLACE_RANGE / OBJECT_IN_ANCHOR_RANGE.
    reset_body(doc, ctx, "HOST  note.", "Start para.", "HOST  note.")
    paras = body_paragraphs(text)
    master = doc.createInstance("com.sun.star.text.fieldmaster.User")
    master.setPropertyValue("Name", "TestClient")
    master.setPropertyValue("Content", "Acme Ltd")
    for idx in (0, 2):
        f_cur = text.createTextCursorByRange(paras[idx].getStart())
        f_cur.goRight(5, False)
        ufld = doc.createInstance("com.sun.star.text.textfield.User")
        ufld.attachTextFieldMaster(master)
        text.insertTextContent(f_cur, ufld, False)
    doc.getTextFields().refresh()

    res_field_partial = tool.execute(tctx, target="search", old_content="HOST Acme", content="HOST Beta")
    assert res_field_partial["code"] == "OLD_CONTENT_NOT_FOUND", res_field_partial
    res_field_whole = tool.execute(tctx, target="search", old_content="HOST Acme Ltd note.", content="<p>Replaced</p>")
    assert res_field_whole["code"] == "OBJECT_IN_REPLACE_RANGE", res_field_whole
    res_field_anchor = tool.execute(
        tctx, target="search", start_anchor="Start para.", end_anchor="HOST Acme Ltd note.", content="<p>Replaced</p>"
    )
    assert res_field_anchor["code"] == "OBJECT_IN_ANCHOR_RANGE", res_field_anchor

    # 4. Manual LINE_BREAK inside a single paragraph matches by its getString().
    reset_body(doc, ctx, "")
    cur = text.createTextCursor()
    text.insertString(cur, "First half", False)
    text.insertControlCharacter(cur, LINE_BREAK, False)
    text.insertString(cur, "second half.", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Next.", False)
    lb_str = body_paragraphs(text)[0].getString()
    res_lb = tool.execute(tctx, target="search", old_content=lb_str, content="Merged single line.")
    assert res_lb["status"] == "ok", res_lb
    assert [p.getString() for p in body_paragraphs(text)] == ["Merged single line.", "Next."]
