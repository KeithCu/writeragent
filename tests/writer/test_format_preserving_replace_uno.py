# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for plain-text format-preserving replace."""

import os
import re
import tempfile
import zipfile
from typing import Any

import uno
from com.sun.star.text.TextContentAnchorType import AT_CHARACTER

from plugin.doc.text_helpers import iter_elements, normalize_linebreaks
from plugin.framework.errors import ToolExecutionError
from plugin.testing_runner import native_test
from plugin.framework.uno_context import enum_has_more
from plugin.tests.testing_utils import (
    TestingFactory,
    native_writer_tool_context,
    with_native_doc,
)
from plugin.writer import review_authors
from plugin.writer.format_preserving_replace import replace_preserving_format
from tests.writer.doc_builders import (
    accept_all_changes,
    add_range_bookmark,
    body_paragraphs,
    body_shape,
    body_texts,
    bookmark_offset,
    clear_bookmarks,
    find_first,
    insert_form_field,
    insert_named_table,
    list_redline_texts,
    list_redlines,
    merged_portions,
    reject_all_changes,
    reset_body,
    review_mode,
    seed_styled_body,
)
from tests.writer.roundtrip import roundtrip


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_replace_preserving_format_edges_fields_links_and_other_author_uno(ctx: Any, doc: Any) -> None:
    """replace_preserving_format keeps adjacent fields, bold/links, and other-author redlines at run edges."""
    def _read_lo_author() -> tuple[str, str]:
        cp = ctx.ServiceManager.createInstanceWithContext("com.sun.star.configuration.ConfigurationProvider", ctx)
        prop = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
        prop.Name = "nodepath"
        prop.Value = "/org.openoffice.UserProfile/Data"
        acc = cp.createInstanceWithArguments("com.sun.star.configuration.ConfigurationAccess", (prop,))
        return str(acc.getPropertyValue("givenname") or ""), str(acc.getPropertyValue("sn") or "")

    def _restore_lo_author(given: str, sn: str) -> None:
        cp = ctx.ServiceManager.createInstanceWithContext("com.sun.star.configuration.ConfigurationProvider", ctx)
        prop = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
        prop.Name = "nodepath"
        prop.Value = "/org.openoffice.UserProfile/Data"
        upd = cp.createInstanceWithArguments("com.sun.star.configuration.ConfigurationUpdateAccess", (prop,))
        upd.setPropertyValue("givenname", given)
        upd.setPropertyValue("sn", sn)
        upd.commitChanges()

    def _portions(para: Any) -> list[tuple[str, str, float, str]]:
        out = []
        enum = para.createEnumeration()
        while enum_has_more(enum):
            pt = enum.nextElement()
            kind = str(pt.getPropertyValue("TextPortionType") or "")
            if kind == "Redline":
                continue
            out.append((
                kind,
                pt.getString(),
                float(pt.getPropertyValue("CharWeight")),
                str(pt.getPropertyValue("HyperLinkURL") or ""),
            ))
        return out

    prev_given, prev_sn = _read_lo_author()
    try:
        # 1. Fields directly at start and end edges of a bold + linked target
        for recording in (False, True):
            for mode in (("off",) if not recording else ("accept", "reject")):
                doc.setPropertyValue("RecordChanges", False)
                text = doc.getText()
                text.setString("")
                cur = text.createTextCursor()
                f1 = doc.createInstance("com.sun.star.text.textfield.DateTime")
                text.insertTextContent(cur, f1, False)
                text.insertString(cur, "click here", False)
                lcur = text.createTextCursorByRange(cur.getEnd())
                lcur.goLeft(len("click here"), True)
                lcur.setPropertyValue("CharWeight", 150.0)
                lcur.setPropertyValue("HyperLinkURL", "https://example.com/target")
                f2 = doc.createInstance("com.sun.star.text.textfield.DateTime")
                text.insertTextContent(cur, f2, False)

                rng = text.createTextCursor()
                rng.gotoStart(False)
                rng.goRight(1, False)  # directly after start field
                rng.goRight(len("click here"), True)
                doc.setPropertyValue("RecordChanges", recording)
                replace_preserving_format(doc, rng, "tap now", in_undo_context=False)

                if mode == "accept":
                    accept_all_changes(doc, ctx)
                elif mode == "reject":
                    reject_all_changes(doc, ctx)

                pts = _portions(body_paragraphs(doc.getText())[0])
                assert pts[0][0] == "TextField" and pts[-1][0] == "TextField", (mode, pts)
                expected_text = "click here" if mode == "reject" else "tap now"
                mid = [p for p in pts if p[0] == "Text"]
                assert "".join(p[1] for p in mid) == expected_text, (mode, pts)
                assert all(p[2] == 150.0 and p[3] == "https://example.com/target" for p in mid), (mode, pts)

        # 2. Another author's insertion & deletion at start and end edges of bold + linked target
        for mode in ("off", "accept", "reject"):
            doc.setPropertyValue("RecordChanges", False)
            text = doc.getText()
            text.setString("")
            cur = text.createTextCursor()
            text.insertString(cur, "alpha ", False)
            review_authors.set_office_author(ctx, "Alice")
            doc.setPropertyValue("RecordChanges", True)
            text.insertString(cur, "ADDED", False)
            doc.setPropertyValue("RecordChanges", False)
            text.insertString(cur, "DEL1", False)
            dcur1 = text.createTextCursorByRange(cur.getEnd())
            dcur1.goLeft(4, True)
            doc.setPropertyValue("RecordChanges", True)
            dcur1.setString("")
            doc.setPropertyValue("RecordChanges", False)

            cur.gotoEnd(False)
            text.insertString(cur, "old words", False)
            tcur = text.createTextCursorByRange(cur.getEnd())
            tcur.goLeft(len("old words"), True)
            tcur.setPropertyValue("CharWeight", 150.0)
            tcur.setPropertyValue("HyperLinkURL", "https://example.com/clause")

            doc.setPropertyValue("RecordChanges", True)
            text.insertString(cur, "TAIL", False)
            doc.setPropertyValue("RecordChanges", False)
            text.insertString(cur, "DEL2", False)
            dcur2 = text.createTextCursorByRange(cur.getEnd())
            dcur2.goLeft(4, True)
            doc.setPropertyValue("RecordChanges", True)
            dcur2.setString("")
            doc.setPropertyValue("RecordChanges", False)
            text.insertString(cur, " omega", False)

            review_authors.set_office_author(ctx, "Bob")
            doc.setPropertyValue("RecordChanges", mode != "off")
            rng = text.createTextCursor()
            rng.gotoStart(False)
            rng.goRight(len("alpha ADDEDDEL1"), False)
            rng.goRight(len("old words"), True)
            assert rng.getString() == "old words", repr(rng.getString())
            replace_preserving_format(doc, rng, "ZZ", in_undo_context=False)

            authors = [r["RedlineAuthor"] for r in list_redlines(doc)]
            assert authors.count("Alice") == 4, (mode, authors)
            if mode == "off":
                assert "Bob" not in authors, authors
                zz = [p for p in _portions(body_paragraphs(doc.getText())[0]) if p[1] == "ZZ"]
                assert zz and zz[0][2] == 150.0 and zz[0][3] == "https://example.com/clause", zz
                accept_all_changes(doc, ctx)
                assert text.getString() == "alpha ADDEDZZTAIL omega"
            elif mode == "accept":
                assert "Bob" in authors, authors
                accept_all_changes(doc, ctx)
                assert text.getString() == "alpha ADDEDZZTAIL omega"
                zz = [p for p in _portions(body_paragraphs(doc.getText())[0]) if p[1] == "ZZ"]
                assert zz and zz[0][2] == 150.0 and zz[0][3] == "https://example.com/clause", zz
            else:
                assert "Bob" in authors, authors
                reject_all_changes(doc, ctx)
                assert text.getString() == "alpha DEL1old wordsDEL2 omega"
                ow = [p for p in _portions(body_paragraphs(doc.getText())[0]) if p[1] == "old words"]
                assert ow and ow[0][2] == 150.0 and ow[0][3] == "https://example.com/clause", ow
    finally:
        _restore_lo_author(prev_given, prev_sn)
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_plain_replace_names_content_control_past_comment_uno(ctx: Any, doc: Any) -> None:
    """When portion text diverges from range text, the error names ContentControl rather than an earlier comment."""
    from plugin.framework.errors import ToolExecutionError

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("Lead  mid CTRL tail")

    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(len("Lead "), False)
    ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
    ann.setPropertyValue("Author", "Reviewer")
    ann.setPropertyValue("Content", "Earlier comment")
    text.insertTextContent(cur, ann, False)

    sel = text.createTextCursor()
    sel.gotoStart(False)
    sel.goRight(len("Lead  mid "), False)
    sel.goRight(len("CTRL"), True)
    cc = doc.createInstance("com.sun.star.text.ContentControl")
    text.insertTextContent(sel, cc, True)

    span = text.createTextCursor()
    span.gotoStart(False)
    span.gotoEnd(True)
    try:
        replace_preserving_format(doc, span, span.getString().replace("tail", "end"))
    except ToolExecutionError as exc:
        assert exc.code == "OBJECT_IN_REPLACE_RANGE", exc
        assert "ContentControl" in str(exc), exc
        assert "Annotation" not in str(exc), exc
    else:
        raise AssertionError("expected OBJECT_IN_REPLACE_RANGE for ContentControl")
    assert body_texts(text) == ["Lead  mid CTRL tail"]


@native_test
@with_native_doc("writer", reuse=False)
def test_plain_replace_multi_paragraph_preserves_breaks_styles_and_objects_uno(ctx: Any, doc: Any) -> None:
    """Plain multi-paragraph replace keeps paragraph breaks, styles, fields, and 2-digit footnotes."""
    from plugin.doc.text_helpers import iter_elements
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()

    def _seed_styled_paras() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        lines = [
            ("First clause ends here.", None),
            ("Second clause starts here.", "Heading 2"),
            ("Third clause.", None),
            ("Tail.", None),
        ]
        for idx, (line, style) in enumerate(lines):
            if idx:
                text.insertControlCharacter(cur, 0, False)
            if style:
                cur.setPropertyValue("ParaStyleName", style)
            else:
                cur.setPropertyValue("ParaStyleName", "Standard")
            text.insertString(cur, line, False)

    old3 = "First clause ends here.\nSecond clause starts here.\nThird clause."

    # Middle paragraph grows: paragraph count and Heading 2 style stay intact.
    _seed_styled_paras()
    res = tool.execute(tctx, target="search", old_content=old3, content=old3.replace("starts", "commences"))
    assert res.get("status") == "ok", res
    paras = body_paragraphs(doc.getText())
    assert [p.getString() for p in paras] == [
        "First clause ends here.",
        "Second clause commences here.",
        "Third clause.",
        "Tail.",
    ]
    assert paras[1].getPropertyValue("ParaStyleName") == "Heading 2"

    # First paragraph shrinks: all 4 paragraphs and Heading 2 style stay intact.
    _seed_styled_paras()
    res = tool.execute(tctx, target="search", old_content=old3, content=old3.replace("ends here", "ends"))
    assert res.get("status") == "ok", res
    paras = body_paragraphs(doc.getText())
    assert [p.getString() for p in paras] == [
        "First clause ends.",
        "Second clause starts here.",
        "Third clause.",
        "Tail.",
    ]
    assert paras[1].getPropertyValue("ParaStyleName") == "Heading 2"

    # List content form with length change.
    _seed_styled_paras()
    res = tool.execute(
        tctx,
        target="search",
        old_content=old3,
        content=["First clause ends here.", "Second clause commences here.", "Third clause."],
    )
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == [
        "First clause ends here.",
        "Second clause commences here.",
        "Third clause.",
        "Tail.",
    ]

    # Paragraph-count changes produce real paragraphs rather than manual line breaks.
    _seed_styled_paras()
    res = tool.execute(
        tctx,
        target="search",
        old_content="First clause ends here.\nSecond clause starts here.",
        content="Combined first and second.",
    )
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == ["Combined first and second.", "Third clause.", "Tail."]

    _seed_styled_paras()
    res = tool.execute(
        tctx,
        target="search",
        old_content="First clause ends here.\nSecond clause starts here.",
        content="First clause ends here.\nInserted clause.\nSecond clause starts here.",
    )
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == [
        "First clause ends here.",
        "Inserted clause.",
        "Second clause starts here.",
        "Third clause.",
        "Tail.",
    ]

    # Dropping a Heading 2 while editing the following Body keeps Body style on the body text.
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for idx, (line, style) in enumerate(
        [("Intro.", "Standard"), ("Scope", "Heading 2"), ("This applies to X.", "Standard")]
    ):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", style)
        text.insertString(cur, line, False)
    res = tool.execute(
        tctx,
        target="search",
        old_content="Intro.\nScope\nThis applies to X.",
        content="Intro.\nThis applies to Y.",
    )
    assert res.get("status") == "ok", res
    paras = body_paragraphs(doc.getText())
    assert [(p.getString(), p.getPropertyValue("ParaStyleName")) for p in paras] == [
        ("Intro.", "Standard"),
        ("This applies to Y.", "Standard"),
    ]

    # Equal paragraph count with a dropped Heading 2 keeps Standard style on the shifted body text.
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for idx, (line, style) in enumerate(
        [("Intro.", "Standard"), ("Scope", "Heading 2"), ("Body.", "Standard"), ("Tail.", "Standard")]
    ):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        cur.setPropertyValue("ParaStyleName", style)
        text.insertString(cur, line, False)
    res = tool.execute(
        tctx,
        target="search",
        old_content="Intro.\nScope\nBody.\nTail.",
        content="Intro.\nBody.\nAppendix.\nTail.",
    )
    assert res.get("status") == "ok", res
    paras = body_paragraphs(doc.getText())
    assert [(p.getString(), p.getPropertyValue("ParaStyleName")) for p in paras] == [
        ("Intro.", "Standard"),
        ("Body.", "Standard"),
        ("Appendix.", "Standard"),
        ("Tail.", "Standard"),
    ]

    # Address block with soft break (Shift+Enter) followed by merged body paragraphs succeeds;
    # changing line count inside the soft-break paragraph refuses with AMBIGUOUS_LINE_BREAK.
    from plugin.framework.errors import ToolExecutionError

    doc.setPropertyValue("RecordChanges", False)
    text = _seed_address_block(doc)
    span = text.createTextCursor()
    span.gotoStart(False)
    span.gotoEnd(True)
    assert replace_preserving_format(doc, span, "Acme Ltd\n1 Main St\nMerged body.") is True
    assert body_texts(doc.getText()) == ["Acme Ltd\n1 Main St", "Merged body."]

    span2 = text.createTextCursor()
    span2.gotoStart(False)
    span2.gotoEnd(True)
    try:
        replace_preserving_format(doc, span2, "Beta Ltd\nMerged body.")
    except ToolExecutionError as exc:
        assert exc.code == "AMBIGUOUS_LINE_BREAK", exc
        assert "manual line break" in str(exc), exc
    else:
        raise AssertionError("expected AMBIGUOUS_LINE_BREAK for soft-break line-count change")
    assert body_texts(doc.getText()) == ["Acme Ltd\n1 Main St", "Merged body."]

    # Multi-paragraph range with a User field in paragraph 2: edit after and before field.
    def _seed_field_chain() -> None:
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Intro paragraph.", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "The Supplier shall deliver the Goods under Clause ", False)
        master_name = "com.sun.star.text.fieldmaster.User.ClauseRefR2"
        masters = doc.getTextFieldMasters()
        master = masters.getByName(master_name) if masters.hasByName(master_name) else doc.createInstance(
            "com.sun.star.text.fieldmaster.User"
        )
        if not masters.hasByName(master_name):
            master.setPropertyValue("Name", "ClauseRefR2")
        master.setPropertyValue("Content", "12.3")
        fld = doc.createInstance("com.sun.star.text.textfield.User")
        fld.attachTextFieldMaster(master)
        text.insertTextContent(cur, fld, False)
        text.insertString(cur, " within ten days.", False)
        text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "Closing paragraph.", False)

    old_f = "Intro paragraph.\nThe Supplier shall deliver the Goods under Clause 12.3 within ten days."
    _seed_field_chain()
    res = tool.execute(tctx, target="search", old_content=old_f, content=old_f.replace("ten", "thirty"))
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == [
        "Intro paragraph.",
        "The Supplier shall deliver the Goods under Clause 12.3 within thirty days.",
        "Closing paragraph.",
    ]
    assert sum(1 for _ in iter_elements(doc.getTextFields().createEnumeration())) == 1

    _seed_field_chain()
    res = tool.execute(
        tctx, target="search", old_content=old_f, content=old_f.replace("shall deliver", "shall promptly deliver")
    )
    assert res.get("status") == "ok", res
    assert body_texts(doc.getText()) == [
        "Intro paragraph.",
        "The Supplier shall promptly deliver the Goods under Clause 12.3 within ten days.",
        "Closing paragraph.",
    ]
    assert sum(1 for _ in iter_elements(doc.getTextFields().createEnumeration())) == 1

    # Regex across the field refuses naming TextField without deleting the field or later text.
    _seed_field_chain()
    ref = tool.execute(
        tctx,
        target="search",
        old_content="Clause.*within",
        content="Clause within",
        regex=True,
    )
    assert ref.get("status") == "error", ref
    assert ref.get("code") == "OBJECT_IN_REPLACE_RANGE", ref
    assert "TextField" in ref.get("message", ""), ref
    assert body_texts(doc.getText())[1] == "The Supplier shall deliver the Goods under Clause 12.3 within ten days."
    assert sum(1 for _ in iter_elements(doc.getTextFields().createEnumeration())) == 1

    # Two-digit footnote ("10") in a multi-paragraph replace.
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Notes: a b c d e f g h i", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Intro paragraph.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "The Supplier shall deliver the Goods within ten days.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Closing paragraph.", False)
    p0 = body_paragraphs(text)[0]
    for idx in range(9):
        fc = text.createTextCursorByRange(p0.getStart())
        fc.goRight(len("Notes: a") + idx * 3, False)
        fn = doc.createInstance("com.sun.star.text.Footnote")
        text.insertTextContent(fc, fn, False)
        fn.setString(f"Note {idx + 1}.")
    p2 = body_paragraphs(text)[2]
    fc10 = text.createTextCursorByRange(p2.getStart())
    fc10.goRight(len("The Supplier"), False)
    fn10 = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(fc10, fn10, False)
    fn10.setString("Tenth note.")
    old_fn = "Intro paragraph.\nThe Supplier10 shall deliver the Goods within ten days."
    res = tool.execute(tctx, target="search", old_content=old_fn, content=old_fn.replace("ten days", "thirty days"))
    assert res.get("status") == "ok", res
    assert body_texts(text)[1:] == [
        "Intro paragraph.",
        "The Supplier10 shall deliver the Goods within thirty days.",
        "Closing paragraph.",
    ]
    assert doc.getFootnotes().getCount() == 10


@native_test
@with_native_doc("writer", reuse=False)
def test_plain_replace_range_bookmark_keeps_extent_and_word_contract_uno(ctx: Any, doc: Any) -> None:
    """Plain replace over a range bookmark keeps its full extent, and Word contract edits stay aligned."""
    from plugin.writer.apply_document_content import ApplyDocumentContent

    tctx = native_writer_tool_context(doc, ctx)
    tool = ApplyDocumentContent()
    base_sent = "The Supplier shall deliver the Goods to the Buyer."

    # 1. UNO range bookmark over "the Goods": word edits keep it over the new word; text added at either edge stays outside.
    for old_s, new_s, expected_bm in (
        ("the Goods", "the Products", "the Products"),
        ("deliver the Goods to", "deliver the Products to", "the Products"),
        ("the Goods", "the Goodz", "the Goodz"),
        ("the Goods", "the Goods and Services", "the Goods"),
        ("deliver the Goods to", "deliver the Goods, as amended, to", "the Goods"),
        ("deliver the Goods to", "deliver all the Goods to", "the Goods"),
    ):
        doc.setPropertyValue("RecordChanges", False)
        text = doc.getText()
        text.setString(base_sent)
        bms = doc.getBookmarks()
        for name in bms.getElementNames():
            bms.getByName(name).dispose()
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("The Supplier shall deliver "), False)
        cur.goRight(len("the Goods"), True)
        bm = doc.createInstance("com.sun.star.text.Bookmark")
        bm.setName("GoodsDef")
        text.insertTextContent(cur, bm, True)

        res = tool.execute(tctx, target="search", old_content=old_s, content=new_s)
        assert res.get("status") == "ok", (old_s, new_s, res)
        assert doc.getBookmarks().getByName("GoodsDef").getAnchor().getString() == expected_bm, (old_s, new_s)
        assert body_texts(text) == [base_sent.replace(old_s, new_s, 1)], (old_s, new_s)

    # 1b. Multi-edit with a bold run before the bookmark keeps bold extent and bookmark text intact.
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString(base_sent)
    bms = doc.getBookmarks()
    for name in bms.getElementNames():
        bms.getByName(name).dispose()
    bold_cur = text.createTextCursor()
    bold_cur.gotoStart(False)
    bold_cur.goRight(len("The "), False)
    bold_cur.goRight(len("Supplier"), True)
    bold_cur.setPropertyValue("CharWeight", 150.0)
    bm_cur = text.createTextCursor()
    bm_cur.gotoStart(False)
    bm_cur.goRight(len("The Supplier shall deliver "), False)
    bm_cur.goRight(len("the Goods"), True)
    bm2 = doc.createInstance("com.sun.star.text.Bookmark")
    bm2.setName("GoodsDef")
    text.insertTextContent(bm_cur, bm2, True)

    res = tool.execute(
        tctx,
        target="search",
        old_content=base_sent,
        content="This Supplier shall deliver the Goods, to the Buyer.",
    )
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["This Supplier shall deliver the Goods, to the Buyer."]
    assert doc.getBookmarks().getByName("GoodsDef").getAnchor().getString() == "the Goods"

    para0 = body_paragraphs(text)[0]
    bold_texts = [
        p.getString()
        for p in iter_elements(para0.createEnumeration())
        if p.getPropertyValue("TextPortionType") == "Text" and p.getPropertyValue("CharWeight") == 150.0
    ]
    assert bold_texts == ["Supplier"], bold_texts

    # 1c. Direct replace_preserving_format over an interior bookmark end keeps punctuation outside.
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString(base_sent)
    bms = doc.getBookmarks()
    for name in bms.getElementNames():
        bms.getByName(name).dispose()
    bm_cur = text.createTextCursor()
    bm_cur.gotoStart(False)
    bm_cur.goRight(len("The Supplier shall deliver "), False)
    bm_cur.goRight(len("the Goods"), True)
    bm3 = doc.createInstance("com.sun.star.text.Bookmark")
    bm3.setName("GoodsDef")
    text.insertTextContent(bm_cur, bm3, True)

    span = text.createTextCursor()
    span.gotoStart(False)
    span.goRight(len("The Supplier shall "), False)
    span.goRight(len("deliver the Goods to"), True)
    assert replace_preserving_format(doc, span, "deliver the Goods, as amended, to") is True
    assert doc.getBookmarks().getByName("GoodsDef").getAnchor().getString() == "the Goods"
    assert body_texts(text) == ["The Supplier shall deliver the Goods, as amended, to the Buyer."]

    # 2. Hand-built Word .docx contract (addressing.md fixture 7): heading bookmark + REF + range comment.
    w_ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document {w_ns}><w:body>'
        f'<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
        f'<w:bookmarkStart w:id="1" w:name="_Ref100"/><w:r><w:t>Definitions</w:t></w:r><w:bookmarkEnd w:id="1"/></w:p>'
        f'<w:p><w:r><w:t>Intro clause.</w:t></w:r></w:p>'
        f'<w:p><w:r><w:t xml:space="preserve">The Supplier shall deliver within ten days, subject to Clause </w:t></w:r>'
        f'<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:instrText xml:space="preserve"> REF _Ref100 \\h </w:instrText></w:r>'
        f'<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>Definitions</w:t></w:r>'
        f'<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        f'<w:r><w:t xml:space="preserve"> of this Agreement.</w:t></w:r></w:p>'
        f'<w:p><w:r><w:t xml:space="preserve">The Buyer shall </w:t></w:r><w:commentRangeStart w:id="0"/>'
        f'<w:r><w:t>pay the Price</w:t></w:r><w:commentRangeEnd w:id="0"/><w:r><w:commentReference w:id="0"/></w:r>'
        f'<w:r><w:t xml:space="preserve"> within thirty days.</w:t></w:r></w:p>'
        f'<w:p><w:r><w:t>End of agreement.</w:t></w:r></w:p>'
        f'</w:body></w:document>'
    )
    comments_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:comments {w_ns}><w:comment w:id="0" w:author="Ana" w:date="2026-01-05T10:00:00Z" w:initials="A">'
        f'<w:p><w:r><w:t>Check the amount.</w:t></w:r></w:p></w:comment></w:comments>'
    )
    styles_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:styles {w_ns}><w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
        f'<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>'
        f'<w:basedOn w:val="Normal"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style></w:styles>'
    )
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '<Override PartName="/word/comments.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"/>'
        '</Types>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'
    )
    drels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments" Target="comments.xml"/>'
        '</Relationships>'
    )

    fd, docx_path = tempfile.mkstemp(suffix=".docx")
    os.close(fd)
    loaded = None
    try:
        with zipfile.ZipFile(docx_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", ct_xml)
            zf.writestr("_rels/.rels", rels_xml)
            zf.writestr("word/document.xml", doc_xml)
            zf.writestr("word/_rels/document.xml.rels", drels_xml)
            zf.writestr("word/styles.xml", styles_xml)
            zf.writestr("word/comments.xml", comments_xml)
        desktop = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
        hidden = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
        hidden.Name = "Hidden"
        hidden.Value = True
        loaded = desktop.loadComponentFromURL(uno.systemPathToFileUrl(docx_path), "_blank", 0, (hidden,))
        loaded.setPropertyValue("RecordChanges", False)
        lctx = native_writer_tool_context(loaded, ctx)

        # Rename bookmarked heading: _Ref100 and its REF field update cleanly.
        r1 = tool.execute(lctx, target="search", old_content="Definitions", content="Defined terms")
        assert r1.get("status") == "ok", r1
        loaded.getTextFields().refresh()
        assert loaded.getBookmarks().getByName("_Ref100").getAnchor().getString() == "Defined terms"
        assert "Clause Defined terms of this Agreement." in body_texts(loaded.getText())[2]

        # Sentence-level edit across the Word range comment.
        r2 = tool.execute(
            lctx,
            target="search",
            old_content="The Buyer shall pay the Price within thirty days.",
            content="The Buyer shall pay the Price within sixty days.",
        )
        assert r2.get("status") == "ok", r2
        assert body_texts(loaded.getText())[3] == "The Buyer shall pay the Price within sixty days."

        # Two-paragraph plain edit across the REF field.
        two_old = (
            "Intro clause.\n"
            "The Supplier shall deliver within ten days, subject to Clause Defined terms of this Agreement."
        )
        r3 = tool.execute(lctx, target="search", old_content=two_old, content=two_old.replace("ten", "thirty"))
        assert r3.get("status") == "ok", r3
        assert body_texts(loaded.getText())[1:5] == [
            "Intro clause.",
            "The Supplier shall deliver within thirty days, subject to Clause Defined terms of this Agreement.",
            "The Buyer shall pay the Price within sixty days.",
            "End of agreement.",
        ]

        # W2 lifted block write-back of the bookmarked heading keeps _Ref100 extent and REF field text.
        # "Defined terms" also matches the REF field's shown text in paragraph 3; target="search" hits the heading first.
        from plugin.writer.get_document_content import GetDocumentContent

        full_html = GetDocumentContent().execute(lctx, scope="full")["content"]
        head_block = re.search(r"<h1\b[^>]*>.*?</h1>", full_html, re.DOTALL)
        assert head_block is not None, full_html
        assert 'data-lo-bookmark-end="_Ref100"' in head_block.group(0), head_block.group(0)
        r4 = tool.execute(
            lctx,
            target="search",
            old_content="Defined terms",
            content=[head_block.group(0).replace("Defined terms", "Defined Terms")],
        )
        assert r4.get("status") == "ok", r4
        loaded.getTextFields().refresh()
        assert loaded.getBookmarks().getByName("_Ref100").getAnchor().getString() == "Defined Terms"
        assert not any("Copy 1" in n for n in loaded.getBookmarks().getElementNames()), list(
            loaded.getBookmarks().getElementNames()
        )
        assert "Clause Defined Terms of this Agreement." in body_texts(loaded.getText())[2]

        # W6 selection round-trip of the bookmarked heading keeps _Ref100 extent and REF field text.
        from tests.testing_utils import pinned_writer_tool_context

        loaded_body = loaded.getText()
        live_head = next(
            el
            for el in iter_elements(loaded_body.createEnumeration())
            if el.supportsService("com.sun.star.text.Paragraph") and el.getString() == "Defined Terms"
        )
        sel_cur = loaded_body.createTextCursorByRange(live_head.getStart())
        sel_cur.gotoRange(live_head.getEnd(), True)
        loaded.getCurrentController().select(sel_cur)
        sel_ctx = pinned_writer_tool_context(loaded, ctx)
        sel_html = GetDocumentContent().execute(sel_ctx, scope="selection")["content"]
        assert 'data-lo-bookmark-end="_Ref100"' in sel_html, sel_html
        r5 = tool.execute(sel_ctx, target="selection", content=[sel_html.replace("Defined Terms", "Defined Clauses")])
        assert r5.get("status") == "ok", r5
        loaded.getTextFields().refresh()
        assert loaded.getBookmarks().getByName("_Ref100").getAnchor().getString() == "Defined Clauses"
        assert not any("Copy 1" in n for n in loaded.getBookmarks().getElementNames()), list(
            loaded.getBookmarks().getElementNames()
        )
        assert "Clause Defined Clauses of this Agreement." in body_texts(loaded_body)[2]
    finally:
        if loaded is not None:
            TestingFactory.close_doc(loaded)
        os.unlink(docx_path)


@native_test
@with_native_doc("writer", reuse=False)
def test_plain_replace_point_bookmark_emptied_run_and_clipped_range_uno(ctx: Any, doc: Any) -> None:
    """Point bookmark at an emptied run refuses; clipped range bookmark shrinks instead of refusing."""
    from plugin.framework.errors import ToolExecutionError

    def _span(start: int, length: int) -> Any:
        text = doc.getText()
        cur = text.createTextCursor()
        cur.gotoStart(False)
        if start:
            cur.goRight(start, False)
        cur.goRight(length, True)
        return cur

    # 1. Point bookmark at offset 2 inside "abcd": short replacement empties its run and is refused.
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("abcd")
    clear_bookmarks(doc)
    bm_cur = text.createTextCursor()
    bm_cur.gotoStart(False)
    bm_cur.goRight(2, False)
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("BM")
    text.insertTextContent(bm_cur, bm, True)

    try:
        replace_preserving_format(doc, _span(0, 4), "X")
        raise AssertionError("expected ToolExecutionError")
    except ToolExecutionError as exc:
        assert exc.code == "OBJECT_IN_REPLACE_RANGE"
    assert body_texts(text) == ["abcd"]
    assert doc.getBookmarks().hasByName("BM")

    assert replace_preserving_format(doc, _span(0, 4), "WXYZ") is True
    assert body_texts(text) == ["WXYZ"]
    assert doc.getBookmarks().hasByName("BM")

    # 2. Range bookmark over "cde" inside "abcdef": deleting "c" shrinks it; deleting "cde" refuses.
    text.setString("abcdef")
    clear_bookmarks(doc)
    bm2 = doc.createInstance("com.sun.star.text.Bookmark")
    bm2.setName("BM")
    text.insertTextContent(_span(2, 3), bm2, True)

    assert replace_preserving_format(doc, _span(2, 1), "") is True
    assert body_texts(text) == ["abdef"]
    assert doc.getBookmarks().getByName("BM").getAnchor().getString() == "de"

    text.setString("abcdef")
    clear_bookmarks(doc)
    bm3 = doc.createInstance("com.sun.star.text.Bookmark")
    bm3.setName("BM")
    text.insertTextContent(_span(2, 3), bm3, True)

    try:
        replace_preserving_format(doc, _span(2, 3), "")
        raise AssertionError("expected ToolExecutionError")
    except ToolExecutionError as exc:
        assert exc.code == "OBJECT_IN_REPLACE_RANGE"
    assert doc.getBookmarks().hasByName("BM")


@native_test
@with_native_doc("writer", reuse=False)
def test_insertion_next_to_point_bookmark_keeps_it_uno(ctx: Any, doc: Any) -> None:
    """Insertions next to or at a point bookmark use bare insertString so the mark survives in place."""
    def _place_bm(offset: int) -> None:
        clear_bookmarks(doc)
        bm_cur = text.createTextCursor()
        bm_cur.gotoStart(False)
        if offset:
            bm_cur.goRight(offset, False)
        bm = doc.createInstance("com.sun.star.text.Bookmark")
        bm.setName("BM")
        text.insertTextContent(bm_cur, bm, True)

    def _para_cursor() -> Any:
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        return cur

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()

    for old, bm_at, new, expected_offset in (
        ("abc", 0, "XabcY", 0),
        ("abcdef", 5, "abcdefY", 5),
        ("abc", 1, "aXbcY", 1),
    ):
        text.setString(old)
        _place_bm(bm_at)
        assert replace_preserving_format(doc, _para_cursor(), new) is True
        assert body_texts(text) == [new]
        assert doc.getBookmarks().hasByName("BM")
        assert bookmark_offset(doc) == expected_offset

    # Mid-run formatting row: "abcdef" with "cd" bold and BM at 1, rewritten to "abXcdef".
    text.setString("abcdef")
    _place_bm(1)
    bold_cur = text.createTextCursor()
    bold_cur.gotoStart(False)
    bold_cur.goRight(2, False)
    bold_cur.goRight(2, True)
    bold_cur.setPropertyValue("CharWeight", 150.0)
    assert replace_preserving_format(doc, _para_cursor(), "abXcdef") is True
    assert body_texts(text) == ["abXcdef"]
    assert bookmark_offset(doc) == 1
    paras = list(iter_elements(text.createEnumeration()))
    bold_text = "".join(
        p.getString()
        for p in iter_elements(paras[0].createEnumeration())
        if p.getPropertyValue("TextPortionType") == "Text" and p.getPropertyValue("CharWeight") == 150.0
    )
    assert bold_text == "cd"

    # Segment-start formatting row: bold "abc" with BM at 0, rewritten to "Xabc".
    text.setString("abc")
    _place_bm(0)
    _para_cursor().setPropertyValue("CharWeight", 150.0)
    assert replace_preserving_format(doc, _para_cursor(), "Xabc") is True
    assert body_texts(text) == ["Xabc"]
    assert bookmark_offset(doc) == 0
    paras = list(iter_elements(text.createEnumeration()))
    bold_start_text = "".join(
        p.getString()
        for p in iter_elements(paras[0].createEnumeration())
        if p.getPropertyValue("TextPortionType") == "Text" and p.getPropertyValue("CharWeight") == 150.0
    )
    assert bold_start_text == "Xabc"

    # Link-end continuation row: link "12" with BM at 2, rewritten to "123".
    text.setString("12")
    _place_bm(2)
    _para_cursor().setPropertyValue("HyperLinkURL", "https://example.com")
    assert replace_preserving_format(doc, _para_cursor(), "123") is True
    assert body_texts(text) == ["123"]
    assert bookmark_offset(doc) == 2
    paras = list(iter_elements(text.createEnumeration()))
    linked_text = "".join(
        p.getString()
        for p in iter_elements(paras[0].createEnumeration())
        if p.getPropertyValue("TextPortionType") == "Text"
        and p.getPropertyValue("HyperLinkURL") == "https://example.com"
    )
    assert linked_text == "123"


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_replace_preserves_hidden_bookmark_properties_uno(ctx: Any, doc: Any) -> None:
    """Re-creating a range bookmark during a recorded replace preserves BookmarkHidden and BookmarkCondition."""
    from plugin.writer import format_preserving_replace

    text = doc.getText()
    reset_body(doc, ctx, "Alpha Beta")
    clear_bookmarks(doc)
    paras = body_paragraphs(text)
    beta_cur = text.createTextCursorByRange(paras[0].getStart())
    beta_cur.goRight(6, False)
    beta_cur.goRight(4, True)  # "Beta"
    add_range_bookmark(doc, text, beta_cur.getStart(), beta_cur.getEnd(), "_RefHid")
    mark = doc.getBookmarks().getByName("_RefHid")
    mark.setPropertyValue("BookmarkHidden", True)
    mark.setPropertyValue("BookmarkCondition", "x==1")
    doc.setPropertyValue("RecordChanges", True)
    try:
        format_preserving_replace.replace_preserving_format(doc, beta_cur, "Delta", in_undo_context=True)
    finally:
        doc.setPropertyValue("RecordChanges", False)
    recreated = doc.getBookmarks().getByName("_RefHid")
    assert recreated.getPropertyValue("BookmarkHidden") is True
    assert recreated.getPropertyValue("BookmarkCondition") == "x==1"
    assert "Delta" in recreated.getAnchor().getString()


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_plain_replace_keeps_at_character_frame_uno(ctx: Any, doc: Any) -> None:
    """Recorded literal and regex plain-text replaces keep an at-character frame on Accept All and Reject All."""
    text = doc.getText()

    def _seed_with_frame() -> None:
        reset_body(doc, ctx, "Intro.", "Framed clause here.", "Tail.")
        paras = body_paragraphs(text)
        anchor = text.createTextCursorByRange(paras[1].getStart())
        anchor.goRight(3, False)
        frame = doc.createInstance("com.sun.star.text.TextFrame")
        frame.setPropertyValue("AnchorType", AT_CHARACTER)
        text.insertTextContent(anchor, frame, False)
        frame.setName("CharBox")
        frame.getText().setString("Char frame")

    for params in (
        {"target": "search", "old_content": "Framed clause", "content": "Framed sentence"},
        {"target": "search", "old_content": "Fr.*clause", "regex": True, "content": "Framed sentence"},
    ):
        _seed_with_frame()
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = TestingFactory.execute_tool(doc, ctx, "apply_content", params, doc_type="writer")
        finally:
            doc.setPropertyValue("RecordChanges", False)
        assert res.get("status") == "ok", res
        accept_all_changes(doc, ctx)
        assert body_texts(text) == ["Intro.", "Framed sentence here.", "Tail."]
        assert doc.getTextFrames().getElementNames() == ("CharBox",)
        frame_anchor = doc.getTextFrames().getByName("CharBox").getAnchor()
        cur = text.createTextCursorByRange(frame_anchor)
        cur.gotoEndOfParagraph(True)
        assert cur.getString() == "Framed sentence here."

    _seed_with_frame()
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = TestingFactory.execute_tool(
            doc,
            ctx,
            "apply_content",
            {"target": "search", "old_content": "Framed clause", "content": "Framed sentence"},
            doc_type="writer",
        )
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert res.get("status") == "ok", res
    reject_all_changes(doc, ctx)
    assert body_texts(text) == ["Intro.", "Framed clause here.", "Tail."]
    assert doc.getTextFrames().getElementNames() == ("CharBox",)
    frame_anchor = doc.getTextFrames().getByName("CharBox").getAnchor()
    cur = text.createTextCursorByRange(frame_anchor)
    cur.gotoStartOfParagraph(True)
    assert cur.getString() == "Fra"


def _seed_address_block(doc: Any) -> Any:
    """Address line with a manual line break, then two body paragraphs."""
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Acme Ltd", False)
    text.insertControlCharacter(cur, 1, False)  # LINE_BREAK
    text.insertString(cur, "1 Main St", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Body one.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Body two.", False)
    return text


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_multi_paragraph_replace_keeps_paragraphs_uno(ctx: Any, doc: Any) -> None:
    """A recorded plain replace across paragraphs stays separate paragraphs after Accept All."""
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.apply_document_content import ApplyDocumentContent

    def _whole_span() -> Any:
        text = doc.getText()
        span = text.createTextCursor()
        span.gotoStart(False)
        span.gotoEnd(True)
        return span

    try:
        reset_body(doc, ctx, "a", "one", "two")
        doc.setPropertyValue("RecordChanges", True)
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="a\none\ntwo",
            content="a\none\nTWO",
        )
        assert res.get("status") == "ok", res
        doc.setPropertyValue("RecordChanges", False)
        accept_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["a", "one", "TWO"]

        reset_body(doc, ctx, "a", "one", "two")
        doc.setPropertyValue("RecordChanges", True)
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="a\none\ntwo",
            content="a\none\nTWO",
        )
        assert res.get("status") == "ok", res
        doc.setPropertyValue("RecordChanges", False)
        reject_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["a", "one", "two"]

        reset_body(doc, ctx, "a", "one", "two")
        doc.setPropertyValue("RecordChanges", True)
        assert replace_preserving_format(
            doc, _whole_span(), "a\none\nTWO", in_undo_context=True, split_author=True
        ) is True
        doc.setPropertyValue("RecordChanges", False)
        accept_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == ["a", "one", "TWO"]

        doc.setPropertyValue("RecordChanges", False)
        text = _seed_address_block(doc)
        doc.setPropertyValue("RecordChanges", True)
        assert replace_preserving_format(doc, _whole_span(), "Acme Ltd\n1 Main St\nMerged body.") is True
        doc.setPropertyValue("RecordChanges", False)
        accept_all_changes(doc, ctx)
        assert body_texts(text) == ["Acme Ltd\n1 Main St", "Merged body."]

        doc.setPropertyValue("RecordChanges", False)
        text = _seed_address_block(doc)
        before = body_texts(text)
        doc.setPropertyValue("RecordChanges", True)
        try:
            replace_preserving_format(doc, _whole_span(), "Beta Ltd\nMerged body.")
        except ToolExecutionError as exc:
            assert exc.code == "AMBIGUOUS_LINE_BREAK", exc
        else:
            raise AssertionError("expected AMBIGUOUS_LINE_BREAK for a recorded soft-break line-count change")
        assert doc.getRedlines().getCount() == 0
        assert body_texts(text) == before

        doc.setPropertyValue("RecordChanges", False)
        text = _seed_address_block(doc)
        before = body_texts(text)
        doc.setPropertyValue("RecordChanges", True)
        try:
            replace_preserving_format(doc, _whole_span(), "Acme Ltd\nSuite 2\n1 Main St\nBody one.\nBody two.")
        except ToolExecutionError as exc:
            assert exc.code == "AMBIGUOUS_LINE_BREAK", exc
        else:
            raise AssertionError("expected AMBIGUOUS_LINE_BREAK for a recorded insert beside a manual line break")
        assert doc.getRedlines().getCount() == 0
        assert body_texts(text) == before
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_multi_paragraph_replace_keeps_each_paragraph_style_uno(ctx: Any, doc: Any) -> None:
    """Recorded multi-paragraph plain replace keeps each paragraph's style and inner bookmarks."""
    from plugin.writer.apply_document_content import ApplyDocumentContent

    orig = [
        ("Heading 1", "Title one"),
        ("Standard", "The clause body says hello."),
        ("Heading 2", "Sub heading"),
    ]
    old = "\n".join(line for _style, line in orig)
    new = "Title One\nThe clause body says goodbye.\nSub Heading"
    expected_accept = [
        ("Heading 1", "Title One"),
        ("Standard", "The clause body says goodbye."),
        ("Heading 2", "Sub Heading"),
    ]
    text = doc.getText()
    tool = ApplyDocumentContent()

    def _seed_styled_with_bm() -> None:
        seed_styled_body(doc, orig)
        if doc.getRedlines().getCount():
            accept_all_changes(doc, ctx)
        clear_bookmarks(doc)
        mid = body_paragraphs(text)[1]
        bm_cur = text.createTextCursorByRange(mid.getStart())
        bm_cur.goRight(len("The clause "), False)
        bm_cur.goRight(len("body"), True)
        add_range_bookmark(doc, text, bm_cur.getStart(), bm_cur.getEnd(), "BM")

    def _whole_span() -> Any:
        span = text.createTextCursor()
        span.gotoStart(False)
        span.gotoEnd(True)
        return span

    try:
        # (a) User recording (split author off), Accept All: styles and inner bookmark survive.
        _seed_styled_with_bm()
        doc.setPropertyValue("RecordChanges", True)
        res = tool.execute(native_writer_tool_context(doc, ctx), target="search", old_content=old, content=new)
        assert res.get("status") == "ok", res
        doc.setPropertyValue("RecordChanges", False)
        accept_all_changes(doc, ctx)
        assert body_shape(text) == expected_accept
        assert doc.getBookmarks().getByName("BM").getAnchor().getString() == "body"

        # (b) Same write, Reject All: paragraphs stay separate with original styles and BM exists.
        _seed_styled_with_bm()
        doc.setPropertyValue("RecordChanges", True)
        res = tool.execute(native_writer_tool_context(doc, ctx), target="search", old_content=old, content=new)
        assert res.get("status") == "ok", res
        doc.setPropertyValue("RecordChanges", False)
        reject_all_changes(doc, ctx)
        assert body_shape(text) == orig
        assert doc.getBookmarks().hasByName("BM") is True

        # (c) Split-author two-step path, Reject All: new text after struck text keeps breaks intact.
        _seed_styled_with_bm()
        with review_mode("record"):
            doc.setPropertyValue("RecordChanges", True)
            prior = review_authors.begin(ctx)
            try:
                assert (
                    replace_preserving_format(doc, _whole_span(), new, in_undo_context=True, split_author=True)
                    is True
                )
            finally:
                review_authors.end(ctx, prior)
            doc.setPropertyValue("RecordChanges", False)
            authors = {rl["RedlineAuthor"] for rl in list_redlines(doc)}
            assert len(authors) == 2, authors
        reject_all_changes(doc, ctx)
        assert body_shape(text) == orig

        # (d) Empty old paragraph getting text falls back to whole-range strike so Reject restores it.
        reset_body(doc, ctx, "Title one", "", "Sub heading")
        clear_bookmarks(doc)
        doc.setPropertyValue("RecordChanges", True)
        assert replace_preserving_format(
            doc, _whole_span(), "Title One\nFilled\nSub heading", in_undo_context=True, split_author=True
        ) is True
        doc.setPropertyValue("RecordChanges", False)
        reject_all_changes(doc, ctx)
        assert body_texts(text) == ["Title one", "", "Sub heading"]

        # (e) Edited last paragraph + trailing insert: Accept takes Heading 2's Next Style; Reject restores.
        three = [("Heading 1", "Title one"), ("Standard", "Body"), ("Heading 2", "Sub heading")]
        for resolve, expected_shape in (
            (
                accept_all_changes,
                [
                    ("Heading 1", "Title one"),
                    ("Standard", "Body"),
                    ("Heading 2", "Sub Heading"),
                    ("Text body", "NEW last"),
                ],
            ),
            (reject_all_changes, three),
        ):
            seed_styled_body(doc, three)
            if doc.getRedlines().getCount():
                accept_all_changes(doc, ctx)
            doc.setPropertyValue("RecordChanges", True)
            res = tool.execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content="Title one\nBody\nSub heading",
                content="Title one\nBody\nSub Heading\nNEW last",
            )
            assert res.get("status") == "ok", res
            doc.setPropertyValue("RecordChanges", False)
            resolve(doc, ctx)
            assert body_shape(text) == expected_shape, (resolve.__name__, body_shape(text))

        # (f) Dropped first paragraph keeps the next paragraph's style on Accept and restores both on Reject.
        scope_body = [("Heading 2", "Scope"), ("Standard", "This applies to X.")]
        for resolve, expected_shape in (
            (accept_all_changes, [("Standard", "This applies to Y.")]),
            (reject_all_changes, scope_body),
        ):
            seed_styled_body(doc, scope_body)
            if doc.getRedlines().getCount():
                accept_all_changes(doc, ctx)
            doc.setPropertyValue("RecordChanges", True)
            res = tool.execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content="Scope\nThis applies to X.",
                content="This applies to Y.",
            )
            assert res.get("status") == "ok", res
            doc.setPropertyValue("RecordChanges", False)
            resolve(doc, ctx)
            assert body_shape(text) == expected_shape, (resolve.__name__, body_shape(text))

        # (g) Dropped first paragraph holding a range bookmark falls back so the bookmark survives Accept All.
        for resolve, expected_bm in (
            (accept_all_changes, "This applies to Y."),
            (reject_all_changes, "Scope\nThis applies to X."),
        ):
            reset_body(doc, ctx, "Scope", "This applies to X.", "Tail")
            clear_bookmarks(doc)
            p0 = body_paragraphs(text)[0]
            add_range_bookmark(doc, text, p0.getStart(), p0.getEnd(), "_Ref1")
            doc.setPropertyValue("RecordChanges", True)
            res = tool.execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content="Scope\nThis applies to X.",
                content="This applies to Y.",
            )
            assert res.get("status") == "ok", res
            doc.setPropertyValue("RecordChanges", False)
            resolve(doc, ctx)
            got_bm = normalize_linebreaks(doc.getBookmarks().getByName("_Ref1").getAnchor().getString())
            assert got_bm == expected_bm, (resolve.__name__, got_bm)

        # (h) Dropped middle paragraph keeps surrounding styles on Accept and restores all three on Reject.
        for resolve, expected_shape in (
            (accept_all_changes, [("Heading 1", "Title one"), ("Heading 2", "Sub heading")]),
            (reject_all_changes, three),
        ):
            seed_styled_body(doc, three)
            if doc.getRedlines().getCount():
                accept_all_changes(doc, ctx)
            doc.setPropertyValue("RecordChanges", True)
            res = tool.execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content="Title one\nBody\nSub heading",
                content="Title one\nSub heading",
            )
            assert res.get("status") == "ok", res
            doc.setPropertyValue("RecordChanges", False)
            resolve(doc, ctx)
            assert body_shape(text) == expected_shape, (resolve.__name__, body_shape(text))

        # (i) Changed paragraph starting inside an own pending insertion falls back so Reject keeps the empty paragraph.
        for mode in ("user_record", "review_record"):
            for resolve, expected_texts in (
                (reject_all_changes, ["Old A", ""]),
                (accept_all_changes, ["Old A2", "Newer"]),
            ):
                reset_body(doc, ctx, "Old A", "")
                clear_bookmarks(doc)
                if mode == "user_record":
                    doc.setPropertyValue("RecordChanges", True)
                    ins = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
                    text.insertString(ins, "New B", False)
                    res = tool.execute(
                        native_writer_tool_context(doc, ctx),
                        target="search",
                        old_content="Old A\nNew B",
                        content="Old A2\nNewer",
                    )
                    assert res.get("status") == "ok", (mode, res)
                    doc.setPropertyValue("RecordChanges", False)
                else:
                    with review_mode("record"):
                        doc.setPropertyValue("RecordChanges", True)
                        ins = text.createTextCursorByRange(body_paragraphs(text)[1].getStart())
                        prior = review_authors.begin(ctx)
                        try:
                            text.insertString(ins, "New B", False)
                        finally:
                            review_authors.end(ctx, prior)
                        doc.setPropertyValue("RecordChanges", False)
                        res = tool.execute(
                            native_writer_tool_context(doc, ctx),
                            target="search",
                            old_content="Old A\nNew B",
                            content="Old A2\nNewer",
                        )
                        assert res.get("status") == "ok", (mode, res)
                resolve(doc, ctx)
                assert body_texts(text) == expected_texts, (mode, resolve.__name__, body_texts(text))

        # (j) Removed paragraph inside the agent's own pending insertion falls back so it stays struck, not deleted outright.
        with review_mode("record"):
            reset_body(doc, ctx, "Orig A", "Tail")
            clear_bookmarks(doc)
            doc.setPropertyValue("RecordChanges", True)
            prior = review_authors.begin(ctx)
            try:
                ins = text.createTextCursorByRange(body_paragraphs(text)[0].getEnd())
                text.insertString(ins, "\rAgent P", False)
            finally:
                review_authors.end(ctx, prior)
            doc.setPropertyValue("RecordChanges", False)
            res = tool.execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content="Orig A\nAgent P",
                content="Orig A2",
            )
            assert res.get("status") == "ok", res
            assert "Agent P" in body_texts(text), body_texts(text)
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_strike_refuses_footnote_nested_in_content_control_uno(ctx: Any, doc: Any) -> None:
    """A recorded plain-text strike over a kept paragraph refuses a footnote nested in a content control."""
    text = doc.getText()
    reset_body(doc, ctx, "Lead clause.", "Noted clause.", "Tail.")

    note = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(find_first(doc, "Noted").getEnd(), note, False)
    note.setString("Nested body.")

    cc = doc.createInstance("com.sun.star.text.ContentControl")
    cur = text.createTextCursorByRange(find_first(doc, "Noted").getStart())
    cur.goRight(len("Noted1"), True)
    text.insertTextContent(cur, cc, True)

    span = text.createTextCursor()
    span.gotoStart(False)
    span.gotoNextParagraph(True)
    span.gotoEndOfParagraph(True)
    assert normalize_linebreaks(span.getString()) == "Lead clause.\nNoted1 clause.", repr(span.getString())

    doc.setPropertyValue("RecordChanges", True)
    try:
        try:
            replace_preserving_format(doc, span, "Lead clause.\nNoted1 clause here.", deleted_notes=[])
        except ToolExecutionError as exc:
            assert exc.code == "OBJECT_IN_REPLACE_RANGE", (exc.code, str(exc))
        else:
            raise AssertionError("Expected OBJECT_IN_REPLACE_RANGE for footnote nested in a content control")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert list_redlines(doc) == []
    assert doc.getFootnotes().getCount() == 1


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_one_word_cell_hit_inserts_after_struck_word_uno(ctx: Any, doc: Any) -> None:
    """A recorded one-word search hit in a table cell inserts after the struck word and keeps its weight."""
    orig = "The Seller shall deliver the Goods promptly."
    expected = "The Seller shall supply the Goods promptly."
    reset_body(doc, ctx, "Intro")
    table = insert_named_table(doc, "T1", 1, 1, {"A1": orig})
    find_first(doc, "deliver").setPropertyValue("CharWeight", 150.0)

    fl: list[Any] = []
    doc.setPropertyValue("RecordChanges", True)
    try:
        replace_preserving_format(doc, find_first(doc, "deliver"), "supply", flattened=fl)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert fl == []
    assert list_redline_texts(doc) == [("Delete", "deliver"), ("Insert", "supply")]
    accept_all_changes(doc, ctx)
    assert table.getCellByName("A1").getString() == expected
    assert float(find_first(doc, "supply").getPropertyValue("CharWeight")) == 150.0


@native_test
@with_native_doc("writer", reuse=False)
def test_untracked_replace_keeps_checkbox_and_dropdown_uno(ctx: Any, doc: Any) -> None:
    """With Track Changes off, replace_preserving_format counts checkboxes and drop-downs as zero width."""
    text = doc.getText()

    def _seed(kind: str, before: str, after: str = "") -> None:
        reset_body(doc, ctx, before)
        insert_form_field(doc, text.getEnd(), kind)
        if after:
            text.insertString(text.getEnd(), after, False)

    def _whole_cursor() -> Any:
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        return cur

    for kind, shown, alt in (("checkbox", "☐", "☒"), ("dropdown", "Yes", "No")):
        # (b) Glyph/entry omitted keeps the field.
        _seed(kind, "Deliver the ", " Goods now.")
        assert replace_preserving_format(doc, _whole_cursor(), "Deliver the  Products now.") is True
        assert merged_portions(body_paragraphs(text)[0]) == [
            ("Text", "Deliver the "),
            ("TextFieldStartEnd", shown),
            ("Text", " Products now."),
        ], kind

        # (d) Writing text at the field's offset refuses with OBJECT_IN_REPLACE_RANGE and leaves portions intact.
        _seed(kind, "Deliver the ", " Goods now.")
        before_d = merged_portions(body_paragraphs(text)[0])
        try:
            replace_preserving_format(doc, _whole_cursor(), f"Deliver the {alt} Goods now.")
            raise AssertionError(f"Expected ToolExecutionError for {kind}")
        except ToolExecutionError as exc:
            assert exc.code == "OBJECT_IN_REPLACE_RANGE", (kind, exc.code)
        assert merged_portions(body_paragraphs(text)[0]) == before_d, kind

        # (f) Writing into a second paragraph that holds only the field refuses via the empty-paragraph barrier check.
        reset_body(doc, ctx, "Intro")
        text.insertControlCharacter(text.getEnd(), 0, False)
        insert_form_field(doc, text.getEnd(), kind)
        try:
            replace_preserving_format(doc, _whole_cursor(), "Intro\nX")
            raise AssertionError(f"Expected ToolExecutionError for field-only second paragraph ({kind})")
        except ToolExecutionError as exc:
            assert exc.code == "OBJECT_IN_REPLACE_RANGE", (kind, exc.code)
        paras_f = body_paragraphs(text)
        assert len(paras_f) == 2, kind
        assert merged_portions(paras_f[0]) == [("Text", "Intro")], kind
        assert merged_portions(paras_f[1]) == [("TextFieldStartEnd", shown)], kind

        # (g) A field-only body (getString() == "") refuses text written at the field.
        _seed(kind, "")
        try:
            replace_preserving_format(doc, _whole_cursor(), alt)
            raise AssertionError(f"Expected ToolExecutionError for field-only range ({kind})")
        except ToolExecutionError as exc:
            assert exc.code == "OBJECT_IN_REPLACE_RANGE", (kind, exc.code)
        assert merged_portions(body_paragraphs(text)[0]) == [("TextFieldStartEnd", shown)], kind


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_strike_over_footnote_and_checkbox_uno(ctx: Any, doc: Any) -> None:
    """A recorded strike over a footnote and a form field allows dropping both, and still refuses a kept note number."""
    text = doc.getText()

    def _seed(kind: str) -> None:
        reset_body(doc, ctx, "Agree ")
        insert_form_field(doc, text.getEnd(), kind)
        text.insertString(text.getEnd(), " to terms", False)
        note = doc.createInstance("com.sun.star.text.Footnote")
        text.insertTextContent(text.getEnd(), note, False)
        note.setString("Term note.")

    def _whole() -> Any:
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        return cur

    for kind, shown in (("checkbox", "☐"), ("dropdown", "Yes")):
        _seed(kind)
        expected_portions = [
            ("Text", "Agree "),
            ("TextFieldStartEnd", shown),
            ("Text", " to terms"),
            ("Footnote", "1"),
        ]
        assert merged_portions(body_paragraphs(text)[0]) == expected_portions, kind

        doc.setPropertyValue("RecordChanges", True)
        try:
            # Genuinely kept note number is still refused even when the field glyph is omitted.
            try:
                replace_preserving_format(doc, _whole(), "Revised clause1", deleted_notes=[])
            except ToolExecutionError as exc:
                assert exc.code == "OBJECT_IN_REPLACE_RANGE", (kind, exc.code, str(exc))
            else:
                raise AssertionError(f"Expected OBJECT_IN_REPLACE_RANGE for kept footnote with {kind}")
            assert list_redlines(doc) == [], kind
            assert doc.getFootnotes().getCount() == 1, kind
            assert merged_portions(body_paragraphs(text)[0]) == expected_portions, kind

            # Leaving both the field glyph and the note number out goes through cleanly.
            assert replace_preserving_format(doc, _whole(), "Revised clause", deleted_notes=[]) is True, kind
        finally:
            doc.setPropertyValue("RecordChanges", False)

        reject_all_changes(doc, ctx)
        assert doc.getFootnotes().getCount() == 1, kind
        assert merged_portions(body_paragraphs(text)[0]) == expected_portions, kind

        doc.setPropertyValue("RecordChanges", True)
        try:
            assert replace_preserving_format(doc, _whole(), "Revised clause", deleted_notes=[]) is True, kind
        finally:
            doc.setPropertyValue("RecordChanges", False)

        accept_all_changes(doc, ctx)
        assert doc.getFootnotes().getCount() == 0, kind
        assert body_texts(text) == ["Revised clause"], kind
        assert merged_portions(body_paragraphs(text)[0]) == [("Text", "Revised clause")], kind


@native_test
@with_native_doc("writer", reuse=False)
def test_replace_in_paragraph_with_emoji_uno(ctx: Any, doc: Any) -> None:
    """apply_content edits text after astral emoji while keeping adjacent bold formatting and single-step Undo."""
    text = doc.getText()
    um = doc.getUndoManager()

    def _run_weights(para: Any) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = []
        enum = para.createEnumeration()
        while enum_has_more(enum):
            pt = enum.nextElement()
            if str(pt.getPropertyValue("TextPortionType") or "") != "Text":
                continue
            s = pt.getString()
            if not s:
                continue
            w = float(pt.getPropertyValue("CharWeight"))
            if out and out[-1][1] == w:
                out[-1] = (out[-1][0] + s, w)
            else:
                out.append((s, w))
        return out

    def _insert_styled(para_text: str) -> None:
        """Insert segments separated by **bold** markers."""
        parts = re.split(r"(\*\*[^*]+\*\*)", para_text)
        for part in parts:
            if not part:
                continue
            cur = text.createTextCursorByRange(text.getEnd())
            if part.startswith("**") and part.endswith("**"):
                cur.setPropertyValue("CharWeight", 150.0)
                text.insertString(cur, part[2:-2], False)
            else:
                cur.setPropertyValue("CharWeight", 100.0)
                text.insertString(cur, part, False)

    def _seed(*paras: str) -> None:
        reset_body(doc, ctx, "")
        for idx, p in enumerate(paras):
            if idx:
                text.insertControlCharacter(text.getEnd(), 0, False)
            _insert_styled(p)
        um.clear()

    def _apply(params: dict[str, Any]) -> dict[str, Any]:
        return TestingFactory.execute_tool(doc, ctx, "apply_content", params, doc_type="writer")

    # 1. Change a word after 🚀 with a bold word next to it; one Undo restores it.
    _seed("\U0001f680 Launch plan for **bold** brave people")
    before = body_texts(text)
    before_runs = _run_weights(body_paragraphs(text)[0])
    res = _apply({"target": "search", "old_content": "brave", "content": "kind"})
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["\U0001f680 Launch plan for bold kind people"]
    assert _run_weights(body_paragraphs(text)[0]) == [
        ("\U0001f680 Launch plan for ", 100.0),
        ("bold", 150.0),
        (" kind people", 100.0),
    ]
    um.undo()
    assert body_texts(text) == before
    assert _run_weights(body_paragraphs(text)[0]) == before_runs

    # 2. Delete a word after 🚀; adjacent bold word stays bold; one Undo restores it.
    _seed("\U0001f680 Launch plan for **bold** brave people")
    before = body_texts(text)
    before_runs = _run_weights(body_paragraphs(text)[0])
    res = _apply({"target": "search", "old_content": " brave", "content": ""})
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["\U0001f680 Launch plan for bold people"]
    assert _run_weights(body_paragraphs(text)[0]) == [
        ("\U0001f680 Launch plan for ", 100.0),
        ("bold", 150.0),
        (" people", 100.0),
    ]
    um.undo()
    assert body_texts(text) == before
    assert _run_weights(body_paragraphs(text)[0]) == before_runs

    # 3. Rewrite the whole paragraph as plain text; bold stays on "bold" and one Undo restores it.
    _seed("\U0001f680 Launch plan for **bold** brave people")
    before = body_texts(text)
    before_runs = _run_weights(body_paragraphs(text)[0])
    res = _apply({
        "target": "search",
        "old_content": "\U0001f680 Launch plan for bold brave people",
        "content": "\U0001f680 Launch plan for bold kind folks",
    })
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["\U0001f680 Launch plan for bold kind folks"]
    assert _run_weights(body_paragraphs(text)[0]) == [
        ("\U0001f680 Launch plan for ", 100.0),
        ("bold", 150.0),
        (" kind folks", 100.0),
    ]
    um.undo()
    assert body_texts(text) == before
    assert _run_weights(body_paragraphs(text)[0]) == before_runs

    # 4. all_matches=True across two paragraphs with emoji; bold words stay bold; one Undo restores both.
    _seed(
        "\U0001f680 First **bold** brave item",
        "\U0001f600 Second **strong** brave item",
    )
    before = body_texts(text)
    res = _apply({"target": "search", "old_content": "brave", "content": "kind", "all_matches": True})
    assert res.get("status") == "ok", res
    assert body_texts(text) == [
        "\U0001f680 First bold kind item",
        "\U0001f600 Second strong kind item",
    ]
    assert _run_weights(body_paragraphs(text)[0]) == [
        ("\U0001f680 First ", 100.0),
        ("bold", 150.0),
        (" kind item", 100.0),
    ]
    assert _run_weights(body_paragraphs(text)[1]) == [
        ("\U0001f600 Second ", 100.0),
        ("strong", 150.0),
        (" kind item", 100.0),
    ]
    um.undo()
    assert body_texts(text) == before

    # 5. Comment on the word and bookmark on the word both allow the edit and survive.
    _seed("\U0001f680 see brave people")
    hit = find_first(doc, "brave")
    ann = doc.createInstance("com.sun.star.text.textfield.Annotation")
    ann.Author = "Reviewer"
    ann.Content = "Keep me"
    text.insertTextContent(hit, ann, True)
    res = _apply({"target": "search", "old_content": "brave", "content": "kind"})
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["\U0001f680 see kind people"]
    assert any(
        fld.supportsService("com.sun.star.text.textfield.Annotation")
        for fld in iter_elements(doc.getTextFields().createEnumeration())
    )

    _seed("\U0001f680 see brave people")
    hit = find_first(doc, "brave")
    add_range_bookmark(doc, text, hit.getStart(), hit.getEnd(), "emoji_bm")
    res = _apply({"target": "search", "old_content": "brave", "content": "kind"})
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["\U0001f680 see kind people"]
    assert doc.getBookmarks().hasByName("emoji_bm")

    # 6. Overshoot into the next paragraph: the first paragraph changes, the second stays untouched.
    _seed("Go \U0001f680\U0001f680\U0001f680ok", "ok")
    res = _apply({"target": "search", "old_content": "ok", "content": "now"})
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["Go \U0001f680\U0001f680\U0001f680now", "ok"]

    # 7. Repeated word next to a bold copy: deleting the first plain copy keeps the bold copy.
    _seed("\U0001f680 a very **very **good plan")
    res = _apply({"target": "search", "old_content": "a very ", "content": "a "})
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["\U0001f680 a very good plan"]
    assert _run_weights(body_paragraphs(text)[0]) == [
        ("\U0001f680 a ", 100.0),
        ("very ", 150.0),
        ("good plan", 100.0),
    ]

    # 8. Phrase crossing a bold word reports that formatting boundaries may have shifted.
    _seed("\U0001f680 plan for **bold** brave people")
    res = _apply({"target": "search", "old_content": "for bold brave", "content": "with calm wise"})
    assert res.get("status") == "ok", res
    assert "may have shifted" in str(res.get("message", "")), res

    # 9. Bold label before the match: inserted text stays plain, only the label is bold.
    _seed("**\U0001f680 Note: **brave people")
    res = _apply({"target": "search", "old_content": "brave people", "content": "now brave folks"})
    assert res.get("status") == "ok", res
    assert _run_weights(body_paragraphs(text)[0]) == [
        ("\U0001f680 Note: ", 150.0),
        ("now brave folks", 100.0),
    ]

    # 10. Link before the match: inserted text stays outside the link ("site " only).
    reset_body(doc, ctx, "\U0001f680 see ")
    link_cur = text.createTextCursorByRange(text.getEnd())
    text.insertString(link_cur, "site ", True)
    link_cur.setPropertyValue("HyperLinkURL", "https://example.com/")
    text.insertString(text.getEnd(), "ok now", False)
    res = _apply({"target": "search", "old_content": "ok", "content": "it is ok then"})
    assert res.get("status") == "ok", res
    link_runs: list[tuple[str, str]] = []
    for pt in iter_elements(body_paragraphs(text)[0].createEnumeration()):
        if str(pt.getPropertyValue("TextPortionType") or "") != "Text":
            continue
        s = pt.getString()
        if not s:
            continue
        url = str(pt.getPropertyValue("HyperLinkURL") or "")
        if link_runs and link_runs[-1][1] == url:
            link_runs[-1] = (link_runs[-1][0] + s, url)
        else:
            link_runs.append((s, url))
    assert link_runs == [
        ("\U0001f680 see ", ""),
        ("site ", "https://example.com/"),
        ("it is ok then now", ""),
    ], link_runs

    # 11. Pending tracked deletion right before the match still covers all of "see ".
    _seed("\U0001f680 see brave people")
    doc.setPropertyValue("RecordChanges", True)
    try:
        find_first(doc, "see ").setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    res = _apply({"target": "search", "old_content": "brave people", "content": "now brave folks"})
    assert res.get("status") == "ok", res
    assert list_redline_texts(doc) == [("Delete", "see ")]
    assert body_texts(text) == ["\U0001f680 see now brave folks"]

    # 12. Checkbox right before the word: edit succeeds and the checkbox stays.
    reset_body(doc, ctx, "\U0001f680 see ")
    insert_form_field(doc, text.getEnd(), "checkbox")
    text.insertString(text.getEnd(), "brave people", False)
    res = _apply({"target": "search", "old_content": "brave", "content": "kind"})
    assert res.get("status") == "ok", res
    assert merged_portions(body_paragraphs(text)[0]) == [
        ("Text", "\U0001f680 see "),
        ("TextFieldStartEnd", "\u2610"),
        ("Text", "kind people"),
    ]

    # 13. Bookmark on the word: appending punctuation keeps it inside the bookmark.
    _seed("\U0001f680 see brave people")
    hit = find_first(doc, "brave")
    add_range_bookmark(doc, text, hit.getStart(), hit.getEnd(), "punct_bm")
    res = _apply({"target": "search", "old_content": "brave", "content": "brave, kind"})
    assert res.get("status") == "ok", res
    assert doc.getBookmarks().getByName("punct_bm").getAnchor().getString() == "brave, kind"

    # 14. Footnote hidden by the emoji shift at range start still refuses instead of being deleted;
    #     replacing a later word after the footnote succeeds.
    reset_body(doc, ctx, "\U0001f680 ")
    note = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(text.getEnd(), note, False)
    note.setString("Keep me")
    text.insertString(text.getEnd(), " brave people", False)
    p0 = body_paragraphs(text)[0]
    fn_cur = text.createTextCursorByRange(p0.getStart())
    fn_cur.goRight(2, False)
    fn_cur.goRight(7, True)
    try:
        replace_preserving_format(doc, fn_cur, "kind")
        raise AssertionError("Expected OBJECT_IN_REPLACE_RANGE for footnote at clipped start")
    except ToolExecutionError as exc:
        assert exc.code == "OBJECT_IN_REPLACE_RANGE", exc
    assert doc.getFootnotes().getCount() == 1
    assert _apply({"target": "search", "old_content": "brave", "content": "kind"}).get("status") == "ok"
    assert doc.getFootnotes().getCount() == 1
    assert body_texts(text) == ["\U0001f680 1 kind people"]


@native_test
@with_native_doc("writer")
def test_untracked_multi_para_replace_starting_with_empty_para_uno(ctx: Any, doc: Any) -> None:
    """Multi-paragraph untracked replace starting with an empty paragraph keeps new lines in order."""
    text = doc.getText()

    # 1. ["", "Keep1"] -> "First\nSecond\nKeep1" via text cursor.
    reset_body(doc, ctx, "", "Keep1")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    assert replace_preserving_format(doc, cur, "First\nSecond\nKeep1") is True
    got = body_texts(text)
    assert got == ["First", "Second", "Keep1"], got

    # 2. ["", "Keep1"] -> "First\nSecond\nThird\nKeep1".
    reset_body(doc, ctx, "", "Keep1")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    assert replace_preserving_format(doc, cur, "First\nSecond\nThird\nKeep1") is True
    got = body_texts(text)
    assert got == ["First", "Second", "Third", "Keep1"], got

    # 3. Range starting at an empty interior paragraph ["Lead", "", "Keep2"].
    reset_body(doc, ctx, "Lead", "", "Keep2")
    paras = body_paragraphs(text)
    cur = text.createTextCursorByRange(paras[1].getStart())
    cur.gotoRange(paras[2].getEnd(), True)
    assert replace_preserving_format(doc, cur, "First\nSecond\nKeep2") is True
    got = body_texts(text)
    assert got == ["Lead", "First", "Second", "Keep2"], got

    # 4. Mark-backed SwXTextRange (bookmark anchor, same range class as findFirst).
    reset_body(doc, ctx, "", "Keep1")
    add_range_bookmark(doc, text, text.getStart(), text.getEnd(), "empty_start_bm")
    bm_range = doc.getBookmarks().getByName("empty_start_bm").getAnchor()
    assert replace_preserving_format(doc, bm_range, "First\nSecond\nKeep1") is True
    got = body_texts(text)
    assert got == ["First", "Second", "Keep1"], got

    # 5. Two empty paragraphs in one replace (leading and interior).
    reset_body(doc, ctx, "", "Keep1", "", "Keep2")
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    assert replace_preserving_format(doc, cur, "A\nB\nKeep1\nC\nD\nE\nKeep2") is True
    got = body_texts(text)
    assert got == ["A", "B", "Keep1", "C", "D", "E", "Keep2"], got

    # 6. Range starting at the end of a non-empty paragraph (empty clipped first paragraph).
    reset_body(doc, ctx, "Lead", "Keep2")
    paras = body_paragraphs(text)
    cur = text.createTextCursorByRange(paras[0].getEnd())
    cur.gotoRange(paras[1].getEnd(), True)
    assert replace_preserving_format(doc, cur, "First\nSecond\nKeep2") is True
    got = body_texts(text)
    assert got == ["LeadFirst", "Second", "Keep2"], got


@native_test
@with_native_doc("writer")
def test_untracked_astral_clipped_deletes_covered_note_uno(ctx: Any, doc: Any) -> None:
    """After an astral character, deleted_notes deletes a covered footnote and renumbers later ones."""
    text = doc.getText()

    # 1. Single footnote covered by the replace is deleted and recorded in deleted_notes.
    reset_body(doc, ctx, "\U0001f600 Hello note")
    note = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(text.getEnd(), note, False)
    note.setString("Drop me")
    text.insertString(text.getEnd(), " world", False)
    rng = text.createTextCursorByRange(find_first(doc, "note").getStart())
    rng.gotoRange(note.getAnchor().getEnd(), True)
    assert rng.getString() == "note1", rng.getString()
    deleted: list[str] = []
    assert replace_preserving_format(doc, rng, "note", deleted_notes=deleted) is True
    assert doc.getFootnotes().getCount() == 0
    assert deleted == ["footnote 1"], deleted
    assert body_texts(text) == ["\U0001f600 Hello note world"]

    # 2. Deleting the first footnote renumbers a surviving second footnote inside the same range.
    reset_body(doc, ctx, "\U0001f600 Hello a")
    fn1 = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(text.getEnd(), fn1, False)
    fn1.setString("First")
    text.insertString(text.getEnd(), " b", False)
    fn2 = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(text.getEnd(), fn2, False)
    fn2.setString("Second")
    text.insertString(text.getEnd(), " world", False)
    rng = text.createTextCursorByRange(find_first(doc, "a").getStart())
    rng.gotoRange(fn2.getAnchor().getEnd(), True)
    assert rng.getString() == "a1 b2", rng.getString()
    deleted = []
    assert replace_preserving_format(doc, rng, "a b2", deleted_notes=deleted) is True
    assert doc.getFootnotes().getCount() == 1
    assert deleted == ["footnote 1"], deleted
    assert body_texts(text) == ["\U0001f600 Hello a b1 world"]


@native_test
@with_native_doc("writer", reuse=False)
def test_plain_replace_one_char_last_run_keeps_body_look_uno(ctx: Any, doc: Any) -> None:
    """Replacing a one-character body paragraph keeps that character's look when the paragraph mark is bold."""
    text = doc.getText()
    text.setString("Q")
    body = text.createTextCursor()
    body.gotoStart(False)
    body.gotoEnd(True)
    body.setPropertyValue("CharWeight", 100.0)
    mark = text.createTextCursor()
    mark.gotoEnd(False)
    mark.setPropertyValue("CharWeight", 150.0)

    def _text_runs() -> list[tuple[str, float]]:
        para = body_paragraphs(text)[0]
        runs: list[tuple[str, float]] = []
        portions = para.createEnumeration()
        while enum_has_more(portions):
            portion = portions.nextElement()
            if portion.getPropertyValue("TextPortionType") == "Text" and portion.getString():
                runs.append((portion.getString(), float(portion.getPropertyValue("CharWeight"))))
        return runs

    runs = _text_runs()
    assert runs == [("Q", 100.0)], runs
    doc.setPropertyValue("RecordChanges", False)
    res = TestingFactory.execute_tool(
        doc, ctx, "apply_content", {"target": "search", "old_content": "Q", "content": "Qx"}, doc_type="writer"
    )
    assert res.get("status") == "ok", res
    assert body_texts(text) == ["Qx"]
    runs = _text_runs()
    assert runs and all(weight != 150.0 for _text, weight in runs), runs
    end = text.createTextCursor()
    end.gotoEnd(False)
    assert float(end.getPropertyValue("CharWeight")) == 150.0, end.getPropertyValue("CharWeight")


@native_test
@with_native_doc("writer", reuse=False)
def test_empty_replace_of_footnote_anchor_keeps_end_bookmark_uno(ctx: Any, doc: Any) -> None:
    """Replacing a lone footnote anchor with empty text keeps a point bookmark at the paragraph end."""
    text = doc.getText()
    text.setString("Total")
    doc.setPropertyValue("RecordChanges", False)

    def end_of() -> Any:
        cur = text.createTextCursor()
        cur.gotoEnd(False)
        return cur

    def last_chars(n: int) -> Any:
        cur = text.createTextCursor()
        cur.gotoEnd(False)
        cur.goLeft(n, True)
        return cur

    fn = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(end_of(), fn, False)
    fn.setString("note text")
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("PB")
    text.insertTextContent(end_of(), bm, False)
    assert replace_preserving_format(doc, last_chars(1), "", deleted_notes=[]) is True
    assert doc.getFootnotes().getCount() == 0
    assert doc.getBookmarks().hasByName("PB")
