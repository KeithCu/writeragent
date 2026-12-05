# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# EditReviewSession: the centralized review story for agent edits. Covers: inert when
# disabled; recording + per-change RedlineComment tokens + author attribution + restore
# semantics; completion keyed to THIS session's tokens (user redlines don't block);
# per-change outcomes accepted/rejected/modified/pending; timeout; stop_checker;
# ShowChanges forced on.
import unittest

import uno
from com.sun.star.beans import UnknownPropertyException

from plugin.framework.uno_context import execute_dispatch
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from plugin.writer import review_authors
from plugin.writer.edit_review import EditReviewSession
from tests.writer.doc_builders import accept_all_changes, find_first, list_redlines, reject_all_changes, reset_body
from com.sun.star.awt.FontWeight import BOLD


def _replace_fn(doc, old, new):
    """A mutation callable: replace first occurrence of *old* with *new* (clean delete+insert)."""
    def fn():
        found = find_first(doc, old)
        assert found is not None, "mutation target %r not found" % old
        text = found.getText()
        c = text.createTextCursorByRange(found)
        c.setString("")
        text.insertString(c, new, False)
    return fn


def _resolve_at(doc, ctx, needle, accept):
    """Resolve the tracked change in *needle*'s paragraph, as a user would (select + native
    accept/reject dispatch). Local on purpose: this suite must not depend on the UI helpers."""
    f = find_first(doc, needle)
    assert f is not None, "resolve target %r not found" % needle
    text = f.getText()
    para = text.createTextCursorByRange(f.getStart())
    para.gotoStartOfParagraph(False)
    para.gotoEndOfParagraph(True)
    view_cursor = doc.getCurrentController().getViewCursor()
    view_cursor.gotoRange(para.getStart(), False)
    view_cursor.gotoRange(para.getEnd(), True)
    command = ".uno:AcceptTrackedChange" if accept else ".uno:RejectTrackedChange"
    execute_dispatch(ctx, doc.getCurrentController(), command)


@native_test
@with_native_doc("writer")
def test_disabled_session_is_inert_uno(ctx, doc):
    reset_body(doc, ctx, "Alpha paragraph.")
    with EditReviewSession(doc, ctx, enabled=False) as session:
        session.record_mutation(_replace_fn(doc, "Alpha paragraph.", "Alpha edited."))
    assert list_redlines(doc) == [], "disabled session must not record redlines"
    assert find_first(doc, "Alpha edited.") is not None, "edit applied directly"
    result = session.wait_for_review(timeout=0.1)
    assert result == {"complete": True, "timed_out": False, "changes": []}, result


@native_test
@with_native_doc("writer")
def test_records_tags_author_and_restores_uno(ctx, doc):
    reset_body(doc, ctx, "Alpha paragraph.")
    doc.setPropertyValue("ShowChanges", False)
    with EditReviewSession(doc, ctx, enabled=True) as session:
        assert doc.getPropertyValue("ShowChanges") is True, "session start must make markup visible"
        session.record_mutation(_replace_fn(doc, "Alpha paragraph.", "Alpha edited."))
    rls = list_redlines(doc)
    assert len(rls) == 2, "a replace records a Delete+Insert pair, got %r" % rls
    token = session.changes[0].token
    assert token.startswith("wa-review:"), token
    assert all(r["RedlineComment"] == token for r in rls), "BOTH redlines carry the change token: %r" % rls
    assert all(r["RedlineAuthor"] == "WriterAgent" for r in rls), "agent attribution: %r" % rls
    assert doc.getPropertyValue("RecordChanges") is False, "prior OFF state restored"


@native_test
@with_native_doc("writer")
def test_bookkeeping_stays_off_the_undo_stack_uno(ctx, doc):
    """The user's first Ctrl+Z after an agent edit must undo the VISIBLE change, not internal
    bookkeeping. Recording locks the document undo manager around tag bookkeeping, so the
    user's undo stack only holds the real edit."""
    reset_body(doc, ctx, "This clause is important.")
    doc.setPropertyValue("RecordChanges", False)
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "This clause is important.", "This clause is essential."))
    um = doc.getUndoManager()
    assert um.isUndoPossible(), "the agent edit must be undoable"
    title = um.getCurrentUndoActionTitle()
    assert "bookmark" not in title.lower(), \
        "internal bookkeeping leaked onto the user's undo stack: top=%r" % title
    # One undo must revert the edit (drop a redline), not no-op on bookkeeping.
    before = len(list_redlines(doc))
    execute_dispatch(ctx, doc.getCurrentController(), ".uno:Undo")
    assert len(list_redlines(doc)) < before, \
        "the first undo must revert the agent edit (had %d redlines)" % before


@native_test
@with_native_doc("writer")
def test_user_redlines_do_not_block_completion_uno(ctx, doc):
    reset_body(doc, ctx, "User paragraph.", "Agent paragraph.")
    # the USER has their own pending tracked change before the agent edits
    doc.setPropertyValue("RecordChanges", True)
    _replace_fn(doc, "User paragraph.", "User edited paragraph.")()
    doc.setPropertyValue("RecordChanges", False)
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "Agent paragraph.", "Agent edited paragraph."))
    untagged = [r for r in list_redlines(doc) if not r["RedlineComment"].startswith("wa-review:")]
    assert len(untagged) == 2, "the user's own redlines must NOT get the session token: %r" % list_redlines(doc)
    _resolve_at(doc, ctx, "Agent edited", True)  # resolve only the agent's change
    result = session.wait_for_review(timeout=2, poll=0.05)
    assert result["complete"] is True, "user's pending redline must not block completion: %r" % result
    assert [r for r in list_redlines(doc) if not r["RedlineComment"].startswith("wa-review:")], \
        "the user's redline must still be pending (untouched)"
    reset_body(doc, ctx, "reset")  # clear the leftover user redline for the next test


@native_test
@with_native_doc("writer", reuse=False)
def test_uno_error_inside_review_session_keeps_its_cause_uno(ctx, doc):
    """A UNO exception raised by a recorded edit reaches the caller as itself, with recording and author restored."""
    reset_body(doc, ctx, "Before.")
    author = review_authors.office_author(ctx)
    session = EditReviewSession(doc, ctx, enabled=True)
    try:
        with session:
            session.record_mutation(lambda: doc.getPropertyValue("NoSuchProperty"))
        raise AssertionError("the UNO exception did not propagate")
    except Exception as exc:
        assert isinstance(exc, UnknownPropertyException), repr(exc)
    assert doc.getPropertyValue("RecordChanges") is False
    assert review_authors.office_author(ctx) == author


@native_test
@with_native_doc("writer")
def test_outcomes_accept_and_reject_per_change_uno(ctx, doc):
    reset_body(doc, ctx, "First clause here.", "Second clause here.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "First clause here.", "First clause EDITED."),
                                original_preview="First clause here.", proposed_preview="First clause EDITED.")
        session.record_mutation(_replace_fn(doc, "Second clause here.", "Second clause EDITED."))
    _resolve_at(doc, ctx, "First clause EDITED", True)    # accept change #1
    _resolve_at(doc, ctx, "Second clause EDITED", False)  # reject change #2
    result = session.wait_for_review(timeout=2, poll=0.05)
    assert result["complete"] is True and result["timed_out"] is False, result
    outcomes = [c["outcome"] for c in result["changes"]]
    assert outcomes == ["accepted", "rejected"], "per-change outcomes: %r" % result
    assert result["changes"][0]["original_preview"] == "First clause here."
    assert result["changes"][0]["proposed_preview"] == "First clause EDITED."


@native_test
@with_native_doc("writer")
def test_outcome_modified_when_user_edits_during_review_uno(ctx, doc):
    reset_body(doc, ctx, "Stable clause here.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "Stable clause here.", "Stable clause EDITED."))
    _resolve_at(doc, ctx, "Stable clause EDITED", True)
    # the user reworks the paragraph after resolving (tracking off = silent manual edit)
    f = find_first(doc, "Stable clause EDITED.")
    c = f.getText().createTextCursorByRange(f)
    c.setString("Something else entirely.")
    result = session.wait_for_review(timeout=2, poll=0.05)
    assert result["changes"][0]["outcome"] == "modified", \
        "user edit during review must report modified, got %r" % result


@native_test
@with_native_doc("writer")
def test_timeout_reports_pending_uno(ctx, doc):
    reset_body(doc, ctx, "Waiting clause here.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "Waiting clause here.", "Waiting clause EDITED."))
    result = session.wait_for_review(timeout=0.3, poll=0.05)  # nobody reviews
    assert result["complete"] is False and result["timed_out"] is True, result
    assert result["changes"][0]["outcome"] == "pending", result
    reset_body(doc, ctx, "reset")  # clear the unresolved change


@native_test
@with_native_doc("writer")
def test_stop_checker_aborts_wait_uno(ctx, doc):
    from plugin.framework.send_cancellation import SendCancellation

    reset_body(doc, ctx, "Abort clause here.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "Abort clause here.", "Abort clause EDITED."))
    scope = SendCancellation()
    scope.cancel()
    result = session.wait_for_review(timeout=30, poll=0.05, cancel=scope)
    assert result["complete"] is False and result["timed_out"] is False, \
        "cancel abort is not a timeout: %r" % result
    reset_body(doc, ctx, "reset")


@native_test
@with_native_doc("writer")
def test_wait_for_review_routes_uno_via_runner_uno(ctx, doc):
    """Off-main-thread callers (MCP HTTP / chat worker) pass uno_runner=main.call;
    every document touch in the wait loop must flow through it."""
    reset_body(doc, ctx, "Runner clause here.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "Runner clause here.", "Runner clause EDITED."))
    _resolve_at(doc, ctx, "Runner clause EDITED", True)
    calls = {"n": 0}

    def runner(fn):
        calls["n"] += 1
        return fn()

    result = session.wait_for_review(timeout=2, poll=0.05, uno_runner=runner)
    assert result["complete"] is True and result["changes"][0]["outcome"] == "accepted", result
    assert calls["n"] >= 2, "pending check and payload must go through the runner, got %d" % calls["n"]


@native_test
@with_native_doc("writer")
def test_prior_recording_on_is_preserved_uno(ctx, doc):
    reset_body(doc, ctx, "Tracked clause here.")
    doc.setPropertyValue("RecordChanges", True)
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "Tracked clause here.", "Tracked clause EDITED."))
    assert doc.getPropertyValue("RecordChanges") is True, "user's ON state must be preserved"
    doc.setPropertyValue("RecordChanges", False)
    assert session.changes, "change recorded under user tracking too"
    reset_body(doc, ctx, "reset")


@native_test
@with_native_doc("writer")
def test_exception_restores_recording_and_author_uno(ctx, doc):
    reset_body(doc, ctx, "Crash clause here.")
    try:
        with EditReviewSession(doc, ctx, enabled=True):
            assert doc.getPropertyValue("RecordChanges") is True
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert doc.getPropertyValue("RecordChanges") is False, "recording restored on exception"

@native_test
@with_native_doc("writer")
def test_anchor_failure_leaves_unregistered_does_not_hang_uno(ctx, doc):
    reset_body(doc, ctx, "Anchor failure clause here.")
    doc.setPropertyValue("RecordChanges", False)

    with EditReviewSession(doc, ctx, enabled=True) as session:
        def mutate():
            t = doc.getText()
            c = t.createTextCursor()
            c.gotoStart(False)
            c.gotoEndOfParagraph(True)
            c.setString("Edited.")

        with unittest.mock.patch(
            "plugin.writer.edit_review._string_skipping_redline",
            side_effect=RuntimeError("mock anchor fail"),
        ):
            session.record_mutation(mutate)

    result = session.wait_for_review(timeout=0.1)
    assert result == {"complete": True, "timed_out": False, "changes": []}, result


@native_test
@with_native_doc("writer")
def test_close_during_wait_returns_pending_without_crash_uno(ctx, doc):
    from plugin.framework.errors import document_is_disposed
    from plugin.tests.testing_utils import TestingFactory

    closable = TestingFactory.create_native_doc(ctx, doc_type="writer", hidden=True)
    try:
        reset_body(closable, ctx, "Alpha two three.")
        with EditReviewSession(closable, ctx, enabled=True) as session:
            session.record_mutation(_replace_fn(closable, "two", "2"))
        TestingFactory.close_doc(closable)
        result = session.wait_for_review(timeout=5, poll=0.05)
        assert result["complete"] is False and result["timed_out"] is False, result
        assert [c["outcome"] for c in result["changes"]] == ["pending"], result
        assert result["changes"][0]["final_text"] == "", result
        assert document_is_disposed(closable) is True
    finally:
        if not document_is_disposed(closable):
            TestingFactory.close_doc(closable)
    reset_body(doc, ctx, "Still alive.")
    assert find_first(doc, "Still alive.") is not None


@native_test
@with_native_doc("writer")
def test_undo_after_resolve_in_wait_does_not_crash_uno(ctx, doc):
    for accept, expected_body in ((True, "Alpha 2 three."), (False, "Alpha two three.")):
        reset_body(doc, ctx, "Alpha two three.")
        with EditReviewSession(doc, ctx, enabled=True) as session:
            session.record_mutation(_replace_fn(doc, "two", "2"))
        (accept_all_changes if accept else reject_all_changes)(doc, ctx)
        result = session.wait_for_review(timeout=2, poll=0.05)
        assert result["complete"] is True, result
        assert doc.getText().getString() == expected_body
        doc.getUndoManager().undo()
        assert {r["type"] for r in list_redlines(doc)} == {"Delete", "Insert"}
        accept_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha 2 three."


@native_test
@with_native_doc("writer")
def test_undo_agent_edit_during_review_reports_rejected_uno(ctx, doc):
    reset_body(doc, ctx, "Alpha two three.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "two", "2"))
    doc.getUndoManager().undo()
    result = session.wait_for_review(timeout=2, poll=0.05)
    assert doc.getText().getString() == "Alpha two three."
    assert result["complete"] is True, result
    assert result["changes"][0]["outcome"] == "rejected", result
    assert result["changes"][0]["final_text"] == "two", result


@native_test
@with_native_doc("writer")
def test_whole_paragraph_and_leading_table_review_outcomes_uno(ctx, doc):
    from plugin.writer.edit_review import EditReviewSession, record_html_atomically
    from plugin.writer.html_import import replace_single_range_with_content

    for accept, expected_outcome in ((True, "accepted"), (False, "rejected")):
        while doc.getTextTables().getCount() > 0:
            doc.getTextTables().getByIndex(0).dispose()
        reset_body(doc, ctx, "Intro", "Para one", "Para two", "Outro")
        session = EditReviewSession(doc, ctx, enabled=True)
        with session:
            r1 = find_first(doc, "Para one")
            r2 = find_first(doc, "Para two")
            assert r1 is not None and r2 is not None
            record_html_atomically(
                session,
                doc,
                lambda: replace_single_range_with_content(doc, r1, "<p>Replaced one</p>", ctx),
            )
            record_html_atomically(
                session,
                doc,
                lambda: replace_single_range_with_content(doc, r2, "<table><tr><td>Cell</td></tr></table>", ctx),
            )
            assert len(session.changes) == 2, session.changes
            resolve_all = accept_all_changes if accept else reject_all_changes
            resolve_all(doc, ctx)
            payload = session.wait_for_review(0)
        assert payload["complete"] is True, payload
        assert [c["outcome"] for c in payload["changes"]] == [expected_outcome, expected_outcome], payload


@native_test
@with_native_doc("writer")
def test_edit_review_formula_only_change_reports_accepted_and_rejected_uno(ctx, doc):
    from plugin.writer.math.math_mml_convert import insert_writer_math_formula

    text = doc.getText()
    for accept, expected_outcome in ((False, "rejected"), (True, "accepted")):
        text.setString("base")
        with EditReviewSession(doc, ctx, enabled=True) as session:
            cur = text.createTextCursor()
            cur.gotoEnd(False)
            session.record_mutation(lambda: insert_writer_math_formula(doc, cur, "x^2", display_block=False))
            assert len(session.changes) == 1
            resolve_all = accept_all_changes if accept else reject_all_changes
            resolve_all(doc, ctx)
            payload = session.wait_for_review(0)
        assert payload["complete"] is True, payload
        assert payload["changes"][0]["outcome"] == expected_outcome, payload


@native_test
@with_native_doc("writer")
def test_cross_paragraph_change_reports_accepted_and_rejected_uno(ctx, doc):
    from plugin.doc.text_helpers import normalize_linebreaks

    text = doc.getText()
    for accept, expected_outcome in ((True, "accepted"), (False, "rejected")):
        reset_body(doc, ctx, "Start gone1", "gone2", "gone3 End")
        with EditReviewSession(doc, ctx, enabled=True) as session:
            def mutate():
                cur = text.createTextCursor()
                cur.gotoStart(False)
                text.insertString(cur, "NEW ", False)
                start_hit = find_first(doc, "gone1")
                end_hit = find_first(doc, "gone3 ")
                assert start_hit is not None and end_hit is not None
                del_cur = text.createTextCursorByRange(start_hit.getStart())
                del_cur.gotoRange(end_hit.getEnd(), True)
                del_cur.setString("")
                cur.gotoEnd(False)
                text.insertString(cur, " MORE", False)

            session.record_mutation(mutate)
            assert len(session.changes) == 1
            change = session.changes[0]
            resolve_all = accept_all_changes if accept else reject_all_changes
            resolve_all(doc, ctx)
            payload = session.wait_for_review(0)
        assert payload["complete"] is True, payload
        assert payload["changes"][0]["outcome"] == expected_outcome, payload
        expected_text = change.accepted_text if accept else change.rejected_text
        assert expected_text == normalize_linebreaks(text.getString())


@native_test
@with_native_doc("writer")
def test_untagged_pending_change_is_not_reported_resolved_uno(ctx, doc):
    # Undo then Redo brings the change back without its token, and editing the change comment
    # replaces the token; in both the change is still pending.
    def undo_redo():
        doc.getUndoManager().undo()
        doc.getUndoManager().redo()

    def edit_comment():
        redlines = doc.getRedlines()
        for rl in [redlines.getByIndex(i) for i in range(redlines.getCount())]:
            rl.setPropertyValue("RedlineComment", "ask Bob")

    for user_action in (undo_redo, edit_comment):
        reset_body(doc, ctx, "Alpha two three.")
        with EditReviewSession(doc, ctx, enabled=True) as session:
            session.record_mutation(_replace_fn(doc, "two", "NEWWORD"))
        user_action()
        assert {r["type"] for r in list_redlines(doc)} == {"Delete", "Insert"}, user_action.__name__
        result = session.wait_for_review(timeout=0.3, poll=0.05)
        assert result["complete"] is False and result["timed_out"] is True, (user_action.__name__, result)
        assert result["changes"][0]["outcome"] == "pending", (user_action.__name__, result)
        accept_all_changes(doc, ctx)
        result = session.wait_for_review(timeout=2, poll=0.05)
        assert result["complete"] is True, (user_action.__name__, result)
        assert result["changes"][0]["outcome"] != "pending", (user_action.__name__, result)

    # An untagged agent format redline right after the change is not the change come back:
    # once the user accepts the change, the wait completes.
    from plugin.writer import review_authors

    reset_body(doc, ctx, "Alpha two three.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "two", "NEWWORD"))
    prior = review_authors.begin(ctx)
    doc.setPropertyValue("RecordChanges", True)
    try:
        find_first(doc, " three.").setPropertyValue("CharWeight", BOLD)
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prior)
    controller = doc.getCurrentController()
    controller.select(find_first(doc, "NEWWORDtwo"))
    execute_dispatch(ctx, controller, ".uno:AcceptTrackedChange")
    assert [(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)] == [("Format", "WriterAgent")]
    result = session.wait_for_review(timeout=2, poll=0.05)
    assert result["complete"] is True, result
    assert result["changes"][0]["outcome"] == "accepted", result
    doc.setPropertyValue("RecordChanges", False)
    reject_all_changes(doc, ctx)

    # Undo of a pure deletion puts the text back: rejected, and the wait completes.
    reset_body(doc, ctx, "Alpha two three.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "two ", ""))
    doc.getUndoManager().undo()
    result = session.wait_for_review(timeout=2, poll=0.05)
    assert doc.getText().getString() == "Alpha two three."
    assert result["complete"] is True, result
    assert result["changes"][0]["outcome"] == "rejected", result


@native_test
@with_native_doc("writer")
def test_edited_context_leaves_out_pending_deletions_uno(ctx, doc):
    """edited_context reads as after Accept: neither the replaced text nor another author's deletion shows."""
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from tests.writer.doc_builders import strike_substring

    reset_body(doc, ctx, "Intro keeps DELINLINE word.", "Third paragraph.", "Tail.")
    strike_substring(doc, doc.getText(), "DELINLINE ", ctx=ctx, author="Alice")
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx), target="search", old_content="Third", content="3rd")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert res.get("tracked") is True, res
    assert res["edited_context"] == "Intro keeps word.\n3rd paragraph.\nTail.", res


@native_test
@with_native_doc("writer")
def test_wait_returns_at_once_when_changes_are_protected_uno(ctx, doc):
    def protect(on):
        key = uno.ByteSequence(b"\x01\x02\x03\x04" if on else b"")
        uno.invoke(doc, "setPropertyValue", ("RedlineProtectionKey", uno.Any("[]byte", key)))

    reset_body(doc, ctx, "Alpha two three.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_replace_fn(doc, "two", "2"))
    protect(True)
    try:
        result = session.wait_for_review(timeout=3, poll=0.05)
        assert result.get("changes_protected") is True, result
        assert result["complete"] is False and result["timed_out"] is False, result
        assert result["changes"][0]["outcome"] == "pending", result
    finally:
        protect(False)
        doc.setPropertyValue("RecordChanges", False)
        reject_all_changes(doc, ctx)


@native_test
@with_native_doc("writer", reuse=False)
def test_record_mutation_with_review_off_is_one_undo_step_and_rolls_back_on_raise_uno(ctx, doc):
    """An inactive session still groups one logical edit into one Ctrl+Z, and undoes it when the edit raises."""
    reset_body(doc, ctx, "Alpha.")
    text = doc.getText()

    def two_writes() -> None:
        text.insertString(text.getEnd(), " one", False)
        text.insertControlCharacter(text.getEnd(), 0, False)  # PARAGRAPH_BREAK
        text.insertString(text.getEnd(), "two", False)

    with EditReviewSession(doc, ctx, enabled=False) as session:
        session.record_mutation(two_writes)
    assert text.getString().endswith("two")
    doc.getUndoManager().undo()
    assert text.getString() == "Alpha."

    def write_then_fail() -> None:
        two_writes()
        raise ValueError("edit failed")

    with EditReviewSession(doc, ctx, enabled=False) as session:
        with unittest.TestCase().assertRaises(ValueError):
            session.record_mutation(write_then_fail)
    assert text.getString() == "Alpha."


@native_test
@with_native_doc("writer", reuse=False)
def test_record_write_refuses_when_undo_locked_uno(ctx, doc):
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.edit_review import record_write

    reset_body(doc, ctx, "")
    um = doc.getUndoManager()
    um.clear()
    text = doc.getText()
    text.insertString(text.getEnd(), "USER EDIT", False)
    titles_before = tuple(um.getAllUndoActionTitles() or ())

    um.lock()
    try:
        with unittest.TestCase().assertRaises(ToolExecutionError) as cm:
            record_write(doc, ctx, lambda: text.insertString(text.getEnd(), " AGENT", False))
    finally:
        um.unlock()

    assert cm.exception.code == "UNDO_UNAVAILABLE"
    assert text.getString() == "USER EDIT"
    assert tuple(um.getAllUndoActionTitles() or ()) == titles_before
