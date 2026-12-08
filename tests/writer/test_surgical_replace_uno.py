# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for recorded surgical replaces around inline objects."""

from __future__ import annotations

from typing import Any

from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER  # type: ignore[import-not-found]

from plugin.doc.text_helpers import iter_elements
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, with_native_doc
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.edit_review import EditReviewSession
from plugin.writer.surgical_replace import record_preserve_replace
from plugin.writer.write_report import FORMATTING_FLATTENED, FORMATTING_KEPT
from tests.writer.doc_builders import (
    accept_all_changes,
    add_range_bookmark,
    body_paragraphs,
    body_texts,
    bookmark_offset,
    clear_bookmarks,
    find_first,
    reject_all_changes,
    reset_body,
    review_mode,
)

# com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK
_PARAGRAPH_BREAK = 0
# com.sun.star.text.ReferenceFieldSource.BOOKMARK / ReferenceFieldPart.TEXT
_REF_SOURCE_BOOKMARK = 2
_REF_PART_TEXT = 2


@native_test
@with_native_doc("writer")
def test_recorded_edit_keeps_fields_after_accept_all_uno(ctx: Any, doc: Any) -> None:
    """A recorded plain search edit beside User and GetReference fields keeps both fields after Accept All."""
    reset_body(doc, ctx, "")
    clear_bookmarks(doc)

    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    text.insertString(cur, "Payment Terms", False)
    heading = body_paragraphs(text)[0]
    add_range_bookmark(doc, text, heading.getStart(), heading.getEnd(), "_Ref1")

    cur.gotoEnd(False)
    text.insertControlCharacter(cur, _PARAGRAPH_BREAK, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    text.insertString(cur, "Client ", False)

    master_name = "com.sun.star.text.fieldmaster.User.Dn11Client"
    masters = doc.getTextFieldMasters()
    if masters.hasByName(master_name):
        master = masters.getByName(master_name)
    else:
        master = doc.createInstance("com.sun.star.text.fieldmaster.User")
        master.setPropertyValue("Name", "Dn11Client")
    master.setPropertyValue("Content", "Acme Ltd")
    user_field = doc.createInstance("com.sun.star.text.textfield.User")
    user_field.attachTextFieldMaster(master)
    text.insertTextContent(cur, user_field, False)

    text.insertString(cur, " will pay the fee under ", False)

    ref_field = doc.createInstance("com.sun.star.text.textfield.GetReference")
    ref_field.setPropertyValue("ReferenceFieldSource", _REF_SOURCE_BOOKMARK)
    ref_field.setPropertyValue("SourceName", "_Ref1")
    ref_field.setPropertyValue("ReferenceFieldPart", _REF_PART_TEXT)
    text.insertTextContent(cur, ref_field, False)

    text.insertString(cur, " today.", False)
    doc.getTextFields().refresh()

    old_text = body_paragraphs(text)[1].getString()
    assert old_text == "Client Acme Ltd will pay the fee under Payment Terms today.", old_text
    new_text = old_text.replace("pay", "owe")

    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content=old_text,
                content=new_text,
            )
        finally:
            doc.setPropertyValue("RecordChanges", False)
    assert res.get("status") == "ok", res

    accept_all_changes(doc, ctx)
    para = body_paragraphs(text)[1]
    assert para.getString() == new_text, para.getString()
    assert "\xa0" not in para.getString(), repr(para.getString())
    portions = [(str(p.TextPortionType), str(p.getString())) for p in iter_elements(para.createEnumeration())]
    assert ("TextField", "Acme Ltd") in portions, portions
    assert ("TextField", "Payment Terms") in portions, portions


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_edit_keeps_frames_in_place_after_accept_all_uno(ctx: Any, doc: Any) -> None:
    """A recorded surgical edit beside at-character and as-character frames keeps both anchors in place after Accept All."""
    seed = "alpha bravo charlie delta echo golf hotel india Z kilo mike november oscar papa."
    reset_body(doc, ctx, seed)
    text = doc.getText()

    hotel = find_first(doc, "hotel")
    assert hotel is not None
    at_char_frame = doc.createInstance("com.sun.star.text.TextFrame")
    at_char_frame.setName("AtCharFrame")
    at_char_frame.setPropertyValue("AnchorType", AT_CHARACTER)
    at_char_frame.setPropertyValue("Width", 2000)
    at_char_frame.setPropertyValue("Height", 800)
    text.insertTextContent(hotel.getStart(), at_char_frame, False)

    z_range = find_first(doc, "Z")
    assert z_range is not None
    as_char_frame = doc.createInstance("com.sun.star.text.TextFrame")
    as_char_frame.setName("AsCharFrame")
    as_char_frame.setPropertyValue("AnchorType", AS_CHARACTER)
    as_char_frame.setPropertyValue("Width", 2000)
    as_char_frame.setPropertyValue("Height", 800)
    text.insertTextContent(z_range, as_char_frame, True)

    para_cursor = text.createTextCursor()
    para_cursor.gotoStartOfParagraph(False)
    para_cursor.gotoEndOfParagraph(True)
    old_text = para_cursor.getString()
    new_text = old_text.replace("hotel", "motel").replace("kilo", "lima")

    doc.setPropertyValue("RecordChanges", True)
    try:
        with EditReviewSession(doc, ctx, enabled=False) as session:
            outcome = record_preserve_replace(session, doc, para_cursor, new_text, False)
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert outcome == FORMATTING_KEPT, outcome

    accept_all_changes(doc, ctx)
    para = body_paragraphs(text)[0]
    assert para.getString() == new_text, para.getString()

    def _prefix_before(frame_name: str) -> str:
        frame = doc.getTextFrames().getByName(frame_name)
        cur = text.createTextCursorByRange(para.getStart())
        cur.gotoRange(frame.getAnchor().getStart(), True)
        return str(cur.getString())

    assert _prefix_before("AtCharFrame") == "alpha bravo charlie delta echo golf "
    assert _prefix_before("AsCharFrame") == "alpha bravo charlie delta echo golf motel india "


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_edit_crossing_at_char_frame_falls_back_to_whole_block_uno(ctx: Any, doc: Any) -> None:
    """A recorded sub-edit spanning an at-character frame anchor falls back to whole-block replace."""
    seed = "alpha bravo charlie delta echo golf hotel india kilo mike november oscar papa."
    reset_body(doc, ctx, seed)
    text = doc.getText()

    alpha = find_first(doc, "alpha")
    assert alpha is not None
    alpha.setPropertyValue("CharWeight", 150.0)

    hotel = find_first(doc, "hotel")
    assert hotel is not None
    anchor_cur = text.createTextCursorByRange(hotel.getStart())
    anchor_cur.goRight(2, False)
    frame = doc.createInstance("com.sun.star.text.TextFrame")
    frame.setName("SpanFrame")
    frame.setPropertyValue("AnchorType", AT_CHARACTER)
    frame.setPropertyValue("Width", 2000)
    frame.setPropertyValue("Height", 800)
    text.insertTextContent(anchor_cur, frame, False)

    para_cursor = text.createTextCursor()
    para_cursor.gotoStartOfParagraph(False)
    para_cursor.gotoEndOfParagraph(True)
    old_text = para_cursor.getString()
    assert old_text == seed, old_text
    new_text = old_text.replace("hotel", "motel")

    doc.setPropertyValue("RecordChanges", True)
    try:
        with EditReviewSession(doc, ctx, enabled=False) as session:
            outcome = record_preserve_replace(session, doc, para_cursor, new_text, False)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert outcome == FORMATTING_FLATTENED, outcome
    accept_all_changes(doc, ctx)
    para = body_paragraphs(text)[0]
    assert para.getString() == new_text, para.getString()
    assert doc.getTextFrames().hasByName("SpanFrame")


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_delete_beside_struck_text_keeps_at_char_frame_uno(ctx: Any, doc: Any) -> None:
    """Two recorded deletes or a delete then replace meeting at an at-character frame keep the frame on Accept All."""
    seed = "alpha golf hotel india kilo mike november oscar papa."
    cases = [
        (
            "delete-left-then-right",
            "alpha hotel india kilo mike november oscar papa.",
            "alpha india kilo mike november oscar papa.",
        ),
        (
            "delete-left-then-replace-right",
            "alpha hotel india kilo mike november oscar papa.",
            "alpha motel india kilo mike november oscar papa.",
        ),
        (
            "delete-right-then-left",
            "alpha golf india kilo mike november oscar papa.",
            "alpha india kilo mike november oscar papa.",
        ),
    ]
    text = doc.getText()
    for label, first_text, second_text in cases:
        frames = doc.getTextFrames()
        if frames.hasByName("GapFrame"):
            frames.getByName("GapFrame").dispose()
        reset_body(doc, ctx, seed)

        hotel = find_first(doc, "hotel")
        assert hotel is not None, label
        frame = doc.createInstance("com.sun.star.text.TextFrame")
        frame.setName("GapFrame")
        frame.setPropertyValue("AnchorType", AT_CHARACTER)
        frame.setPropertyValue("Width", 2000)
        frame.setPropertyValue("Height", 800)
        text.insertTextContent(hotel.getStart(), frame, False)

        doc.setPropertyValue("RecordChanges", True)
        try:
            for target_text in (first_text, second_text):
                para_cursor = text.createTextCursor()
                para_cursor.gotoStartOfParagraph(False)
                para_cursor.gotoEndOfParagraph(True)
                with EditReviewSession(doc, ctx, enabled=False) as session:
                    record_preserve_replace(session, doc, para_cursor, target_text, False)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        accept_all_changes(doc, ctx)
        para = body_paragraphs(text)[0]
        assert para.getString() == second_text, (label, para.getString())
        assert doc.getTextFrames().hasByName("GapFrame"), label


def _struck_texts(para: Any) -> list[str]:
    """Return the text collected inside each Delete redline span of *para*."""
    out: list[str] = []
    parts: list[str] | None = None
    for portion in iter_elements(para.createEnumeration()):
        ptype = str(portion.TextPortionType)
        if ptype == "Redline" and str(portion.RedlineType) == "Delete":
            if bool(portion.IsStart):
                parts = []
            elif parts is not None:
                out.append("".join(parts))
                parts = None
        elif parts is not None:
            parts.append(str(portion.getString()))
    return out


def _para_cursor_at(text: Any, para: Any, offset: int) -> Any:
    cur = text.createTextCursorByRange(para.getStart())
    if offset:
        cur.goRight(offset, False)
    return cur


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_edit_beside_bookmarks_strikes_only_changed_words_uno(ctx: Any, doc: Any) -> None:
    """A recorded plain replace beside range and point bookmarks strikes only changed words and preserves all marks."""
    p0_old = "The Seller shall deliver the Goods to the Buyer at the Site."
    p0_new = p0_old.replace("Goods", "Products")
    text = doc.getText()

    for mode_label, mode_name, user_record in (
        ("user_recording", "off", True),
        ("record_wait", "record", False),
    ):
        for resolve_label, resolve_fn, exp, exp_ref2 in (
            ("accept", accept_all_changes, p0_new, "the Products to"),
            ("reject", reject_all_changes, p0_old, "the Goods to"),
        ):
            case = (mode_label, resolve_label)
            reset_body(doc, ctx, p0_old, "See: ")
            clear_bookmarks(doc)

            paras = body_paragraphs(text)
            p0, p1 = paras[0], paras[1]
            add_range_bookmark(doc, text, p0.getStart(), p0.getEnd(), "_Ref1")
            add_range_bookmark(
                doc,
                text,
                _para_cursor_at(text, p0, 25),
                _para_cursor_at(text, p0, 37),
                "_Ref2",
            )
            pt = _para_cursor_at(text, p0, 24)
            add_range_bookmark(doc, text, pt, pt, "_Hlk1")

            ref_field = doc.createInstance("com.sun.star.text.textfield.GetReference")
            ref_field.setPropertyValue("ReferenceFieldSource", _REF_SOURCE_BOOKMARK)
            ref_field.setPropertyValue("SourceName", "_Ref1")
            ref_field.setPropertyValue("ReferenceFieldPart", _REF_PART_TEXT)
            text.insertTextContent(p1.getEnd(), ref_field, False)
            doc.getTextFields().refresh()

            with review_mode(mode_name):
                if user_record:
                    doc.setPropertyValue("RecordChanges", True)
                try:
                    res = ApplyDocumentContent().execute(
                        native_writer_tool_context(doc, ctx),
                        target="search",
                        old_content=p0_old,
                        content=p0_new,
                    )
                finally:
                    if user_record:
                        doc.setPropertyValue("RecordChanges", False)
            assert res.get("status") == "ok", (case, res)

            assert _struck_texts(body_paragraphs(text)[0]) == ["Goods"], case

            resolve_fn(doc, ctx)
            doc.getTextFields().refresh()

            assert body_texts(text) == [exp, "See: " + exp], (case, body_texts(text))
            bms = doc.getBookmarks()
            assert str(bms.getByName("_Ref1").getAnchor().getString()) == exp, case
            assert str(bms.getByName("_Ref2").getAnchor().getString()) == exp_ref2, case
            assert bookmark_offset(doc, "_Hlk1") == 24, case


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_edit_touching_bookmark_takes_whole_block_uno(ctx: Any, doc: Any) -> None:
    """A recorded sub-edit starting, ending, or lying at any bookmark (including _GoBack) takes the whole-block path."""
    p0_old = "The Seller shall deliver the Goods to the Buyer at the Site."
    p0_new = p0_old.replace("Goods", "Products")
    text = doc.getText()

    cases = [
        ("control", "_Hlk1", 24, 24, FORMATTING_KEPT, ["Goods"]),
        ("range_over_word", "_Ref1", 29, 34, FORMATTING_FLATTENED, [p0_old]),
        ("point_at_start", "_Hlk1", 29, 29, FORMATTING_FLATTENED, [p0_old]),
        ("goback_at_end", "_GoBack", 34, 34, FORMATTING_FLATTENED, [p0_old]),
    ]
    for label, bm_name, start_off, end_off, exp_outcome, exp_struck in cases:
        reset_body(doc, ctx, p0_old)
        clear_bookmarks(doc)

        p0 = body_paragraphs(text)[0]
        start_cur = _para_cursor_at(text, p0, start_off)
        end_cur = start_cur if start_off == end_off else _para_cursor_at(text, p0, end_off)
        add_range_bookmark(doc, text, start_cur, end_cur, bm_name)

        para_cursor = text.createTextCursor()
        para_cursor.gotoStartOfParagraph(False)
        para_cursor.gotoEndOfParagraph(True)

        doc.setPropertyValue("RecordChanges", True)
        try:
            with EditReviewSession(doc, ctx, enabled=False) as session:
                outcome = record_preserve_replace(session, doc, para_cursor, p0_new, False)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        assert outcome == exp_outcome, (label, outcome)
        assert _struck_texts(body_paragraphs(text)[0]) == exp_struck, label
        if label == "point_at_start":
            reject_all_changes(doc, ctx)
            assert bookmark_offset(doc, "_Hlk1") == 29, label
