"""Live UNO tests for footnote/endnote deletion and pinned-selection insertion.

The deletion tests run ``FootnotesDelete`` on a live document and check both the
supplier and the visible body text. One test pins the underlying anchor-clear
mechanism under change recording.
"""

from pathlib import Path
import tempfile

import uno
from com.sun.star.awt.FontSlant import ITALIC, NONE as SLANT_NONE
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

from plugin.doc.compound_undo import undo_titles
from plugin.doc.text_helpers import iter_elements
from plugin.framework.config import get_config, save
from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    TestingFactory,
    native_writer_tool_context,
    pinned_writer_tool_context,
    with_native_doc,
)
from plugin.writer import review_authors, write_report
from plugin.writer.replace_refusals import OWN_FORMAT_CHANGE_WARNING
from plugin.writer.specialized.footnotes import (
    FootnotesDelete,
    FootnotesEdit,
    FootnotesInsert,
    FootnotesSettingsGet,
    FootnotesSettingsUpdate,
)
from tests.writer.corpus_fixture import field, para, run, write_docx
from tests.writer.doc_builders import (
    accept_all_changes,
    add_range_bookmark,
    clear_bookmarks,
    insert_form_field,
    list_redline_types,
    list_redlines,
    merged_portions,
    portion_types,
    recording_as,
    reject_all_changes,
    review_mode,
)


def _insert_note(doc, note_type, text):
    """Mirror FootnotesInsert.execute: create, insert at end, set text."""
    service_name = "com.sun.star.text.Footnote" if note_type == "footnote" else "com.sun.star.text.Endnote"
    note = doc.createInstance(service_name)
    cursor = doc.getText().createTextCursor()
    cursor.gotoEnd(False)
    doc.getText().insertTextContent(cursor, note, False)
    note.setString(text)
    return note


def _supplier(doc, note_type):
    return doc.getFootnotes() if note_type == "footnote" else doc.getEndnotes()


def _body_text(doc):
    return doc.getText().getString()


def _assert_single_note_deleted(doc, note_type):
    """Shared assertions: one fresh note was deleted -- supplier empty, the
    reference-mark character gone from the body (a single note's mark is the
    deterministic "1" for footnotes / "i" for endnotes)."""
    assert _supplier(doc, note_type).getCount() == 0, "note must leave the supplier"
    assert _body_text(doc) == "probe text ", f"reference mark must vanish from body, got {_body_text(doc)!r}"


def _delete_first_note(doc, ctx, note_type):
    res = FootnotesDelete().execute(native_writer_tool_context(doc, ctx), note=note_type, index=0)
    assert res["status"] == "ok", res
    assert "tracked" not in res, res


@native_test
@with_native_doc("writer")
def test_footnote_delete_clears_supplier(ctx, doc):
    """FootnotesDelete clears a footnote and its reference mark."""
    doc.getText().setString("probe text ")
    _insert_note(doc, "footnote", "note body")
    assert _supplier(doc, "footnote").getCount() == 1
    assert _body_text(doc) == "probe text 1"

    _delete_first_note(doc, ctx, "footnote")

    _assert_single_note_deleted(doc, "footnote")


@native_test
@with_native_doc("writer")
def test_endnote_delete_clears_supplier(ctx, doc):
    """FootnotesDelete clears an endnote and its reference mark."""
    doc.getText().setString("probe text ")
    _insert_note(doc, "endnote", "note body")
    assert _supplier(doc, "endnote").getCount() == 1
    assert _body_text(doc) == "probe text i"

    _delete_first_note(doc, ctx, "endnote")

    _assert_single_note_deleted(doc, "endnote")


@native_test
@with_native_doc("writer")
def test_delete_one_of_two_keeps_the_other(ctx, doc):
    """Deletion is surgical: the surviving note and its mark are untouched."""
    doc.getText().setString("probe text ")
    _insert_note(doc, "footnote", "first")
    _insert_note(doc, "footnote", "second")
    assert _body_text(doc) == "probe text 12"

    _delete_first_note(doc, ctx, "footnote")

    assert _supplier(doc, "footnote").getCount() == 1, "the other note must survive"
    survivor = _supplier(doc, "footnote").getByIndex(0)
    assert survivor.getString() == "second"
    # The surviving note renumbers to 1 after the first is removed.
    assert _body_text(doc) == "probe text 1"


@native_test
@with_native_doc("writer")
def test_anchor_delete_records_redline_when_recording_on(ctx, doc):
    """With RecordChanges on, the anchor-clear records a tracked deletion and the
    note survives until the change is rejected/accepted (never silently dropped)."""
    doc.getText().setString("probe text ")
    note = _insert_note(doc, "footnote", "note body")

    doc.setPropertyValue("RecordChanges", True)
    try:
        note.getAnchor().setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    # The footnote is still there, only marked for deletion.
    assert _supplier(doc, "footnote").getCount() == 1, "note must survive as a tracked deletion"

    redlines = list_redline_types(doc)
    assert "Delete" in redlines, f"anchor-clear under RecordChanges must record a Delete redline, got {redlines}"

    # Reject the tracked deletion: the note (and its mark) come back.
    reject_all_changes(doc, ctx)
    assert _supplier(doc, "footnote").getCount() == 1
    assert _body_text(doc) == "probe text 1", f"reject must restore the mark, got {_body_text(doc)!r}"


@native_test
@with_native_doc("writer")
def test_delete_tool_reports_a_tracked_deletion(ctx, doc):
    doc.getText().setString("probe text ")
    _insert_note(doc, "footnote", "note body")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = FootnotesDelete().execute(native_writer_tool_context(doc, ctx), note="footnote", index=0)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    assert res["status"] == "ok"
    assert res.get("tracked") is True
    assert res.get("pending_review") is True
    assert "review_mode" not in res
    assert "marked for deletion" in res["message"]
    assert list_redline_types(doc) == ["Delete"]
    assert _supplier(doc, "footnote").getCount() == 1


@native_test
@with_native_doc("writer")
def test_footnote_insert_uses_pinned_selection_uno(ctx, doc):
    from plugin.writer.specialized.footnotes import FootnotesInsert

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Alpha beta gamma", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Second para", False)
    sd = doc.createSearchDescriptor()
    sd.SearchString = "beta"
    found = doc.findFirst(sd)
    assert found is not None
    controller = doc.getCurrentController()
    controller.select(found)

    tctx = pinned_writer_tool_context(doc, ctx)
    controller.getViewCursor().gotoEnd(False)

    res = FootnotesInsert().execute(tctx, note="footnote", text="Pinned note")
    assert res["status"] == "ok", res
    assert doc.getFootnotes().getCount() == 1

    anchor = doc.getFootnotes().getByIndex(0).getAnchor()
    before = anchor.getText().createTextCursorByRange(anchor.getStart())
    before.gotoStart(True)
    assert before.getString() == "Alpha beta"
    assert "Second para" in text.getString()


@native_test
@with_native_doc("writer")
def test_footnote_delete_in_record_mode_is_a_tagged_agent_change_uno(ctx, doc):
    doc.getText().setString("probe text ")
    _insert_note(doc, "footnote", "note body")
    assert doc.getPropertyValue("RecordChanges") is False

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        res = FootnotesDelete().execute(native_writer_tool_context(doc, ctx), note="footnote", index=0)
    finally:
        save({"doc.agent_edit_review_mode": prev})

    assert res["status"] == "ok", res
    assert res.get("tracked") is True
    assert res.get("pending_review") is True
    assert res.get("review_mode") == "record"
    assert _supplier(doc, "footnote").getCount() == 1
    rls = list_redlines(doc)
    assert len(rls) == 1
    assert rls[0]["type"] == "Delete"
    assert rls[0]["RedlineAuthor"] == "WriterAgent"
    assert rls[0]["RedlineComment"].startswith("wa-review:")
    assert doc.getPropertyValue("RecordChanges") is False

    reject_all_changes(doc, ctx)
    assert _body_text(doc) == "probe text 1"


@native_test
@with_native_doc("writer")
def test_footnote_insert_in_record_mode_rejects_to_no_note_uno(ctx, doc):
    doc.getText().setString("probe text ")
    doc.getCurrentController().getViewCursor().gotoEnd(False)

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        res = FootnotesInsert().execute(
            native_writer_tool_context(doc, ctx),
            note="footnote",
            text="inserted note",
            occurrence=0,
        )
    finally:
        save({"doc.agent_edit_review_mode": prev})

    assert res["status"] == "ok", res
    assert res.get("tracked") is True
    rls = list_redlines(doc)
    assert rls and all(rl["RedlineAuthor"] == "WriterAgent" for rl in rls), rls

    reject_all_changes(doc, ctx)
    assert _supplier(doc, "footnote").getCount() == 0
    assert _body_text(doc) == "probe text "


@native_test
@with_native_doc("writer")
def test_footnote_edit_text_and_label_in_record_mode_uno(ctx, doc):
    """The text change is tracked, so the label warning must not turn the result into tracked: false."""
    doc.getText().setString("probe text ")
    note = _insert_note(doc, "footnote", "old body")

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        res = FootnotesEdit().execute(
            native_writer_tool_context(doc, ctx),
            note="footnote",
            index=0,
            text="new body",
            label="*",
        )
    finally:
        save({"doc.agent_edit_review_mode": prev})

    assert res["status"] == "ok", res
    assert res.get("tracked") is True
    assert res.get("pending_review") is True
    assert "custom mark" in res.get("warning", "")

    reject_all_changes(doc, ctx)
    assert note.getString() == "old body"
    assert note.getLabel() == "*"


@native_test
@with_native_doc("writer")
def test_footnote_insert_and_edit_off_mode_no_tracked_or_warning_uno(ctx, doc):
    doc.getText().setString("probe text ")
    doc.getCurrentController().getViewCursor().gotoEnd(False)
    assert doc.getPropertyValue("RecordChanges") is False

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        tctx = native_writer_tool_context(doc, ctx)
        ins_res = FootnotesInsert().execute(
            tctx,
            note="footnote",
            text="plain note",
            occurrence=0,
        )
        edit_res = FootnotesEdit().execute(
            tctx,
            note="footnote",
            index=0,
            text="updated note",
            label="*",
        )
    finally:
        save({"doc.agent_edit_review_mode": prev})

    for res in (ins_res, edit_res):
        assert res["status"] == "ok", res
        assert "tracked" not in res, res
        assert "pending_review" not in res, res
        assert "warning" not in res, res


@native_test
@with_native_doc("writer")
def test_footnote_list_hides_tracked_deletion_uno(ctx, doc):
    from plugin.writer.specialized.footnotes import FootnotesList

    doc.getText().setString("Body ")
    note = _insert_note(doc, "footnote", "note velha nova")
    cur = note.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(len("note "), False)
    cur.goRight(len("velha "), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    res = FootnotesList().execute(native_writer_tool_context(doc, ctx), note="footnote")
    assert res["status"] == "ok", res
    assert res["notes"][0]["text"] == "note nova"


@native_test
@with_native_doc("writer")
def test_footnote_list_flags_note_with_struck_mark_uno(ctx, doc):
    """A note whose mark sits in a pending deletion is flagged pending_deletion; a live note is not."""
    from plugin.tests.testing_utils import TestingFactory

    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    text.setString("")
    cur = text.createTextCursor()
    for word in ("KEEP", "GONE"):
        text.insertString(cur, " %s" % word, False)
        note = doc.createInstance("com.sun.star.text.Footnote")
        text.insertTextContent(cur, note, False)
        note.setString("NOTE-%s body" % word)
    # The footnote mark is one character: strike " GONE" and the mark after it.
    struck = text.createTextCursorByRange(text.getEnd())
    struck.goLeft(len(" GONE") + 1, True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        struck.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    res = TestingFactory.execute_tool(doc, ctx, "footnote_list", {"note": "footnote"}, doc_type="writer")
    assert [(n["text"], n.get("pending_deletion", False)) for n in res["notes"]] == [
        ("NOTE-KEEP body", False), ("NOTE-GONE body", True)], res


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_refuses_unrecorded_rewrite_over_pending_changes_uno(ctx, doc):
    from plugin.writer import review_authors
    from plugin.writer.specialized.footnotes import FootnotesList

    doc.getText().setString("Body ")
    note = _insert_note(doc, "footnote", "Foot keeps FOOTDEL word end.")

    prev_author = review_authors.begin(ctx)
    review_authors.set_office_author(ctx, "Alice")
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur = note.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("Foot keeps "), False)
        cur.goRight(len("FOOTDEL "), True)
        cur.setString("")

        ins = note.createTextCursor()
        ins.gotoEnd(False)
        note.insertString(ins, " FOOTINS", False)
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prev_author)

    prev_mode = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        tctx = native_writer_tool_context(doc, ctx)
        listed = FootnotesList().execute(tctx, note="footnote")
        assert listed["status"] == "ok", listed

        before_note = note.getString()
        refused = FootnotesEdit().execute(
            tctx, note="footnote", index=0, text="Changed note"
        )
        assert refused.get("status") == "error", refused
        assert refused.get("code") == "MATCH_CROSSES_DELETION", refused
        assert note.getString() == before_note

        label_ok = FootnotesEdit().execute(tctx, note="footnote", index=0, label="*")
        assert label_ok.get("status") == "ok", label_ok

        doc.setPropertyValue("RecordChanges", True)
        try:
            rec_ok = FootnotesEdit().execute(tctx, note="footnote", index=0, text="New note")
            assert rec_ok.get("status") == "ok", rec_ok
            assert rec_ok.get("tracked") is True, rec_ok
        finally:
            doc.setPropertyValue("RecordChanges", False)

        reject_all_changes(doc, ctx)
        assert note.getString() == "Foot keeps FOOTDEL word end."
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({"doc.agent_edit_review_mode": prev_mode})


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_insert_is_one_undo_step_with_review_off_uno(ctx, doc):
    """With review Off, one Undo removes the footnote and its text, with or without the user's recording."""
    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "off"})
    try:
        for user_records in (False, True):
            doc.getText().setString("probe text ")
            doc.getCurrentController().getViewCursor().gotoEnd(False)
            doc.setPropertyValue("RecordChanges", user_records)
            try:
                res = FootnotesInsert().execute(native_writer_tool_context(doc, ctx), note="footnote", text="note body")
            finally:
                doc.setPropertyValue("RecordChanges", False)
            assert res["status"] == "ok", res
            assert _supplier(doc, "footnote").getCount() == 1
            doc.getUndoManager().undo()

            assert _supplier(doc, "footnote").getCount() == 0, user_records
            assert _body_text(doc) == "probe text ", user_records
            assert doc.getRedlines().getCount() == 0, user_records
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_refuses_rich_content_and_keeps_noop_uno(ctx, doc):
    """footnote_edit keeps a no-op unchanged and refuses editing notes with more than plain text."""
    from plugin.framework.uno_context import enum_has_more
    from plugin.writer.specialized.footnotes import FootnotesList

    text = doc.getText()
    text.setString("Body ")
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    fn = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(cur, fn, False)
    fn_cur = fn.createTextCursor()
    fn.insertString(fn_cur, "See ", False)
    fn_cur.gotoEnd(False)
    fn_cur.setPropertyValue("CharWeight", 150.0)
    fn.insertString(fn_cur, "Smith", False)
    fn_cur.gotoEnd(False)
    fn_cur.setPropertyValue("CharWeight", 100.0)
    fn.insertControlCharacter(fn_cur, PARAGRAPH_BREAK, False)
    fn.insertString(fn_cur, "Second paragraph.", False)

    tctx = native_writer_tool_context(doc, ctx)
    listed = FootnotesList().execute(tctx, note="footnote")
    assert listed["status"] == "ok", listed
    noop = FootnotesEdit().execute(tctx, note="footnote", index=0, text=listed["notes"][0]["text"])
    assert noop["status"] == "ok", noop

    paras = []
    e = fn.createEnumeration()
    while enum_has_more(e):
        paras.append(e.nextElement())
    assert len(paras) == 2

    refused = FootnotesEdit().execute(tctx, note="footnote", index=0, text="Flattened")
    assert refused["status"] == "error", refused
    assert refused["code"] == "RICH_CONTENT_NOT_SUPPORTED", refused
    assert "more than plain text" in refused["message"], refused
    paras_after = []
    e2 = fn.createEnumeration()
    while enum_has_more(e2):
        paras_after.append(e2.nextElement())
    assert len(paras_after) == 2


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_label_only_with_unchanged_text_and_pending_changes_uno(ctx, doc):
    """footnote_edit allows updating label when text matches the note's live text over pending changes."""
    from plugin.writer.specialized.footnotes import FootnotesList

    doc.setPropertyValue("RecordChanges", False)
    doc.getText().setString("Body ")
    fn = _insert_note(doc, "footnote", "Note text")
    cur = fn.createTextCursor()
    cur.gotoEnd(False)
    doc.setPropertyValue("RecordChanges", True)
    try:
        fn.insertString(cur, " added", False)
    finally:
        doc.setPropertyValue("RecordChanges", False)

    redlines_before = doc.getRedlines().getCount()
    tctx = native_writer_tool_context(doc, ctx)
    listed = FootnotesList().execute(tctx, note="footnote")
    assert listed["status"] == "ok", listed
    live_text = listed["notes"][0]["text"]

    res = FootnotesEdit().execute(
        tctx,
        note="footnote",
        index=0,
        text=live_text,
        label="*",
    )
    assert res["status"] == "ok", res
    assert fn.getLabel() == "*"
    assert doc.getRedlines().getCount() == redlines_before


def _word_run(text: str, rpr: str = "") -> str:
    return (
        f'<w:r><w:rPr>{rpr}'
        '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:cs="Times New Roman"/>'
        '<w:sz w:val="18"/><w:szCs w:val="18"/></w:rPr>'
        f'<w:t xml:space="preserve">{text}</w:t></w:r>'
    )


def _write_word_notes(path: Path) -> None:
    """Write a Word-style .docx holding formatted, field, two-paragraph, and hyperlink footnotes."""
    body = (
        para(
            '<w:bookmarkStart w:id="50" w:name="_Ref1"/>'
            + run("Definitions")
            + '<w:bookmarkEnd w:id="50"/>',
            "Heading1",
        )
        + para(
            run("Notes")
            + "".join(f'<w:r><w:footnoteReference w:id="{nid}"/></w:r>' for nid in (2, 3, 4, 5))
            + run(".")
        )
    )
    separators = (
        '<w:footnote w:type="separator" w:id="0"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
        '<w:footnote w:type="continuationSeparator" w:id="1"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
    )
    ref = '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr><w:footnoteRef/></w:r>'
    footnotes = (
        separators
        + f'<w:footnote w:id="2"><w:p>{ref}'
        + _word_run(" See ")
        + _word_run("Smith v. Jones", "<w:i/>")
        + _word_run(", 123 F.3d 456 (1999).")
        + "</w:p></w:footnote>"
        + f'<w:footnote w:id="3"><w:p>{ref}'
        + _word_run(" See clause ")
        + field("REF _Ref1 \\h", _word_run("Definitions"))
        + _word_run(".")
        + "</w:p></w:footnote>"
        + f'<w:footnote w:id="4"><w:p>{ref}'
        + _word_run(" First paragraph.")
        + "</w:p><w:p>"
        + _word_run("Second paragraph.")
        + "</w:p></w:footnote>"
        + f'<w:footnote w:id="5"><w:p>{ref}'
        + _word_run(" Available at ")
        + '<w:hyperlink w:anchor="_Ref1">'
        + _word_run("the definitions")
        + "</w:hyperlink>"
        + _word_run(".")
        + "</w:p></w:footnote>"
    )
    write_docx(path, body, notes={"footnotes": footnotes})


def _runs(note) -> list[tuple[str, str, float, bool]]:
    """Return (text, CharFontName, CharHeight, is_italic) for every non-empty Text portion."""
    out: list[tuple[str, str, float, bool]] = []
    p_enum = note.createEnumeration()
    while enum_has_more(p_enum):
        para_el = p_enum.nextElement()
        r_enum = para_el.createEnumeration()
        while enum_has_more(r_enum):
            portion = r_enum.nextElement()
            if portion.TextPortionType != "Text":
                continue
            text = portion.getString()
            if not text:
                continue
            out.append(
                (
                    text,
                    portion.getPropertyValue("CharFontName"),
                    portion.getPropertyValue("CharHeight"),
                    portion.getPropertyValue("CharPosture").value == "ITALIC",
                )
            )
    return out


@native_test
def test_footnote_edit_keeps_word_note_formatting_uno(ctx):
    """footnote_edit preserves Word direct fonts, sizes, and italics across untracked and recorded modes."""
    original = " See Smith v. Jones, 123 F.3d 456 (1999)."
    edited = " See Smith v. Jones, 123 F.3d 456 (2001)."
    before_runs = [
        (" See ", "Times New Roman", 9.0, False),
        ("Smith v. Jones", "Times New Roman", 9.0, True),
        (", 123 F.3d 456 (1999).", "Times New Roman", 9.0, False),
    ]
    after_runs = [
        (" See ", "Times New Roman", 9.0, False),
        ("Smith v. Jones", "Times New Roman", 9.0, True),
        (", 123 F.3d 456 (2001).", "Times New Roman", 9.0, False),
    ]

    # A skipped close_doc on Windows leaves the last copy locked.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        # On Windows TestingFactory.close_doc can leave the previous Writer open. Its system
        # file lock makes a second load of the same file read-only (SfxMedium::LockOrigFileOnDemand,
        # sfx2/source/doc/docfile.cxx), which disables Reject All, so each open gets its own file.
        path_off = Path(folder) / "word_notes_off.docx"
        _write_word_notes(path_off)
        with review_mode("off"):
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path_off)), reuse=False) as doc:
                doc.setPropertyValue("RecordChanges", False)
                note = doc.getFootnotes().getByIndex(0)
                assert _runs(note) == before_runs
                res = FootnotesEdit().execute(
                    native_writer_tool_context(doc, ctx), note="footnote", index=0, text=edited
                )
                assert res["status"] == "ok", res
                assert "tracked" not in res, res
                assert _runs(note) == after_runs
                doc.getUndoManager().undo()
                assert note.getString() == original
                assert _runs(note) == before_runs

        path_rec = Path(folder) / "word_notes_rec.docx"
        _write_word_notes(path_rec)
        with review_mode("off"):
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path_rec)), reuse=False) as doc:
                note = doc.getFootnotes().getByIndex(0)
                doc.setPropertyValue("RecordChanges", True)
                try:
                    res = FootnotesEdit().execute(
                        native_writer_tool_context(doc, ctx), note="footnote", index=0, text=edited
                    )
                finally:
                    doc.setPropertyValue("RecordChanges", False)
                assert res["status"] == "ok", res
                assert res.get("tracked") is True, res
                assert note.getString() == " See Smith v. Jones, 123 F.3d 456 (1999).(2001)."
                reject_all_changes(doc, ctx)
                assert note.getString() == original
                assert _runs(note) == before_runs

        path_review = Path(folder) / "word_notes_review.docx"
        _write_word_notes(path_review)
        with review_mode("record"):
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path_review)), reuse=False) as doc:
                note = doc.getFootnotes().getByIndex(0)
                res = FootnotesEdit().execute(
                    native_writer_tool_context(doc, ctx), note="footnote", index=0, text=edited
                )
                assert res["status"] == "ok", res
                assert res.get("tracked") is True, res
                accept_all_changes(doc, ctx)
                assert _runs(note) == after_runs


@native_test
def test_footnote_edit_refuses_word_note_with_field_link_or_two_paragraphs_uno(ctx):
    """footnote_edit refuses fields, links, multi-paragraph notes, and untracked multi-run rewrites; recorded rewrites warn."""
    # A skipped close_doc on Windows leaves the last copy locked.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "word_notes_refusals.docx"
        _write_word_notes(path)
        with review_mode("off"):
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
                doc.setPropertyValue("RecordChanges", False)
                tctx = native_writer_tool_context(doc, ctx)
                notes = doc.getFootnotes()

                for idx, label in ((1, "field"), (2, "multiple paragraphs"), (3, "hyperlink")):
                    note = notes.getByIndex(idx)
                    before_text = note.getString()
                    res = FootnotesEdit().execute(tctx, note="footnote", index=idx, text="Changed.")
                    assert res["status"] == "error", (idx, res)
                    assert res["code"] == "RICH_CONTENT_NOT_SUPPORTED", (idx, res)
                    assert label in res["message"], (idx, res)
                    assert note.getString() == before_text

                note0 = notes.getByIndex(0)
                before_text0 = note0.getString()
                before_runs0 = _runs(note0)
                undo_before = doc.getUndoManager().getAllUndoActionTitles()
                refused = FootnotesEdit().execute(
                    tctx, note="footnote", index=0, text="Completely different note."
                )
                assert refused["status"] == "error", refused
                assert refused["code"] == "RICH_CONTENT_NOT_SUPPORTED", refused
                assert note0.getString() == before_text0
                assert _runs(note0) == before_runs0
                assert doc.getUndoManager().getAllUndoActionTitles() == undo_before

                doc.setPropertyValue("RecordChanges", True)
                try:
                    recorded = FootnotesEdit().execute(
                        tctx, note="footnote", index=0, text="Completely different note."
                    )
                finally:
                    doc.setPropertyValue("RecordChanges", False)
                assert recorded["status"] == "ok", recorded
                assert recorded.get("tracked") is True, recorded
                assert write_report.FLATTENED_WARNING in recorded["message"], recorded
                accept_all_changes(doc, ctx)
                assert note0.getString() == "Completely different note."


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_refuses_other_authors_format_change_uno(ctx, doc):
    """While recording, footnote_edit refuses a note carrying another author's pending Format redline."""
    doc.getText().setString("probe text ")
    note = _insert_note(doc, "footnote", "Smith v Jones 1999 ruling")

    cur = note.createTextCursor()
    cur.goRight(14, False)
    cur.goRight(4, True)
    assert cur.getString() == "1999"
    with recording_as(doc, ctx, author="Bob"):
        cur.setPropertyValue("CharPosture", ITALIC)

    redlines_before = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]
    assert redlines_before == [("Format", "Bob")], redlines_before

    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("record"):
        res = FootnotesEdit().execute(
            tctx, note="footnote", index=0, text="Smith v Jones 2001 ruling", label="*"
        )
        assert res["status"] == "error", res
        assert res["code"] == "MATCH_CROSSES_FORMAT_CHANGE", res
        assert note.getString() == "Smith v Jones 1999 ruling"
        assert note.getLabel() == ""
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        res_off = FootnotesEdit().execute(
            tctx, note="footnote", index=0, text="Smith v Jones 2001 ruling"
        )
        assert res_off["status"] == "error", res_off
        assert res_off["code"] == "MATCH_CROSSES_FORMAT_CHANGE", res_off
        assert note.getString() == "Smith v Jones 1999 ruling"
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

        doc.setPropertyValue("RecordChanges", True)
        try:
            res_user = FootnotesEdit().execute(
                tctx, note="footnote", index=0, text="Smith v Jones 2001 ruling"
            )
        finally:
            doc.setPropertyValue("RecordChanges", False)
        assert res_user["status"] == "error", res_user
        assert res_user["code"] == "MATCH_CROSSES_FORMAT_CHANGE", res_user
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

    reject_all_changes(doc, ctx)
    assert note.getString() == "Smith v Jones 1999 ruling"
    after_cur = note.createTextCursor()
    after_cur.goRight(14, False)
    after_cur.goRight(4, True)
    assert after_cur.getString() == "1999"
    assert after_cur.getPropertyValue("CharPosture") == SLANT_NONE


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_over_own_format_change_flags_style_unreviewed_uno(ctx, doc):
    """Over the agent's own pending Format redline, footnote_edit goes ahead with style_unreviewed and a warning."""
    doc.getText().setString("probe text ")
    note = _insert_note(doc, "footnote", "Smith v Jones 1999 ruling")

    cur = note.createTextCursor()
    cur.goRight(14, False)
    cur.goRight(4, True)
    assert cur.getString() == "1999"
    with recording_as(doc, ctx, review_authors.INSERT_AUTHOR):
        cur.setPropertyValue("CharWeight", 150.0)

    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("record"):
        res = FootnotesEdit().execute(
            tctx, note="footnote", index=0, text="Smith v Jones 2001 ruling"
        )
    assert res.get("status") == "ok", res
    assert res.get("style_unreviewed") is True, res
    assert OWN_FORMAT_CHANGE_WARNING in res.get("warnings", []), res


_NOTE_NUMBER_STYLES = (
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
    '<w:style w:type="character" w:default="1" w:styleId="DefaultParagraphFont"><w:name w:val="Default Paragraph Font"/></w:style>'
    '<w:style w:type="character" w:styleId="FootnoteReference"><w:name w:val="footnote reference"/>'
    '<w:rPr><w:vertAlign w:val="superscript"/></w:rPr></w:style>'
)


def _write_note_number_space_notes(path: Path) -> None:
    """Notes whose space or tab after the note number carries Word's "footnote reference" style."""
    body = para(run("Notes") + "".join(f'<w:r><w:footnoteReference w:id="{nid}"/></w:r>' for nid in (2, 3, 4)) + run("."))
    separators = (
        '<w:footnote w:type="separator" w:id="0"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
        '<w:footnote w:type="continuationSeparator" w:id="1"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
    )
    styled = '<w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr>'
    ref = f"<w:r>{styled}<w:footnoteRef/></w:r>"
    footnotes = (
        separators
        + f'<w:footnote w:id="2"><w:p>{ref}<w:r>{styled}<w:t xml:space="preserve"> </w:t></w:r>{run("Smith v Jones 1999.")}</w:p></w:footnote>'
        + f'<w:footnote w:id="3"><w:p><w:r>{styled}<w:footnoteRef/><w:tab/></w:r>{run("Tabbed note.")}</w:p></w:footnote>'
        + f'<w:footnote w:id="4"><w:p>{ref}<w:r>{styled}<w:t xml:space="preserve"> See</w:t></w:r>{run(" Smith.")}</w:p></w:footnote>'
    )
    write_docx(path, body, notes={"footnotes": footnotes}, styles=_NOTE_NUMBER_STYLES)


def _note_portions(note) -> list[tuple[str, str, float]]:
    """``(text, CharStyleName, CharEscapement)`` for every non-empty Text portion of *note*."""
    out: list[tuple[str, str, float]] = []
    for para_el in iter_elements(note.createEnumeration()):
        for portion in iter_elements(para_el.createEnumeration()):
            if portion.TextPortionType == "Text" and portion.getString():
                out.append((portion.getString(), portion.CharStyleName, portion.CharEscapement))
    return out


@native_test
def test_footnote_edit_word_note_number_space_uno(ctx):
    """The space or tab Word styles as the note number does not block footnote_edit, and new words stay unstyled."""
    # A skipped close_doc on Windows leaves the last copy locked.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path_off = Path(folder) / "note_number_off.docx"
        _write_note_number_space_notes(path_off)
        with review_mode("off"):
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path_off)), reuse=False) as doc:
                doc.setPropertyValue("RecordChanges", False)
                tctx = native_writer_tool_context(doc, ctx)
                notes = doc.getFootnotes()
                note_a, note_b, note_c = (notes.getByIndex(i) for i in range(3))
                assert _note_portions(note_a)[0][:2] == (" ", "Footnote Symbol")

                def edit(index, text):
                    return FootnotesEdit().execute(tctx, note="footnote", index=index, text=text)

                res = edit(0, " Smith v Jones 2001.")
                assert res["status"] == "ok", res
                assert note_a.getString() == " Smith v Jones 2001."

                res = edit(0, " See Smith v Jones 2001.")
                assert res["status"] == "ok", res
                portions = _note_portions(note_a)
                assert portions[0][:2] == (" ", "Footnote Symbol"), portions
                assert portions[1][0].startswith("See ") and portions[1][1:] == ("", 0), portions

                res = edit(1, "\tSee Tabbed note.")
                assert res["status"] == "ok", res
                portions = _note_portions(note_b)
                assert portions[0][:2] == ("\t", "Footnote Symbol"), portions
                assert portions[1][0].startswith("See ") and portions[1][1:] == ("", 0), portions

                res = edit(2, " See Smith. Also.")
                assert res["status"] == "error", res
                assert res["code"] == "RICH_CONTENT_NOT_SUPPORTED", res
                assert "a character style" in res["message"], res
                assert note_c.getString() == " See Smith."

        path_rec = Path(folder) / "note_number_rec.docx"
        _write_note_number_space_notes(path_rec)
        with review_mode("off"):
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path_rec)), reuse=False) as doc:
                note = doc.getFootnotes().getByIndex(0)
                doc.setPropertyValue("RecordChanges", True)
                try:
                    res = FootnotesEdit().execute(
                        native_writer_tool_context(doc, ctx), note="footnote", index=0, text=" Cf. Smith v Jones 2001."
                    )
                finally:
                    doc.setPropertyValue("RecordChanges", False)
                assert res["status"] == "ok", res
                assert res.get("tracked") is True, res
                cf = [p for p in _note_portions(note) if p[0].startswith("Cf. ")]
                assert cf and cf[0][1:] == ("", 0), _note_portions(note)
                reject_all_changes(doc, ctx)
                assert note.getString() == " Smith v Jones 1999."
                assert _note_portions(note)[0][:2] == (" ", "Footnote Symbol")


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_beside_other_authors_format_change_uno(ctx, doc):
    """footnote_edit edits words away from another author's pending Format redline and keeps that redline."""
    doc.getText().setString("probe text ")
    note = _insert_note(doc, "footnote", "Smith v Jones 1999 ruling")

    cur = note.createTextCursor()
    cur.goRight(5, True)
    assert cur.getString() == "Smith"
    with recording_as(doc, ctx, author="Bob"):
        cur.setPropertyValue("CharPosture", ITALIC)
    redlines_before = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]
    assert redlines_before == [("Format", "Bob")], redlines_before

    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)
        res = FootnotesEdit().execute(tctx, note="footnote", index=0, text="Smith v Jones 2001 ruling")
        assert res["status"] == "ok", res
        assert note.getString() == "Smith v Jones 2001 ruling"
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

    with review_mode("record"):
        res = FootnotesEdit().execute(tctx, note="footnote", index=0, text="Smith v Jones 2001 decision")
        assert res["status"] == "ok", res
        assert res.get("tracked") is True, res
        assert ("Format", "Bob") in [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]

    reject_all_changes(doc, ctx)
    assert note.getString() == "Smith v Jones 2001 ruling"
    after_cur = note.createTextCursor()
    after_cur.goRight(5, True)
    assert after_cur.getString() == "Smith"
    assert after_cur.getPropertyValue("CharPosture") == SLANT_NONE


@native_test
def test_search_insert_after_word_note_number_space_uno(ctx):
    """apply_content target='search' after Word's styled leading space keeps inserted words unstyled."""
    from plugin.writer.apply_document_content import ApplyDocumentContent

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "search_note_space.docx"
        _write_note_number_space_notes(path)
        with review_mode("off"):
            with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as doc:
                doc.setPropertyValue("RecordChanges", False)
                tctx = native_writer_tool_context(doc, ctx)
                note = doc.getFootnotes().getByIndex(0)

                res = ApplyDocumentContent().execute(
                    tctx, target="search", old_content="Smith", content="See Smith"
                )
                assert res["status"] == "ok", res
                portions = _note_portions(note)
                assert portions[0][:2] == (" ", "Footnote Symbol"), portions
                assert portions[1][0].startswith("See ") and portions[1][1:] == ("", 0), portions

                doc.setPropertyValue("RecordChanges", True)
                try:
                    res_rec = ApplyDocumentContent().execute(
                        tctx, target="search", old_content="See", content="Cf. See"
                    )
                finally:
                    doc.setPropertyValue("RecordChanges", False)
                assert res_rec["status"] == "ok", res_rec
                cf = [p for p in _note_portions(note) if p[0].startswith("Cf. ")]
                assert cf and cf[0][1:] == ("", 0), _note_portions(note)
                reject_all_changes(doc, ctx)
                assert note.getString() == " See Smith v Jones 1999."
                assert _note_portions(note)[0][:2] == (" ", "Footnote Symbol")

                # Note 2 has a pre-styled word ("See" in Footnote Symbol); editing elsewhere must keep it.
                note_pre = doc.getFootnotes().getByIndex(2)
                assert any(
                    p[0].lstrip().startswith("See") and p[1] == "Footnote Symbol" for p in _note_portions(note_pre)
                ), _note_portions(note_pre)
                res_pre = ApplyDocumentContent().execute(
                    tctx, target="search", old_content="Smith.", content="Jones."
                )
                assert res_pre["status"] == "ok", res_pre
                assert note_pre.getString() == " See Jones."
                assert any(
                    p[0].lstrip().startswith("See") and p[1] == "Footnote Symbol" for p in _note_portions(note_pre)
                ), _note_portions(note_pre)


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_beside_pending_changes_untracked_uno(ctx, doc):
    """With Track Changes off, footnote_edit allows edits beside pending changes and refuses overlapping ones."""
    doc.getText().setString("probe text ")
    note_del = _insert_note(doc, "footnote", "See Smith v Jones ruling")
    note_ins = _insert_note(doc, "footnote", "See Smith Jones ruling")

    with recording_as(doc, ctx, author="Bob"):
        cur = note_del.createTextCursor()
        cur.gotoStart(False)
        cur.goRight(len("See Smith "), False)
        cur.goRight(len("v "), True)
        assert cur.getString() == "v "
        cur.setString("")

        ins = note_ins.createTextCursor()
        ins.gotoEnd(False)
        note_ins.insertString(ins, " today", False)

    redlines_before = [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)]
    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)

        ok_del = FootnotesEdit().execute(
            tctx, note="footnote", index=0, text="Cf. Smith Jones ruling"
        )
        assert ok_del["status"] == "ok", ok_del
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

        ref_del = FootnotesEdit().execute(
            tctx, note="footnote", index=0, text="Entirely new note"
        )
        assert ref_del["status"] == "error" and ref_del["code"] == "MATCH_CROSSES_DELETION", ref_del

        ok_ins = FootnotesEdit().execute(
            tctx, note="footnote", index=1, text="Cf. Smith Jones ruling today"
        )
        assert ok_ins["status"] == "ok", ok_ins
        assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == redlines_before

        ref_ins = FootnotesEdit().execute(
            tctx, note="footnote", index=1, text="Cf. Smith Jones ruling tomorrow"
        )
        assert ref_ins["status"] == "error" and ref_ins["code"] == "MATCH_IN_PENDING_INSERTION", ref_ins

    reject_all_changes(doc, ctx)
    assert note_del.getString() == "Cf. Smith v Jones ruling"
    assert note_ins.getString() == "Cf. Smith Jones ruling"


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_untracked_rewrite_over_marks_uno(ctx, doc):
    """With Track Changes off, footnote_edit allows one-look rewrites over own-insertion or _GoBack marks and refuses bold splits."""
    doc.getText().setString("probe text ")
    clear_bookmarks(doc)
    note_own = _insert_note(doc, "footnote", "Smith v Jones ruling")
    note_bm = _insert_note(doc, "footnote", "Plain note words")
    note_bold = _insert_note(doc, "footnote", "Smith v Jones ruling")

    def _insert_own_end(note, text_to_add: str, *, bold: bool = False) -> None:
        cur = note.createTextCursor()
        cur.gotoEnd(False)
        with recording_as(doc, ctx, review_authors.INSERT_AUTHOR):
            if bold:
                cur.setPropertyValue("CharWeight", 150.0)
            note.insertString(cur, text_to_add, False)

    _insert_own_end(note_own, " 1999", bold=False)
    bm_cur = note_bm.createTextCursor()
    bm_cur.gotoStart(False)
    bm_cur.goRight(6, False)
    add_range_bookmark(doc, note_bm, bm_cur, bm_cur, "_GoBack")
    _insert_own_end(note_bold, " 1999", bold=True)

    # Guard: note_own really has a Redline portion and note_bm really has a Bookmark portion before the edit.
    own_para = next(iter_elements(note_own.createEnumeration()))
    assert any(kind == "Redline" for kind, _t in portion_types(own_para)), portion_types(own_para)
    bm_para = next(iter_elements(note_bm.createEnumeration()))
    assert any(kind == "Bookmark" for kind, _t in portion_types(bm_para)), portion_types(bm_para)

    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)

        res_own = FootnotesEdit().execute(
            tctx, note="footnote", index=0, text="Completely different note."
        )
        assert res_own["status"] == "ok", res_own
        assert note_own.getString() == "Completely different note."
        own_after = next(iter_elements(note_own.createEnumeration()))
        assert all(
            p.getPropertyValue("CharWeight") == 100.0
            for p in iter_elements(own_after.createEnumeration())
            if p.getPropertyValue("TextPortionType") == "Text"
        )

        res_bm = FootnotesEdit().execute(
            tctx, note="footnote", index=1, text="Completely different note."
        )
        assert res_bm["status"] == "ok", res_bm
        assert note_bm.getString() == "Completely different note."
        assert "_GoBack" in doc.getBookmarks().getElementNames()

        res_bold = FootnotesEdit().execute(
            tctx, note="footnote", index=2, text="Completely different note."
        )
        assert res_bold["status"] == "error", res_bold
        assert res_bold["code"] == "RICH_CONTENT_NOT_SUPPORTED", res_bold
        assert note_bold.getString() == "Smith v Jones ruling 1999"


def _insert_form_field_note(doc, prefix: str, kind: str, suffix: str):
    note = _insert_note(doc, "footnote", prefix)
    mark = insert_form_field(doc, note.getEnd(), kind)
    if suffix:
        note.insertString(note.getEnd(), suffix, False)
    return note, mark


def _first_note_portions(note):
    return merged_portions(next(iter_elements(note.createEnumeration())))


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_keeps_echoed_checkbox_and_dropdown_uno(ctx, doc):
    """With Track Changes off, footnote_edit keeps checkboxes and drop-downs (echoed or omitted) and refuses writes at or over a field and text form fields."""
    doc.getText().setString("Body ")
    note_cb, cb_mark = _insert_form_field_note(doc, "Agree ", "checkbox", " terms")
    note_dd, _dd_mark = _insert_form_field_note(doc, "Pick ", "dropdown", " now")
    note_ft, _ft_mark = _insert_form_field_note(doc, "Enter ", "formtext", " here")
    note_omit, _omit_mark = _insert_form_field_note(doc, "Agree ", "checkbox", " terms")

    tctx = native_writer_tool_context(doc, ctx)
    um = doc.getUndoManager()
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", False)

        titles_before_noop = tuple(um.getAllUndoActionTitles() or ())
        res_noop = FootnotesEdit().execute(tctx, note="footnote", index=0, text="Agree \u2610 terms")
        assert res_noop["status"] == "ok", res_noop
        assert tuple(um.getAllUndoActionTitles() or ()) == titles_before_noop
        assert _first_note_portions(note_cb) == [
            ("Text", "Agree "),
            ("TextFieldStartEnd", "\u2610"),
            ("Text", " terms"),
        ]

        res_cb = FootnotesEdit().execute(tctx, note="footnote", index=0, text="Agree \u2610 to all terms")
        assert res_cb["status"] == "ok", res_cb
        assert _first_note_portions(note_cb) == [
            ("Text", "Agree "),
            ("TextFieldStartEnd", "\u2610"),
            ("Text", " to all terms"),
        ]

        res_dd = FootnotesEdit().execute(tctx, note="footnote", index=1, text="Pick Yes right now")
        assert res_dd["status"] == "ok", res_dd
        assert _first_note_portions(note_dd) == [
            ("Text", "Pick "),
            ("TextFieldStartEnd", "Yes"),
            ("Text", " right now"),
        ]

        res_ballot = FootnotesEdit().execute(tctx, note="footnote", index=0, text="Agree \u2612 to all terms")
        assert res_ballot["status"] == "error", res_ballot
        assert res_ballot.get("code") == "OBJECT_IN_REPLACE_RANGE", res_ballot
        assert _first_note_portions(note_cb) == [
            ("Text", "Agree "),
            ("TextFieldStartEnd", "\u2610"),
            ("Text", " to all terms"),
        ]
        assert cb_mark.getPropertyValue("Checked") is False

        res_ft = FootnotesEdit().execute(tctx, note="footnote", index=2, text="Enter Goods today")
        assert res_ft["status"] == "error", res_ft
        assert res_ft.get("code") == "RICH_CONTENT_NOT_SUPPORTED", res_ft
        assert any(kind == "TextFieldStart" for kind, _s in _first_note_portions(note_ft))

        # Omitted-glyph path (the model leaves the checkbox out): writing at the field refuses,
        # while editing words beside it keeps the checkbox in place.
        res_at_field = FootnotesEdit().execute(tctx, note="footnote", index=3, text="Agree X terms")
        assert res_at_field["status"] == "error", res_at_field
        assert res_at_field.get("code") == "OBJECT_IN_REPLACE_RANGE", res_at_field
        assert _first_note_portions(note_omit) == [
            ("Text", "Agree "),
            ("TextFieldStartEnd", "\u2610"),
            ("Text", " terms"),
        ]

        res_omit = FootnotesEdit().execute(tctx, note="footnote", index=3, text="Agree  to all terms")
        assert res_omit["status"] == "ok", res_omit
        assert _first_note_portions(note_omit) == [
            ("Text", "Agree "),
            ("TextFieldStartEnd", "\u2610"),
            ("Text", " to all terms"),
        ]


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_records_around_echoed_checkbox_uno(ctx, doc):
    """While recording, footnote_edit records around an echoed checkbox so Reject restores and Accept keeps it."""
    doc.getText().setString("Body ")
    note_reject, _m0 = _insert_form_field_note(doc, "Agree ", "checkbox", " terms")
    note_accept, _m1 = _insert_form_field_note(doc, "Agree ", "checkbox", " terms")

    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", True)
        try:
            res_rej = FootnotesEdit().execute(
                tctx, note="footnote", index=0, text="Agree \u2610 to all terms"
            )
            assert res_rej["status"] == "ok", res_rej
            assert res_rej.get("tracked") is True, res_rej
        finally:
            doc.setPropertyValue("RecordChanges", False)

        reject_all_changes(doc, ctx)
        assert _first_note_portions(note_reject) == [
            ("Text", "Agree "),
            ("TextFieldStartEnd", "\u2610"),
            ("Text", " terms"),
        ]

        doc.setPropertyValue("RecordChanges", True)
        try:
            res_acc = FootnotesEdit().execute(
                tctx, note="footnote", index=1, text="Agree \u2610 to all terms"
            )
            assert res_acc["status"] == "ok", res_acc
            assert res_acc.get("tracked") is True, res_acc
        finally:
            doc.setPropertyValue("RecordChanges", False)

        accept_all_changes(doc, ctx)
        assert _first_note_portions(note_accept) == [
            ("Text", "Agree "),
            ("TextFieldStartEnd", "\u2610"),
            ("Text", " to all terms"),
        ]


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_edit_recorded_refuses_broad_rewrite_over_checkbox_uno(ctx, doc):
    """While recording, footnote_edit refuses a broad rewrite that would strike a checkbox and keeps surgical edits beside it."""
    doc.getText().setString("Body ")
    note_broad, _m0 = _insert_form_field_note(doc, "Agree ", "checkbox", " terms")
    note_omit, _m1 = _insert_form_field_note(doc, "Agree ", "checkbox", " terms")

    tctx = native_writer_tool_context(doc, ctx)
    with review_mode("off"):
        doc.setPropertyValue("RecordChanges", True)
        try:
            res_broad = FootnotesEdit().execute(
                tctx, note="footnote", index=0, text="The Buyer accepts all conditions"
            )
            assert res_broad["status"] == "error", res_broad
            assert res_broad.get("code") == "OBJECT_IN_REPLACE_RANGE", res_broad
            assert list_redlines(doc) == []
            assert _first_note_portions(note_broad) == [
                ("Text", "Agree "),
                ("TextFieldStartEnd", "\u2610"),
                ("Text", " terms"),
            ]

            res_omit = FootnotesEdit().execute(
                tctx, note="footnote", index=1, text="Agree  to all terms"
            )
            assert res_omit["status"] == "ok", res_omit
            assert res_omit.get("tracked") is True, res_omit
        finally:
            doc.setPropertyValue("RecordChanges", False)

        accept_all_changes(doc, ctx)
        assert _first_note_portions(note_omit) == [
            ("Text", "Agree "),
            ("TextFieldStartEnd", "\u2610"),
            ("Text", " to all terms"),
        ]


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_list_shows_checkboxes_and_dropdown_uno(ctx, doc):
    """footnote_list shows unchecked/checked checkbox glyphs and drop-down entries while hiding pending deletions."""
    from plugin.writer.specialized.footnotes import FootnotesList

    doc.getText().setString("Body ")
    _insert_form_field_note(doc, "Agree ", "checkbox", " terms")
    _note_checked, checked_mark = _insert_form_field_note(doc, "Agree ", "checkbox", " terms")
    checked_mark.setPropertyValue("Checked", True)
    _insert_form_field_note(doc, "Pick ", "dropdown", " now")
    note_del, _del_mark = _insert_form_field_note(doc, "Keep ", "checkbox", " old new")

    cur = note_del.createTextCursor()
    cur.gotoEnd(False)
    cur.goLeft(len("old new"), False)
    cur.goRight(len("old "), True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    res = FootnotesList().execute(native_writer_tool_context(doc, ctx), note="footnote")
    assert res["status"] == "ok", res
    assert [n["text"] for n in res["notes"]] == [
        "Agree \u2610 terms",
        "Agree \u2612 terms",
        "Pick Yes now",
        "Keep \u2610 new",
    ]


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_settings_start_at_one_based_and_validates_names_uno(ctx, doc):
    """StartAt is 1-based in get/update and an unknown property name leaves earlier properties untouched."""
    doc.getText().setString("Body ")
    tctx = native_writer_tool_context(doc, ctx)

    initial = FootnotesSettingsGet().execute(tctx, note="footnote")
    assert initial["status"] == "ok" and initial["settings"]["StartAt"] == 1, initial

    upd1 = FootnotesSettingsUpdate().execute(tctx, note="footnote", properties={"StartAt": 1})
    assert upd1["status"] == "ok", upd1
    ins = FootnotesInsert().execute(tctx, note="footnote", text="First note", insert_after="Body ", occurrence=0)
    assert ins["status"] == "ok", ins
    assert _body_text(doc) == "Body 1", repr(_body_text(doc))
    assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]["StartAt"] == 1

    upd5 = FootnotesSettingsUpdate().execute(tctx, note="footnote", properties={"StartAt": 5})
    assert upd5["status"] == "ok", upd5
    assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]["StartAt"] == 5
    assert _body_text(doc) == "Body 5", repr(_body_text(doc))

    bad = FootnotesSettingsUpdate().execute(tctx, note="footnote", properties={"Prefix": "[", "Nope": 3})
    assert bad["status"] == "error" and bad.get("code") == "INVALID_PARAM", bad
    assert bad["updated_properties"] == [], bad
    assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]["Prefix"] == ""


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_update_settings_is_one_undo_step_and_rolls_back_uno(ctx, doc):
    """footnote_update_settings groups multiple properties into one undo step and rolls back on failure."""
    tctx = native_writer_tool_context(doc, ctx)
    initial = FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]

    um = doc.getUndoManager()
    um.clear()
    res = FootnotesSettingsUpdate().execute(
        tctx,
        note="footnote",
        properties={"Prefix": "[", "Suffix": "]", "StartAt": 5},
    )
    assert res["status"] == "ok", res
    assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)

    um.undo()
    reverted = FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]
    assert reverted["Prefix"] == initial["Prefix"]
    assert reverted["Suffix"] == initial["Suffix"]
    assert reverted["StartAt"] == initial["StartAt"]

    um.clear()
    bad = FootnotesSettingsUpdate().execute(
        tctx,
        note="footnote",
        properties={"Prefix": "(", "NumberingType": -1},
    )
    assert bad["status"] == "error", bad
    assert bad["updated_properties"] == [], bad
    assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]["Prefix"] == initial["Prefix"]
    assert undo_titles(doc) == ()


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_update_settings_char_styles_undo_and_rollback_uno(ctx, doc):
    """CharStyleName and AnchorCharStyleName revert on Undo and on mid-batch rollback."""
    doc.getText().setString("Body ")
    _insert_note(doc, "footnote", "note body")
    tctx = native_writer_tool_context(doc, ctx)
    um = doc.getUndoManager()

    for prop_name, expected_default in (
        ("CharStyleName", "Footnote Symbol"),
        ("AnchorCharStyleName", "Footnote anchor"),
    ):
        before_settings = FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]
        assert before_settings[prop_name] == expected_default, before_settings

        um.clear()
        res = FootnotesSettingsUpdate().execute(tctx, note="footnote", properties={prop_name: "Emphasis"})
        assert res["status"] == "ok", res
        assert len(undo_titles(doc) or ()) == 1, undo_titles(doc)
        assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"][prop_name] == "Emphasis"

        um.undo()
        # Writing another setting re-reads the pool id on AnchorCharStyleName (where a bare
        # getPropertyValue right after Undo can still show the old name even if the pool id stayed).
        probe_set = FootnotesSettingsUpdate().execute(tctx, note="footnote", properties={"Prefix": "p"})
        assert probe_set["status"] == "ok", probe_set
        assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"][prop_name] == expected_default
        um.undo()

        # Rollback when a later property fails in the same call must also restore the style.
        um.clear()
        bad = FootnotesSettingsUpdate().execute(
            tctx,
            note="footnote",
            properties={"Prefix": "(", prop_name: "Emphasis", "NumberingType": -1},
        )
        assert bad["status"] == "error", bad
        assert bad["updated_properties"] == [], bad
        assert not bad["message"].rstrip().endswith(":"), bad["message"]
        assert undo_titles(doc) == ()

        probe_after_rb = FootnotesSettingsUpdate().execute(tctx, note="footnote", properties={"Prefix": "q"})
        assert probe_after_rb["status"] == "ok", probe_after_rb
        after_rb = FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]
        assert after_rb[prop_name] == expected_default, after_rb
        um.undo()
        assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]["Prefix"] == ""


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_update_settings_rejects_unknown_style_names_uno(ctx, doc):
    """Unknown style names fail upfront before any setting changes, naming the style and style_list."""
    tctx = native_writer_tool_context(doc, ctx)
    before = FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]

    for prop in ("CharStyleName", "AnchorCharStyleName", "ParaStyleName", "PageStyleName"):
        res = FootnotesSettingsUpdate().execute(
            tctx,
            note="footnote",
            properties={"Prefix": "[", prop: "No such"},
        )
        assert res["status"] == "error", (prop, res)
        assert res.get("code") == "STYLE_NOT_FOUND", (prop, res)
        assert res.get("updated_properties") == [], (prop, res)
        assert "No such" in res["message"], (prop, res)
        assert "style_list" in res["message"], (prop, res)
        after = FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]
        assert after["Prefix"] == before["Prefix"], (prop, after)
        assert after[prop] == before[prop], (prop, after)

    # Round-tripping the settings dict returned by footnote_get_settings (including "" for unset
    # styles) with a Prefix change succeeds for both footnote and endnote.
    for note_kind in ("footnote", "endnote"):
        got = FootnotesSettingsGet().execute(tctx, note=note_kind)["settings"]
        roundtrip = FootnotesSettingsUpdate().execute(
            tctx,
            note=note_kind,
            properties={**got, "Prefix": "["},
        )
        assert roundtrip["status"] == "ok", (note_kind, roundtrip)
        assert FootnotesSettingsGet().execute(tctx, note=note_kind)["settings"]["Prefix"] == "["
        # Reset Prefix so the checks below compare against "".
        assert FootnotesSettingsUpdate().execute(tctx, note=note_kind, properties={"Prefix": ""})["status"] == "ok"

    # A real style name still updates cleanly and reads back.
    ok_fn = FootnotesSettingsUpdate().execute(
        tctx,
        note="footnote",
        properties={"CharStyleName": "Emphasis", "ParaStyleName": "Standard"},
    )
    assert ok_fn["status"] == "ok", ok_fn
    after_fn = FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]
    assert after_fn["CharStyleName"] == "Emphasis", after_fn
    assert after_fn["ParaStyleName"] == "Standard", after_fn

    # Passing "" for a style that is already set is still refused because LibreOffice cannot clear it.
    bad_clear = FootnotesSettingsUpdate().execute(
        tctx,
        note="footnote",
        properties={"Prefix": "[", "CharStyleName": ""},
    )
    assert bad_clear["status"] == "error" and bad_clear.get("code") == "STYLE_NOT_FOUND", bad_clear
    assert bad_clear.get("updated_properties") == [], bad_clear
    assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]["Prefix"] == ""

    # CharacterStyles "Standard" and "No Character Style" are rejected upfront with a clear message.
    for root_name in ("Standard", "No Character Style"):
        bad_std = FootnotesSettingsUpdate().execute(
            tctx,
            note="footnote",
            properties={"Prefix": "[", "CharStyleName": root_name},
        )
        assert bad_std["status"] == "error" and bad_std.get("code") == "STYLE_NOT_FOUND", bad_std
        assert bad_std.get("updated_properties") == [], bad_std
        assert "root character style" in bad_std["message"] and "style_list" in bad_std["message"], bad_std
        assert "Did you mean" not in bad_std["message"], bad_std
        assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]["Prefix"] == ""

    # Setting both CharStyleName and AnchorCharStyleName to the same character style causes
    # LibreOffice to revert CharStyleName; post-write readback catches it and drops it from
    # updated_properties, whether both are changed together, the reset slot was sent unchanged,
    # or the reset slot was omitted (in either direction).
    for note_kind in ("footnote", "endnote"):
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as fresh:
            ftctx = native_writer_tool_context(fresh, ctx)
            same_style = FootnotesSettingsUpdate().execute(
                ftctx,
                note=note_kind,
                properties={"CharStyleName": "Strong Emphasis", "AnchorCharStyleName": "Strong Emphasis"},
            )
            assert same_style["status"] == "error" and same_style.get("code") == "STYLE_NOT_FOUND", (note_kind, same_style)
            assert same_style.get("updated_properties") == ["AnchorCharStyleName"], (note_kind, same_style)
            assert "CharStyleName" in same_style["message"] and "did not keep" in same_style["message"], same_style
            assert "serve only one" in same_style["message"], same_style
            assert "Did you mean" not in same_style["message"], same_style
            assert "style_list" in same_style["message"], same_style

    # Sent unchanged: CharStyleName is already "Emphasis", then AnchorCharStyleName is also set to "Emphasis".
    with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as fresh:
        ftctx = native_writer_tool_context(fresh, ctx)
        assert FootnotesSettingsUpdate().execute(ftctx, note="footnote", properties={"CharStyleName": "Emphasis"})["status"] == "ok"
        sent_unchanged = FootnotesSettingsUpdate().execute(
            ftctx,
            note="footnote",
            properties={"CharStyleName": "Emphasis", "AnchorCharStyleName": "Emphasis"},
        )
        assert sent_unchanged["status"] == "error" and sent_unchanged.get("code") == "STYLE_NOT_FOUND", sent_unchanged
        assert sent_unchanged.get("updated_properties") == ["AnchorCharStyleName"], sent_unchanged
        assert "CharStyleName" in sent_unchanged["message"] and "did not keep" in sent_unchanged["message"], sent_unchanged

    # Omitted slot in both directions: writing one character style resets the other already-set slot.
    for first_prop, second_prop in (("CharStyleName", "AnchorCharStyleName"), ("AnchorCharStyleName", "CharStyleName")):
        with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as fresh:
            ftctx = native_writer_tool_context(fresh, ctx)
            res_first = FootnotesSettingsUpdate().execute(ftctx, note="footnote", properties={first_prop: "Emphasis"})
            assert res_first["status"] == "ok", (first_prop, res_first)
            omitted = FootnotesSettingsUpdate().execute(ftctx, note="footnote", properties={second_prop: "Emphasis"})
            assert omitted["status"] == "error" and omitted.get("code") == "STYLE_NOT_FOUND", (first_prop, omitted)
            assert omitted.get("updated_properties") == [second_prop], (first_prop, omitted)
            assert first_prop in omitted["message"] and "did not keep" in omitted["message"], (first_prop, omitted)

    # Endnote settings enforce the same upfront check.
    bad_end = FootnotesSettingsUpdate().execute(
        tctx,
        note="endnote",
        properties={"Suffix": "]", "PageStyleName": "No such"},
    )
    assert bad_end["status"] == "error" and bad_end.get("code") == "STYLE_NOT_FOUND", bad_end
    assert bad_end.get("updated_properties") == [], bad_end
    assert "No such" in bad_end["message"] and "style_list" in bad_end["message"], bad_end
    assert FootnotesSettingsGet().execute(tctx, note="endnote")["settings"]["Suffix"] == ""


@native_test
@with_native_doc("writer", reuse=False)
def test_footnote_update_settings_rejects_cross_note_default_collisions_and_bad_types_uno(ctx, doc):
    """Cross-note and default-style collisions and wrong-typed/out-of-range settings fail upfront without mutating."""
    tctx = native_writer_tool_context(doc, ctx)
    assert FootnotesSettingsUpdate().execute(
        tctx,
        note="footnote",
        properties={"Prefix": "(", "Suffix": ")", "BeginNotice": "cont", "EndNotice": "cont"},
    )["status"] == "ok"
    assert FootnotesSettingsUpdate().execute(
        tctx,
        note="endnote",
        properties={"Prefix": "(", "Suffix": ")"},
    )["status"] == "ok"
    fn_before = FootnotesSettingsGet().execute(tctx, note="footnote")["settings"]
    en_before = FootnotesSettingsGet().execute(tctx, note="endnote")["settings"]

    # Cross-note default style collision: footnote CharStyleName -> "Endnote Symbol".
    cross = FootnotesSettingsUpdate().execute(
        tctx,
        note="footnote",
        properties={"Prefix": "[", "CharStyleName": "Endnote Symbol"},
    )
    assert cross["status"] == "error" and cross["code"] == "STYLE_NOT_FOUND", cross
    assert cross["updated_properties"] == [], cross
    assert "endnote" in cross["message"].lower(), cross
    assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"] == fn_before
    assert FootnotesSettingsGet().execute(tctx, note="endnote")["settings"] == en_before

    # Same-note default style collision: footnote CharStyleName -> "Footnote anchor" (with Prefix).
    default_col = FootnotesSettingsUpdate().execute(
        tctx,
        note="footnote",
        properties={"CharStyleName": "Footnote anchor", "Prefix": "["},
    )
    assert default_col["status"] == "error" and default_col["code"] == "STYLE_NOT_FOUND", default_col
    assert default_col["updated_properties"] == [], default_col
    assert "AnchorCharStyleName" in default_col["message"], default_col
    assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"] == fn_before

    # Wrong-typed and out-of-range settings fail upfront without mutating.
    for note_kind, bad_props in (
        ("footnote", {"Prefix": 5}),
        ("footnote", {"Suffix": None}),
        ("footnote", {"BeginNotice": True}),
        ("footnote", {"EndNotice": ["x"]}),
        ("endnote", {"Prefix": 5}),
        ("endnote", {"Suffix": None}),
        ("footnote", {"Prefix": "[", "NumberingType": "not_an_int"}),
        ("footnote", {"Prefix": "[", "NumberingType": True}),
        ("footnote", {"Prefix": "[", "NumberingType": 70000}),
        ("endnote", {"Prefix": "[", "NumberingType": -1}),
        ("endnote", {"Prefix": "[", "NumberingType": 70000}),
        ("footnote", {"Prefix": "[", "FootnoteCounting": "PER_PAGE"}),
        ("footnote", {"Prefix": "[", "FootnoteCounting": 7}),
        ("footnote", {"Prefix": "[", "FootnoteCounting": 70000}),
        ("footnote", {"Prefix": "[", "PositionEndOfDoc": "true"}),
    ):
        bad_type = FootnotesSettingsUpdate().execute(tctx, note=note_kind, properties=bad_props)
        assert bad_type["status"] == "error" and bad_type["code"] == "INVALID_PARAM", (note_kind, bad_props, bad_type)
        assert bad_type["updated_properties"] == [], (note_kind, bad_props, bad_type)
        assert FootnotesSettingsGet().execute(tctx, note="footnote")["settings"] == fn_before
        assert FootnotesSettingsGet().execute(tctx, note="endnote")["settings"] == en_before

    # Custom cross-note collision: endnote takes "Emphasis", then footnote tries "Emphasis".
    ok_en = FootnotesSettingsUpdate().execute(tctx, note="endnote", properties={"CharStyleName": "Emphasis"})
    assert ok_en["status"] == "ok", ok_en
    cross_custom = FootnotesSettingsUpdate().execute(tctx, note="footnote", properties={"CharStyleName": "Emphasis"})
    assert cross_custom["status"] == "error" and cross_custom["code"] == "STYLE_NOT_FOUND", cross_custom
    assert cross_custom["updated_properties"] == [], cross_custom
    assert FootnotesSettingsGet().execute(tctx, note="endnote")["settings"]["CharStyleName"] == "Emphasis"
