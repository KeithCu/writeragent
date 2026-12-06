# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Inline review (model layer): accept/reject the tracked change under the cursor as one unit,
# resolving a replace's delete+insert pair together. Drives native .uno:Accept/RejectTrackedChange
# on a selection made with the controller's select().
import uno  # noqa: F401

from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import agent_changes, with_native_doc
from plugin.writer.edit_review import EditReviewSession
from plugin.writer.inline_review import (
    _build_bounds_from_view,
    _resolve_all_agent_changes,
    cursor_in_agent_change,
    goto_adjacent_agent_change,
    ResolveStatus,
    resolve_agent_change,
    resolve_all_with_feedback,
    resolve_change_at_cursor,
    scan_redline_view,
)
from plugin.writer.review_scan import agent_change_presence
from tests.writer.doc_builders import accept_all_changes, find_first, list_redlines, reset_body

_PARA_BREAK = uno.getConstantByName("com.sun.star.text.ControlCharacter.PARAGRAPH_BREAK")


def _tracked_replace(doc, old, new):
    """Replace the first occurrence of *old* with *new* as a tracked Delete+Insert."""
    text = doc.getText()
    found = find_first(doc, old)
    assert found is not None, "setup: %r not found" % old
    doc.setPropertyValue("RecordChanges", True)
    c = text.createTextCursorByRange(found)
    c.setString("")
    text.insertString(c, new, False)
    doc.setPropertyValue("RecordChanges", False)


def _caret_in(doc, needle):
    f = find_first(doc, needle)
    assert f is not None, "caret target %r not found" % needle
    doc.getCurrentController().getViewCursor().gotoRange(f.getStart(), False)


def _para_with(doc, needle):
    f = find_first(doc, needle)
    if f is None:
        return None
    t = f.getText().createTextCursorByRange(f.getStart())
    t.gotoStartOfParagraph(False)
    t.gotoEndOfParagraph(True)
    return t.getString()


def _redline_count(doc):
    n = 0
    e = doc.getRedlines().createEnumeration()
    while enum_has_more(e):
        e.nextElement()
        n += 1
    return n


@native_test
@with_native_doc("writer")
def test_has_agent_changes_gates_on_agent_tokens_uno(ctx, doc):
    # Separate paragraphs: stacking an agent replace on the same range as a user
    # insert can reuse RedlineIdentifiers, so tagging never sees a "new" redline.
    reset_body(doc, ctx, "User paragraph.", "Agent paragraph.")
    assert not (agent_change_presence(doc, stop_at_first=True)[0] > 0), "clean doc has no agent changes"
    _tracked_replace(doc, "User paragraph.", "User edited.")  # user-style redline, no token
    assert not (agent_change_presence(doc, stop_at_first=True)[0] > 0), "the user's own redline must not count as an agent change"
    _agent_edit(doc, ctx, ("Agent paragraph.", "Agent edited paragraph."))
    assert agent_change_presence(doc, stop_at_first=True)[0] > 0, "an agent (tokened) change must be detected"


@native_test
@with_native_doc("writer")
def test_resolve_accept_keeps_new_and_clears_pair_uno(ctx, doc):
    reset_body(doc, ctx, "This clause is important.")
    _agent_edit(doc, ctx, ("This clause is important.", "This clause is essential."))
    _caret_in(doc, "essential")
    ok, msg = resolve_change_at_cursor(doc, ctx, True)
    assert ok, msg
    assert _para_with(doc, "clause") == "This clause is essential.", "accept keeps only the new text, got %r" % _para_with(doc, "clause")
    assert _redline_count(doc) == 0, "the whole pair (delete+insert) must be resolved, got %d left" % _redline_count(doc)


@native_test
@with_native_doc("writer")
def test_resolve_reject_restores_old_and_clears_pair_uno(ctx, doc):
    reset_body(doc, ctx, "This clause is important.")
    _agent_edit(doc, ctx, ("This clause is important.", "This clause is essential."))
    _caret_in(doc, "essential")
    ok, msg = resolve_change_at_cursor(doc, ctx, False)
    assert ok, msg
    assert _para_with(doc, "clause") == "This clause is important.", "reject restores the old text, got %r" % _para_with(doc, "clause")
    assert _redline_count(doc) == 0, "reject must clear the pair, got %d left" % _redline_count(doc)


@native_test
@with_native_doc("writer")
def test_resolve_does_nothing_when_cursor_off_change_uno(ctx, doc):
    # change in paragraph A, cursor parked in a DIFFERENT paragraph B -> no-op, friendly message
    reset_body(doc, ctx, "First paragraph here.", "Second paragraph here.")
    _agent_edit(doc, ctx, ("First paragraph here.", "First paragraph edited."))
    _caret_in(doc, "Second paragraph")
    before = _redline_count(doc)
    ok, msg = resolve_change_at_cursor(doc, ctx, True)
    assert ok is False, "cursor not on the change -> should not resolve, msg=%r" % msg
    assert _redline_count(doc) == before, "a no-op must not touch the other paragraph's change"


@native_test
@with_native_doc("writer")
def test_resolve_reports_when_no_changes_uno(ctx, doc):
    reset_body(doc, ctx, "Nothing tracked here.")
    ok, msg = resolve_change_at_cursor(doc, ctx, True)
    assert ok is False and "No agent changes" in msg, msg


@native_test
@with_native_doc("writer")
def test_resolve_ignores_user_own_redline_uno(ctx, doc):
    """The user's own tracked change (no session token) is not the agent UI's business."""
    reset_body(doc, ctx, "User paragraph here.")
    _tracked_replace(doc, "User paragraph here.", "User edited paragraph.")  # untokened
    _caret_in(doc, "User edited")
    before = _redline_count(doc)
    ok, msg = resolve_change_at_cursor(doc, ctx, True)
    assert ok is False, "a user redline must not be resolved via the agent UI: %r" % msg
    assert _redline_count(doc) == before, "the user's redline must remain pending"


# --- token-based agent-change helpers (used by the click popup and the context menu) ------

def _agent_edit(doc, ctx, *pairs):
    """Record each (old, new) replace as ONE tagged agent change via EditReviewSession."""
    with EditReviewSession(doc, ctx, enabled=True) as session:
        for old, new in pairs:
            session.record_mutation(_tracked_replace_fn(doc, old, new))
    return session


def _tracked_replace_fn(doc, old, new):
    def fn():
        found = find_first(doc, old)
        assert found is not None, "agent edit target %r not found" % old
        text = found.getText()
        c = text.createTextCursorByRange(found)
        c.setString("")
        text.insertString(c, new, False)
    return fn


@native_test
@with_native_doc("writer")
def test_agent_changes_lists_per_change_previews_uno(ctx, doc):
    reset_body(doc, ctx, "Alpha clause one.", "Beta clause two.")
    _agent_edit(doc, ctx, ("Alpha clause one.", "Alpha EDITED one."), ("Beta clause two.", "Beta EDITED two."))
    changes = agent_changes(doc)
    assert len(changes) == 2, changes
    assert changes[0]["old"] == "Alpha clause one." and changes[0]["new"] == "Alpha EDITED one.", changes[0]
    assert changes[1]["old"] == "Beta clause two." and changes[1]["new"] == "Beta EDITED two.", changes[1]


@native_test
@with_native_doc("writer")
def test_agent_changes_ignores_user_redlines_uno(ctx, doc):
    reset_body(doc, ctx, "User paragraph.", "Agent paragraph.")
    doc.setPropertyValue("RecordChanges", True)
    _tracked_replace_fn(doc, "User paragraph.", "User edited.")()
    doc.setPropertyValue("RecordChanges", False)
    _agent_edit(doc, ctx, ("Agent paragraph.", "Agent edited."))
    changes = agent_changes(doc)
    assert len(changes) == 1 and changes[0]["new"] == "Agent edited.", \
        "only the agent's tagged change is listed: %r" % changes


@native_test
@with_native_doc("writer")
def test_resolve_agent_change_by_token_resolves_only_that_pair_uno(ctx, doc):
    reset_body(doc, ctx, "First clause here.", "Second clause here.")
    _agent_edit(doc, ctx, ("First clause here.", "First EDITED."), ("Second clause here.", "Second EDITED."))
    changes = agent_changes(doc)
    res, _ = resolve_agent_change(doc, ctx, changes[0]["token"], True)
    assert res.status == ResolveStatus.RESOLVED
    left = agent_changes(doc)
    assert len(left) == 1 and left[0]["token"] == changes[1]["token"], \
        "only the targeted change resolves: %r" % left
    assert _para_with(doc, "First") == "First EDITED.", _para_with(doc, "First")


@native_test
@with_native_doc("writer")
def test_resolve_all_agent_changes_spares_user_redlines_uno(ctx, doc):
    reset_body(doc, ctx, "User paragraph.", "Agent one.", "Agent two.")
    doc.setPropertyValue("RecordChanges", True)
    _tracked_replace_fn(doc, "User paragraph.", "User edited.")()
    doc.setPropertyValue("RecordChanges", False)
    _agent_edit(doc, ctx, ("Agent one.", "Agent one EDITED."), ("Agent two.", "Agent two EDITED."))
    n = _resolve_all_agent_changes(doc, ctx, True).resolved
    assert n == 2, "both agent changes resolved, got %d" % n
    assert agent_changes(doc) == [], "no agent changes left"
    assert _redline_count(doc) > 0, "the user's own redline must remain pending"


@native_test
@with_native_doc("writer")
def test_resolve_all_counts_siblings_cleared_together_uno(ctx, doc):
    """resolve-all must count EVERY agent change that disappears, even when one paragraph-wide
    dispatch clears several siblings in the same clean paragraph at once (a user redline elsewhere
    forces the per-change path). The old +1-per-pass undercounted -> false 'Resolved 1 of 2'.
    (ported from feat 4c7afb98; more relevant now that an edit is split into several.)"""
    reset_body(doc, ctx, "The quick brown fox.", "Lonely user paragraph.")
    _agent_edit(doc, ctx, ("quick", "fast"), ("fox", "dog"))                     # two agent changes, SAME para 1
    _tracked_replace(doc, "Lonely user paragraph.", "Lonely user EDITED.")  # user redline in para 2 -> mixed path
    n = _resolve_all_agent_changes(doc, ctx, True).resolved
    assert n == 2, "both same-paragraph agent changes must be counted, got %d" % n
    assert not (agent_change_presence(doc, stop_at_first=True)[0] > 0), "no agent change left pending"


@native_test
@with_native_doc("writer")
def test_resolve_all_global_path_when_only_agent_redlines_uno(ctx, doc):
    """Gate: a document holding ONLY agent changes (no user redlines) takes the global
    AcceptAll fast path (_all_redlines_are_agent True) -- every change resolves and counts, leaving
    zero redlines. The mixed-redline per-change loop is covered by the *spares_user_redlines* tests;
    this pins the OTHER branch and that its (now reliability-checked) count is honest."""
    reset_body(doc, ctx, "The quick brown fox.", "Another clean clause here.")
    _agent_edit(doc, ctx, ("quick", "fast"), ("Another clean clause here.", "Another EDITED clause here."))
    n_changes = len(agent_changes(doc))
    assert n_changes >= 2, "precondition: multiple agent changes, got %d" % n_changes
    assert _redline_count(doc) > 0, "precondition: redlines present"
    n = _resolve_all_agent_changes(doc, ctx, True).resolved
    assert n == n_changes, "global path must resolve AND count every agent change, got %d of %d" % (n, n_changes)
    assert not (agent_change_presence(doc, stop_at_first=True)[0] > 0), "no agent change left pending"
    assert _redline_count(doc) == 0, "global AcceptAll must clear all redlines, got %d" % _redline_count(doc)


@native_test
@with_native_doc("writer")
def test_snapshot_reliable_with_table_cell_redline_uno(ctx, doc):
    """Robustness: the snapshot helpers fail closed when the redline enumeration is shorter
    than getRedlines().getCount() (a silent truncation). That guard must NOT misfire on a HEALTHY doc
    whose redlines live in a NON-BODY container -- here a table cell. getRedlines() is one flat table
    spanning body + cells, so getCount() must equal the enumeration length; this pins that, proving
    resolve never spuriously refuses on documents containing tables."""

    reset_body(doc, ctx, "Body clause one here.")
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, _PARA_BREAK, False)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    text.insertTextContent(cur, table, False)
    cell_text = table.getCellByName("A1").getText()
    cell_text.setString("Cell clause two here.")

    # A tracked change in the BODY and another inside the TABLE CELL.
    _tracked_replace(doc, "Body clause one here.", "Body clause ONE here.")
    doc.setPropertyValue("RecordChanges", True)
    cc = cell_text.createTextCursor()
    cc.gotoStart(False)
    cc.gotoEnd(True)
    cc.setString("")
    cell_text.insertString(cc, "Cell clause TWO here.", False)
    doc.setPropertyValue("RecordChanges", False)

    assert _redline_count(doc) >= 2, "precondition: redlines in both the body and the table cell"
    assert _redline_count(doc) == len(doc.getRedlines()), "enumeration length must equal getCount()"
    view = scan_redline_view(doc)
    assert view.reliable is True, "a table-cell redline must NOT make the snapshot 'unreliable'"
    accept_all_changes(doc, ctx)


@native_test
@with_native_doc("writer")
def test_cursor_in_agent_change_detects_token_uno(ctx, doc):
    reset_body(doc, ctx, "Plain paragraph.", "Target clause here.")
    session = _agent_edit(doc, ctx, ("Target clause here.", "Target EDITED here."))
    _caret_in(doc, "Target EDITED")
    got = cursor_in_agent_change(doc)
    assert got == session.changes[0].token, \
        "got=%r want=%r changes=%r" % (got, session.changes[0].token, agent_changes(doc))
    _caret_in(doc, "Plain paragraph")
    assert cursor_in_agent_change(doc) is None, "caret outside the change -> None"


@native_test
@with_native_doc("writer")
def test_resolve_spares_user_redline_in_same_paragraph_uno(ctx, doc):
    """The precise (exact-bounds) resolve accepts the agent change WITHOUT touching the user's
    own (non-overlapping) tracked change in the SAME paragraph. Modern LibreOffice resolves only
    the selected marks, so -- unlike the old paragraph-wide dispatch -- we no longer refuse here.
    The OVERLAPPING case is refused -- covered by
    test_resolve_refuses_when_user_redline_overlaps_change_uno."""
    reset_body(doc, ctx, "The quick brown fox jumps.")
    _tracked_replace(doc, "quick", "fast")     # the user's own (untokened) redline ...
    _agent_edit(doc, ctx, ("fox", "dog"))           # ... and an agent change in the SAME paragraph
    before = _redline_count(doc)
    _caret_in(doc, "dog")
    ok, msg = resolve_change_at_cursor(doc, ctx, True)
    assert ok, "the agent change must resolve precisely, sparing the user's redline: %r" % msg
    assert not (agent_change_presence(doc, stop_at_first=True)[0] > 0), "the agent change was accepted"
    assert _redline_count(doc) < before, "the agent change's marks were resolved"
    assert _redline_count(doc) >= 1 and find_first(doc, "fast") is not None, \
        "the user's own redline must remain pending and untouched, got %d redlines" % _redline_count(doc)


@native_test
@with_native_doc("writer")
def test_resolve_refuses_when_user_redline_overlaps_change_uno(ctx, doc):
    """SAFETY (the data-loss guard): when one of the USER's own tracked changes OVERLAPS the
    agent change's exact span, the precise resolve must REFUSE -- an exact-bounds dispatch would
    resolve the user's redline too. Resolve by token to force the _foreign_redline_in_span guard.
    Nothing may be touched. (This is the branch the spares-user test does NOT cover.)"""
    reset_body(doc, ctx, "The quick brown fox.")
    _agent_edit(doc, ctx, ("fox", "dog"))               # agent change fox -> dog (tokened)
    _tracked_replace(doc, "dog", "cat")            # user edits the agent's inserted word -> overlapping redline
    changes = agent_changes(doc)
    assert changes, "agent change should still be listed"
    token = changes[0]["token"]
    before = _redline_count(doc)
    res, _ = resolve_agent_change(doc, ctx, token, True)
    assert res.status == ResolveStatus.REFUSED_FOREIGN, "must refuse to resolve an agent change whose exact span overlaps a user redline"
    assert _redline_count(doc) == before, "nothing may be resolved -- the user's redline must survive intact"


@native_test
@with_native_doc("writer")
def test_resolve_one_of_several_agent_changes_in_paragraph_uno(ctx, doc):
    """Core: with several agent changes in ONE paragraph, accepting one resolves ONLY it and
    leaves the others pending. Modern LibreOffice resolves the exact selection -- the old code
    refused this dense case and forced 'accept all'."""
    reset_body(doc, ctx, "Alpha beta gamma delta.")
    _agent_edit(doc, ctx, ("Alpha", "One"), ("gamma", "Three"))
    assert len(agent_changes(doc)) == 2, agent_changes(doc)
    _caret_in(doc, "One")
    ok, msg = resolve_change_at_cursor(doc, ctx, True)
    assert ok, "accepting one of several same-paragraph agent changes must work now: %r" % msg
    left = agent_changes(doc)
    assert len(left) == 1 and left[0]["new"] == "Three", "only the targeted change resolved: %r" % left


@native_test
@with_native_doc("writer")
def test_resolve_reject_one_of_several_agent_changes_in_paragraph_uno(ctx, doc):
    """Rejecting one of several same-paragraph agent changes restores only that word and leaves
    the others pending."""
    reset_body(doc, ctx, "Alpha beta gamma delta.")
    _agent_edit(doc, ctx, ("Alpha", "One"), ("gamma", "Three"))
    _caret_in(doc, "Three")
    ok, msg = resolve_change_at_cursor(doc, ctx, False)
    assert ok, "rejecting one of several must work: %r" % msg
    left = agent_changes(doc)
    assert len(left) == 1 and left[0]["new"] == "One", "only the targeted change rejected: %r" % left
    assert find_first(doc, "gamma") is not None, "reject restored the original 'gamma'"


@native_test
@with_native_doc("writer")
def test_resolve_all_skips_change_sharing_paragraph_with_user_redline_uno(ctx, doc):
    """resolve-all spares a user redline even when it shares a paragraph with an agent change:
    non-overlapping agent changes resolve via exact retry while the user's redline remains."""
    reset_body(doc, ctx, "The quick brown fox jumps.", "Lonely agent clause here.")
    _tracked_replace(doc, "quick", "fast")                         # user redline in paragraph 1
    _agent_edit(doc, ctx, ("fox", "dog"), ("Lonely agent clause here.", "Lonely agent clause EDITED."))
    resolved = _resolve_all_agent_changes(doc, ctx, True).resolved
    assert resolved == 2, "both agent changes resolve, got %d" % resolved
    assert not (agent_change_presence(doc, stop_at_first=True)[0] > 0), "all agent changes resolved"
    assert find_first(doc, "fast") is not None, "the user's 'fast' redline remains"


@native_test
@with_native_doc("writer")
def test_resolve_all_with_feedback_reports_skipped_then_silent_when_clean_uno(ctx, doc):
    """resolve_all_with_feedback surfaces a user-facing note when overlapping changes are skipped,
    and returns an empty message when all changes can be resolved."""
    # Non-overlapping in same paragraph resolves cleanly -> empty message.
    reset_body(doc, ctx, "The quick brown fox jumps.", "Lonely agent clause here.")
    _tracked_replace(doc, "quick", "fast")
    _agent_edit(doc, ctx, ("fox", "dog"), ("Lonely agent clause here.", "Lonely agent clause EDITED."))
    n, msg = resolve_all_with_feedback(doc, ctx, True)
    assert n == 2, "both agent changes resolve, got %d" % n
    assert msg == "", "non-overlapping fixture resolves with an empty message: %r" % msg

    # Overlapping user redline: overlapping agent change stays, clean resolves, user redline remains.
    reset_body(doc, ctx, "The quick brown fox.", "Lonely agent clause here.")
    _agent_edit(doc, ctx, ("fox", "dog"), ("Lonely agent clause here.", "Lonely agent clause EDITED."))
    _tracked_replace(doc, "dog", "cat")
    n_overlap, msg_overlap = resolve_all_with_feedback(doc, ctx, True)
    assert n_overlap == 1, "only the clean-paragraph agent change resolves, got %d" % n_overlap
    assert msg_overlap and "Manage" in msg_overlap, "skipped overlapping change must mention Manage: %r" % msg_overlap
    assert find_first(doc, "cat") is not None, "user redline remains"

    # All-clean run -> no message.
    reset_body(doc, ctx, "Clean one.", "Clean two.")
    _agent_edit(doc, ctx, ("Clean one.", "Clean one EDITED."), ("Clean two.", "Clean two EDITED."))
    n2, msg2 = resolve_all_with_feedback(doc, ctx, True)
    assert n2 == 2 and msg2 == "", "all-clean resolve-all returns no message, got n=%d msg=%r" % (n2, msg2)


@native_test
@with_native_doc("writer")
def test_resolve_all_stacked_agent_pair_with_non_overlapping_user_redline_uno(ctx, doc):
    """Stacked agent pair plus a non-overlapping user redline in the same paragraph:
    both agent tokens resolve and the user redline remains."""
    reset_body(doc, ctx, "The quick brown fox jumps.")
    _tracked_replace(doc, "quick", "fast")
    _agent_edit(doc, ctx, ("fox", "dog"))
    _agent_edit(doc, ctx, ("dog", "wolf"))
    resolved = _resolve_all_agent_changes(doc, ctx, True).resolved
    assert resolved == 2, "both agent tokens resolve, got %d" % resolved
    assert not (agent_change_presence(doc, stop_at_first=True)[0] > 0), "all agent changes resolved"
    assert find_first(doc, "fast") is not None, "the user's 'fast' redline remains"


@native_test
@with_native_doc("writer")
def test_resolve_all_whitespace_adjacent_user_redline_skipped_uno(ctx, doc):
    """A user redline separated from an agent change by only whitespace blocks resolve-all
    for that change while clean paragraphs still resolve."""
    reset_body(doc, ctx, "Alpha one.", "Bravo two.", "Charlie three.")
    _agent_edit(
        doc,
        ctx,
        ("Alpha", "Alpha1"),
        ("Bravo", "Bravo2"),
        ("Charlie", "Charlie3"),
    )
    _tracked_replace(doc, "two", "UserEdit")
    n, msg = resolve_all_with_feedback(doc, ctx, True)
    assert n == 2, "two clean paragraphs resolve, got %d" % n
    assert "overlap" in msg or "Manage" in msg, "skipped change must mention overlap/Manage: %r" % msg
    remaining = agent_changes(doc)
    assert len(remaining) == 1 and "Bravo" in (remaining[0]["old"] + remaining[0]["new"]), (
        "middle agent edit must stay pending: %r" % remaining
    )
    assert find_first(doc, "UserEdit") is not None, "the user's 'UserEdit' redline remains"
    assert _redline_count(doc) >= 1, "at least one redline remains"


# --- fast-travel: count + next/previous navigation -------------------------------------

def _three_changes(doc, ctx):
    # Leading plain paragraph so the document start is unambiguously BEFORE every change
    # (otherwise the cursor at offset 0 coincides with the first change's start).
    reset_body(doc, ctx, "Intro paragraph, no change.",
          "First clause here.", "Second clause here.", "Third clause here.")
    _agent_edit(doc, ctx, ("First clause here.", "Alpha one."),
                ("Second clause here.", "Beta two."),
                ("Third clause here.", "Gamma three."))
    return [c["token"] for c in agent_changes(doc)]  # document order


@native_test
@with_native_doc("writer")
def test_pending_count_reflects_agent_changes_uno(ctx, doc):
    assert agent_change_presence(doc)[0] == 0, "clean doc has 0 pending"
    _three_changes(doc, ctx)
    assert agent_change_presence(doc)[0] == 3, agent_change_presence(doc)[0]


@native_test
@with_native_doc("writer")
def test_fast_travel_next_visits_in_order_and_cycles_uno(ctx, doc):
    order = _three_changes(doc, ctx)
    assert len(order) == 3, order
    doc.getCurrentController().getViewCursor().gotoRange(doc.getText().getStart(), False)
    visited = [goto_adjacent_agent_change(doc, True) for _ in range(4)]
    assert visited == [order[0], order[1], order[2], order[0]], \
        "next must walk doc order then cycle: %r vs order %r" % (visited, order)


@native_test
@with_native_doc("writer")
def test_fast_travel_prev_visits_in_reverse_and_cycles_uno(ctx, doc):
    order = _three_changes(doc, ctx)
    doc.getCurrentController().getViewCursor().gotoRange(doc.getText().getEnd(), False)
    visited = [goto_adjacent_agent_change(doc, False) for _ in range(4)]
    assert visited == [order[2], order[1], order[0], order[2]], \
        "prev must walk reverse then cycle: %r vs order %r" % (visited, order)


@native_test
@with_native_doc("writer")
def test_fast_travel_next_from_caret_at_change_start_does_not_skip_uno(ctx, doc):
    """A bare (collapsed) caret resting at a change's start -- e.g. where an agent edit left it --
    must let the user START at that change: Next goes to IT, not the one after. Regression for the
    fast-travel bug where 'strictly after the cursor' skipped the change under the caret."""
    order = _three_changes(doc, ctx)
    vc = doc.getCurrentController().getViewCursor()
    # Caret exactly at the FIRST change's start.
    left0, _ = _build_bounds_from_view(scan_redline_view(doc), order[0])
    vc.gotoRange(left0, False)
    assert goto_adjacent_agent_change(doc, True) == order[0], "must not skip the change at the caret (first)"
    # Caret exactly at the MIDDLE change's start.
    left1, _ = _build_bounds_from_view(scan_redline_view(doc), order[1])
    vc.gotoRange(left1, False)
    assert goto_adjacent_agent_change(doc, True) == order[1], "must not skip the change at the caret (middle)"
    # But once a change is SELECTED (reviewing it), Next must STEP to the following change.
    assert goto_adjacent_agent_change(doc, True) == order[2], "selected change -> Next advances"


@native_test
@with_native_doc("writer")
def test_fast_travel_none_when_no_changes_uno(ctx, doc):
    reset_body(doc, ctx, "Nothing tracked here.")
    assert agent_change_presence(doc)[0] == 0
    assert goto_adjacent_agent_change(doc, True) is None, "no changes -> nowhere to travel"


@native_test
@with_native_doc("writer")
def test_fast_travel_visits_across_text_objects_uno(ctx, doc):
    reset_body(doc, ctx, "Intro paragraph, no change.", "Body one.", "Body two.")
    cursor = doc.getText().createTextCursor()
    r = find_first(doc, "Body one.")
    assert r is not None
    cursor.gotoRange(r.getEnd(), False)
    table = doc.createInstance("com.sun.star.text.TextTable")
    table.initialize(1, 1)
    doc.getText().insertTextContent(cursor, table, False)
    cell = table.getCellByName("A1")
    cell.getText().setString("Cell text.")

    _agent_edit(
        doc,
        ctx,
        ("Body one.", "Body one EDITED."),
        ("Cell text.", "Cell text EDITED."),
        ("Body two.", "Body two EDITED."),
    )

    order = [c["token"] for c in agent_changes(doc)]
    assert len(order) == 3

    vc = doc.getCurrentController().getViewCursor()
    vc.gotoRange(doc.getText().getStart(), False)
    visited = [goto_adjacent_agent_change(doc, True) for _ in range(4)]
    assert visited == [order[0], order[1], order[2], order[0]], (
        "next must visit across text objects: %r vs order %r" % (visited, order)
    )


@native_test
@with_native_doc("writer")
def test_leading_table_agent_replace_not_eligible_inline_but_resolves_all_uno(ctx, doc):
    from plugin.writer.edit_review import EditReviewSession
    from plugin.writer.html_replace import replace_single_range_with_content

    reset_body(doc, ctx, "Intro", "Replace me", "Outro")
    session = EditReviewSession(doc, ctx, enabled=True)
    with session:
        rng = find_first(doc, "Replace me")
        assert rng is not None
        session.record_mutation(
            lambda: replace_single_range_with_content(doc, rng, "<table><tr><td>Cell</td></tr></table>", ctx),
        )
    assert len(session.changes) == 1
    token = session.changes[0].token
    redlines_before = _redline_count(doc)
    text_before = doc.getText().getString()

    result, _after = resolve_agent_change(doc, ctx, token, accept=True)
    assert result.status == ResolveStatus.NOT_ELIGIBLE, result
    assert _redline_count(doc) == redlines_before
    assert doc.getText().getString() == text_before

    resolved, _msg = resolve_all_with_feedback(doc, ctx, True)
    assert resolved == 1
    assert agent_change_presence(doc, stop_at_first=True)[0] == 0
    assert doc.getTextTables().getCount() == 1
    assert "Replace me" not in doc.getText().getString()


@native_test
@with_native_doc("writer")
def test_inline_review_accept_and_reject_multi_cell_change_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.review_scan import is_agent_token
    from plugin.writer.specialized.tables import TableDelete, TableInsert

    text = doc.getText()
    text.setString("User keeps this")
    doc.setPropertyValue("RecordChanges", True)
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(4, True)
    cur.setString("")
    doc.setPropertyValue("RecordChanges", False)
    assert _redline_count(doc) == 1

    prev = get_config("doc.agent_edit_review_mode")
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t_name = TableInsert().execute(tctx, rows=2, columns=2, data=[["a", "b"], ["c", "d"]])["table_name"]
    save({"doc.agent_edit_review_mode": "record"})
    try:
        res = TableDelete().execute(tctx, name=t_name)
        assert res["status"] == "ok" and res["pending_review"] is True
        comments = [r["RedlineComment"] for r in list_redlines(doc)]
        tok = next(c for c in comments if is_agent_token(c))
        res_rej, _after = resolve_agent_change(doc, ctx, tok, accept=False)
        assert res_rej.status == ResolveStatus.RESOLVED, res_rej
        assert doc.getTextTables().hasByName(t_name)
        assert _redline_count(doc) == 1  # user's redline preserved

        res2 = TableDelete().execute(tctx, name=t_name)
        assert res2["status"] == "ok"
        resolved, _msg = resolve_all_with_feedback(doc, ctx, True)
        assert resolved == 1
        assert not doc.getTextTables().hasByName(t_name)
        assert _redline_count(doc) == 1  # user's redline preserved

        # Row delete + column delete + cursor entry point + one undo step.
        save({"doc.agent_edit_review_mode": "off"})
        t2_name = TableInsert().execute(tctx, rows=3, columns=3, data=[["a", "b", "c"], ["d", "e", "f"], ["g", "h", "i"]])["table_name"]
        save({"doc.agent_edit_review_mode": "record"})
        from plugin.writer.inline_review import resolve_change_at_cursor
        from plugin.writer.specialized.tables import ManageTableStructure

        res_row = ManageTableStructure().execute_safe(tctx, action="delete", axis="row", name=t2_name, index=1)
        assert res_row["status"] == "ok" and res_row["pending_review"] is True
        t2 = doc.getTextTables().getByName(t2_name)
        doc.getCurrentController().getViewCursor().gotoRange(t2.getCellByName("A2").getStart(), False)
        um = doc.getUndoManager()
        undo_before = len(um.getAllUndoActionTitles())
        cur_ok, cur_msg = resolve_change_at_cursor(doc, ctx, accept=True)
        assert cur_ok is True, (cur_ok, cur_msg)
        assert len(um.getAllUndoActionTitles()) == undo_before + 1
        assert t2.getRows().getCount() == 2

        res_col = ManageTableStructure().execute_safe(tctx, action="delete", axis="column", name=t2_name, index=1)
        assert res_col["status"] == "ok" and res_col["pending_review"] is True
        col_comments = [r["RedlineComment"] for r in list_redlines(doc)]
        col_tok = next(c for c in col_comments if is_agent_token(c))
        col_res, _after2 = resolve_agent_change(doc, ctx, col_tok, accept=False)
        assert col_res.status == ResolveStatus.RESOLVED, col_res
        assert t2.getColumns().getCount() == 3
        assert _redline_count(doc) == 1  # user's redline preserved
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer")
def test_resolve_one_of_two_agent_row_deletes_in_same_table_uno(ctx, doc):
    from plugin.framework.config import get_config, save
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.specialized.tables import ManageTableStructure, TableInsert

    prev = get_config("doc.agent_edit_review_mode")
    tctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    try:
        for accept in (True, False):
            save({"doc.agent_edit_review_mode": "off"})
            doc.getText().setString("")
            t_name = TableInsert().execute(
                tctx,
                rows=4,
                columns=2,
                data=[["r0a", "r0b"], ["r1a", "r1b"], ["r2a", "r2b"], ["r3a", "r3b"]],
            )["table_name"]
            save({"doc.agent_edit_review_mode": "record"})
            r0 = ManageTableStructure().execute_safe(tctx, action="delete", axis="row", name=t_name, index=0)
            r2 = ManageTableStructure().execute_safe(tctx, action="delete", axis="row", name=t_name, index=2)
            assert r0["status"] == "ok" and r2["status"] == "ok"
            changes = agent_changes(doc)
            assert len(changes) == 2, changes

            res, _after = resolve_agent_change(doc, ctx, changes[0]["token"], accept=accept)
            assert res.status == ResolveStatus.RESOLVED, res
            left = agent_changes(doc)
            assert len(left) == 1 and left[0]["token"] == changes[1]["token"], left
            expected_rows = 3 if accept else 4
            assert doc.getTextTables().getByName(t_name).getRows().getCount() == expected_rows
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer")
def test_resolve_puts_the_users_caret_back_uno(ctx, doc):
    # A selection left on the resolved text would be replaced by the user's next keystroke.
    reset_body(doc, ctx, "The quick brown fox.", "Second para.")
    _agent_edit(doc, ctx, ("quick", "fast"))
    view_cursor = doc.getCurrentController().getViewCursor()
    view_cursor.gotoRange(find_first(doc, "fast").getStart(), False)
    view_cursor.goRight(1, False)
    ok, msg = resolve_change_at_cursor(doc, ctx, True)
    assert ok, msg
    assert view_cursor.isCollapsed(), repr(view_cursor.getString())

    # The caret sits inside the insertion that Reject removes: it stays a caret where the text was.
    reset_body(doc, ctx, "The quick brown fox.", "Second para.")
    _agent_edit(doc, ctx, ("quick", "fast"))
    view_cursor.gotoRange(find_first(doc, "fast").getStart(), False)
    view_cursor.goRight(1, False)
    ok, msg = resolve_change_at_cursor(doc, ctx, False)
    assert ok, msg
    assert _para_with(doc, "brown") == "The quick brown fox."
    assert view_cursor.isCollapsed(), repr(view_cursor.getString())

    reset_body(doc, ctx, "The quick brown fox.", "Second para.")
    _tracked_replace(doc, "Second", "2nd")
    _agent_edit(doc, ctx, ("quick", "fast"))
    _caret_in(doc, "brown")
    resolved, msg = resolve_all_with_feedback(doc, ctx, False)
    assert resolved == 1, msg
    assert view_cursor.isCollapsed(), repr(view_cursor.getString())


@native_test
@with_native_doc("writer", reuse=False)
def test_resolve_all_rejects_ocr_insert_that_deleted_its_image_uno(ctx, doc):
    # The OCR insert deletes its picture by selecting it, which leaves the view in picture mode;
    # with another author's redline in the document, resolve-all goes change by change and must
    # still be able to select the agent change.
    from plugin.framework.config import get_config, save
    from plugin.tests.testing_utils import logo_32_path
    from plugin.vision.vision_egress import insert_vision_result_into_writer
    from plugin.writer import review_authors
    from plugin.writer.images.image_tools import insert_image_at_locator

    reset_body(doc, ctx, "Intro para.", "Before image after image text.", "Outro para.")
    doc.getCurrentController().getViewCursor().gotoRange(find_first(doc, "Before image").getEnd(), False)
    insert_image_at_locator(ctx, doc, logo_32_path(), width_mm=10, height_mm=10).setName("OcrPic1")
    prior = review_authors.begin(ctx)
    doc.setPropertyValue("RecordChanges", True)
    try:
        review_authors.set_office_author(ctx, "Alice")
        outro = find_first(doc, "Outro")
        outro.getText().createTextCursorByRange(outro).setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)
        review_authors.end(ctx, prior)
    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        outcome = insert_vision_result_into_writer(
            ctx, doc, {"status": "ok", "helper": "extract_structure", "html": "<p>OCR text</p><p>second</p>"},
            params={"image_name": "OcrPic1", "delete_image_after_insert": True},
        )
    finally:
        save({"doc.agent_edit_review_mode": prev})
    assert outcome == ("image_deleted", True)

    resolved, msg = resolve_all_with_feedback(doc, ctx, False)

    assert resolved == 1, msg
    assert "OCR text" not in doc.getText().getString()
    assert doc.getGraphicObjects().hasByName("OcrPic1")
    assert _redline_count(doc) == 1, "Alice's deletion stays"


@native_test
@with_native_doc("writer")
def test_token_shaped_user_comment_is_not_an_agent_change_uno(ctx, doc):
    from tests.writer.doc_builders import list_redlines, strike_substring

    doc.setPropertyValue("RecordChanges", False)
    doc.getText().setString("First one two three.")
    strike_substring(doc, doc.getText(), "two", ctx=ctx, author="Alice")
    doc.getRedlines().getByIndex(0).setPropertyValue("RedlineComment", "wa-review:deadbeef:0")

    assert agent_change_presence(doc) == (0, True)
    resolved, _msg = resolve_all_with_feedback(doc, ctx, False)
    assert resolved == 0
    assert list_redlines(doc) == [
        {"type": "Delete", "RedlineAuthor": "Alice", "RedlineComment": "wa-review:deadbeef:0"}
    ]


_HIDDEN_SENT = "The quick brown fox jumps over the lazy dog near the river bank today."


def _two_agent_replaces_hidden(doc, ctx):
    """Two agent replaces in one paragraph, then deleted text hidden as tracking_show(show=False) does."""
    reset_body(doc, ctx, _HIDDEN_SENT, "Second para.")
    _agent_edit(doc, ctx, ("quick", "fast"), ("river", "canal"))
    doc.setPropertyValue("RedlineDisplayType", 1)
    doc.getCurrentController().getViewCursor().gotoRange(doc.getText().getStart(), False)


@native_test
@with_native_doc("writer")
def test_resolve_with_deletions_hidden_resolves_whole_pair_uno(ctx, doc):
    """Hidden deletions have no span; one resolve still takes both halves and keeps the user's display type."""
    try:
        for accept, para in (
            (True, "The fast brown fox jumps over the lazy dog near the canalriver bank today."),
            (False, "The quick brown fox jumps over the lazy dog near the canalriver bank today."),
        ):
            _two_agent_replaces_hidden(doc, ctx)
            assert goto_adjacent_agent_change(doc, True) is not None
            ok, msg = resolve_change_at_cursor(doc, ctx, accept)
            assert ok, msg
            assert doc.getPropertyValue("RedlineDisplayType") == 1
            doc.setPropertyValue("RedlineDisplayType", 2)
            assert _para_with(doc, "brown fox") == para, _para_with(doc, "brown fox")
            left = agent_changes(doc)
            assert len(left) == 1 and left[0]["new"] == "canal", left
    finally:
        doc.setPropertyValue("RedlineDisplayType", 2)


@native_test
@with_native_doc("writer")
def test_resolve_all_reject_with_cells_selected_in_agent_table_uno(ctx, doc):
    """Reject all from the review toolbar while cells of the agent's table are selected.

    The toolbar restores the view selection. Putting that table cursor back after the table
    is gone aborts LibreOffice.
    """
    def _insert_table():
        body = doc.getText()
        cur = body.createTextCursor()
        cur.gotoEnd(False)
        inserted = doc.createInstance("com.sun.star.text.TextTable")
        inserted.initialize(3, 3)
        body.insertTextContent(cur, inserted, False)

    reset_body(doc, ctx, "Before")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        session.record_mutation(_insert_table)
    table = doc.getTextTables().getByIndex(0)
    doc.getCurrentController().select(table.getCellRangeByName("A1:B2"))
    resolved, _msg = resolve_all_with_feedback(doc, ctx, False)
    assert resolved == 1
    assert doc.getTextTables().getCount() == 0
    assert doc.getText().getString() == "Before"
    assert doc.getRedlines().getCount() == 0


@native_test
@with_native_doc("writer")
def test_resolve_all_with_deletions_hidden_keeps_display_type_uno(ctx, doc):
    try:
        _two_agent_replaces_hidden(doc, ctx)
        n, msg = resolve_all_with_feedback(doc, ctx, False)
        assert n == 2 and msg == "", (n, msg)
        assert doc.getPropertyValue("RedlineDisplayType") == 1
        assert _para_with(doc, "brown fox") == _HIDDEN_SENT
        assert _redline_count(doc) == 0
    finally:
        doc.setPropertyValue("RedlineDisplayType", 2)
