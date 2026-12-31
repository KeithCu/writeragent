# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Streamed Writer selection edits: rewrite and append sessions, and the refusal
# when the selection touches a tracked change or a table.
import unittest
from unittest.mock import patch

from com.sun.star.awt.FontWeight import BOLD
from com.sun.star.style.ParagraphAdjust import CENTER
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER

from plugin.doc.text_helpers import (
    get_string_without_tracked_deletions,
    normalize_linebreaks,
    visible_range_text,
)
from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from plugin.writer.editselection import do_edit_selection
from plugin.writer.streamed_edit import (
    StreamedSelectionRefused,
    TrackedChangesInSelection,
    WriterStreamedAppendSession,
    WriterStreamedRewriteSession,
)
from tests.writer.doc_builders import (
    accept_all_changes,
    find_first,
    list_redlines,
    reject_all_changes,
    reset_body,
    seed_styled_body,
)
from tests.writer.roundtrip import snapshot


@native_test
@with_native_doc("writer")
def test_stream_chunk_and_finish_after_close_do_not_crash_uno(ctx, doc):
    from plugin.framework.errors import DocumentDisposedError, document_is_disposed
    from plugin.tests.testing_utils import TestingFactory

    closable = TestingFactory.create_native_doc(ctx, doc_type="writer", hidden=True)
    try:
        reset_body(closable, ctx, "Original text.")
        rng = find_first(closable, "Original text.")
        session = WriterStreamedRewriteSession(closable, rng, "Original text.", track_reviewable=True)
        session.append_chunk("2")
        TestingFactory.close_doc(closable)
        session.append_chunk(" more")
        assert session.last_write_error is None
        with unittest.TestCase().assertRaises(DocumentDisposedError):
            session.finish()
    finally:
        if not document_is_disposed(closable):
            TestingFactory.close_doc(closable)
    reset_body(doc, ctx, "Still alive.")
    assert find_first(doc, "Still alive.") is not None


@native_test
@with_native_doc("writer")
def test_refuse_tracked_insert_or_delete_blocks_interior_selection_uno(ctx, doc):
    from plugin.writer.streamed_edit import TrackedChangesInSelection, refuse_streamed_selection

    text = doc.getText()
    text.setString("ABCDE")
    del_cur = text.createTextCursor()
    del_cur.gotoStart(False)
    del_cur.goRight(1, False)
    del_cur.goRight(3, True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    inner_del = text.createTextCursor()
    inner_del.gotoStart(False)
    inner_del.goRight(2, False)
    inner_del.goRight(1, True)
    with unittest.TestCase().assertRaises(TrackedChangesInSelection):
        refuse_streamed_selection(doc, inner_del)
    assert text.getString() == "ABCDE"

    # Interior selection inside a tracked Insert.
    text.setString("StartEnd")
    ins_cur = text.createTextCursor()
    ins_cur.gotoStart(False)
    ins_cur.goRight(5, False)
    doc.setPropertyValue("RecordChanges", True)
    try:
        text.insertString(ins_cur, "INS", False)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    inner_ins = text.createTextCursor()
    inner_ins.gotoStart(False)
    inner_ins.goRight(6, False)
    inner_ins.goRight(1, True)
    with unittest.TestCase().assertRaises(TrackedChangesInSelection):
        refuse_streamed_selection(doc, inner_ins)
    assert text.getString() == "StartINSEnd"

    # Collapsed caret inside an Insert is not refused by refuse_streamed_selection.
    caret_ins = text.createTextCursor()
    caret_ins.gotoStart(False)
    caret_ins.goRight(6, False)
    refuse_streamed_selection(doc, caret_ins)


def _shape(doc):
    """Snapshot paragraph styles, adjustments, bold runs, and embedded object counts."""
    from plugin.framework.uno_context import enum_has_more

    paras = []
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if el.supportsService("com.sun.star.text.TextTable"):
            paras.append(("TABLE", el.getName(), 0, ()))
            continue
        bolds = []
        p_enum = el.createEnumeration()
        while enum_has_more(p_enum):
            part = p_enum.nextElement()
            if part.getPropertyValue("TextPortionType") == "Text":
                if part.getPropertyValue("CharWeight") == BOLD:
                    bolds.append(part.getString())
        paras.append((
            el.getString(),
            el.getPropertyValue("ParaStyleName"),
            el.getPropertyValue("ParaAdjust"),
            tuple(bolds),
        ))
    return {
        "paras": paras,
        "footnotes": doc.getFootnotes().getCount(),
        "fields": len(list(_iter_fields(doc))),
        "frames": doc.getTextFrames().getCount(),
        "bookmarks": doc.getBookmarks().getCount(),
        "tables": doc.getTextTables().getCount(),
    }


def _iter_fields(doc):
    from plugin.framework.uno_context import enum_has_more

    enum = doc.getTextFields().createEnumeration()
    while enum_has_more(enum):
        yield enum.nextElement()


def _redline_spans(doc):
    """Return ``(type, start, end, text)`` per redline; all proxies stay held until read (see ``list_redlines``)."""
    redlines = doc.getRedlines()
    held = [redlines.getByIndex(idx) for idx in range(redlines.getCount())]
    spans = []
    for rl in held:
        rs = rl.getPropertyValue("RedlineStart")
        re_end = rl.getPropertyValue("RedlineEnd")
        rcur = rs.getText().createTextCursorByRange(rs)
        rcur.gotoRange(re_end, True)
        spans.append((str(rl.getPropertyValue("RedlineType")), rs, re_end, rcur.getString()))
    return spans


def _build_multi_para(doc, ctx):
    reset_body(doc, ctx, "Intro para one.", "Second quote.", "Third para centered.", "Outro para.")
    text = doc.getText()
    c2 = find_first(doc, "Second quote.")
    assert c2 is not None
    c2.setPropertyValue("ParaStyleName", "Quotations")
    c3 = find_first(doc, "Third para centered.")
    assert c3 is not None
    c3.setPropertyValue("ParaAdjust", CENTER)
    bw = find_first(doc, "quote")
    assert bw is not None
    bw.setPropertyValue("CharWeight", BOLD)
    start = find_first(doc, "para one.")
    end = find_first(doc, "Third para")
    assert start is not None and end is not None
    rng = text.createTextCursorByRange(start.getStart())
    rng.gotoRange(end.getEnd(), True)
    return rng


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_multi_paragraph_reject_restores_uno(ctx, doc):
    for track_reviewable, rec in ((True, False), (False, True)):
        rng = _build_multi_para(doc, ctx)
        orig_shape = _shape(doc)
        doc.setPropertyValue("RecordChanges", rec)
        try:
            session = WriterStreamedRewriteSession(doc, rng, rng.getString(), track_reviewable=track_reviewable)
            session.append_chunk("Replaced ")
            session.append_chunk("span")
            assert session.finish() is None
            reject_all_changes(doc, ctx)
            assert _shape(doc) == orig_shape
        finally:
            doc.setPropertyValue("RecordChanges", False)

    # Compare Accept against untracked twin.
    rng_twin = _build_multi_para(doc, ctx)
    s_twin = WriterStreamedRewriteSession(doc, rng_twin, rng_twin.getString(), track_reviewable=False)
    s_twin.append_chunk("Replaced span")
    assert s_twin.finish() is None
    twin_text = doc.getText().getString()

    rng_acc = _build_multi_para(doc, ctx)
    s_acc = WriterStreamedRewriteSession(doc, rng_acc, rng_acc.getString(), track_reviewable=True)
    s_acc.append_chunk("Replaced span")
    assert s_acc.finish() is None
    accept_all_changes(doc, ctx)
    assert doc.getText().getString() == twin_text


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_objects_reject_restores_uno(ctx, doc):
    reset_body(doc, ctx, "Before link text bold after.")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(7, False)
    fn = doc.createInstance("com.sun.star.text.Footnote")
    fn.setLabel("1")
    text.insertTextContent(cur, fn, False)
    fld = doc.createInstance("com.sun.star.text.TextField.PageNumber")
    text.insertTextContent(cur, fld, False)
    fr = doc.createInstance("com.sun.star.text.TextFrame")
    fr.AnchorType = AS_CHARACTER
    fr.Width = 1000
    fr.Height = 500
    text.insertTextContent(cur, fr, False)
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.Name = "bm_obj"
    text.insertTextContent(cur, bm, False)
    ann = doc.createInstance("com.sun.star.text.TextField.Annotation")
    ann.Content = "note"
    text.insertTextContent(cur, ann, False)

    link_rng = find_first(doc, "link")
    assert link_rng is not None
    link_rng.setPropertyValue("HyperLinkURL", "https://example.org/")
    bold_rng = find_first(doc, "bold")
    assert bold_rng is not None
    bold_rng.setPropertyValue("CharWeight", BOLD)

    orig_shape = _shape(doc)
    sel = text.createTextCursor()
    sel.gotoStart(False)
    sel.gotoEnd(True)
    session = WriterStreamedRewriteSession(doc, sel, sel.getString(), track_reviewable=True)
    session.append_chunk("Clean text")
    assert session.finish() is None
    reject_all_changes(doc, ctx)
    assert _shape(doc) == orig_shape
    link_after = find_first(doc, "link")
    assert link_after is not None
    assert link_after.getPropertyValue("HyperLinkURL") == "https://example.org/"

    # Bold-run selection at paragraph start: Accept keeps bold like the untracked twin.
    reset_body(doc, ctx, "bold after.")
    b_sel = find_first(doc, "bold")
    assert b_sel is not None
    b_sel.setPropertyValue("CharWeight", BOLD)
    s_rec = WriterStreamedRewriteSession(doc, b_sel, b_sel.getString(), track_reviewable=True)
    s_rec.append_chunk("strong")
    assert s_rec.finish() is None
    accept_all_changes(doc, ctx)
    strong_rng = find_first(doc, "strong")
    assert strong_rng is not None
    rec_weight = strong_rng.getPropertyValue("CharWeight")

    reset_body(doc, ctx, "bold after.")
    bold_twin = find_first(doc, "bold")
    assert bold_twin is not None
    bold_twin.setPropertyValue("CharWeight", BOLD)
    s_twin = WriterStreamedRewriteSession(doc, bold_twin, bold_twin.getString(), track_reviewable=False)
    s_twin.append_chunk("strong")
    assert s_twin.finish() is None
    twin_rng = find_first(doc, "strong")
    assert twin_rng is not None
    assert rec_weight == BOLD and rec_weight == twin_rng.getPropertyValue("CharWeight")


@native_test
@with_native_doc("writer")
def test_streamed_append_never_writes_selection_uno(ctx, doc):
    for track_reviewable, rec in ((True, False), (False, True), (False, False)):
        rng = _build_multi_para(doc, ctx)
        orig_shape = _shape(doc)
        doc.setPropertyValue("RecordChanges", rec)
        try:
            session = WriterStreamedAppendSession(doc, rng, rng.getString(), track_reviewable=track_reviewable)
            session.append_chunk(" MORE")
            assert session.finish() is None
            assert "Third para MORE" in doc.getText().getString()
            if track_reviewable or rec:
                reject_all_changes(doc, ctx)
                assert _shape(doc) == orig_shape
            else:
                assert _shape(doc)["paras"][1][1] == "Quotations"
                assert _shape(doc)["paras"][1][3] == ("quote",)
        finally:
            doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_streamed_sessions_refuse_table_and_any_redline_uno(ctx, doc):
    from plugin.writer.streamed_edit import (
        TableInSelection,
        TrackedChangesInSelection,
    )

    reset_body(doc, ctx, "Before table", "After table")
    text = doc.getText()
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(2, 2)
    cur = find_first(doc, "After table")
    assert cur is not None
    text.insertTextContent(cur.getStart(), tbl, False)

    whole = text.createTextCursor()
    whole.gotoStart(False)
    whole.gotoEnd(True)
    undo_before = doc.getUndoManager().getAllUndoActionTitles()
    for cls in (WriterStreamedRewriteSession, WriterStreamedAppendSession):
        with unittest.TestCase().assertRaises(TableInSelection):
            cls(doc, whole, whole.getString(), track_reviewable=True)

    # Partial body selection spanning the table (non-whole-body range).
    before_hit = find_first(doc, "Before table")
    after_hit = find_first(doc, "After table")
    assert before_hit is not None and after_hit is not None
    span_cur = text.createTextCursorByRange(before_hit.getStart())
    span_cur.gotoRange(after_hit.getEnd(), True)
    for cls in (WriterStreamedRewriteSession, WriterStreamedAppendSession):
        with unittest.TestCase().assertRaises(TableInSelection):
            cls(doc, span_cur, span_cur.getString(), track_reviewable=True)

    assert doc.getTextTables().getCount() == 1
    assert doc.getUndoManager().getAllUndoActionTitles() == undo_before
    assert doc.getPropertyValue("RecordChanges") is False

    # Format redline inside selection is refused for both sessions.
    reset_body(doc, ctx, "Plain formatted text.")
    fmt = find_first(doc, "formatted")
    assert fmt is not None
    doc.setPropertyValue("RecordChanges", True)
    try:
        fmt.setPropertyValue("CharWeight", 150.0)
    finally:
        doc.setPropertyValue("RecordChanges", False)
    sel = text.createTextCursor()
    sel.gotoStart(False)
    sel.gotoEnd(True)
    for cls in (WriterStreamedRewriteSession, WriterStreamedAppendSession):
        with unittest.TestCase().assertRaises(TrackedChangesInSelection):
            cls(doc, sel, sel.getString())
    assert [r["type"] for r in list_redlines(doc)] == ["Format"]


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_preserve_breaks_untracked_uno(ctx, doc):
    reset_body(doc, ctx, "Old one.", "Old two.")
    text = doc.getText()
    sel = text.createTextCursor()
    sel.gotoStart(False)
    sel.gotoEnd(True)
    session = WriterStreamedRewriteSession(
        doc, sel, sel.getString(), track_reviewable=False, preserve_paragraph_breaks=True,
    )
    session.append_chunk("New one.\nNew two.\nNew three\nNew tail.")
    assert session.finish() is None
    assert [p[0] for p in _shape(doc)["paras"]] == ["New one.", "New two.", "New three", "New tail."]
    assert list_redlines(doc) == []
    doc.getUndoManager().undo()
    assert [p[0] for p in _shape(doc)["paras"]] == ["Old one.", "Old two."]


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_preserve_breaks_mid_document_uno(ctx, doc):
    reset_body(doc, ctx, "Intro para.", "Target one.", "Target two.", "Outro para.")
    start_hit = find_first(doc, "Target one.")
    end_hit = find_first(doc, "Target two.")
    assert start_hit is not None and end_hit is not None
    text = doc.getText()
    sel = text.createTextCursorByRange(start_hit.getStart())
    sel.gotoRange(end_hit.getEnd(), True)
    session = WriterStreamedRewriteSession(
        doc, sel, sel.getString(), track_reviewable=False, preserve_paragraph_breaks=True,
    )
    session.append_chunk("New one.\n\nNew two.\n\nNew three.")
    assert session.finish() is None
    assert [p[0] for p in _shape(doc)["paras"]] == [
        "Intro para.",
        "New one.",
        "New two.",
        "New three.",
        "Outro para.",
    ]
    doc.getUndoManager().undo()
    assert [p[0] for p in _shape(doc)["paras"]] == [
        "Intro para.",
        "Target one.",
        "Target two.",
        "Outro para.",
    ]


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_preserve_breaks_mid_document_recorded_uno(ctx, doc):
    text = doc.getText()

    def _run_rewrite(track_reviewable: bool, rec: bool) -> None:
        reset_body(doc, ctx, "Intro para.", "Target one.", "Target two.", "Outro para.")
        start_hit = find_first(doc, "Target one.")
        end_hit = find_first(doc, "Target two.")
        assert start_hit is not None and end_hit is not None
        sel = text.createTextCursorByRange(start_hit.getStart())
        sel.gotoRange(end_hit.getEnd(), True)
        doc.setPropertyValue("RecordChanges", rec)
        try:
            session = WriterStreamedRewriteSession(
                doc, sel, sel.getString(), track_reviewable=track_reviewable, preserve_paragraph_breaks=True,
            )
            session.append_chunk("New one.\n\nNew two.\n\nNew three.")
            assert session.finish() is None
        finally:
            doc.setPropertyValue("RecordChanges", False)

    for track_reviewable, rec in ((True, False), (False, True)):
        # Accept All keeps the new paragraphs between Intro and Outro.
        _run_rewrite(track_reviewable, rec)
        spans = _redline_spans(doc)
        inserts = [(rs, re_end, ins_text) for kind, rs, re_end, ins_text in spans if kind == "Insert"]
        deletes = [(ds, de_end, del_text) for kind, ds, de_end, del_text in spans if kind == "Delete"]
        assert len(inserts) == 1, f"Expected 1 Insert redline, got {len(inserts)}"
        assert len(deletes) >= 1

        intro = find_first(doc, "Intro para.")
        outro = find_first(doc, "Outro para.")
        assert intro is not None and outro is not None
        rs, re_end, ins_text = inserts[0]
        cmp_intro = text.compareRegionStarts(intro.getEnd(), rs)
        cmp_outro = text.compareRegionStarts(re_end, outro.getStart())
        assert cmp_intro == 1, f"Expected Insert after Intro para., got compareRegionStarts={cmp_intro}"
        assert cmp_outro == 1, f"Expected Insert before Outro para., got compareRegionStarts={cmp_outro}"
        assert "New one." in ins_text and "New two." in ins_text and "New three." in ins_text
        assert "Intro para." not in ins_text and "Outro para." not in ins_text

        del_combined = "".join(del_text for _, _, del_text in deletes)
        assert "Target one." in del_combined and "Target two." in del_combined
        for ds, de_end, _ in deletes:
            assert text.compareRegionStarts(re_end, ds) >= 0, "Expected Delete not before Insert end"
            assert text.compareRegionStarts(de_end, outro.getStart()) == 1, "Expected Delete before Outro para."

        accept_all_changes(doc, ctx)
        assert [p[0] for p in _shape(doc)["paras"]] == [
            "Intro para.",
            "New one.",
            "New two.",
            "New three.",
            "Outro para.",
        ]

        # Reject All restores the original paragraphs.
        _run_rewrite(track_reviewable, rec)
        reject_all_changes(doc, ctx)
        assert [p[0] for p in _shape(doc)["paras"]] == [
            "Intro para.",
            "Target one.",
            "Target two.",
            "Outro para.",
        ]


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_scaffold_only_output_leaves_document_uno(ctx, doc):
    for track_reviewable in (False, True):
        reset_body(doc, ctx, "Untouched text.")
        text = doc.getText()
        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        undo_before = doc.getUndoManager().getAllUndoActionTitles()
        session = WriterStreamedRewriteSession(doc, sel, sel.getString(), track_reviewable=track_reviewable)
        session.append_chunk("END OF ")
        session.append_chunk("DOCUMENT")
        assert session.finish() is None
        assert text.getString() == "Untouched text."
        assert list_redlines(doc) == []
        assert doc.getUndoManager().getAllUndoActionTitles() == undo_before


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_finish_with_no_chunks_leaves_document_uno(ctx, doc):
    """A rewrite with no replacement text never writes, and Undo stays usable."""
    for track_reviewable in (False, True):
        reset_body(doc, ctx, "Original")
        text = doc.getText()
        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        um = doc.getUndoManager()
        undo_before = um.getAllUndoActionTitles()

        session = WriterStreamedRewriteSession(doc, sel, "Original", track_reviewable=track_reviewable)
        assert text.getString() == "Original"
        assert list_redlines(doc) == []

        assert session.finish() is None
        assert text.getString() == "Original"
        assert list_redlines(doc) == []
        assert um.getAllUndoActionTitles() == undo_before
        assert um.isRedoPossible() is False
        # An undo group left open makes undo() raise UndoContextNotClosedException.
        assert um.isUndoPossible()
        um.undo()


def _insert_at_end_of(doc, needle, extra):
    hit = find_first(doc, needle)
    assert hit is not None
    cur = doc.getText().createTextCursorByRange(hit.getEnd())
    doc.getText().insertString(cur, extra, False)


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_no_output_keeps_user_typing_uno(ctx, doc):
    """Typing outside the selection during a rewrite with no output stays in the document."""
    for finish_via in ("finish", "abort"):
        reset_body(doc, ctx, "Before. Original text. After.")
        sel = find_first(doc, "Original text.")
        assert sel is not None
        session = WriterStreamedRewriteSession(doc, sel, sel.getString(), track_reviewable=False)
        _insert_at_end_of(doc, "After.", " USER")
        if finish_via == "finish":
            assert session.finish() is None
        else:
            session.abort_and_restore()
        assert doc.getText().getString() == "Before. Original text. After. USER"
        assert list_redlines(doc) == []


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_selection_edited_before_first_chunk_is_kept_uno(ctx, doc):
    """A selection the user edits before the first chunk is refused, and abort keeps that edit."""
    reset_body(doc, ctx, "Before. Original text. After.")
    sel = find_first(doc, "Original text.")
    assert sel is not None
    session = WriterStreamedRewriteSession(doc, sel, sel.getString(), track_reviewable=False)
    inner = find_first(doc, "Original")
    assert inner is not None
    cur = doc.getText().createTextCursorByRange(inner.getEnd())
    doc.getText().insertString(cur, " USER", False)
    with unittest.TestCase().assertRaises(StreamedSelectionRefused):
        session.append_chunk("New text.")
    session.abort_and_restore()
    assert "Original USER text." in doc.getText().getString()
    assert "New text." not in doc.getText().getString()

    reset_body(doc, ctx, "Before. Original text. After.")
    sel = find_first(doc, "Original text.")
    assert sel is not None
    session = WriterStreamedRewriteSession(doc, sel, sel.getString(), track_reviewable=False)
    fmt = find_first(doc, "Original")
    assert fmt is not None
    doc.setPropertyValue("RecordChanges", True)
    try:
        fmt.setPropertyValue("CharWeight", BOLD)
    finally:
        doc.setPropertyValue("RecordChanges", False)
    with unittest.TestCase().assertRaises(TrackedChangesInSelection):
        session.append_chunk("New text.")
    session.abort_and_restore()
    kept = find_first(doc, "Original")
    assert kept is not None
    assert kept.getPropertyValue("CharWeight") == BOLD
    assert "Original text." in doc.getText().getString()
    assert "New text." not in doc.getText().getString()


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_first_chunk_after_close_is_dropped_uno(ctx, doc):
    from plugin.framework.errors import DocumentDisposedError, document_is_disposed

    for track_reviewable in (False, True):
        closable = TestingFactory.create_native_doc(ctx, doc_type="writer", hidden=True)
        try:
            reset_body(closable, ctx, "Original text.")
            rng = find_first(closable, "Original text.")
            session = WriterStreamedRewriteSession(
                closable, rng, "Original text.", track_reviewable=track_reviewable,
            )
            TestingFactory.close_doc(closable)
            session.append_chunk("New")
            assert session.last_write_error is None
            with unittest.TestCase().assertRaises(DocumentDisposedError):
                session.finish()
        finally:
            if not document_is_disposed(closable):
                TestingFactory.close_doc(closable)
    reset_body(doc, ctx, "Still alive.")
    assert find_first(doc, "Still alive.") is not None


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_record_on_before_first_chunk_stays_untracked_uno(ctx, doc):
    """Turning Record on during the wait must not record the untracked clear."""
    reset_body(doc, ctx, "Before. Original text. After.")
    sel = find_first(doc, "Original text.")
    assert sel is not None
    session = WriterStreamedRewriteSession(doc, sel, sel.getString(), track_reviewable=False)
    doc.setPropertyValue("RecordChanges", True)
    try:
        session.append_chunk("New ")
        session.append_chunk("text.")
        assert session.finish() is None
        assert doc.getText().getString() == "Before. New text. After."
        assert list_redlines(doc) == []
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Before. New text. After."
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_user_typing_midstream_is_recorded_uno(ctx, doc):
    from plugin.writer.review_scan import is_agent_token

    reset_body(doc, ctx, "Target line.", "Outro para.")
    text = doc.getText()
    sel = find_first(doc, "Target line.")
    assert sel is not None
    doc.setPropertyValue("RecordChanges", True)
    try:
        session = WriterStreamedRewriteSession(doc, sel, sel.getString(), track_reviewable=False)
        session.append_chunk("First ")
        assert doc.getPropertyValue("RecordChanges") is True
        end_cur = text.createTextCursor()
        end_cur.gotoEnd(False)
        text.insertString(end_cur, " USERTYPED", False)
        session.append_chunk("Second")
        assert session.finish() is None
        assert "Outro para. USERTYPED" in text.getString()
        insert_texts = [span_text for kind, _, _, span_text in _redline_spans(doc) if kind == "Insert"]
        assert " USERTYPED" in insert_texts
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # Review Record + user toggles Record on mid-stream: stays on, one agent token, Reject restores.
    reset_body(doc, ctx, "Target line.", "Outro para.")
    sel2 = find_first(doc, "Target line.")
    assert sel2 is not None
    session2 = WriterStreamedRewriteSession(doc, sel2, sel2.getString(), track_reviewable=True)
    session2.append_chunk("One ")
    doc.setPropertyValue("RecordChanges", True)
    try:
        session2.append_chunk("Two")
        assert session2.finish() is None
        assert doc.getPropertyValue("RecordChanges") is True
        redlines = list_redlines(doc)
        comments = {r["RedlineComment"] for r in redlines}
        assert len(comments) == 1 and all(is_agent_token(c) for c in comments)
        reject_all_changes(doc, ctx)
        assert [p[0] for p in _shape(doc)["paras"]] == ["Target line.", "Outro para."]
    finally:
        doc.setPropertyValue("RecordChanges", False)


@native_test
@with_native_doc("writer")
def test_streamed_rewrite_abort_clears_redo_uno(ctx, doc):
    reset_body(doc, ctx, "Original text.")
    text = doc.getText()
    sel = text.createTextCursor()
    sel.gotoStart(False)
    sel.gotoEnd(True)
    session = WriterStreamedRewriteSession(doc, sel, sel.getString(), track_reviewable=True)
    session.append_chunk("One ")
    session.append_chunk("Two")
    session.abort_and_restore()
    assert text.getString() == "Original text."
    assert doc.getUndoManager().isRedoPossible() is False


@native_test
def test_writer_streamed_rewrite_session_collapses_chunked_edit(ctx):
    with TestingFactory.native_doc(ctx, "writer") as doc:
        text = doc.getText()
        cursor = text.createTextCursor()
        text.insertString(cursor, "Alpha Beta", False)

        doc.setPropertyValue("RecordChanges", True)
        cursor.gotoStart(False)
        cursor.goRight(6, False)
        cursor.goRight(4, True)

        session = WriterStreamedRewriteSession(doc, cursor, "Beta")
        session.append_chunk("Ga")
        session.append_chunk("mma")
        warning = session.finish()

        assert warning is None

        full_range = text.createTextCursor()
        full_range.gotoStart(False)
        full_range.gotoEnd(True)
        assert get_string_without_tracked_deletions(full_range) == "Alpha Gamma"

        redlines = doc.getRedlines().createEnumeration()
        count = 0
        while enum_has_more(redlines):
            redlines.nextElement()
            count += 1
        assert 1 <= count <= 2, f"Expected one clean replacement, got {count} redlines"

        um = doc.getUndoManager()
        assert um.isUndoPossible()
        um.undo()
        full_range_undo = text.createTextCursor()
        full_range_undo.gotoStart(False)
        full_range_undo.gotoEnd(True)
        assert get_string_without_tracked_deletions(full_range_undo) == "Alpha Beta"


def _run_whole_doc_slash(
    ctx, doc, instruction: str, model_output: str, *, track_reviewable: bool = False,
) -> tuple[list[str], list[str]]:
    """Run ``do_edit_selection`` with no selection and a mocked LLM stream."""
    doc.CurrentController.getViewCursor().gotoStart(False)
    prompts: list[str] = []
    messages: list[str] = []

    def fake_stream(
        _ctx, _client, prompt, _sys, _max_tokens, apply_chunk, on_done, _on_error, **_kw
    ) -> None:
        prompts.append(prompt)
        apply_chunk(model_output)
        on_done()

    with (
        patch("plugin.writer.editselection.create_validated_client", return_value=object()),
        patch("plugin.writer.editselection.update_lru_history"),
        patch("plugin.writer.editselection.review_recording_enabled", return_value=track_reviewable),
        patch(
            "plugin.writer.editselection.get_config",
            side_effect=lambda key: 100 if "tokens" in key else "sys",
        ),
        patch("plugin.writer.editselection.stream_completion", side_effect=fake_stream),
        patch(
            "plugin.writer.editselection.msgbox",
            side_effect=lambda _ctx, _title, text: messages.append(text),
        ),
    ):
        do_edit_selection(
            ctx,
            doc,
            preset_instruction=instruction,
            allow_whole_document=True,
        )
    return prompts, messages


@native_test
@with_native_doc("writer")
def test_whole_doc_slash_rewrite_keeps_blank_paragraphs_uno(ctx, doc):
    cases = [
        (
            "proofread_scrolly_shape",
            "Fix spelling, grammar, and punctuation only. Do not change style, tone, or meaning.",
            ["Title", "", "Para 1", "", "Para 2", "", "Para 3", "", "Para 4", "", "Para 5"],
            "Title\n\nPara 1.\n\nPara 2.\n\nPara 3.\n\nPara 4.\n\nPara 5.",
            ["Title", "", "Para 1.", "", "Para 2.", "", "Para 3.", "", "Para 4.", "", "Para 5."],
        ),
        (
            "shorten_leading_blank",
            "Make the text shorter while preserving the meaning.",
            ["", "Para 1", "Para 2"],
            "\nShort 1\nShort 2",
            ["", "Short 1", "Short 2"],
        ),
        (
            "expand_trailing_blank",
            "Expand the text with more detail and clarity.",
            ["Para 1", "Para 2", ""],
            "Expanded 1\nExpanded 2\n",
            ["Expanded 1", "Expanded 2", ""],
        ),
        (
            "tone_consecutive_blanks",
            "Rewrite the text to match this tone or style: formal",
            ["Para 1", "", "", "Para 2"],
            "Formal 1\n\n\nFormal 2",
            ["Formal 1", "", "", "Formal 2"],
        ),
        (
            "no_blanks_still_collapses_newline_runs",
            "Fix spelling, grammar, and punctuation only. Do not change style, tone, or meaning.",
            ["Para 1", "Para 2"],
            "New 1\n\nNew 2",
            ["New 1", "New 2"],
        ),
    ]
    for label, instruction, initial, model_output, expected in cases:
        reset_body(doc, ctx, *initial)
        prompts, messages = _run_whole_doc_slash(ctx, doc, instruction, model_output)
        assert messages == [], f"{label}: unexpected msgbox {messages}"
        assert len(prompts) == 1, f"{label}: expected 1 stream call"
        actual = [p[0] for p in _shape(doc)["paras"]]
        assert actual == expected, f"{label}: expected {expected!r}, got {actual!r}"


@native_test
@with_native_doc("writer")
def test_whole_doc_slash_rewrite_recorded_keeps_blank_paragraphs_uno(ctx, doc):
    initial = ["Title", "", "Para 1", "", "Para 2"]
    model_output = "Title\n\nPara 1.\n\nPara 2."
    expected = ["Title", "", "Para 1.", "", "Para 2."]
    instruction = "Fix spelling, grammar, and punctuation only. Do not change style, tone, or meaning."

    reset_body(doc, ctx, *initial)
    _prompts, messages = _run_whole_doc_slash(
        ctx, doc, instruction, model_output, track_reviewable=True,
    )
    assert messages == []
    assert list_redlines(doc) != []
    accept_all_changes(doc, ctx)
    assert [p[0] for p in _shape(doc)["paras"]] == expected

    reset_body(doc, ctx, *initial)
    _prompts, messages = _run_whole_doc_slash(
        ctx, doc, instruction, model_output, track_reviewable=True,
    )
    assert messages == []
    reject_all_changes(doc, ctx)
    assert [p[0] for p in _shape(doc)["paras"]] == initial


@native_test
@with_native_doc("writer")
def test_whole_doc_slash_rewrite_roundtrip_snapshot_uno(ctx, doc):
    instruction = "Fix spelling, grammar, and punctuation only. Do not change style, tone, or meaning."

    seed_styled_body(
        doc,
        [
            ("Heading 1", "Chapter One"),
            ("Heading 1", ""),
            ("Heading 1", "Chapter Two"),
            ("Standard", "Tail paragraph."),
        ],
    )
    before_heading = snapshot(doc)
    cursor = doc.getText().createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    heading_text = normalize_linebreaks(visible_range_text(doc, cursor))
    _prompts, messages = _run_whole_doc_slash(ctx, doc, instruction, heading_text)
    assert messages == []
    assert [p["text"] for p in snapshot(doc)["body"]] == [p["text"] for p in before_heading["body"]]

    reset_body(doc, ctx, "One", "", "Three")
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        enum.nextElement().setPropertyValue("NumberingStyleName", "List 1")
    before_list = snapshot(doc)
    cursor = doc.getText().createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    list_text = normalize_linebreaks(visible_range_text(doc, cursor))
    _prompts, messages = _run_whole_doc_slash(ctx, doc, instruction, list_text)
    assert messages == []
    assert [p["text"] for p in snapshot(doc)["body"]] == [p["text"] for p in before_list["body"]]
