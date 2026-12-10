# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# A small edit (1-2 words) inside a long block must land as TIGHT surgical redlines
# -- one reviewable change per changed run -- instead of a whole-paragraph delete+insert. A
# large edit (> threshold of words changed) still lands as a single clean block change. The
# split is internal: the agent issues one edit and simply gets one outcome per sub-change.
import uno  # noqa: F401

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import agent_changes, with_native_doc
from plugin.writer import surgical_replace
from plugin.writer.edit_review import EditReviewSession
from plugin.writer.surgical_replace import record_preserve_replace
from plugin.writer.write_report import FORMATTING_FLATTENED, FORMATTING_KEPT
from plugin.writer.inline_review import ResolveStatus, resolve_agent_change
from tests.writer.doc_builders import (
    accept_all_changes,
    find_first,
    list_redline_types,
    list_redlines,
    recording_as,
    reject_all_changes,
    reset_body,
    review_mode,
    tagged_runs,
)


def _para_with(doc, needle):
    f = find_first(doc, needle)
    if f is None:
        return None
    t = f.getText().createTextCursorByRange(f.getStart())
    t.gotoStartOfParagraph(False)
    t.gotoEndOfParagraph(True)
    return t.getString()


_LONG = "The quick brown fox jumps over the lazy dog near the river bank today."


@native_test
@with_native_doc("writer")
def test_split_small_change_makes_tight_surgical_changes_uno(ctx, doc):
    """Two non-adjacent word tweaks in a long paragraph -> TWO tight surgical changes (just the
    words), not one whole-paragraph delete+insert."""
    reset_body(doc, ctx, _LONG)
    found = find_first(doc, _LONG)
    new = _LONG.replace("quick", "fast").replace("lazy", "sleepy")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, found, new, True)
    changes = agent_changes(doc)
    assert len(changes) == 2, "a 2-word tweak must split into 2 surgical changes: %r" % changes
    assert sorted(c["old"] for c in changes) == ["lazy", "quick"], changes
    assert sorted(c["new"] for c in changes) == ["fast", "sleepy"], changes


@native_test
@with_native_doc("writer")
def test_split_adjacent_words_agglutinate_into_one_change_uno(ctx, doc):
    """Two ADJACENT changed words collapse into ONE surgical change (consecutive run)."""
    reset_body(doc, ctx, _LONG)
    found = find_first(doc, _LONG)
    new = _LONG.replace("quick brown", "slow grey")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, found, new, True)
    changes = agent_changes(doc)
    assert len(changes) == 1, "adjacent changed words must agglutinate into 1 change: %r" % changes
    assert changes[0]["old"] == "quick brown" and changes[0]["new"] == "slow grey", changes[0]


@native_test
@with_native_doc("writer")
def test_split_changes_resolve_individually_uno(ctx, doc):
    """Each surgical change is its own reviewable unit -- accept one, the other stays."""
    reset_body(doc, ctx, _LONG)
    found = find_first(doc, _LONG)
    new = _LONG.replace("quick", "fast").replace("lazy", "sleepy")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, found, new, True)
    changes = agent_changes(doc)
    assert len(changes) == 2, changes
    tok = [c["token"] for c in changes if c["new"] == "fast"][0]
    assert resolve_agent_change(doc, ctx, tok, True)[0].status == ResolveStatus.RESOLVED, "one surgical change must resolve alone"
    left = agent_changes(doc)
    assert len(left) == 1 and left[0]["new"] == "sleepy", "the other surgical change stays pending: %r" % left


@native_test
@with_native_doc("writer")
def test_split_large_change_stays_single_block_uno(ctx, doc):
    """A change above the threshold (most words changed) stays ONE clean block edit."""
    reset_body(doc, ctx, "alpha beta gamma")
    found = find_first(doc, "alpha beta gamma")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, found, "totally different replacement words", True)
    changes = agent_changes(doc)
    assert len(changes) == 1, "a >threshold change must stay a single block change: %r" % changes


@native_test
@with_native_doc("writer")
def test_split_accept_all_reconstructs_new_text_uno(ctx, doc):
    """Accepting every surgical change yields exactly the agent's intended new text."""
    para = "The quick brown fox jumps over the lazy dog."
    new = "The fast brown fox leaps over the lazy dog."  # quick->fast, jumps->leaps
    reset_body(doc, ctx, para)
    found = find_first(doc, para)
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, found, new, True)
    assert len(agent_changes(doc)) == 2, agent_changes(doc)
    accept_all_changes(doc, ctx)
    assert _para_with(doc, "brown") == new, "accepting all surgical edits must yield the new text, got %r" % _para_with(doc, "brown")


@native_test
@with_native_doc("writer")
def test_review_payload_includes_final_text_uno(ctx, doc):
    """Per-change final_text is the CHANGE's OWN region (scoped to its anchor span), not
    the whole paragraph -- so neighbouring changes in the same paragraph don't contaminate each
    other's report, and a change deep in a long paragraph is never truncated out of the preview."""
    reset_body(doc, ctx, "Intro.", _LONG)
    found = find_first(doc, _LONG)
    new = _LONG.replace("quick", "fast").replace("lazy", "sleepy")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, found, new, True)
        payload = session._review_payload(complete=False, timed_out=False)
    changes = payload["changes"]
    assert len(changes) == 2, changes
    fts = [c.get("final_text") or "" for c in changes]
    joined = " ".join(fts)
    # Each change reports its own inserted word; struck old text is skipped (no "quickfast" glue).
    assert "fast" in joined and "sleepy" in joined, fts
    assert "quickfast" not in joined and "sleepylazy" not in joined, fts
    # Scoped per change -> the two reports differ, and neither carries the OTHER change's word
    # or the unrelated "brown" between them, which a whole-paragraph final_text would include.
    fast_ft = next(ft for ft in fts if "fast" in ft)
    sleepy_ft = next(ft for ft in fts if "sleepy" in ft)
    assert "sleepy" not in fast_ft and "brown" not in fast_ft, fast_ft
    assert "fast" not in sleepy_ft and "brown" not in sleepy_ft, sleepy_ft


@native_test
@with_native_doc("writer")
def test_e2e_split_navigate_resolve_report_uno(ctx, doc):
    """End-to-end (logical, not GUI): agent edit changes 2 words in a long paragraph -> splits into
    2 surgical changes -> fast-travel visits them -> accept one individually ->
    per-change report shows outcome + final_text."""
    from plugin.writer.inline_review import (ResolveStatus, goto_adjacent_agent_change,
                                             resolve_agent_change)
    from plugin.writer.review_scan import agent_change_presence
    reset_body(doc, ctx, "Intro.", _LONG)
    found = find_first(doc, _LONG)
    new = _LONG.replace("quick", "fast").replace("lazy", "sleepy")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, found, new, True)
        assert agent_change_presence(doc)[0] == 2, "split into 2 surgical changes"
        doc.getCurrentController().getViewCursor().gotoRange(doc.getText().getStart(), False)
        first = goto_adjacent_agent_change(doc, True)
        assert first is not None, "fast-travel must land on a change"
        assert resolve_agent_change(doc, ctx, first, True)[0].status == ResolveStatus.RESOLVED, "accept that one alone"
        assert agent_change_presence(doc)[0] == 1, "the other stays pending"
        payload = session._review_payload(complete=False, timed_out=False)
    chs = payload["changes"]
    assert len(chs) == 2, chs
    # Each outcome is scoped to the change's own region, so a PARTIAL resolution of two changes
    # sharing a paragraph reports the accepted one as "accepted" and the other as "pending"
    # rather than one answer for the whole paragraph.
    by_outcome = {c["outcome"]: c for c in chs}
    assert set(by_outcome) == {"accepted", "pending"}, chs
    assert "fast" in (by_outcome["accepted"]["final_text"] or ""), by_outcome["accepted"]
    assert "sleepy" in (by_outcome["pending"]["final_text"] or ""), by_outcome["pending"]


@native_test
@with_native_doc("writer")
def test_pure_insertion_and_deletion_outcomes_uno(ctx, doc):
    """Edge: pure-insertion and pure-deletion changes (the redline shapes the scoping fix
    changed, not covered by the replace tests) report outcome + final_text from their own scoped
    anchor span."""
    # Pure insertion, accepted -> "accepted", inserted word present in final_text.
    reset_body(doc, ctx, "The lazy dog.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, find_first(doc, "dog"), "dog runs", True)
        chs = agent_changes(doc)
        assert len(chs) == 1 and "runs" in chs[0]["new"], chs
        assert resolve_agent_change(doc, ctx, chs[0]["token"], True)[0].status == ResolveStatus.RESOLVED
        ins = session._review_payload(complete=False, timed_out=False)["changes"][0]
    assert ins["outcome"] == "accepted" and "runs" in (ins["final_text"] or ""), ins

    # Pure deletion, rejected -> "rejected", restored word present in final_text.
    reset_body(doc, ctx, "The lazy dog.")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, find_first(doc, "lazy "), "", True)
        chs = agent_changes(doc)
        assert len(chs) == 1 and "lazy" in chs[0]["old"], chs
        assert resolve_agent_change(doc, ctx, chs[0]["token"], False)[0].status == ResolveStatus.RESOLVED
        dele = session._review_payload(complete=False, timed_out=False)["changes"][0]
    assert dele["outcome"] == "rejected" and "lazy" in (dele["final_text"] or ""), dele


@native_test
@with_native_doc("writer")
def test_split_three_runs_resolve_individually_and_reconstruct_uno(ctx, doc):
    """THREE surgical changes in one paragraph -> three independently reviewable changes. This
    exercises right-to-left offset application for 3+ runs (not just two words): resolve the middle
    one alone, then accept the rest and confirm the paragraph reconstructs to the agent's text exactly."""
    base = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu"
    reset_body(doc, ctx, "Intro.", base)
    found = find_first(doc, base)
    new = base.replace("beta", "BETA").replace("delta", "DELTA").replace("zeta", "ZETA")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, found, new, True)
        chs = agent_changes(doc)
        assert len(chs) == 3, chs   # three independent surgical runs
        mid = [c for c in chs if "DELTA" in c["new"]][0]
        assert resolve_agent_change(doc, ctx, mid["token"], True)[0].status == ResolveStatus.RESOLVED  # accept the middle alone
        assert len(agent_changes(doc)) == 2, "the other two stay pending"
    accept_all_changes(doc, ctx)  # accept the remaining two
    assert _para_with(doc, "alpha") == new, "paragraph must reconstruct to the agent's text exactly"


@native_test
@with_native_doc("writer")
def test_final_text_not_truncated_for_deep_change_uno(ctx, doc):
    """A change deep in a long paragraph (well past the preview cap) is still shown in
    final_text, because final_text is the change's OWN region, not the paragraph's first N chars."""
    long_para = ("alpha " * 120) + "TARGETWORD " + ("omega " * 40)  # TARGETWORD sits ~720 chars in
    reset_body(doc, ctx, "Intro.", long_para)
    found = find_first(doc, long_para)
    new = long_para.replace("TARGETWORD", "REPLACEMENT")
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, found, new, True)
        payload = session._review_payload(complete=False, timed_out=False)
    chs = payload["changes"]
    assert len(chs) == 1, chs
    ft = chs[0]["final_text"] or ""
    assert "REPLACEMENT" in ft, "deep change must appear in final_text (N2): %r" % ft


@native_test
@with_native_doc("writer")
def test_block_redline_spans_uno(ctx, doc):
    """_block_redline_spans returns [] on a clean block, None on multi-paragraph, and clipped spans on redlined text."""
    from plugin.writer.surgical_replace import _BlockChange, _block_redline_spans

    reset_body(doc, ctx, "Just some plain words here.")
    assert _block_redline_spans(find_first(doc, "Just some plain words here."), bookmark_offsets=set()) == []

    reset_body(doc, ctx, "First para here.", "Second para here.")
    cur = doc.getText().createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    assert _block_redline_spans(cur, bookmark_offsets=set()) is None

    reset_body(doc, ctx, "Alpha beta gamma delta.")
    with recording_as(doc, ctx, "Alice"):
        f = find_first(doc, "beta")
        tc = f.getText().createTextCursorByRange(f)
        tc.setString("")
        f.getText().insertString(tc, "BETA", False)
    para = find_first(doc, "Alpha")
    pc = para.getText().createTextCursorByRange(para.getStart())
    pc.gotoStartOfParagraph(False)
    pc.gotoEndOfParagraph(True)
    spans = _block_redline_spans(pc, bookmark_offsets=set())
    assert spans == [
        _BlockChange(6, 10, "Insert", "Alice"),
        _BlockChange(10, 14, "Delete", "Alice"),
    ]
    assert _block_redline_spans(find_first(doc, "delta"), bookmark_offsets=set()) == []
    assert _block_redline_spans(find_first(doc, " gamma"), bookmark_offsets=set()) == [_BlockChange(0, 0, "Delete", "Alice")]
    assert _block_redline_spans(find_first(doc, "Alpha "), bookmark_offsets=set()) == [_BlockChange(6, 6, "Insert", "Alice")]
    accept_all_changes(doc, ctx)


@native_test
@with_native_doc("writer")
def test_go_right_chunks_past_short_cap_uno(ctx, doc):
    """_go_right moves/selects correctly PAST goRight's 32767 short cap (chunked). This is
    the offset helper the surgical path uses; a raw goRight(>32767) overflows without chunking.
    Tested directly because the surgical path needs a search range (which we can't build for a
    35000-char block via findFirst)."""
    from plugin.doc.text_helpers import go_right
    reset_body(doc, ctx, ("word " * 7000) + "TARGET tail.")    # ~35000 chars, one paragraph, past the short cap
    cur = doc.getText().createTextCursor()
    cur.gotoStart(False)
    go_right(cur, len("word " * 7000), False)   # move to offset 35000 (> 32767)
    go_right(cur, len("TARGET"), True)          # select the next word
    assert cur.getString() == "TARGET", "chunked goRight landed at the wrong offset: %r" % cur.getString()


@native_test
@with_native_doc("writer")
def test_surgical_partial_apply_rolls_back_atomically_uno(ctx, doc):
    """Atomicity: when a surgical sub-edit fails AFTER an earlier one already landed (a
    replace deletes then inserts -- insertString can throw post-delete), the WHOLE batch must roll
    back. Proves the two UNO semantics the fix relies on and unit fakes can't: (a) undoing the
    grouped context removes the first sub-edit's tagged redlines, (b) the orphan anchor bookmark is
    cleaned -- so the document is byte-for-byte pristine and the failure is surfaced, not swallowed."""
    base = "The quick brown fox jumps over the lazy dog near the river."
    reset_body(doc, ctx, base)
    found = find_first(doc, base)
    new = base.replace("quick", "fast").replace("lazy", "sleepy")  # exactly two surgical sub-edits

    redlines_before = len(doc.getRedlines())
    bookmarks_before = set(doc.getBookmarks().getElementNames())

    real = surgical_replace.replace_preserving_format
    state = {"n": 0}

    def flaky(*a, **k):
        state["n"] += 1
        if state["n"] == 2:  # second applied sub-edit: simulate insertString failing after the delete
            raise RuntimeError("simulated mid-apply failure")
        return real(*a, **k)

    raised = False
    surgical_replace.replace_preserving_format = flaky
    try:
        with EditReviewSession(doc, ctx, enabled=True) as session:
            record_preserve_replace(session, doc, found, new, True)
    except RuntimeError as e:
        raised = True
        assert "mid-apply failure" in str(e), e
    finally:
        surgical_replace.replace_preserving_format = real

    assert raised, "a mid-apply sub-edit failure must propagate (honest failure), not be swallowed"
    assert state["n"] == 2, "expected 1 ok + 1 failing apply, got %d calls" % state["n"]
    # All-or-nothing: document rolled back to the original.
    assert _para_with(doc, "fox") == base, "paragraph must be rolled back to the original: %r" % _para_with(doc, "fox")
    assert len(doc.getRedlines()) == redlines_before, \
        "the first sub-edit's tracked change must be undone (no redlines left): %d" % len(doc.getRedlines())
    assert set(doc.getBookmarks().getElementNames()) == bookmarks_before, \
        "no orphan anchor bookmark may survive the rollback"
    assert len(session.changes) == 0, "partial change records must be trimmed: %r" % session.changes


@native_test
@with_native_doc("writer")
def test_surgical_first_subedit_failure_preserves_prior_undo_uno(ctx, doc):
    """Empty-context safety: if the FIRST surgical sub-edit fails BEFORE mutating anything,
    the undo context is empty and discarded on leave -- so the rollback must NOT call undo() (that
    would revert the user's PRIOR action). Proves the empty-context-discard semantics with a real
    undoable user edit that must survive the failed batch."""
    reset_body(doc, ctx, "Alpha beta gamma delta epsilon zeta.")
    # A real, undoable user edit BEFORE the agent batch -- it MUST survive the rollback.
    doc.setPropertyValue("RecordChanges", False)
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, " USEREDIT", False)
    assert "USEREDIT" in _para_with(doc, "Alpha"), "precondition: the user edit is present"

    base = "Alpha beta gamma delta epsilon zeta. USEREDIT"
    found = find_first(doc, base)
    new = base.replace("beta", "BETA").replace("delta", "DELTA")  # two surgical sub-edits

    real = surgical_replace.replace_preserving_format

    def always_fail(*a, **k):
        raise RuntimeError("first sub-edit fails before mutating")

    raised = False
    surgical_replace.replace_preserving_format = always_fail
    try:
        with EditReviewSession(doc, ctx, enabled=True) as session:
            record_preserve_replace(session, doc, found, new, True)
    except RuntimeError:
        raised = True
    finally:
        surgical_replace.replace_preserving_format = real

    assert raised, "the failure must propagate"
    assert "USEREDIT" in _para_with(doc, "Alpha"), \
        "rollback wrongly reverted the user's prior action: %r" % _para_with(doc, "Alpha")
    assert len(session.changes) == 0, "nothing was applied, so no change records: %r" % session.changes


@native_test
@with_native_doc("writer")
def test_prior_surgical_batch_survives_later_empty_failed_batch_uno(ctx, doc):
    """Two surgical batches in one session (the all_matches case) on a REAL undo manager.
    Batch 1 applies and leaves its uniquely-titled context on the undo stack; batch 2's first sub-edit
    fails before mutating, so its context is EMPTY and discarded on leave -- exposing batch 1's title
    on top. The per-batch-unique title must stop batch 2's rollback from undoing batch 1's good edit
    (a constant title would match and revert it)."""
    b1 = "The quick brown fox jumps over the lazy dog."
    b2 = "A nimble red cat leaps across the small wooden fence."
    reset_body(doc, ctx, b1, b2)
    new1 = b1.replace("quick", "fast").replace("lazy", "sleepy")
    new2 = b2.replace("nimble", "quick").replace("small", "tiny")

    real = surgical_replace.replace_preserving_format
    raised = False
    with EditReviewSession(doc, ctx, enabled=True) as session:
        record_preserve_replace(session, doc, find_first(doc, b1), new1, True)  # batch 1 succeeds
        changes_after_b1 = len(session.changes)
        assert changes_after_b1 >= 1, "batch 1 must record at least one change"

        def always_fail(*a, **k):  # batch 2's first sub-edit fails before mutating -> empty context
            raise RuntimeError("batch2 boom")

        surgical_replace.replace_preserving_format = always_fail
        try:
            record_preserve_replace(session, doc, find_first(doc, b2), new2, True)
        except RuntimeError:
            raised = True
        finally:
            surgical_replace.replace_preserving_format = real

        assert raised, "batch 2's failure must propagate"
        assert len(session.changes) == changes_after_b1, "batch 2 must not drop batch 1's records"

    # Batch 1's edit must still be present (NOT reverted by batch 2's rollback). _para_with skips the
    # tracked deletions, so the live paragraph reads as the post-accept text.
    assert "fast" in (_para_with(doc, "brown") or ""), \
        "batch 1's surgical edit was wrongly reverted by batch 2's rollback: %r" % _para_with(doc, "brown")


_CLAUSE = (
    "The Supplier shall deliver the Goods to the Buyer within thirty days of the Order Date, "
    "and the Buyer shall pay the Price as set out in Schedule A within sixty days after delivery."
)
_SLANT_ITALIC = uno.Enum("com.sun.star.awt.FontSlant", "ITALIC")


def _seed_clause(doc, ctx):
    reset_body(doc, ctx, _CLAUSE)
    for word in ("Supplier", "Goods"):
        find_first(doc, word).setPropertyValue("CharWeight", 150.0)
    find_first(doc, "Order Date").setPropertyValue("CharPosture", _SLANT_ITALIC)
    find_first(doc, "Schedule A").setPropertyValue("HyperLinkURL", "https://example.org/sched-a")


@native_test
@with_native_doc("writer")
def test_untracked_replace_keeps_formatting_boundaries_uno(ctx, doc):
    """An untracked whole-paragraph replace splits into per-word sub-edits so formatting stays put, and one undo reverts it."""
    _seed_clause(doc, ctx)
    before = tagged_runs(doc)
    new = _CLAUSE.replace("thirty", "forty")
    with EditReviewSession(doc, ctx, enabled=False) as session:
        assert record_preserve_replace(session, doc, find_first(doc, _CLAUSE), new, review=False) == FORMATTING_KEPT
    assert _para_with(doc, "forty") == new
    assert tagged_runs(doc) == before
    assert doc.getRedlines().getCount() == 0
    doc.getUndoManager().undo()
    assert _para_with(doc, "thirty") == _CLAUSE
    assert tagged_runs(doc) == before


@native_test
@with_native_doc("writer")
def test_user_recording_replace_keeps_formatting_after_accept_uno(ctx, doc):
    """With user Track Changes on and review Off, surgical split produces one Delete+Insert and Accept keeps formatting."""
    _seed_clause(doc, ctx)
    before = tagged_runs(doc)
    new = _CLAUSE.replace("thirty", "forty")
    doc.setPropertyValue("RecordChanges", True)
    try:
        with EditReviewSession(doc, ctx, enabled=False) as session:
            assert record_preserve_replace(session, doc, find_first(doc, _CLAUSE), new, review=False) == FORMATTING_KEPT
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert list_redline_types(doc) == ["Delete", "Insert"]
    accept_all_changes(doc, ctx)
    assert tagged_runs(doc) == before


@native_test
@with_native_doc("writer")
def test_one_char_sub_edit_at_link_end_keeps_link_uno(ctx, doc):
    """A one-character sub-edit at the end of a hyperlink keeps the link URL as one hint."""
    old = "See Schedule A and clause A."
    new = "See Schedule B and clause B."
    reset_body(doc, ctx, old)
    find_first(doc, "Schedule A").setPropertyValue("HyperLinkURL", "https://example.org/a")
    find_first(doc, "clause A").setPropertyValue("CharWeight", 150.0)
    with EditReviewSession(doc, ctx, enabled=False) as session:
        assert record_preserve_replace(session, doc, find_first(doc, old), new, review=False) == FORMATTING_KEPT
    assert tagged_runs(doc) == [("Schedule B", "L"), ("clause B", "B")], tagged_runs(doc)
    assert find_first(doc, "Schedule B").getPropertyValue("HyperLinkURL") == "https://example.org/a"


@native_test
@with_native_doc("writer")
def test_append_after_linked_word_does_not_spread_link_uno(ctx, doc):
    """Appending text after a linked one-char or multi-char word leaves the added tail unlinked."""
    for label in ("Schedule A", "Schedule 12"):
        old = f"See {label} within the term."
        new = f"See {label}, as amended, within the term."
        reset_body(doc, ctx, old)
        find_first(doc, label).setPropertyValue("HyperLinkURL", "https://example.org/ref")
        with EditReviewSession(doc, ctx, enabled=False) as session:
            assert record_preserve_replace(session, doc, find_first(doc, old), new, review=False) == FORMATTING_KEPT
        assert _para_with(doc, label) == new
        assert tagged_runs(doc) == [(label, "L")], tagged_runs(doc)


def _seed_alice_beta_replace(doc, ctx, body):
    reset_body(doc, ctx, body)
    with recording_as(doc, ctx, "Alice"):
        f = find_first(doc, "beta")
        tc = f.getText().createTextCursorByRange(f)
        tc.setString("")
        f.getText().insertString(tc, "BETA", False)
    pc = doc.getText().createTextCursor()
    pc.gotoStartOfParagraph(False)
    pc.gotoEndOfParagraph(True)
    return pc


@native_test
@with_native_doc("writer")
def test_surgical_beside_other_author_change_uno(ctx, doc):
    """Sub-edits abutting a foreign change or wholly inside a recorded foreign Insert stay surgical; crossing the edge falls back to whole-block."""
    from plugin.writer.review_authors import DELETE_AUTHOR, INSERT_AUTHOR

    with review_mode("record"):
        pc = _seed_alice_beta_replace(doc, ctx, "Alpha beta gamma delta epsilon.")
        with EditReviewSession(doc, ctx, enabled=True) as session:
            res = record_preserve_replace(session, doc, pc, "Alpha BETA gamma DELTA epsilon.", review=True)
            assert res == FORMATTING_KEPT
        assert len(session.changes) == 1
        pairs = {(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)}
        assert ("Insert", "Alice") in pairs and ("Delete", "Alice") in pairs
        assert ("Delete", DELETE_AUTHOR) in pairs and ("Insert", INSERT_AUTHOR) in pairs
        assert "deltaDELTA" in doc.getText().getString()
        accept_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha BETA gamma DELTA epsilon."

        pc = _seed_alice_beta_replace(doc, ctx, "Alpha beta gamma delta epsilon.")
        with EditReviewSession(doc, ctx, enabled=True) as session:
            assert record_preserve_replace(session, doc, pc, "Alpha BETA gamma DELTA epsilon.", review=True) == FORMATTING_KEPT
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha beta gamma delta epsilon."

        # Sub-edit on a word boundary abutting Alice's Insert end (10 == 10) -> stays surgical.
        def _seed_alice_insert():
            reset_body(doc, ctx, "Alpha gamma delta.")
            with recording_as(doc, ctx, "Alice"):
                f = find_first(doc, "gamma")
                tc = f.getText().createTextCursorByRange(f.getStart())
                f.getText().insertString(tc, "NEW ", False)
            pc = doc.getText().createTextCursor()
            pc.gotoStartOfParagraph(False)
            pc.gotoEndOfParagraph(True)
            return pc

        pc_abut = _seed_alice_insert()
        with EditReviewSession(doc, ctx, enabled=True) as session:
            assert record_preserve_replace(session, doc, pc_abut, "Alpha NEW GAMMA delta.", review=True) == FORMATTING_KEPT
        assert len(session.changes) == 1
        pairs_abut = {(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)}
        assert ("Insert", "Alice") in pairs_abut
        assert ("Delete", DELETE_AUTHOR) in pairs_abut and ("Insert", INSERT_AUTHOR) in pairs_abut
        accept_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha NEW GAMMA delta."

        pc_abut_reject = _seed_alice_insert()
        with EditReviewSession(doc, ctx, enabled=True) as session:
            assert record_preserve_replace(session, doc, pc_abut_reject, "Alpha NEW GAMMA delta.", review=True) == FORMATTING_KEPT
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha gamma delta."

        # Sub-edit on a word boundary abutting Alice's Delete end -> stays surgical.
        def _seed_alice_delete():
            reset_body(doc, ctx, "Alpha old gamma delta.")
            with recording_as(doc, ctx, "Alice"):
                find_first(doc, "old ").setString("")
            pc = doc.getText().createTextCursor()
            pc.gotoStartOfParagraph(False)
            pc.gotoEndOfParagraph(True)
            return pc

        pc_del_abut = _seed_alice_delete()
        with EditReviewSession(doc, ctx, enabled=True) as session:
            assert record_preserve_replace(session, doc, pc_del_abut, "Alpha GAMMA delta.", review=True) == FORMATTING_KEPT
        pairs_del = {(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)}
        assert ("Delete", "Alice") in pairs_del
        assert ("Delete", DELETE_AUTHOR) in pairs_del and ("Insert", INSERT_AUTHOR) in pairs_del
        accept_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha GAMMA delta."

        pc_del_reject = _seed_alice_delete()
        with EditReviewSession(doc, ctx, enabled=True) as session:
            assert record_preserve_replace(session, doc, pc_del_reject, "Alpha GAMMA delta.", review=True) == FORMATTING_KEPT
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha old gamma delta."

        # Sub-edit wholly inside Alice's Insert -> stays surgical when recording.
        pc_inside = _seed_alice_insert()
        with EditReviewSession(doc, ctx, enabled=True) as session:
            assert record_preserve_replace(session, doc, pc_inside, "Alpha OLD gamma delta.", review=True) == FORMATTING_KEPT
        assert len(session.changes) == 1
        assert doc.getText().getString() == "Alpha NEWOLD gamma delta."
        accept_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha OLD gamma delta."

        # Sub-edit crossing Alice's Insert edge -> whole-block fallback.
        pc_overlap = _seed_alice_insert()
        with EditReviewSession(doc, ctx, enabled=True) as session:
            assert record_preserve_replace(session, doc, pc_overlap, "Alpha OLD-GAMMA delta.", review=True) == FORMATTING_FLATTENED
        assert len(session.changes) == 1
        assert doc.getText().getString().endswith("Alpha OLD-GAMMA delta.")
        accept_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha OLD-GAMMA delta."

        # One char further -> surgical again.
        pc_clear = _seed_alice_beta_replace(doc, ctx, "Alpha beta gamma delta.")
        with EditReviewSession(doc, ctx, enabled=True) as session:
            assert record_preserve_replace(session, doc, pc_clear, "Alpha BETA GAMMA delta.", review=True) == FORMATTING_KEPT
        assert doc.getText().getString() == "Alpha BETAbeta gammaGAMMA delta."
        accept_all_changes(doc, ctx)

    # Track Changes off: abutting Alice's Insert stays surgical and preserves Alice's redline.
    with review_mode("off"):
        pc_off = _seed_alice_insert()
        with EditReviewSession(doc, ctx, enabled=False) as session:
            assert record_preserve_replace(session, doc, pc_off, "Alpha NEW GAMMA delta.", review=False) == FORMATTING_KEPT
        assert {(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)} == {("Insert", "Alice")}
        accept_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha NEW GAMMA delta."

        pc_off_reject = _seed_alice_insert()
        with EditReviewSession(doc, ctx, enabled=False) as session:
            assert record_preserve_replace(session, doc, pc_off_reject, "Alpha NEW GAMMA delta.", review=False) == FORMATTING_KEPT
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha GAMMA delta."

        # Track Changes off: abutting Alice's Delete stays surgical and preserves Alice's redline.
        pc_del_off = _seed_alice_delete()
        with EditReviewSession(doc, ctx, enabled=False) as session:
            assert record_preserve_replace(session, doc, pc_del_off, "Alpha GAMMA delta.", review=False) == FORMATTING_KEPT
        assert {(r["type"], r["RedlineAuthor"]) for r in list_redlines(doc)} == {("Delete", "Alice")}
        accept_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha GAMMA delta."

        pc_del_off_reject = _seed_alice_delete()
        with EditReviewSession(doc, ctx, enabled=False) as session:
            assert record_preserve_replace(session, doc, pc_del_off_reject, "Alpha GAMMA delta.", review=False) == FORMATTING_KEPT
        reject_all_changes(doc, ctx)
        assert doc.getText().getString() == "Alpha old GAMMA delta."


@native_test
@with_native_doc("writer")
def test_identical_visible_text_over_pending_deletion_returns_no_change_uno(ctx, doc):
    """Identical visible text over a pending deletion writes nothing and returns a no-change message."""
    from plugin.tests.testing_utils import native_writer_tool_context
    from plugin.writer.apply_document_content import ApplyDocumentContent

    reset_body(doc, ctx, "Alpha old beta.")
    with recording_as(doc, ctx, "Alice"):
        find_first(doc, "old ").setString("")

    before_redlines = len(list_redlines(doc))
    with review_mode("record"):
        res = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Alpha beta.",
            content="Alpha beta.",
        )
    assert res["status"] == "ok", res
    assert res["replaced_count"] == 0, res
    assert res["message"] == "No change needed (visible text is already identical).", res
    assert len(list_redlines(doc)) == before_redlines

    # all_matches with every match identical must not append the multi-occurrence edited_context note.
    reset_body(doc, ctx, "Alpha old beta.", "Alpha beta.")
    with recording_as(doc, ctx, "Alice"):
        find_first(doc, "old ").setString("")
    with review_mode("record"):
        res_all = ApplyDocumentContent().execute(
            native_writer_tool_context(doc, ctx),
            target="search",
            old_content="Alpha beta.",
            content="Alpha beta.",
            all_matches=True,
        )
    assert res_all["status"] == "ok", res_all
    assert res_all["replaced_count"] == 0, res_all
    assert res_all["message"] == "No change needed (visible text is already identical).", res_all
