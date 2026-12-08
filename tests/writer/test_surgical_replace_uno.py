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
from plugin.writer.review_authors import DELETE_AUTHOR
from plugin.writer.surgical_replace import record_preserve_replace
from plugin.writer.write_report import FORMATTING_FLATTENED, FORMATTING_KEPT
from tests.writer.doc_builders import (
    accept_all_changes,
    add_range_bookmark,
    body_paragraphs,
    body_shape,
    clear_bookmarks,
    find_first,
    list_redline_texts,
    list_redlines,
    reject_all_changes,
    reset_body,
    review_mode,
    seed_styled_body,
    strike_substring,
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


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_multi_paragraph_replace_strikes_only_changed_words_uno(ctx: Any, doc: Any) -> None:
    """Paired recorded paragraphs strike only changed words and fall back on offset-0 pure insertions."""
    orig = [
        ("Heading 1", "Title one"),
        ("Standard", "The clause body says hello."),
        ("Heading 2", "Sub heading"),
    ]
    old = "\n".join(line for _style, line in orig)
    text = doc.getText()
    tool = ApplyDocumentContent()

    def _seed() -> None:
        seed_styled_body(doc, orig)
        if doc.getRedlines().getCount():
            accept_all_changes(doc, ctx)

    # (a) Word change in paragraph 2: strikes only "hello." -> "goodbye.", keeping styles on Accept/Reject.
    new_a = "Title one\nThe clause body says goodbye.\nSub heading"
    expected_accept_a = [
        ("Heading 1", "Title one"),
        ("Standard", "The clause body says goodbye."),
        ("Heading 2", "Sub heading"),
    ]
    for resolve, expected_shape in ((accept_all_changes, expected_accept_a), (reject_all_changes, orig)):
        _seed()
        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            try:
                res = tool.execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content=old,
                    content=new_a,
                )
            finally:
                doc.setPropertyValue("RecordChanges", False)
        assert res.get("status") == "ok", (resolve.__name__, res)
        assert set(list_redline_texts(doc)) == {("Delete", "hello."), ("Insert", "goodbye.")}, list_redline_texts(doc)
        resolve(doc, ctx)
        assert body_shape(text) == expected_shape, (resolve.__name__, body_shape(text))

    # Same edit in review_mode("record") with split colours: Delete uses DELETE_AUTHOR, Reject restores.
    _seed()
    with review_mode("record"):
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content=old,
            content=new_a,
        )
    assert res.get("status") == "ok", res
    assert set(list_redline_texts(doc)) == {("Delete", "hello."), ("Insert", "goodbye.")}, list_redline_texts(doc)
    deletes = [rl for rl in list_redlines(doc) if rl["type"] == "Delete"]
    assert deletes and all(rl["RedlineAuthor"] == DELETE_AUTHOR for rl in deletes), deletes
    reject_all_changes(doc, ctx)
    assert body_shape(text) == orig, body_shape(text)

    # (b) Trailing insert on paragraph 1 + offset-0 pure insertion on paragraph 2:
    # paragraph 1 records only ("Insert", " more"); paragraph 2 strikes whole so Reject All keeps the break.
    new_b = "Title one more\nNew The clause body says hello.\nSub heading"
    expected_accept_b = [
        ("Heading 1", "Title one more"),
        ("Standard", "New The clause body says hello."),
        ("Heading 2", "Sub heading"),
    ]
    for resolve, expected_shape in ((reject_all_changes, orig), (accept_all_changes, expected_accept_b)):
        _seed()
        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            try:
                res = tool.execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content=old,
                    content=new_b,
                )
            finally:
                doc.setPropertyValue("RecordChanges", False)
        assert res.get("status") == "ok", (resolve.__name__, res)
        redline_texts = list_redline_texts(doc)
        assert ("Insert", " more") in redline_texts, redline_texts
        assert ("Delete", "Title one") not in redline_texts, redline_texts
        assert ("Delete", "The clause body says hello.") in redline_texts, redline_texts
        assert ("Insert", "New The clause body says hello.") in redline_texts, redline_texts
        resolve(doc, ctx)
        assert body_shape(text) == expected_shape, (resolve.__name__, body_shape(text))

    # (c) Paired paragraph whose only difference from the requested line is a foreign pending
    # deletion is not re-struck: only the changed word in paragraph 1 and the counterparty delete exist.
    orig_c = [("Heading 1", "Section one title here"), ("Standard", "The clause old body stays.")]
    for resolve, expected_shape in (
        (accept_all_changes, [("Heading 1", "Section One title here"), ("Standard", "The clause body stays.")]),
        (reject_all_changes, orig_c),
    ):
        seed_styled_body(doc, orig_c)
        if doc.getRedlines().getCount():
            accept_all_changes(doc, ctx)
        strike_substring(doc, text, "old ", ctx=ctx, author="Counterparty")
        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            try:
                res = tool.execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content="Section one title here\nThe clause body stays.",
                    content="Section One title here\nThe clause body stays.",
                )
            finally:
                doc.setPropertyValue("RecordChanges", False)
        assert res.get("status") == "ok", (resolve.__name__, res)
        assert set(list_redline_texts(doc)) == {
            ("Delete", "one"),
            ("Insert", "One"),
            ("Delete", "old "),
        }, list_redline_texts(doc)
        resolve(doc, ctx)
        assert body_shape(text) == expected_shape, (resolve.__name__, body_shape(text))
