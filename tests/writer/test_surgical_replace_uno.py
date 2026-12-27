# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for recorded surgical replaces around inline objects."""

from __future__ import annotations

from typing import Any

import uno
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_CHARACTER  # type: ignore[import-not-found]

from plugin.doc.text_helpers import iter_elements, normalize_linebreaks
from plugin.framework.errors import ToolExecutionError
from plugin.framework.uno_context import execute_dispatch
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import native_writer_tool_context, with_native_doc
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.writer.edit_review import EditReviewSession
from plugin.writer.review_authors import AGENT_AUTHORS, DELETE_AUTHOR
from plugin.writer.surgical_replace import record_preserve_replace
from plugin.writer.write_report import FORMATTING_FLATTENED, FORMATTING_KEPT
from tests.writer.doc_builders import (
    accept_all_changes,
    add_comment,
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
    portion_types,
    recording_as,
    reject_all_changes,
    reloaded_as,
    reloaded_as_docx,
    reset_body,
    review_mode,
    seed_styled_body,
    strike_substring,
    tagged_runs,
)

# com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK
_PARAGRAPH_BREAK = 0
# com.sun.star.text.ReferenceFieldSource.BOOKMARK / ReferenceFieldPart.TEXT
_REF_SOURCE_BOOKMARK = 2
_REF_PART_TEXT = 2


def _seed_bookmarked_heading(doc: Any, ctx: Any, heading_text: str, bookmark_name: str = "_Ref1") -> Any:
    """Reset *doc* to a bookmarked ``Heading 1`` followed by an empty ``Standard`` paragraph; return its cursor."""
    reset_body(doc, ctx, "")
    clear_bookmarks(doc)
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.setPropertyValue("ParaStyleName", "Heading 1")
    text.insertString(cur, heading_text, False)
    heading = body_paragraphs(text)[0]
    add_range_bookmark(doc, text, heading.getStart(), heading.getEnd(), bookmark_name)
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, _PARAGRAPH_BREAK, False)
    cur.setPropertyValue("ParaStyleName", "Standard")
    return cur


def _insert_ref_field(doc: Any, text: Any, cur: Any, source_name: str = "_Ref1") -> None:
    """Insert a ``GetReference`` field referencing bookmark *source_name* at *cur*."""
    ref_field = doc.createInstance("com.sun.star.text.textfield.GetReference")
    ref_field.setPropertyValue("ReferenceFieldSource", _REF_SOURCE_BOOKMARK)
    ref_field.setPropertyValue("SourceName", source_name)
    ref_field.setPropertyValue("ReferenceFieldPart", _REF_PART_TEXT)
    text.insertTextContent(cur, ref_field, False)


def _frame_prefix_before(doc: Any, para: Any, frame_name: str) -> str:
    """Return paragraph text preceding *frame_name*'s anchor start."""
    text = doc.getText()
    frame = doc.getTextFrames().getByName(frame_name)
    cur = text.createTextCursorByRange(para.getStart())
    cur.gotoRange(frame.getAnchor().getStart(), True)
    return str(cur.getString())


def _seed_mid_word_at_char_frame(doc: Any, ctx: Any, seed: str) -> None:
    """Seed *seed* with bold ``alpha`` and an at-character ``SpanFrame`` anchored inside ``ho|tel``."""
    frames = doc.getTextFrames()
    if frames.hasByName("SpanFrame"):
        frames.getByName("SpanFrame").dispose()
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


@native_test
@with_native_doc("writer")
def test_recorded_edit_keeps_fields_after_accept_all_uno(ctx: Any, doc: Any) -> None:
    """A recorded plain search edit beside User and GetReference fields keeps both fields after Accept All."""
    text = doc.getText()
    cur = _seed_bookmarked_heading(doc, ctx, "Payment Terms")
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
    _insert_ref_field(doc, text, cur)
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
    portions = portion_types(para)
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

    assert _frame_prefix_before(doc, para, "AtCharFrame") == "alpha bravo charlie delta echo golf "
    assert _frame_prefix_before(doc, para, "AsCharFrame") == "alpha bravo charlie delta echo golf motel india "


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_edit_crossing_at_char_frame_falls_back_to_whole_block_uno(ctx: Any, doc: Any) -> None:
    """A recorded sub-edit changing text on both sides of an at-character frame anchor falls back to whole-block replace."""
    seed = "alpha bravo charlie delta echo golf hotel india kilo mike november oscar papa."
    _seed_mid_word_at_char_frame(doc, ctx, seed)
    text = doc.getText()

    para_cursor = text.createTextCursor()
    para_cursor.gotoStartOfParagraph(False)
    para_cursor.gotoEndOfParagraph(True)
    old_text = para_cursor.getString()
    assert old_text == seed, old_text
    new_text = old_text.replace("hotel", "cabin")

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
def test_recorded_one_side_edit_beside_mid_word_at_char_frame_stays_surgical_uno(ctx: Any, doc: Any) -> None:
    """A recorded edit changing only one side of a mid-word at-character frame trims to that segment and keeps the frame."""
    seed = "alpha bravo charlie delta echo golf hotel india kilo mike november oscar papa."
    new_text = seed.replace("hotel", "motel")
    text = doc.getText()

    # replace_preserving_format inserts "mo" at the end of "ho" (the AT_CHARACTER anchor offset),
    # and SwTextNode::Update (sw/source/core/txtnode/ndtxt.cxx:1560-1579) keeps the frame anchor
    # before text inserted at that offset, so Accept All leaves SpanFrame at "|motel" while
    # Reject All restores it at "ho|tel".
    for label, resolve_fn, expected_text, expected_prefix in (
        ("accept", accept_all_changes, new_text, "alpha bravo charlie delta echo golf "),
        ("reject", reject_all_changes, seed, "alpha bravo charlie delta echo golf ho"),
    ):
        _seed_mid_word_at_char_frame(doc, ctx, seed)
        para_cursor = text.createTextCursor()
        para_cursor.gotoStartOfParagraph(False)
        para_cursor.gotoEndOfParagraph(True)
        assert para_cursor.getString() == seed, (label, para_cursor.getString())

        doc.setPropertyValue("RecordChanges", True)
        try:
            with EditReviewSession(doc, ctx, enabled=False) as session:
                outcome = record_preserve_replace(session, doc, para_cursor, new_text, False)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        assert outcome == FORMATTING_KEPT, (label, outcome)
        resolve_fn(doc, ctx)
        para = body_paragraphs(text)[0]
        assert para.getString() == expected_text, (label, para.getString())
        assert doc.getTextFrames().hasByName("SpanFrame"), label
        assert _frame_prefix_before(doc, para, "SpanFrame") == expected_prefix, label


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


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_punctuation_edit_beside_cross_reference_keeps_field_uno(ctx: Any, doc: Any) -> None:
    """A recorded punctuation edit glued to a cross-reference (plain or foreign-inserted) stays surgical and keeps the field."""
    text = doc.getText()
    old_text = "See Section 3.2, which applies."
    new_text = "See Section 3.2; which applies."

    def _seed_ref_paragraph(foreign: bool) -> None:
        cur = _seed_bookmarked_heading(doc, ctx, "3.2")
        text.insertString(cur, "See Section ", False)
        if foreign:
            with recording_as(doc, ctx, "Counterparty"):
                _insert_ref_field(doc, text, cur)
        else:
            _insert_ref_field(doc, text, cur)
        text.insertString(cur, ", which applies.", False)
        doc.getTextFields().refresh()

    for foreign in (False, True):
        cases = (
            ("accept", accept_all_changes, new_text, True),
            (
                "reject",
                reject_all_changes,
                "See Section , which applies." if foreign else old_text,
                not foreign,
            ),
        )
        for label, resolve_fn, expected_text, expect_field in cases:
            _seed_ref_paragraph(foreign)
            para = body_paragraphs(text)[1]
            para_cursor = text.createTextCursorByRange(para.getStart())
            para_cursor.gotoRange(para.getEnd(), True)
            assert para_cursor.getString() == old_text, (foreign, label, para_cursor.getString())

            doc.setPropertyValue("RecordChanges", True)
            try:
                with EditReviewSession(doc, ctx, enabled=False) as session:
                    outcome = record_preserve_replace(session, doc, para_cursor, new_text, False)
            finally:
                doc.setPropertyValue("RecordChanges", False)
            assert outcome == FORMATTING_KEPT, (foreign, label, outcome)

            resolve_fn(doc, ctx)
            resolved = body_paragraphs(text)[1]
            assert resolved.getString() == expected_text, (foreign, label, resolved.getString())
            portions = portion_types(resolved)
            if expect_field:
                assert ("TextField", "3.2") in portions, (foreign, label, portions)
            else:
                assert not any(pt == "TextField" for pt, _text in portions), (foreign, label, portions)


def _resolve_author_changes(doc: Any, ctx: Any, authors: frozenset[str], command: str) -> None:
    """Resolve every pending redline authored by *authors*, selecting each by its model range."""
    controller = doc.getCurrentController()
    for _idx in range(6):
        redlines = doc.getRedlines()
        held = [redlines.getByIndex(i) for i in range(redlines.getCount())]
        target = next((rl for rl in held if str(rl.getPropertyValue("RedlineAuthor")) in authors), None)
        if target is None:
            return
        start = target.getPropertyValue("RedlineStart")
        end = target.getPropertyValue("RedlineEnd")
        cur = start.getText().createTextCursorByRange(start)
        cur.gotoRange(end, True)
        controller.select(cur)
        execute_dispatch(ctx, controller, command)
    raise AssertionError(f"Redlines for {authors!r} remained after {command}: {list_redlines(doc)!r}")


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_word_edit_inside_counterparty_insertion_stays_word_level_uno(ctx: Any, doc: Any) -> None:
    """A recorded word edit inside a counterparty's pending insertion stays word-level across resolve and DOCX round trip."""
    base_text = "Alpha delta epsilon zeta eta theta."
    old_text = "Alpha beta gamma delta epsilon zeta eta theta."
    new_text = "Alpha beta GAMMA delta epsilon zeta eta theta."
    expected_redlines = sorted([
        ("Insert", "beta "),
        ("Delete", "gamma"),
        ("Insert", "GAMMA"),
        ("Insert", " "),
    ])
    tool = ApplyDocumentContent()
    text = doc.getText()

    def _seed_and_edit() -> None:
        reset_body(doc, ctx, base_text)
        cur = _para_cursor_at(text, body_paragraphs(text)[0], 6)
        with recording_as(doc, ctx, "Counterparty"):
            text.insertString(cur, "beta gamma ", False)
        assert body_texts(text) == [old_text], body_texts(text)
        with review_mode("record"):
            res = tool.execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content=old_text,
                content=new_text,
            )
        assert res.get("status") == "ok", res
        assert sorted(list_redline_texts(doc)) == expected_redlines, list_redline_texts(doc)

    _seed_and_edit()
    accept_all_changes(doc, ctx)
    assert body_texts(text) == [new_text], body_texts(text)
    assert list_redline_texts(doc) == [], list_redline_texts(doc)

    _seed_and_edit()
    reject_all_changes(doc, ctx)
    assert body_texts(text) == [base_text], body_texts(text)
    assert list_redline_texts(doc) == [], list_redline_texts(doc)

    _seed_and_edit()
    _resolve_author_changes(doc, ctx, AGENT_AUTHORS, ".uno:RejectTrackedChange")
    assert body_texts(text) == [old_text], body_texts(text)
    assert list_redline_texts(doc) == [("Insert", "beta gamma ")], list_redline_texts(doc)

    _seed_and_edit()
    with reloaded_as_docx(ctx, doc) as rdoc:
        assert sorted(list_redline_texts(rdoc)) == expected_redlines, list_redline_texts(rdoc)
        _resolve_author_changes(rdoc, ctx, AGENT_AUTHORS, ".uno:RejectTrackedChange")
        assert body_texts(rdoc.getText()) == [old_text], body_texts(rdoc.getText())
        assert list_redline_texts(rdoc) == [("Insert", "beta gamma ")], list_redline_texts(rdoc)


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_word_edit_across_counterparty_insertion_edge_stays_word_level_uno(ctx: Any, doc: Any) -> None:
    """Recorded word edits crossing or covering a counterparty's pending insertion stay word-level."""
    base_text = "Alpha delta epsilon zeta eta theta."
    old_text = "Alpha beta gamma delta epsilon zeta eta theta."
    cases = [
        (
            "end_edge",
            "Alpha beta GAMMA DELTA epsilon zeta eta theta.",
            sorted([("Delete", "delta"), ("Delete", "gamma "), ("Insert", "GAMMA DELTA"), ("Insert", "beta ")]),
            [("Insert", "beta ")],
        ),
        (
            "start_edge",
            "ALPHA BETA gamma delta epsilon zeta eta theta.",
            sorted([("Delete", "Alpha "), ("Delete", "beta"), ("Insert", " gamma "), ("Insert", "ALPHA BETA")]),
            [("Insert", " gamma ")],
        ),
        (
            "covering",
            "Alpha omega epsilon zeta eta theta.",
            sorted([("Delete", "beta gamma "), ("Delete", "delta"), ("Insert", "omega")]),
            [],
        ),
    ]
    tool = ApplyDocumentContent()
    text = doc.getText()

    for label, new_text, expected_redlines, accepted_remainder in cases:
        def _seed_and_edit(nt: str = new_text, exp: list[tuple[str, str]] = expected_redlines, lbl: str = label) -> None:
            reset_body(doc, ctx, base_text)
            cur = _para_cursor_at(text, body_paragraphs(text)[0], 6)
            with recording_as(doc, ctx, "Counterparty"):
                text.insertString(cur, "beta gamma ", False)
            assert body_texts(text) == [old_text], (lbl, body_texts(text))
            with review_mode("record"):
                res = tool.execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content=old_text,
                    content=nt,
                )
            assert res.get("status") == "ok", (lbl, res)
            assert sorted(list_redline_texts(doc)) == exp, (lbl, list_redline_texts(doc))

        _seed_and_edit()
        accept_all_changes(doc, ctx)
        assert body_texts(text) == [new_text], (label, body_texts(text))
        assert list_redline_texts(doc) == [], (label, list_redline_texts(doc))

        _seed_and_edit()
        reject_all_changes(doc, ctx)
        assert body_texts(text) == [base_text], (label, body_texts(text))
        assert list_redline_texts(doc) == [], (label, list_redline_texts(doc))

        _seed_and_edit()
        _resolve_author_changes(doc, ctx, AGENT_AUTHORS, ".uno:RejectTrackedChange")
        assert body_texts(text) == [old_text], (label, body_texts(text))
        assert list_redline_texts(doc) == [("Insert", "beta gamma ")], (label, list_redline_texts(doc))

        _seed_and_edit()
        _resolve_author_changes(doc, ctx, AGENT_AUTHORS, ".uno:AcceptTrackedChange")
        assert body_texts(text) == [new_text], (label, body_texts(text))
        assert list_redline_texts(doc) == accepted_remainder, (label, list_redline_texts(doc))

        _seed_and_edit()
        with reloaded_as_docx(ctx, doc) as rdoc:
            assert sorted(list_redline_texts(rdoc)) == expected_redlines, (label, list_redline_texts(rdoc))
            _resolve_author_changes(rdoc, ctx, AGENT_AUTHORS, ".uno:RejectTrackedChange")
            assert body_texts(rdoc.getText()) == [old_text], (label, body_texts(rdoc.getText()))
            assert list_redline_texts(rdoc) == [("Insert", "beta gamma ")], (label, list_redline_texts(rdoc))

    # Recording author's own insertion (review off, Track Changes on): LibreOffice removes overlapped
    # inserted text outright and records only the base deletion and new insertion.
    own_new_text = "Alpha beta GAMMA DELTA epsilon zeta eta theta."

    def _seed_and_edit_own() -> None:
        reset_body(doc, ctx, base_text)
        doc.setPropertyValue("RecordChanges", True)
        cur = _para_cursor_at(text, body_paragraphs(text)[0], 6)
        text.insertString(cur, "beta gamma ", False)
        assert body_texts(text) == [old_text], body_texts(text)
        with review_mode("off"):
            res = tool.execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content=old_text,
                content=own_new_text,
            )
        assert res.get("status") == "ok", res
        assert sorted(list_redline_texts(doc)) == sorted([
            ("Delete", "delta"),
            ("Insert", "beta GAMMA DELTA"),
        ]), list_redline_texts(doc)

    _seed_and_edit_own()
    accept_all_changes(doc, ctx)
    assert body_texts(text) == [own_new_text], body_texts(text)
    assert list_redline_texts(doc) == [], list_redline_texts(doc)

    _seed_and_edit_own()
    reject_all_changes(doc, ctx)
    assert body_texts(text) == [base_text], body_texts(text)
    assert list_redline_texts(doc) == [], list_redline_texts(doc)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_two_paragraph_replace_across_counterparty_insertion_edge_uno(ctx: Any, doc: Any) -> None:
    """A recorded two-paragraph plain replace crossing a counterparty insertion edge preserves text and paragraph count."""
    base_paras = ["Alpha delta epsilon.", "Second paragraph keeps old word."]
    old_paras = ["Alpha beta gamma delta epsilon.", "Second paragraph keeps old word."]
    old_text = "\n".join(old_paras)
    cases = [
        (
            "end_edge",
            ["Alpha beta GAMMA DELTA epsilon.", "Second paragraph keeps new word."],
            sorted([
                ("Insert", "beta "),
                ("Delete", "gamma "),
                ("Delete", "delta"),
                ("Insert", "GAMMA DELTA"),
                ("Delete", "old"),
                ("Insert", "new"),
            ]),
        ),
        (
            "start_edge",
            ["ALPHA BETA gamma delta epsilon.", "Second paragraph keeps new word."],
            sorted([
                ("Delete", "Alpha "),
                ("Delete", "beta"),
                ("Insert", "ALPHA BETA"),
                ("Insert", " gamma "),
                ("Delete", "old"),
                ("Insert", "new"),
            ]),
        ),
    ]
    tool = ApplyDocumentContent()
    text = doc.getText()

    for label, new_paras, expected_redlines in cases:
        new_text = "\n".join(new_paras)

        def _seed_and_edit(nt: str = new_text, exp: list[tuple[str, str]] = expected_redlines, lbl: str = label) -> None:
            seed_styled_body(doc, [("Standard", p) for p in base_paras])
            if doc.getRedlines().getCount():
                accept_all_changes(doc, ctx)
            cur = _para_cursor_at(text, body_paragraphs(text)[0], 6)
            with recording_as(doc, ctx, "Counterparty"):
                text.insertString(cur, "beta gamma ", False)
            assert body_texts(text) == old_paras, (lbl, body_texts(text))
            with review_mode("record"):
                res = tool.execute(
                    native_writer_tool_context(doc, ctx),
                    target="search",
                    old_content=old_text,
                    content=nt,
                )
            assert res.get("status") == "ok", (lbl, res)
            assert sorted(list_redline_texts(doc)) == exp, (lbl, list_redline_texts(doc))

        _seed_and_edit()
        accept_all_changes(doc, ctx)
        accepted = body_texts(text)
        assert len(accepted) == 2 and accepted == new_paras, (label, accepted)
        assert list_redline_texts(doc) == [], (label, list_redline_texts(doc))

        _seed_and_edit()
        reject_all_changes(doc, ctx)
        rejected = body_texts(text)
        assert len(rejected) == 2 and rejected == base_paras, (label, rejected)
        assert list_redline_texts(doc) == [], (label, list_redline_texts(doc))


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


def _seed_bookmarked_clause(doc: Any, ctx: Any, p0_old: str) -> None:
    """Reset *doc* to a clause with ``_Ref1``, ``_Ref2``, point ``_Hlk1``, and a ``REF`` field in paragraph 2."""
    text = doc.getText()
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

    _insert_ref_field(doc, text, p1.getEnd())
    doc.getTextFields().refresh()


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
            _seed_bookmarked_clause(doc, ctx, p0_old)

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
def test_recorded_edit_beside_ref_bookmarks_survives_docx_reload_uno(ctx: Any, doc: Any) -> None:
    """A recorded surgical replace beside Word ``_Ref`` bookmarks round-trips through DOCX with word-level redlines."""
    p0_old = "The Seller shall deliver the Goods to the Buyer at the Site."
    p0_new = p0_old.replace("Goods", "Products")
    _seed_bookmarked_clause(doc, ctx, p0_old)

    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", True)
        try:
            res = ApplyDocumentContent().execute(
                native_writer_tool_context(doc, ctx),
                target="search",
                old_content=p0_old,
                content=p0_new,
            )
        finally:
            doc.setPropertyValue("RecordChanges", False)
    assert res.get("status") == "ok", res

    for resolve_label, resolve_fn, exp, exp_ref2 in (
        ("accept", accept_all_changes, p0_new, "the Products to"),
        ("reject", reject_all_changes, p0_old, "the Goods to"),
    ):
        with reloaded_as_docx(ctx, doc) as rdoc:
            rtext = rdoc.getText()
            assert _struck_texts(body_paragraphs(rtext)[0]) == ["Goods"], resolve_label
            assert sorted(list_redline_texts(rdoc)) == [("Delete", "Goods"), ("Insert", "Products")], resolve_label

            resolve_fn(rdoc, ctx)
            rdoc.getTextFields().refresh()

            assert body_texts(rtext) == [exp, "See: " + exp], (resolve_label, body_texts(rtext))
            bms = rdoc.getBookmarks()
            assert str(bms.getByName("_Ref1").getAnchor().getString()) == exp, resolve_label
            assert str(bms.getByName("_Ref2").getAnchor().getString()) == exp_ref2, resolve_label
            assert bookmark_offset(rdoc, "_Hlk1") == 24, resolve_label


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_edit_touching_bookmark_takes_whole_block_uno(ctx: Any, doc: Any) -> None:
    """A recorded sub-edit touching a point bookmark, _GoBack, or covering a range mark takes the whole-block path."""
    p0_old = "The Seller shall deliver the Goods to the Buyer at the Site."
    p0_replace = p0_old.replace("Goods", "Products")
    p0_delete_covering = p0_old.replace("Goods ", "", 1)
    text = doc.getText()

    cases = [
        ("control", "_Hlk1", 24, 24, p0_replace, FORMATTING_KEPT, ["Goods"]),
        ("point_at_start", "_Hlk1", 29, 29, p0_replace, FORMATTING_FLATTENED, [p0_old]),
        ("goback_at_end", "_GoBack", 34, 34, p0_replace, FORMATTING_FLATTENED, [p0_old]),
        ("delete_covering_range", "_Ref2", 29, 35, p0_delete_covering, FORMATTING_FLATTENED, [p0_old]),
    ]
    for label, bm_name, start_off, end_off, new_text, exp_outcome, exp_struck in cases:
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
                outcome = record_preserve_replace(session, doc, para_cursor, new_text, False)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        assert outcome == exp_outcome, (label, outcome)
        assert _struck_texts(body_paragraphs(text)[0]) == exp_struck, label
        if label == "point_at_start":
            reject_all_changes(doc, ctx)
            assert bookmark_offset(doc, "_Hlk1") == 29, label


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_edit_at_range_bookmark_edge_stays_word_level_uno(ctx: Any, doc: Any) -> None:
    """Recorded word replacements, edge deletions, appends, and prepends at a range or cross-ref heading bookmark edge stay word-level."""
    p0_old = "The Seller shall deliver the Goods to the Buyer at the Site."
    h0_old = "Article Five Payment of the Price for the Goods"
    text = doc.getText()

    rows = [
        (
            "first_word",
            p0_old,
            "Standard",
            "_Ref1",
            0,
            len(p0_old),
            None,
            p0_old.replace("The Seller", "A Seller", 1),
            ["The"],
            p0_old.replace("The Seller", "A Seller", 1),
            p0_old,
            False,
        ),
        (
            "last_word_bold",
            p0_old,
            "Standard",
            "_Ref1",
            0,
            len(p0_old),
            (55, 60),
            p0_old.replace("Site.", "Premises.", 1),
            ["Site."],
            p0_old.replace("Site.", "Premises.", 1),
            p0_old,
            False,
        ),
        (
            "range_over_word",
            p0_old,
            "Standard",
            "_Ref2",
            29,
            34,
            None,
            p0_old.replace("Goods", "Products", 1),
            ["Goods"],
            "Products",
            "Goods",
            False,
        ),
        (
            "heading_first",
            h0_old,
            "Heading 1",
            "__RefHeading___Toc1",
            0,
            len(h0_old),
            None,
            h0_old.replace("Article", "Section", 1),
            ["Article"],
            h0_old.replace("Article", "Section", 1),
            h0_old,
            True,
        ),
        (
            "heading_last",
            h0_old,
            "Heading 1",
            "__RefHeading___Toc1",
            0,
            len(h0_old),
            None,
            h0_old.replace("Goods", "Products", 1),
            ["Goods"],
            h0_old.replace("Goods", "Products", 1),
            h0_old,
            True,
        ),
        (
            "delete_first",
            p0_old,
            "Standard",
            "_Ref1",
            0,
            len(p0_old),
            None,
            p0_old.replace("The ", "", 1),
            ["The "],
            p0_old.replace("The ", "", 1),
            p0_old,
            False,
        ),
        (
            "delete_last",
            p0_old,
            "Standard",
            "_Ref1",
            0,
            len(p0_old),
            None,
            p0_old[:-6],
            [" Site."],
            p0_old[:-6],
            p0_old,
            False,
        ),
        (
            "append",
            p0_old,
            "Standard",
            "_Ref1",
            0,
            len(p0_old),
            None,
            p0_old + " Time is of the essence.",
            [],
            p0_old,
            p0_old,
            False,
        ),
        (
            "prepend",
            p0_old,
            "Standard",
            "_Ref1",
            0,
            len(p0_old),
            None,
            "Note: " + p0_old,
            [],
            p0_old,
            p0_old,
            False,
        ),
        (
            "heading_delete_first",
            h0_old,
            "Heading 1",
            "__RefHeading___Toc1",
            0,
            len(h0_old),
            None,
            h0_old.replace("Article ", "", 1),
            ["Article "],
            h0_old.replace("Article ", "", 1),
            h0_old,
            True,
        ),
        (
            "heading_delete_last",
            h0_old,
            "Heading 1",
            "__RefHeading___Toc1",
            0,
            len(h0_old),
            None,
            h0_old[:-6],
            [" Goods"],
            h0_old[:-6],
            h0_old,
            True,
        ),
        (
            "heading_append",
            h0_old,
            "Heading 1",
            "__RefHeading___Toc1",
            0,
            len(h0_old),
            None,
            h0_old + " and Services",
            [],
            h0_old + " and Services",
            h0_old,
            True,
        ),
        (
            "heading_prepend",
            h0_old,
            "Heading 1",
            "__RefHeading___Toc1",
            0,
            len(h0_old),
            None,
            "New " + h0_old,
            [],
            "New " + h0_old,
            h0_old,
            True,
        ),
    ]

    for (
        label,
        old_text,
        para_style,
        bm_name,
        bm_start,
        bm_end,
        bold_range,
        new_text,
        exp_struck,
        exp_accept_bm,
        exp_reject_bm,
        is_heading,
    ) in rows:
        for review in (False, True):
            for resolve_label, resolve_fn, exp_para, exp_bm in (
                ("accept", accept_all_changes, new_text, exp_accept_bm),
                ("reject", reject_all_changes, old_text, exp_reject_bm),
            ):
                case = (label, review, resolve_label)
                reset_body(doc, ctx, old_text, "See: ")
                clear_bookmarks(doc)

                paras = body_paragraphs(text)
                p0, p1 = paras[0], paras[1]
                p0_cur = text.createTextCursorByRange(p0)
                p0_cur.setPropertyValue("ParaStyleName", para_style)
                p0_cur.setPropertyValue("CharWeight", 100.0)
                text.createTextCursorByRange(p1).setPropertyValue("ParaStyleName", "Standard")
                if bold_range is not None:
                    b_start, b_end = bold_range
                    b_cur = _para_cursor_at(text, p0, b_start)
                    b_cur.goRight(b_end - b_start, True)
                    b_cur.setPropertyValue("CharWeight", 150.0)

                add_range_bookmark(
                    doc,
                    text,
                    _para_cursor_at(text, p0, bm_start),
                    _para_cursor_at(text, p0, bm_end),
                    bm_name,
                )
                _insert_ref_field(doc, text, p1.getEnd(), bm_name)
                doc.getTextFields().refresh()

                target = text.createTextCursorByRange(p0)
                doc.setPropertyValue("RecordChanges", True)
                try:
                    with EditReviewSession(doc, ctx, enabled=review) as session:
                        outcome = record_preserve_replace(session, doc, target, new_text, review)
                finally:
                    doc.setPropertyValue("RecordChanges", False)

                assert outcome == FORMATTING_KEPT, (case, outcome)
                assert _struck_texts(body_paragraphs(text)[0]) == exp_struck, case
                if label == "append":
                    inserts = [txt for kind, txt in list_redline_texts(doc) if kind == "Insert"]
                    assert inserts == [" Time is of the essence."], (case, inserts)

                resolve_fn(doc, ctx)
                doc.getTextFields().refresh()

                assert body_texts(text) == [exp_para, "See: " + exp_bm], (case, body_texts(text))
                if not is_heading:
                    bm_text = str(doc.getBookmarks().getByName(bm_name).getAnchor().getString())
                    assert bm_text == exp_bm, (case, bm_text)
                if label == "last_word_bold" and resolve_label == "accept":
                    weights = [
                        float(portion.getPropertyValue("CharWeight"))
                        for portion in iter_elements(body_paragraphs(text)[0].createEnumeration())
                        if str(portion.TextPortionType) == "Text" and str(portion.getString()) == "Premises."
                    ]
                    assert weights == [150.0], (case, weights)


@native_test
@with_native_doc("writer", reuse=False)
def test_text_added_at_bookmark_edge_stays_outside_uno(ctx: Any, doc: Any) -> None:
    """Text added at either edge of a range bookmark stays outside it in both untracked and recorded modes."""
    p0_old = "The Seller shall deliver the Goods to the Buyer at the Site."
    text = doc.getText()
    tool = ApplyDocumentContent()

    cases: list[tuple[str, list[tuple[str, int, int, str]], str, str]] = [
        ("term_punct", [("_Ref1", 29, 34, "Goods")], p0_old.replace("Goods", "Goods, Inc."), ", Inc."),
        (
            "term_prepend",
            [("_Ref1", 29, 34, "Goods")],
            p0_old.replace("the Goods", "the finished Goods"),
            "finished ",
        ),
        (
            "clause_append",
            [("_Ref1", 0, len(p0_old), p0_old)],
            p0_old + " Time is of the essence.",
            " Time is of the essence.",
        ),
        ("clause_prepend", [("_Ref1", 0, len(p0_old), p0_old)], "Note: " + p0_old, "Note: "),
        (
            "marks_meet",
            [("_Ref1", 25, 34, "the Goods"), ("_Ref2", 34, 47, " to the Buyer")],
            p0_old.replace("Goods", "Goods, Inc."),
            ", Inc.",
        ),
    ]

    for label, marks, new_text, added_text in cases:
        for mode in ("untracked", "accept", "reject"):
            case = (label, mode)
            reset_body(doc, ctx, p0_old, "See: ")
            clear_bookmarks(doc)
            paras = body_paragraphs(text)
            p0, p1 = paras[0], paras[1]
            for bm_name, bm_start, bm_end, _exp_bm in marks:
                add_range_bookmark(
                    doc,
                    text,
                    _para_cursor_at(text, p0, bm_start),
                    _para_cursor_at(text, p0, bm_end),
                    bm_name,
                )
            _insert_ref_field(doc, text, p1.getEnd(), "_Ref1")
            doc.getTextFields().refresh()

            recording = mode != "untracked"
            with review_mode("off"):
                doc.setPropertyValue("RecordChanges", recording)
                try:
                    res = tool.execute(
                        native_writer_tool_context(doc, ctx),
                        target="search",
                        old_content=p0_old,
                        content=new_text,
                    )
                finally:
                    doc.setPropertyValue("RecordChanges", False)
            assert res.get("status") == "ok", (case, res)

            if recording:
                assert list_redline_texts(doc) == [("Insert", added_text)], (case, list_redline_texts(doc))
                if mode == "accept":
                    accept_all_changes(doc, ctx)
                else:
                    reject_all_changes(doc, ctx)

            doc.getTextFields().refresh()
            exp_para = p0_old if mode == "reject" else new_text
            exp_ref = marks[0][3]
            assert body_texts(text) == [exp_para, "See: " + exp_ref], (case, body_texts(text))
            bms = doc.getBookmarks()
            for bm_name, _bm_start, _bm_end, exp_bm in marks:
                got_bm = str(bms.getByName(bm_name).getAnchor().getString())
                assert got_bm == exp_bm, (case, bm_name, got_bm)

    # Untracked combining-mark append continues the word, so the bookmark and its cross-reference
    # expand to cover the whole new word instead of ending inside the grapheme cluster.
    combining_word = "Goods\u0301"
    combining_text = p0_old.replace("Goods", combining_word)
    reset_body(doc, ctx, p0_old, "See: ")
    clear_bookmarks(doc)
    paras = body_paragraphs(text)
    p0, p1 = paras[0], paras[1]
    add_range_bookmark(
        doc,
        text,
        _para_cursor_at(text, p0, 29),
        _para_cursor_at(text, p0, 34),
        "_Ref1",
    )
    _insert_ref_field(doc, text, p1.getEnd(), "_Ref1")
    doc.getTextFields().refresh()
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content=p0_old,
            content=combining_text,
        )
    assert res.get("status") == "ok", ("combining_mark", res)
    doc.getTextFields().refresh()
    assert body_texts(text) == [combining_text, "See: " + combining_word], body_texts(text)
    assert str(doc.getBookmarks().getByName("_Ref1").getAnchor().getString()) == combining_word


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_edit_at_bookmark_edge_survives_docx_reload_uno(ctx: Any, doc: Any) -> None:
    """Recorded word replacements at Word ``_Ref`` and ``_Toc`` bookmark edges survive DOCX reload."""
    p0_old = "The Seller shall deliver the Goods to the Buyer at the Site."
    h0_old = "Article Five Payment of the Price for the Goods"
    text = doc.getText()

    rows = [
        (
            "ref_first_word",
            p0_old,
            "Standard",
            "_Ref1",
            0,
            len(p0_old),
            p0_old.replace("The Seller", "A Seller", 1),
            "The",
            "A",
            p0_old.replace("The Seller", "A Seller", 1),
            p0_old,
        ),
        (
            "ref_last_word",
            p0_old,
            "Standard",
            "_Ref1",
            0,
            len(p0_old),
            p0_old.replace("Site.", "Premises.", 1),
            "Site.",
            "Premises.",
            p0_old.replace("Site.", "Premises.", 1),
            p0_old,
        ),
        (
            "ref_over_word",
            p0_old,
            "Standard",
            "_Ref2",
            29,
            34,
            p0_old.replace("Goods", "Products", 1),
            "Goods",
            "Products",
            "Products",
            "Goods",
        ),
        (
            "toc_first_word",
            h0_old,
            "Heading 1",
            "_Toc1",
            0,
            len(h0_old),
            h0_old.replace("Article", "Section", 1),
            "Article",
            "Section",
            h0_old.replace("Article", "Section", 1),
            h0_old,
        ),
        (
            "toc_last_word",
            h0_old,
            "Heading 1",
            "_Toc1",
            0,
            len(h0_old),
            h0_old.replace("Goods", "Products", 1),
            "Goods",
            "Products",
            h0_old.replace("Goods", "Products", 1),
            h0_old,
        ),
    ]

    for (
        label,
        old_text,
        para_style,
        bm_name,
        bm_start,
        bm_end,
        new_text,
        exp_del,
        exp_ins,
        exp_accept_bm,
        exp_reject_bm,
    ) in rows:
        reset_body(doc, ctx, old_text, "See: ")
        clear_bookmarks(doc)

        paras = body_paragraphs(text)
        p0, p1 = paras[0], paras[1]
        text.createTextCursorByRange(p0).setPropertyValue("ParaStyleName", para_style)
        text.createTextCursorByRange(p1).setPropertyValue("ParaStyleName", "Standard")
        add_range_bookmark(
            doc,
            text,
            _para_cursor_at(text, p0, bm_start),
            _para_cursor_at(text, p0, bm_end),
            bm_name,
        )
        _insert_ref_field(doc, text, p1.getEnd(), bm_name)
        doc.getTextFields().refresh()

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
        assert res.get("status") == "ok", (label, res)

        for resolve_label, resolve_fn, exp_para, exp_bm in (
            ("accept", accept_all_changes, new_text, exp_accept_bm),
            ("reject", reject_all_changes, old_text, exp_reject_bm),
        ):
            case = (label, resolve_label)
            with reloaded_as_docx(ctx, doc) as rdoc:
                rtext = rdoc.getText()
                assert _struck_texts(body_paragraphs(rtext)[0]) == [exp_del], case
                assert sorted(list_redline_texts(rdoc)) == sorted([("Delete", exp_del), ("Insert", exp_ins)]), case

                resolve_fn(rdoc, ctx)
                rdoc.getTextFields().refresh()

                assert body_texts(rtext) == [exp_para, "See: " + exp_bm], (case, body_texts(rtext))
                bm_text = str(rdoc.getBookmarks().getByName(bm_name).getAnchor().getString())
                assert bm_text == exp_bm, (case, bm_text)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_paired_paragraphs_edit_bookmark_edges_word_by_word_uno(ctx: Any, doc: Any) -> None:
    """A recorded paired-paragraph replace edits range and heading bookmark edges word by word."""
    h0_old = "Article Five Payment of the Price for the Goods"
    h0_new = h0_old.replace("Goods", "Products", 1)
    p0_old = "The Seller shall deliver the Goods to the Buyer at the Site."
    p0_new = p0_old.replace("Site.", "Premises.", 1)
    text = doc.getText()

    for resolve_label, resolve_fn, exp_h0, exp_p0 in (
        ("accept", accept_all_changes, h0_new, p0_new),
        ("reject", reject_all_changes, h0_old, p0_old),
    ):
        reset_body(doc, ctx, h0_old, p0_old, "See: ")
        clear_bookmarks(doc)

        paras = body_paragraphs(text)
        h0, p0, p2 = paras[0], paras[1], paras[2]
        text.createTextCursorByRange(h0).setPropertyValue("ParaStyleName", "Heading 1")
        text.createTextCursorByRange(p0).setPropertyValue("ParaStyleName", "Standard")
        text.createTextCursorByRange(p2).setPropertyValue("ParaStyleName", "Standard")

        add_range_bookmark(doc, text, h0.getStart(), h0.getEnd(), "__RefHeading___Toc1")
        add_range_bookmark(doc, text, p0.getStart(), p0.getEnd(), "_Ref1")
        _insert_ref_field(doc, text, p2.getEnd(), "__RefHeading___Toc1")
        sep_cur = text.createTextCursorByRange(p2.getEnd())
        text.insertString(sep_cur, " | ", False)
        _insert_ref_field(doc, text, p2.getEnd(), "_Ref1")
        doc.getTextFields().refresh()

        span = text.createTextCursorByRange(h0.getStart())
        span.gotoRange(p0.getEnd(), True)
        doc.setPropertyValue("RecordChanges", True)
        try:
            with EditReviewSession(doc, ctx, enabled=False) as session:
                outcome = record_preserve_replace(session, doc, span, h0_new + "\n" + p0_new, False)
        finally:
            doc.setPropertyValue("RecordChanges", False)

        assert outcome == FORMATTING_KEPT, (resolve_label, outcome)
        live_paras = body_paragraphs(text)
        assert [_struck_texts(live_paras[0]), _struck_texts(live_paras[1])] == [["Goods"], ["Site."]], resolve_label

        resolve_fn(doc, ctx)
        doc.getTextFields().refresh()

        assert body_texts(text) == [exp_h0, exp_p0, f"See: {exp_h0} | {exp_p0}"], (resolve_label, body_texts(text))
        bm_text = str(doc.getBookmarks().getByName("_Ref1").getAnchor().getString())
        assert bm_text == exp_p0, (resolve_label, bm_text)


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_multi_paragraph_ref_bookmark_edges_uno(ctx: Any, doc: Any) -> None:
    """A recorded edit at an in-paragraph edge of a multi-paragraph _Ref bookmark stays word-level."""
    p0_old = "The Seller shall deliver the Goods."
    p1_old = "The Buyer shall pay the Price."
    p0_new = "A Seller shall deliver the Goods."
    p1_new = "The Buyer shall pay the Amount."
    p0_mid_new = p0_old.replace("Seller", "Vendor", 1)
    p1_mid_new = p1_old.replace("the Price.", "this Price.", 1)
    text = doc.getText()

    # Columns: (label, bm_start, bm_end, span_mode, new_text, exp_struck,
    #           exp_p0_acc, exp_p1_acc, exp_ref_acc, exp_bm_acc, exp_bm_rej, exp_ref_rej)
    # Multi-paragraph bookmarks resolve GetReference to the start paragraph only
    # (SwGetRefFieldType::FindAnchor in sw/source/core/fields/reffld.cxx sets *pEnd = -1
    # and UpdateField reads to that paragraph's end); the anchor check below pins p1.
    rows = [
        (
            "single_p0_start",
            0,
            len(p1_old),
            "p0",
            p0_new,
            [["The"], []],
            p0_new,
            p1_old,
            p0_new,
            p0_new + "\n" + p1_old,
            p0_old + "\n" + p1_old,
            p0_old,
        ),
        (
            "single_p1_end",
            0,
            len(p1_old),
            "p1",
            p1_new,
            [[], ["Price."]],
            p0_old,
            p1_new,
            p0_old,
            p0_old + "\n" + p1_new,
            p0_old + "\n" + p1_old,
            p0_old,
        ),
        (
            "paired_both_edges",
            0,
            len(p1_old),
            "both",
            p0_new + "\n" + p1_new,
            [["The"], ["Price."]],
            p0_new,
            p1_new,
            p0_new,
            p0_new + "\n" + p1_new,
            p0_old + "\n" + p1_old,
            p0_old,
        ),
        (
            "mid_p0_start",
            4,
            len(p1_old) - 6,
            "p0",
            p0_mid_new,
            [["Seller"], []],
            p0_mid_new,
            p1_old,
            "Vendor shall deliver the Goods.",
            "Vendor shall deliver the Goods.\nThe Buyer shall pay the ",
            "Seller shall deliver the Goods.\nThe Buyer shall pay the ",
            "Seller shall deliver the Goods.",
        ),
        (
            "mid_p1_end",
            4,
            len(p1_old) - 7,
            "p1",
            p1_mid_new,
            [[], ["the"]],
            p0_old,
            p1_mid_new,
            "Seller shall deliver the Goods.",
            "Seller shall deliver the Goods.\nThe Buyer shall pay this",
            "Seller shall deliver the Goods.\nThe Buyer shall pay the",
            "Seller shall deliver the Goods.",
        ),
        (
            "paired_mid_both_edges",
            4,
            len(p1_old) - 7,
            "both",
            p0_mid_new + "\n" + p1_mid_new,
            [["Seller"], ["the"]],
            p0_mid_new,
            p1_mid_new,
            "Vendor shall deliver the Goods.",
            "Vendor shall deliver the Goods.\nThe Buyer shall pay this",
            "Seller shall deliver the Goods.\nThe Buyer shall pay the",
            "Seller shall deliver the Goods.",
        ),
    ]

    for (
        label,
        bm_start,
        bm_end,
        span_mode,
        new_text,
        exp_struck,
        exp_p0_acc,
        exp_p1_acc,
        exp_ref_acc,
        exp_bm_acc,
        exp_bm_rej,
        exp_ref_rej,
    ) in rows:
        for review in (False, True):
            for resolve_label, resolve_fn, exp_p0, exp_p1, exp_ref, exp_bm in (
                ("accept", accept_all_changes, exp_p0_acc, exp_p1_acc, exp_ref_acc, exp_bm_acc),
                ("reject", reject_all_changes, p0_old, p1_old, exp_ref_rej, exp_bm_rej),
            ):
                case = (label, review, resolve_label)
                reset_body(doc, ctx, p0_old, p1_old, "See: ")
                clear_bookmarks(doc)

                paras = body_paragraphs(text)
                p0, p1, p2 = paras[0], paras[1], paras[2]
                add_range_bookmark(
                    doc,
                    text,
                    _para_cursor_at(text, p0, bm_start),
                    _para_cursor_at(text, p1, bm_end),
                    "_Ref1",
                )
                _insert_ref_field(doc, text, p2.getEnd(), "_Ref1")
                doc.getTextFields().refresh()

                if span_mode == "both":
                    target = text.createTextCursorByRange(p0.getStart())
                    target.gotoRange(p1.getEnd(), True)
                elif span_mode == "p0":
                    target = text.createTextCursorByRange(p0)
                else:
                    target = text.createTextCursorByRange(p1)

                doc.setPropertyValue("RecordChanges", True)
                try:
                    with EditReviewSession(doc, ctx, enabled=review) as session:
                        outcome = record_preserve_replace(session, doc, target, new_text, review)
                finally:
                    doc.setPropertyValue("RecordChanges", False)

                assert outcome == FORMATTING_KEPT, (case, outcome)
                live_paras = body_paragraphs(text)
                assert [_struck_texts(live_paras[0]), _struck_texts(live_paras[1])] == exp_struck, case

                resolve_fn(doc, ctx)
                doc.getTextFields().refresh()

                assert body_texts(text) == [exp_p0, exp_p1, "See: " + exp_ref], (case, body_texts(text))
                bm_text = normalize_linebreaks(doc.getBookmarks().getByName("_Ref1").getAnchor().getString())
                assert bm_text == exp_bm, (case, bm_text)


@native_test
@with_native_doc("writer")
def test_recorded_multi_paragraph_reports_flattened_only_when_runs_lost_uno(ctx: Any, doc: Any) -> None:
    """Recorded multi-paragraph writes report FORMATTING_FLATTENED only when a multi-run paragraph is struck whole."""
    text = doc.getText()
    slant_none = uno.Enum("com.sun.star.awt.FontSlant", "NONE")
    slant_italic = uno.Enum("com.sun.star.awt.FontSlant", "ITALIC")

    def _seed(p1_bold_range: tuple[int, int] | None, p1_all_bold: bool, p2_all_italic: bool) -> None:
        reset_body(doc, ctx, "Alpha beta gamma", "Delta epsilon zeta")
        clear = text.createTextCursor()
        clear.gotoStart(False)
        clear.gotoEnd(True)
        clear.setPropertyValue("CharWeight", 100.0)
        clear.setPropertyValue("CharPosture", slant_none)
        paras = body_paragraphs(text)
        if p1_all_bold:
            cur = text.createTextCursorByRange(paras[0])
            cur.setPropertyValue("CharWeight", 150.0)
        elif p1_bold_range is not None:
            start, end = p1_bold_range
            cur = text.createTextCursorByRange(paras[0].getStart())
            cur.goRight(start, False)
            cur.goRight(end - start, True)
            cur.setPropertyValue("CharWeight", 150.0)
        if p2_all_italic:
            cur = text.createTextCursorByRange(paras[1])
            cur.setPropertyValue("CharPosture", slant_italic)

    def _run(new_text: str) -> Any:
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        doc.setPropertyValue("RecordChanges", True)
        try:
            with EditReviewSession(doc, ctx, enabled=False) as session:
                outcome = record_preserve_replace(session, doc, cur, new_text, False)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        accept_all_changes(doc, ctx)
        return outcome

    # (A) Word-by-word edits in both paragraphs keep formatting -> FORMATTING_KEPT.
    _seed(None, True, True)
    assert _run("Alpha BETA gamma\nDelta EPSILON zeta") == FORMATTING_KEPT
    assert tagged_runs(doc, 0) == [("Alpha BETA gamma", "B")]
    assert tagged_runs(doc, 1) == [("Delta EPSILON zeta", "I")]

    # (B) P1 declined due to offset-0 insert, struck whole over one run -> FORMATTING_KEPT.
    _seed(None, True, True)
    assert _run("New Alpha beta gamma\nDelta epsilon zeta") == FORMATTING_KEPT
    assert tagged_runs(doc, 0) == [("New Alpha beta gamma", "B")]

    # (C) P1 declined due to offset-0 insert, struck whole over 3 runs -> FORMATTING_FLATTENED.
    _seed((6, 10), False, True)
    assert _run("New Alpha beta gamma\nDelta epsilon zeta") == FORMATTING_FLATTENED
    assert tagged_runs(doc, 0) == []

    # (D) Word-level sub-edit whose old text spans several runs ("ta" bold in "beta") -> FORMATTING_FLATTENED.
    _seed((8, 10), False, True)
    assert _run("Alpha BETA gamma\nDelta epsilon zeta") == FORMATTING_FLATTENED
    assert tagged_runs(doc, 0) == []


@native_test
@with_native_doc("writer")
def test_recorded_word_edit_over_several_runs_reports_flattened_uno(ctx: Any, doc: Any) -> None:
    """Single-paragraph recorded word edit reports FORMATTING_FLATTENED iff old text spans several runs."""
    text = doc.getText()

    def _run_word_edit(bold_start: int, bold_end: int) -> Any:
        reset_body(doc, ctx, "Alpha beta gamma")
        clear = text.createTextCursor()
        clear.gotoStart(False)
        clear.gotoEnd(True)
        clear.setPropertyValue("CharWeight", 100.0)
        para = body_paragraphs(text)[0]
        bold_cur = text.createTextCursorByRange(para.getStart())
        bold_cur.goRight(bold_start, False)
        bold_cur.goRight(bold_end - bold_start, True)
        bold_cur.setPropertyValue("CharWeight", 150.0)

        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        doc.setPropertyValue("RecordChanges", True)
        try:
            with EditReviewSession(doc, ctx, enabled=False) as session:
                outcome = record_preserve_replace(session, doc, cur, "Alpha BETA gamma", False)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        accept_all_changes(doc, ctx)
        return outcome

    assert _run_word_edit(8, 10) == FORMATTING_FLATTENED
    assert tagged_runs(doc, 0) == []

    assert _run_word_edit(6, 10) == FORMATTING_KEPT
    assert tagged_runs(doc, 0) == [("BETA", "B")]


def _note_offset(para: Any) -> int:
    """Return the character offset of the first ``Footnote`` portion in *para*."""
    offset = 0
    for pt, s in portion_types(para):
        if pt == "Footnote":
            return offset
        offset += len(s)
    raise AssertionError(f"Footnote portion not found in {portion_types(para)!r}")


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_edit_beside_notes_keeps_them_uno(ctx: Any, doc: Any) -> None:
    """Recorded surgical edits beside footnote and endnote anchors keep the note on Accept All and Reject All."""
    text = doc.getText()
    cases = [
        ("footnote", "com.sun.star.text.Footnote", "before", len("Deliver the ")),
        ("footnote", "com.sun.star.text.Footnote", "after", len("Deliver the Goods")),
        ("endnote", "com.sun.star.text.Endnote", "before", len("Deliver the ")),
        ("endnote", "com.sun.star.text.Endnote", "after", len("Deliver the Goods")),
    ]
    for kind, service, pos, offset in cases:
        label = f"{kind}/{pos}"
        reset_body(doc, ctx, "Deliver the Goods now.")
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(offset, False)
        note = doc.createInstance(service)
        text.insertTextContent(cur, note, False)
        note.setString("note body")

        p0 = body_paragraphs(text)[0]
        orig_text = str(p0.getString())
        assert _note_offset(p0) == offset, label

        para_cursor = text.createTextCursor()
        para_cursor.gotoStartOfParagraph(False)
        para_cursor.gotoEndOfParagraph(True)

        doc.setPropertyValue("RecordChanges", True)
        try:
            with EditReviewSession(doc, ctx, enabled=False) as session:
                outcome = record_preserve_replace(
                    session, doc, para_cursor, orig_text.replace("Goods", "Products"), False
                )
        finally:
            doc.setPropertyValue("RecordChanges", False)

        assert outcome == FORMATTING_KEPT, (label, outcome)
        assert _struck_texts(body_paragraphs(text)[0]) == ["Goods"], label

        with reloaded_as(ctx, doc, ".odt", "writer8") as rdoc:
            reject_all_changes(rdoc, ctx)
            assert body_texts(rdoc.getText()) == [orig_text], label
            assert _note_offset(body_paragraphs(rdoc.getText())[0]) == offset, label
            r_notes = rdoc.getFootnotes() if kind == "footnote" else rdoc.getEndnotes()
            assert r_notes.getCount() == 1, label
            assert str(r_notes.getByIndex(0).getString()) == "note body", label

        accept_all_changes(doc, ctx)
        p0_after = body_paragraphs(text)[0]
        new_text = orig_text.replace("Goods", "Products")
        assert body_texts(text) == [new_text], label
        exp_after_offset = len("Deliver the ") if pos == "before" else len("Deliver the Products")
        assert _note_offset(p0_after) == exp_after_offset, (label, portion_types(p0_after))
        notes = doc.getFootnotes() if kind == "footnote" else doc.getEndnotes()
        assert notes.getCount() == 1, label
        assert str(notes.getByIndex(0).getString()) == "note body", label


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_recorded_edit_beside_form_fields_keeps_them_uno(ctx: Any, doc: Any) -> None:
    """Recorded surgical edits beside FORMTEXT and FORMCHECKBOX fieldmarks keep them on Accept All and Reject All."""
    text = doc.getText()

    def _seed_formtext(prefix: str = "Deliver the ") -> None:
        reset_body(doc, ctx, prefix)
        insert_form_field(doc, text.getEnd(), "formtext")
        text.insertString(text.getEnd(), " now.", False)

    def _seed_checkbox() -> None:
        reset_body(doc, ctx, "Deliver the ")
        insert_form_field(doc, text.getEnd(), "checkbox")
        text.insertString(text.getEnd(), " Goods now.", False)

    cases = [
        ("formtext/before", _seed_formtext, "Deliver", "Send", [
            ("Text", "Send the "), ("TextFieldStart", ""), ("TextFieldSeparator", ""),
            ("Text", "Goods"), ("TextFieldEnd", ""), ("Text", " now."),
        ]),
        ("formtext/adjacent_before", lambda: _seed_formtext("The Seller shall deliver"), "deliver", "supply", [
            ("Text", "The Seller shall supply"), ("TextFieldStart", ""), ("TextFieldSeparator", ""),
            ("Text", "Goods"), ("TextFieldEnd", ""), ("Text", " now."),
        ]),
        ("formtext/inside", _seed_formtext, "Goods", "Products", [
            ("Text", "Deliver the "), ("TextFieldStart", ""), ("TextFieldSeparator", ""),
            ("Text", "Products"), ("TextFieldEnd", ""), ("Text", " now."),
        ]),
        ("formtext/after", _seed_formtext, "now.", "today.", [
            ("Text", "Deliver the "), ("TextFieldStart", ""), ("TextFieldSeparator", ""),
            ("Text", "Goods"), ("TextFieldEnd", ""), ("Text", " today."),
        ]),
        ("checkbox/before", _seed_checkbox, "Deliver", "Send", [
            ("Text", "Send the "), ("TextFieldStartEnd", "☐"), ("Text", " Goods now."),
        ]),
        ("checkbox/after", _seed_checkbox, "Goods", "Products", [
            ("Text", "Deliver the "), ("TextFieldStartEnd", "☐"), ("Text", " Products now."),
        ]),
    ]
    for label, seed_fn, old_word, new_word, exp_after_portions in cases:
        seed_fn()
        p0 = body_paragraphs(text)[0]
        orig_text = str(p0.getString())
        orig_portions = merged_portions(p0)

        para_cursor = text.createTextCursor()
        para_cursor.gotoStartOfParagraph(False)
        para_cursor.gotoEndOfParagraph(True)

        doc.setPropertyValue("RecordChanges", True)
        try:
            with EditReviewSession(doc, ctx, enabled=False) as session:
                outcome = record_preserve_replace(
                    session, doc, para_cursor, orig_text.replace(old_word, new_word), False
                )
        finally:
            doc.setPropertyValue("RecordChanges", False)

        assert outcome == FORMATTING_KEPT, (label, outcome)
        struck = _struck_texts(body_paragraphs(text)[0])
        assert struck == [old_word], (label, struck, portion_types(body_paragraphs(text)[0]))

        with reloaded_as(ctx, doc, ".odt", "writer8") as rdoc:
            reject_all_changes(rdoc, ctx)
            assert body_texts(rdoc.getText()) == [orig_text], label
            rp0 = body_paragraphs(rdoc.getText())[0]
            assert merged_portions(rp0) == orig_portions, label

        accept_all_changes(doc, ctx)
        p0_after = body_paragraphs(text)[0]
        assert body_texts(text) == [orig_text.replace(old_word, new_word)], label
        assert merged_portions(p0_after) == exp_after_portions, label


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_cell_search_hit_strikes_only_changed_words_uno(ctx: Any, doc: Any) -> None:
    """Recorded search hits inside table cells split word by word; untracked stays whole-block."""
    orig = "The Seller shall deliver the Goods promptly."
    expected = "The Seller shall supply the Goods promptly."

    def _seed(cols: int) -> Any:
        reset_body(doc, ctx, "Intro")
        cells = {"A1": orig} if cols == 1 else {"A1": "Other cell", "B1": orig}
        return insert_named_table(doc, "T1", 1, cols, cells)

    def _run_case(cols: int, needle: str, new_text: str, *, record: bool) -> tuple[Any, Any]:
        table = _seed(cols)
        found = find_first(doc, needle)
        doc.setPropertyValue("RecordChanges", record)
        try:
            with EditReviewSession(doc, ctx, enabled=False) as session:
                outcome = record_preserve_replace(session, doc, found, new_text, False)
        finally:
            doc.setPropertyValue("RecordChanges", False)
        return table, outcome

    # (a) 1x1 cell, whole sentence hit, recorded -> word-level redlines, Accept and Reject.
    table, outcome = _run_case(1, orig, expected, record=True)
    assert outcome == FORMATTING_KEPT
    assert list_redline_texts(doc) == [("Delete", "deliver"), ("Insert", "supply")]
    accept_all_changes(doc, ctx)
    assert table.getCellByName("A1").getString() == expected

    table, outcome = _run_case(1, orig, expected, record=True)
    assert outcome == FORMATTING_KEPT
    reject_all_changes(doc, ctx)
    assert table.getCellByName("A1").getString() == orig

    # (b) 1x2 row, partial cell hit in B1, recorded -> word-level redlines, A1 untouched.
    table, outcome = _run_case(2, "shall deliver the", "shall supply the", record=True)
    assert outcome == FORMATTING_KEPT
    assert list_redline_texts(doc) == [("Delete", "deliver"), ("Insert", "supply")]
    accept_all_changes(doc, ctx)
    assert table.getCellByName("A1").getString() == "Other cell"
    assert table.getCellByName("B1").getString() == expected

    table, outcome = _run_case(2, "shall deliver the", "shall supply the", record=True)
    assert outcome == FORMATTING_KEPT
    reject_all_changes(doc, ctx)
    assert table.getCellByName("A1").getString() == "Other cell"
    assert table.getCellByName("B1").getString() == orig

    # (c) Untracked cell hits stay the whole-block replace (per Keith 2026-12-08) and report kept for one run.
    table, outcome = _run_case(2, "shall deliver the", "shall supply the", record=False)
    assert outcome == FORMATTING_KEPT
    assert doc.getRedlines().getCount() == 0
    assert table.getCellByName("A1").getString() == "Other cell"
    assert table.getCellByName("B1").getString() == expected


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_paragraph_start_insertion_after_own_insertion_keeps_break_uno(ctx: Any, doc: Any) -> None:
    """A recorded insertion at a paragraph start after an own insertion does not join the paragraphs on Reject All."""
    original = ["Alpha clause text.", "Beta clause text.", "Gamma end."]
    accepted = ["Alpha clause text. More.", "New Beta clause text.", "Gamma end."]
    tool = ApplyDocumentContent()

    def _seed() -> None:
        seed_styled_body(doc, [("Standard", line) for line in original])
        if doc.getRedlines().getCount():
            accept_all_changes(doc, ctx)

    def _search(old: str, new: str) -> None:
        res = tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content=old,
            content=new,
        )
        assert res.get("status") == "ok", res

    def _both_edits() -> None:
        _search("Alpha clause text.", "Alpha clause text. More.")
        _search("Beta clause text.", "New Beta clause text.")

    try:
        _seed()
        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            _both_edits()
        inserts = [text for kind, text in list_redline_texts(doc) if kind == "Insert"]
        assert inserts and all("\n" not in text for text in inserts), list_redline_texts(doc)
        reject_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == original, body_texts(doc.getText())

        _seed()
        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            _both_edits()
        accept_all_changes(doc, ctx)
        assert body_texts(doc.getText()) == accepted, body_texts(doc.getText())

        # The same offset-0 edit with no earlier insertion stays surgical.
        _seed()
        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            _search("Beta clause text.", "New Beta clause text.")
        assert list_redline_texts(doc) == [("Insert", "New ")], list_redline_texts(doc)

        # A wa-review: comment on the earlier insertion does not join, so both edits stay surgical.
        _seed()
        with review_mode("record"):
            doc.setPropertyValue("RecordChanges", True)
            _both_edits()
        assert set(list_redline_texts(doc)) == {("Insert", " More."), ("Insert", "New ")}, list_redline_texts(doc)
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer", reuse=False)
def test_recorded_paragraph_start_insertion_after_own_insertion_keeps_field_and_note_uno(
    ctx: Any, doc: Any
) -> None:
    """A recorded prefix on a field, footnote, or edge-comment paragraph stays surgical and keeps the object."""
    tool = ApplyDocumentContent()
    lines = ["Alpha clause text.", "Beta clause text", "Gamma end."]

    def _seed() -> None:
        seed_styled_body(doc, [("Standard", line) for line in lines])
        if doc.getRedlines().getCount():
            accept_all_changes(doc, ctx)

    def _search(old: str, new: str) -> Any:
        return tool.execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content=old,
            content=new,
        )

    text = doc.getText()
    try:
        _seed()
        cur = text.createTextCursorByRange(body_paragraphs(text)[1].getEnd())
        text.insertString(cur, " for ", False)
        master_name = "com.sun.star.text.fieldmaster.User.Dn13A1Acme"
        masters = doc.getTextFieldMasters()
        if masters.hasByName(master_name):
            master = masters.getByName(master_name)
        else:
            master = doc.createInstance("com.sun.star.text.fieldmaster.User")
            master.setPropertyValue("Name", "Dn13A1Acme")
        master.setPropertyValue("Content", "Acme")
        user_field = doc.createInstance("com.sun.star.text.textfield.User")
        user_field.attachTextFieldMaster(master)
        text.insertTextContent(cur, user_field, False)
        text.insertString(cur, " today.", False)
        doc.getTextFields().refresh()
        para_text = body_paragraphs(text)[1].getString()

        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            res_alpha = _search("Alpha clause text.", "Alpha clause text. More.")
            res_field = _search(para_text, "New " + para_text)
        assert res_alpha.get("status") == "ok", res_alpha
        assert res_field.get("status") == "ok", res_field
        # The prefix stays an insert at offset 0, so PreAppendInsertRedline joins it to the
        # earlier insert. The whole-block path would also record a Delete and drop the field.
        redlines = {(kind, normalize_linebreaks(text)) for kind, text in list_redline_texts(doc)}
        assert redlines == {("Insert", " More.\nNew ")}, redlines
        accept_all_changes(doc, ctx)
        assert ("TextField", "Acme") in portion_types(body_paragraphs(text)[1])

        _seed()
        cur = text.createTextCursorByRange(body_paragraphs(text)[1].getEnd())
        note = doc.createInstance("com.sun.star.text.Footnote")
        text.insertTextContent(cur, note, False)
        text.insertString(cur, " tail.", False)
        para_text = body_paragraphs(text)[1].getString()

        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            res_alpha = _search("Alpha clause text.", "Alpha clause text. More.")
            res_note = _search(para_text, "New " + para_text)
        assert res_alpha.get("status") == "ok", res_alpha
        assert res_note.get("status") == "ok", (res_note, repr(para_text))
        redlines = {(kind, normalize_linebreaks(text)) for kind, text in list_redline_texts(doc)}
        assert redlines == {("Insert", " More.\nNew ")}, redlines
        accept_all_changes(doc, ctx)
        note_portions = portion_types(body_paragraphs(text)[1])
        assert doc.getFootnotes().getCount() == 1
        assert ("Footnote", "1") in note_portions, note_portions

        # A point comment at the paragraph end is zero-width, so the paragraph is still one
        # text segment. A search hit of the visible text ends before that comment; the paragraph
        # range includes it. The prefix stays surgical; the whole-block path would strike the comment.
        _seed()
        add_comment(doc, body_paragraphs(text)[1].getEnd(), "Reviewer", "Edge note")

        with review_mode("off"):
            doc.setPropertyValue("RecordChanges", True)
            res_alpha = _search("Alpha clause text.", "Alpha clause text. More.")
            para = body_paragraphs(text)[1]
            old = str(para.getString())
            with EditReviewSession(doc, ctx, enabled=False) as session:
                record_preserve_replace(session, doc, para, "New " + old, False)
        assert res_alpha.get("status") == "ok", res_alpha
        redlines = {(kind, normalize_linebreaks(text)) for kind, text in list_redline_texts(doc)}
        assert redlines == {("Insert", " More.\nNew ")}, redlines
        accept_all_changes(doc, ctx)
        comment_portions = portion_types(body_paragraphs(text)[1])
        assert ("Annotation", "") in comment_portions, comment_portions
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_record_preserve_replace_writes_around_shown_form_fields_uno(ctx: Any, doc: Any) -> None:
    """record_preserve_replace writes around echoed checkboxes and drop-downs (including words moved across them) in both modes and refuses ballot boxes over a checkbox."""
    text = doc.getText()

    def _seed(
        kind: str,
        checked: bool,
        before: str,
        after: str = "",
        extra_para: str | None = None,
    ) -> None:
        reset_body(doc, ctx, before)
        insert_form_field(doc, text.getEnd(), kind, checked=checked)
        if after:
            text.insertString(text.getEnd(), after, False)
        if extra_para is not None:
            text.insertControlCharacter(text.getEnd(), _PARAGRAPH_BREAK, False)
            text.insertString(text.getEnd(), extra_para, False)

    def _whole_cursor() -> Any:
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        return cur

    def _para_portions() -> list[list[tuple[str, str]]]:
        return [merged_portions(p) for p in body_paragraphs(text)]

    def _write(new_text: str, recording: bool) -> None:
        doc.setPropertyValue("RecordChanges", recording)
        try:
            with EditReviewSession(doc, ctx, enabled=False) as session:
                record_preserve_replace(session, doc, _whole_cursor(), new_text, False)
        finally:
            doc.setPropertyValue("RecordChanges", False)

    specs = (
        ("checkbox", False, "☐", "☒"),
        ("checkbox", True, "☒", "☐"),
        ("dropdown", False, "Yes", "No"),
    )
    for kind, checked, shown, alt in specs:
        cases = [
            (
                "a",
                ("Deliver the ", " Goods now.", None),
                f"Send the {shown} Goods now.",
                [[("Text", "Send the "), ("TextFieldStartEnd", shown), ("Text", " Goods now.")]],
            ),
            (
                "c",
                ("Agree ", "", None),
                f"Agree {shown} to terms",
                [[("Text", "Agree "), ("TextFieldStartEnd", shown), ("Text", " to terms")]],
            ),
            (
                "e",
                ("Deliver the ", " Goods now.", "Second line."),
                f"Send the {shown} Goods now.\nUpdated line.",
                [
                    [("Text", "Send the "), ("TextFieldStartEnd", shown), ("Text", " Goods now.")],
                    [("Text", "Updated line.")],
                ],
            ),
            (
                "g2-before",
                ("", "", None),
                f"Agree {shown}",
                [[("Text", "Agree "), ("TextFieldStartEnd", shown)]],
            ),
            (
                "g2-after",
                ("", "", None),
                f"{shown} Yes",
                [[("TextFieldStartEnd", shown), ("Text", " Yes")]],
            ),
            (
                "lead-insert",
                ("", " Yes", None),
                f"Answer: {shown} Yes",
                [[("Text", "Answer: "), ("TextFieldStartEnd", shown), ("Text", " Yes")]],
            ),
            (
                "move",
                ("", " Hello world", None),
                f"Hello {shown} world",
                [[("Text", "Hello "), ("TextFieldStartEnd", shown), ("Text", " world")]],
            ),
            (
                "swap",
                ("Before ", " after", None),
                f"after {shown} Before",
                [[("Text", "after "), ("TextFieldStartEnd", shown), ("Text", " Before")]],
            ),
        ]
        for recording in (False, True):
            for label, seed_args, new_text, expected in cases:
                tag = (kind, checked, recording, label)
                _seed(kind, checked, *seed_args)
                orig = _para_portions()
                _write(new_text, recording)
                if not recording:
                    assert _para_portions() == expected, (tag, _para_portions())
                    if label == "a":
                        with reloaded_as(ctx, doc, ".odt", "writer8") as rdoc:
                            assert [merged_portions(p) for p in body_paragraphs(rdoc.getText())] == expected, tag
                else:
                    rls = list_redline_texts(doc)
                    assert rls, tag
                    if label == "g2-after" and kind == "dropdown":
                        assert rls == [("Insert", " Yes")], (tag, rls)
                    else:
                        assert not any(shown in rt for _rk, rt in rls), (tag, rls)
                    accept_all_changes(doc, ctx)
                    assert _para_portions() == expected, (tag, "accept", _para_portions())

                    _seed(kind, checked, *seed_args)
                    _write(new_text, recording)
                    reject_all_changes(doc, ctx)
                    assert _para_portions() == orig, (tag, "reject", _para_portions())

            if kind == "checkbox":
                _seed(kind, checked, "")
                try:
                    _write(alt, recording)
                    raise AssertionError(f"Expected OBJECT_IN_REPLACE_RANGE for {(kind, checked, recording)}")
                except ToolExecutionError as exc:
                    assert exc.code == "OBJECT_IN_REPLACE_RANGE", (kind, checked, recording, exc.code)
                assert list_redlines(doc) == [], (kind, checked, recording)
                assert _para_portions() == [[("TextFieldStartEnd", shown)]], (kind, checked, recording)

    # Recorded text other than a ballot box written where the new text leaves a checkbox out stays on the D3 path.
    _seed("checkbox", False, "Deliver the ", " Goods now.")
    _write("Deliver the X Goods now.", True)
    accept_all_changes(doc, ctx)
    assert _para_portions() == [
        [("Text", "Deliver the X"), ("TextFieldStartEnd", "☐"), ("Text", " Goods now.")]
    ], _para_portions()


@native_test
@with_native_doc("writer", reuse=False)
def test_record_preserve_replace_form_field_bookmark_cross_uno(ctx: Any, doc: Any) -> None:
    """An untracked write around a shown checkbox refuses when edits cross both ends of a range bookmark."""
    text = doc.getText()
    reset_body(doc, ctx, "abcdef ")
    clear_bookmarks(doc)
    insert_form_field(doc, text.getEnd(), "checkbox")
    text.insertString(text.getEnd(), " ghijkl", False)

    bm_start = text.createTextCursor()
    bm_start.gotoStart(False)
    bm_start.goRight(3, False)
    bm_end = text.createTextCursor()
    bm_end.gotoStart(False)
    bm_end.goRight(12, False)
    add_range_bookmark(doc, text, bm_start, bm_end, "BM")

    def _whole_cursor() -> Any:
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        return cur

    orig_portions = merged_portions(body_paragraphs(text)[0])
    assert doc.getBookmarks().getByName("BM").getAnchor().getString() == "def  ghi"

    doc.setPropertyValue("RecordChanges", False)
    try:
        with EditReviewSession(doc, ctx, enabled=False) as session:
            record_preserve_replace(session, doc, _whole_cursor(), "abXYef ☐ ghZWkl", False)
        raise AssertionError("Expected OBJECT_IN_REPLACE_RANGE")
    except ToolExecutionError as exc:
        assert exc.code == "OBJECT_IN_REPLACE_RANGE", exc.code

    assert merged_portions(body_paragraphs(text)[0]) == orig_portions
    assert doc.getBookmarks().getByName("BM").getAnchor().getString() == "def  ghi"

    with EditReviewSession(doc, ctx, enabled=False) as session:
        record_preserve_replace(session, doc, _whole_cursor(), "abXYef ☐ ghijkl", False)
    after_para = body_paragraphs(text)[0]
    after_portions = merged_portions(after_para)
    assert after_para.getString() == "abXYef  ghijkl", after_para.getString()
    assert ("TextFieldStartEnd", "☐") in after_portions, after_portions
    assert doc.getBookmarks().getByName("BM").getAnchor().getString() == "Yef  ghi", (
        doc.getBookmarks().getByName("BM").getAnchor().getString()
    )


@native_test
@with_native_doc("writer", reuse=False)
def test_record_preserve_replace_refuses_unanchored_ballot_box_uno(ctx: Any, doc: Any) -> None:
    """A ballot box that cannot be anchored (extra ballot or cross-paragraph move) refuses OBJECT_IN_REPLACE_RANGE in both modes."""
    text = doc.getText()

    def _whole_cursor() -> Any:
        cur = text.createTextCursor()
        cur.gotoStart(False)
        cur.gotoEnd(True)
        return cur

    cases = [
        ("extra-ballot", None, "Deliver ☐ ☐"),
        ("cross-para", "Now", "Deliver\n☐ Now"),
    ]
    for label, extra_para, new_text in cases:
        for recording in (False, True):
            reset_body(doc, ctx, "")
            insert_form_field(doc, text.getEnd(), "checkbox")
            text.insertString(text.getEnd(), " Deliver", False)
            if extra_para is not None:
                text.insertControlCharacter(text.getEnd(), _PARAGRAPH_BREAK, False)
                text.insertString(text.getEnd(), extra_para, False)
            orig = [merged_portions(p) for p in body_paragraphs(text)]
            doc.setPropertyValue("RecordChanges", recording)
            try:
                with EditReviewSession(doc, ctx, enabled=False) as session:
                    record_preserve_replace(session, doc, _whole_cursor(), new_text, False)
                raise AssertionError(f"Expected OBJECT_IN_REPLACE_RANGE for {(label, recording)}")
            except ToolExecutionError as exc:
                assert exc.code == "OBJECT_IN_REPLACE_RANGE", (label, recording, exc.code)
            finally:
                doc.setPropertyValue("RecordChanges", False)
            assert list_redlines(doc) == [], (label, recording)
            assert [merged_portions(p) for p in body_paragraphs(text)] == orig, (label, recording)


@native_test
@with_native_doc("writer", reuse=False)
def test_untracked_whole_block_over_field_reports_kept_uno(ctx: Any, doc: Any) -> None:
    """An untracked whole-block replace over a paragraph holding a field and one text look reports kept."""
    reset_body(doc, ctx, "")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    text.insertString(cur, "Due on ", False)
    text.insertTextContent(cur, doc.createInstance("com.sun.star.text.textfield.PageNumber"), False)
    text.insertString(cur, " please", False)

    para_cur = text.createTextCursor()
    para_cur.gotoStartOfParagraph(False)
    para_cur.gotoEndOfParagraph(True)
    new_text = str(para_cur.getString()).replace("Due on", "Due by", 1)

    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        with EditReviewSession(doc, ctx, enabled=False) as session:
            outcome = record_preserve_replace(session, doc, para_cur, new_text, review=False)

    assert outcome == FORMATTING_KEPT, outcome
    para = body_paragraphs(text)[0]
    assert para.getString() == new_text, para.getString()
    portions = [
        (str(p.getPropertyValue("TextPortionType")), p)
        for p in iter_elements(para.createEnumeration())
    ]
    assert any(kind == "TextField" for kind, _p in portions), portions
    assert all(p.getPropertyValue("CharWeight") == 100.0 for kind, p in portions if kind == "Text"), portions
