# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for EditReviewSession, redline tagging, and string_skipping_redline (no UNO)."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from plugin.writer.review_scan import make_agent_token, session_token_prefix
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum


# --------------------------------- snapshot_redline_ids reliability + record_mutation fail-closed

_RAISE = object()  # marker: a redline whose RedlineIdentifier read should raise


class _FakeRl:
    def __init__(self, rid, raise_set=False, comment="", raise_comment=False, raise_revert=False,
                 start=None, end=None, author="", redline_type="Insert"):
        self._rid = rid
        self._author = author
        self._type = redline_type
        self._raise_set = raise_set
        self._raise_revert = raise_revert  # tagging (set token) succeeds, but reverting (set "") fails
        self._raise_comment = raise_comment
        self.comment = comment  # current RedlineComment: getPropertyValue returns it, setPropertyValue updates it
        self._start = start
        self._end = end

    def getPropertyValue(self, name):
        if name == "RedlineComment":
            if self._raise_comment:
                raise RuntimeError("comment unreadable")
            return self.comment
        if name == "RedlineDateTime":
            return None
        if name == "RedlineSuccessorData":
            return ()
        if name == "RedlineAuthor":
            return self._author
        if name == "RedlineType":
            return self._type
        if name == "RedlineStart" and self._start is not None:
            return self._start
        if name == "RedlineEnd" and self._end is not None:
            return self._end
        assert name == "RedlineIdentifier"
        if self._rid is _RAISE:
            raise RuntimeError("identifier unreadable")
        return self._rid

    def setPropertyValue(self, name, val):
        assert name == "RedlineComment"
        if self._raise_set:
            raise RuntimeError("set boom")
        if self._raise_revert and val == "":
            raise RuntimeError("revert boom")  # cannot clear the tag -> orphan
        self.comment = val


class _MutateThenThrow(_FakeRl):
    def setPropertyValue(self, name, val):
        if val == "":
            raise RuntimeError("revert cannot clear it")  # revert fails WITHOUT clearing
        self.comment = val                                # tag writes the token...
        raise RuntimeError("set wrote then threw")        # ...then throws


class _FakeEnum:
    def __init__(self, items, raise_hasmore=False):
        self._items = list(items)
        self._raise_hasmore = raise_hasmore

    def hasMoreElements(self):
        if self._raise_hasmore:
            raise RuntimeError("hasMore boom")
        return bool(self._items)

    def nextElement(self):
        return self._items.pop(0)


class _FakeRedlines:
    def __init__(self, items, count=None, raise_enum=False, raise_count=False, raise_hasmore=False):
        # items may be raw ids (wrapped in _FakeRl) or already-built _FakeRl objects
        self._items = [r if isinstance(r, _FakeRl) else _FakeRl(r) for r in items]
        self._count = count
        self._raise_enum = raise_enum
        self._raise_count = raise_count
        self._raise_hasmore = raise_hasmore

    def getCount(self):
        if self._raise_count:
            raise RuntimeError("count boom")
        return len(self._items) if self._count is None else self._count

    def createEnumeration(self):
        if self._raise_enum:
            raise RuntimeError("enum boom")
        return _FakeEnum(self._items, raise_hasmore=self._raise_hasmore)


def _redlines_doc(items, count=None, raise_enum=False, raise_count=False, raise_hasmore=False):
    doc = MagicMock()
    doc.getRedlines.return_value = _FakeRedlines(items, count, raise_enum, raise_count, raise_hasmore)
    return doc


def test_snapshot_redline_ids_reliable_when_complete():
    from plugin.writer.review_scan import snapshot_redline_ids
    ids, ok = snapshot_redline_ids(_redlines_doc(["a", "b"]))
    assert ok is True and {key[0] for key in ids} == {"a", "b"}


def test_snapshot_redline_ids_unreliable_on_silent_truncation():
    # 1 redline enumerated but getCount() reports 2 -> a pre-existing redline may be unseen -> a later
    # edit's new-redline diff could misclassify it -> unreliable.
    from plugin.writer.review_scan import snapshot_redline_ids
    _, ok = snapshot_redline_ids(_redlines_doc(["a"], count=2))
    assert ok is False


def test_snapshot_redline_ids_unreliable_on_unreadable_identifier():
    from plugin.writer.review_scan import snapshot_redline_ids
    _, ok = snapshot_redline_ids(_redlines_doc(["a", _RAISE]))
    assert ok is False


def test_snapshot_redline_ids_unreliable_on_enum_error():
    from plugin.writer.review_scan import snapshot_redline_ids
    _, ok = snapshot_redline_ids(_redlines_doc(["a"], raise_enum=True))
    assert ok is False


def test_snapshot_redline_ids_unreliable_on_count_error():
    from plugin.writer.review_scan import snapshot_redline_ids
    _, ok = snapshot_redline_ids(_redlines_doc(["a"], raise_count=True))
    assert ok is False


def test_snapshot_redline_ids_unreliable_on_hasmore_error():
    # hasMoreElements() throwing must honor the (ids, False) contract, not propagate.
    from plugin.writer.review_scan import snapshot_redline_ids
    _, ok = snapshot_redline_ids(_redlines_doc(["a"], raise_hasmore=True))
    assert ok is False


# ----------------------------------------------- _new_redlines_complete + _tag_new_redlines

def test_new_redlines_complete_finds_new_when_complete():
    from plugin.writer.review_scan import new_redlines_since as _new_redlines_complete
    from plugin.writer.review_scan import snapshot_redline_ids
    before, _ok = snapshot_redline_ids(_redlines_doc(["old"]))
    new, ok = _new_redlines_complete(_redlines_doc(["old", "new1", "new2"]), before)
    assert ok is True and len(new) == 2


def test_new_redlines_complete_unreliable_on_silent_truncation():
    from plugin.writer.review_scan import new_redlines_since as _new_redlines_complete
    _, ok = _new_redlines_complete(_redlines_doc(["old", "new1"], count=3), {"old"})
    assert ok is False


def test_new_redlines_complete_unreliable_on_unreadable_id():
    from plugin.writer.review_scan import new_redlines_since as _new_redlines_complete
    _, ok = _new_redlines_complete(_redlines_doc(["old", _RAISE]), {"old"})
    assert ok is False


def test_new_redlines_complete_unreliable_on_hasmore_error():
    from plugin.writer.review_scan import new_redlines_since as _new_redlines_complete
    _, ok = _new_redlines_complete(_redlines_doc(["old"], raise_hasmore=True), {"old"})
    assert ok is False


def test_tag_new_redlines_success_tags_all():
    from plugin.writer.edit_review import _tag_new_redlines
    rls = [_FakeRl("a"), _FakeRl("b")]
    assert _tag_new_redlines(rls, "TOKEN") == (True, 0)   # success, no orphans
    assert all(r.comment == "TOKEN" for r in rls)


def test_tag_new_redlines_all_or_nothing_reverts_on_failure():
    # Tagging the second redline fails -> the first tag is REVERTED so the change is never half-tagged.
    # A CLEAN revert is (False, 0) -- failure, no orphan.
    from plugin.writer.edit_review import _tag_new_redlines
    rl1, rl2 = _FakeRl("a"), _FakeRl("b", raise_set=True)
    assert _tag_new_redlines([rl1, rl2], "TOKEN") == (False, 0)
    assert rl1.comment == ""      # reverted (back to a fresh redline's empty comment)
    assert rl2.comment == ""      # never tagged (set always raised)


def test_tag_new_redlines_reports_orphan_count_when_revert_fails():
    # rl1 tags OK but its revert fails; rl2's tag fails (triggering the revert). The revert of rl1
    # cannot remove the token -> (False, 1): failure with one orphan. success and the count are
    # SEPARATE so the caller can never read it as success.
    from plugin.writer.edit_review import _tag_new_redlines
    rl1, rl2 = _FakeRl("a", raise_revert=True), _FakeRl("b", raise_set=True)
    assert _tag_new_redlines([rl1, rl2], "TOKEN") == (False, 1)
    assert rl1.comment == "TOKEN"   # still tagged -- the orphan
    assert rl2.comment == ""        # never tagged (set always raised)


def test_tag_new_redlines_single_redline_orphan_is_failure_not_success():
    # KEY case: ONE redline that mutates-then-throws and can't be reverted. orphans == len
    # == 1, which an ambiguous int return would make look like full success. The (bool, int) return
    # keeps it a FAILURE: (False, 1).
    from plugin.writer.edit_review import _tag_new_redlines

    rl = _MutateThenThrow("a")
    assert _tag_new_redlines([rl], "TOKEN") == (False, 1)   # FAILURE, not (True, ...)
    assert rl.comment == "TOKEN"                             # the orphan tag remains


def _anchor_pair(span_error=None):
    start = MagicMock()
    end = MagicMock()
    text = MagicMock()
    cursor = MagicMock()
    start.getText.return_value = text
    end.getText.return_value = text
    text.createTextCursorByRange.return_value = cursor
    cursor.getText.return_value = text
    if span_error is not None:
        cursor.gotoRange.side_effect = span_error
    return start, end


def test_record_mutation_single_orphan_not_registered():
    # A SINGLE new redline that mutates-then-throws (orphan==len==1). record_mutation must
    # NOT register it as a successful change -- it went through the failure path.
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    start, end = _anchor_pair()
    rl = _MutateThenThrow("a", start=start, end=end)
    with _patch.object(session, "_redline_idents", return_value=(set(), True)), \
         _patch("plugin.writer.review_scan.new_redlines_since", return_value=([rl], True)), \
         _patch("plugin.writer.edit_review.string_skipping_redline", return_value=""):
        result = session.record_mutation(lambda: "r")

    assert result == "r"
    assert session.changes == []   # NOT registered -- the single-orphan failure isn't success


def test_record_mutation_does_not_register_when_revert_leaves_orphan():
    # A dirty revert (orphan remains) must NOT register the change (no half-tagged reviewable change).
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    start, end = _anchor_pair()
    rl1 = _FakeRl("a", raise_revert=True, start=start, end=end)
    rl2 = _FakeRl("b", raise_set=True, start=start, end=end)
    with _patch.object(session, "_redline_idents", return_value=(set(), True)), \
         _patch("plugin.writer.review_scan.new_redlines_since", return_value=([rl1, rl2], True)), \
         _patch("plugin.writer.edit_review.string_skipping_redline", return_value=""):
        result = session.record_mutation(lambda: "r")

    assert result == "r"
    assert session.changes == []   # not registered despite the orphan


# ---------------------------------------- _review_payload / _outcome honor pending reliability

def test_review_payload_reports_pending_on_unreliable_snapshot():
    # An unreliable pending scan must report a non-listed change as "pending", never a guessed outcome
    # from the anchor text.
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    session.changes = [ChangeRecord("t", "bm", "ACCEPTED", "REJECTED", "", "")]
    with _patch.object(session, "_pending_tokens", return_value=(set(), False)), \
         _patch.object(session, "_change_text_at_anchor", return_value="ACCEPTED"):
        payload = session._review_payload(complete=False, timed_out=True)
    assert payload["changes"][0]["outcome"] == "pending"   # NOT "accepted" -- snapshot unreliable


def test_outcome_when_anchor_is_gone():
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True

    # 1. Rejected pure insertion (rejected_text == "") -> "rejected"
    rec_ins = ChangeRecord("t1", "bm1", accepted_text="new text", rejected_text="", original_preview="", proposed_preview="")
    with _patch.object(session, "_change_text_at_anchor", return_value=None):
        assert session._outcome(rec_ins, pending_tokens=set(), pending_reliable=True) == "rejected"

    # 2. Accepted pure deletion (accepted_text == "") -> "accepted"
    rec_del = ChangeRecord("t2", "bm2", accepted_text="", rejected_text="old text", original_preview="", proposed_preview="")
    with _patch.object(session, "_change_text_at_anchor", return_value=None):
        assert session._outcome(rec_del, pending_tokens=set(), pending_reliable=True) == "accepted"

    # 3. Modification where anchor is gone -> "modified"
    rec_mod = ChangeRecord("t3", "bm3", accepted_text="new", rejected_text="old", original_preview="", proposed_preview="")
    with _patch.object(session, "_change_text_at_anchor", return_value=None):
        assert session._outcome(rec_mod, pending_tokens=set(), pending_reliable=True) == "modified"


def test_review_payload_header_and_outcomes_stay_consistent_on_unreliable_rescan():
    # Even if the caller passes complete=True (its loop scan was clean), a transient UNRELIABLE re-scan
    # inside the payload must downgrade complete to False so the header matches the all-"pending"
    # outcomes -- never complete=True alongside pending outcomes (consistency).
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    session.changes = [ChangeRecord("t", "bm", "ACCEPTED", "REJECTED", "", "")]
    with _patch.object(session, "_pending_tokens", return_value=(set(), False)), \
         _patch.object(session, "_change_text_at_anchor", return_value="ACCEPTED"):
        payload = session._review_payload(complete=True, timed_out=False)
    assert payload["complete"] is False                      # downgraded -- scan unreliable
    assert payload["changes"][0]["outcome"] == "pending"     # header and body agree


def test_outcome_ignores_edge_paragraph_breaks():
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True

    rec = ChangeRecord("t1", "bm1", accepted_text="A\n", rejected_text="one\n", original_preview="", proposed_preview="")
    with _patch.object(session, "_change_text_at_anchor", return_value="A"):
        assert session._outcome(rec, pending_tokens=set(), pending_reliable=True) == "accepted"
    with _patch.object(session, "_change_text_at_anchor", return_value="one"):
        assert session._outcome(rec, pending_tokens=set(), pending_reliable=True) == "rejected"

    rec_empty = ChangeRecord("t2", "bm2", accepted_text="\n", rejected_text="", original_preview="", proposed_preview="")
    with _patch.object(session, "_change_text_at_anchor", return_value="\n\n"):
        assert session._outcome(rec_empty, pending_tokens=set(), pending_reliable=True) == "modified"


def test_record_mutation_does_not_tag_when_after_scan_incomplete():
    # before-snapshot reliable, but the post-edit scan is incomplete -> leave the edit untagged rather
    # than register a half-tagged change.
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    applied = {"n": 0}

    def apply_fn():
        applied["n"] += 1
        return "r"

    start, end = _anchor_pair()
    rl = _FakeRl("new", start=start, end=end)
    with _patch.object(session, "_redline_idents", return_value=({"x"}, True)), \
         _patch("plugin.writer.review_scan.new_redlines_since", return_value=([rl], False)), \
         _patch("plugin.writer.edit_review.string_skipping_redline", return_value=""):
        result = session.record_mutation(apply_fn)

    assert result == "r" and applied["n"] == 1 and session.changes == []


# ------------------------------------------- _pending_tokens reliability + wait_for_review fail-closed

def test_pending_tokens_reliable_lists_only_session_tokens():
    # Pending is the intersection of this session's prefix with registered ChangeRecords.
    # An orphan tag (same prefix, never registered) must not appear: it has no review row.
    from plugin.writer.edit_review import ChangeRecord, EditReviewSession
    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    mine = session_token_prefix(session.session_id) + "0"
    orphan = session_token_prefix(session.session_id) + "1"
    session.changes = [ChangeRecord(mine, "bm", "", "", "", "")]
    session.doc = _redlines_doc([_FakeRl("i1", comment=mine),
                                 _FakeRl("i2", comment=orphan),
                                 _FakeRl("i3", comment="wa-review:other:0"),
                                 _FakeRl("i4", comment="")])
    pending, ok = session._pending_tokens()
    assert ok is True and pending == {mine}   # orphan, other-session, and empty comments excluded


def test_pending_tokens_unreliable_on_silent_truncation():
    from plugin.writer.edit_review import EditReviewSession
    session = EditReviewSession(_redlines_doc([_FakeRl("i1", comment="")], count=2), MagicMock(),
                                enabled=True)
    session._active = True
    _, ok = session._pending_tokens()
    assert ok is False


def test_pending_tokens_unreliable_on_unreadable_comment():
    from plugin.writer.edit_review import EditReviewSession
    session = EditReviewSession(_redlines_doc([_FakeRl("i1", raise_comment=True)]), MagicMock(),
                                enabled=True)
    session._active = True
    _, ok = session._pending_tokens()
    assert ok is False


def test_wait_for_review_not_complete_on_unreliable_pending():
    # An unreliable pending scan must NOT be read as "done": wait keeps going until the deadline and
    # reports complete=False / timed_out=True, never a false completion.
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    session.changes = [ChangeRecord("t", None, "", "", "", "")]
    with _patch.object(session, "_pending_tokens", return_value=(set(), False)):
        result = session.wait_for_review(timeout=0.0, poll=0.01)
    assert result["complete"] is False and result["timed_out"] is True


@pytest.mark.parametrize(("author", "comment", "redline_type", "pending"), [
    ("WriterAgent", "", "Insert", True),                     # Undo then Redo brought the change back untagged
    ("WriterAgent (deletions)", "ask Bob", "Delete", True),  # the user rewrote the change comment
    ("Alice", "", "Insert", False),                          # another author's redline next to the change
    ("WriterAgent", "", "ParagraphFormat", False),           # an untagged agent format redline
])
def test_untagged_agent_redline_at_the_anchor_keeps_the_change_pending(author, comment, redline_type, pending):
    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    token = make_agent_token(session.session_id, 0)
    anchor = MagicMock()
    anchor.getText.return_value.compareRegionStarts.return_value = 0  # touching
    session.changes = [ChangeRecord(token, anchor, "NEW", "OLD", "", "")]
    session.doc = _redlines_doc([
        _FakeRl("r", comment=comment, author=author, redline_type=redline_type, start=MagicMock(), end=MagicMock())
    ])
    session.doc.getPropertyValue.return_value = b""  # RedlineProtectionKey: not protected

    assert session._pending_tokens() == ({token} if pending else set(), True)
    result = session.wait_for_review(timeout=0.1, poll=0.05)

    assert result["complete"] is (not pending), result
    assert (result["changes"][0]["outcome"] == "pending") is pending, result


def test_wait_for_review_orphan_token_does_not_block_after_registered_change_resolves():
    # The registered change's token is gone. An unregistered wa-review tag from a failed
    # tag or a failed missing-anchor clear is still on a redline. wait_for_review must
    # not loop on that orphan; the user has no review row for it.
    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    registered = make_agent_token(session.session_id, 0)
    orphan = make_agent_token(session.session_id, 1)
    session.changes = [ChangeRecord(registered, None, "NEW", "OLD", "", "")]
    session.doc = _redlines_doc([
        _FakeRl("orphan", comment=orphan),
        _FakeRl("user", comment="a user redline"),
    ])
    result = session.wait_for_review(timeout=0.2, poll=0.05)
    assert result["complete"] is True
    assert result["timed_out"] is False
    assert [change["id"] for change in result["changes"]] == [registered]


def test_wait_for_review_still_waits_on_open_registered_change_beside_orphan():
    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    registered = make_agent_token(session.session_id, 0)
    orphan = make_agent_token(session.session_id, 1)
    session.changes = [ChangeRecord(registered, None, "NEW", "OLD", "", "")]
    session.doc = _redlines_doc([
        _FakeRl("open", comment=registered),
        _FakeRl("orphan", comment=orphan),
    ])
    result = session.wait_for_review(timeout=0.0, poll=0.01)
    assert result["complete"] is False
    assert result["timed_out"] is True
    assert result["changes"][0]["outcome"] == "pending"


def test_wait_for_review_aborts_when_still_reviewing_false():
    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    registered = make_agent_token(session.session_id, 0)
    session.changes = [ChangeRecord(registered, "", "NEW", "OLD", "", "")]
    session.doc = _redlines_doc([_FakeRl("open", comment=registered)])
    result = session.wait_for_review(
        timeout=0.2,
        poll=0.01,
        still_reviewing=lambda: False,
        cancel=None,
    )
    assert result["complete"] is False
    assert result["timed_out"] is False


def test_wait_for_review_still_reviewing_true_times_out():
    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    registered = make_agent_token(session.session_id, 0)
    session.changes = [ChangeRecord(registered, "", "NEW", "OLD", "", "")]
    session.doc = _redlines_doc([_FakeRl("open", comment=registered)])
    result = session.wait_for_review(
        timeout=0,
        poll=0.01,
        still_reviewing=lambda: True,
        cancel=None,
    )
    assert result["timed_out"] is True


def test_wait_for_review_unreliable_scan_does_not_complete_on_empty_intersection():
    # The partial scan sees only an orphan. getCount() says more redlines exist, so the
    # registered token might be in the unseen tail. Do not declare the review complete.
    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    registered = make_agent_token(session.session_id, 0)
    orphan = make_agent_token(session.session_id, 1)
    session.changes = [ChangeRecord(registered, "", "NEW", "OLD", "", "")]
    session.doc = _redlines_doc([_FakeRl("orphan", comment=orphan)], count=3)
    result = session.wait_for_review(timeout=0.0, poll=0.01)
    assert result["complete"] is False
    assert result["timed_out"] is True


def test_record_mutation_does_not_tag_when_before_snapshot_unreliable():
    # If the pre-edit redline snapshot is unreliable, the edit still APPLIES but is NOT tagged or
    # registered -- so a pre-existing user redline can never be mis-stamped as an agent change and
    # later resolved by Accept/Reject All.
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    applied = {"n": 0}

    def apply_fn():
        applied["n"] += 1
        return "result"

    start, end = _anchor_pair()
    rl = _FakeRl("new", start=start, end=end)
    with _patch.object(session, "_redline_idents", return_value=(set(), False)), \
         _patch("plugin.writer.review_scan.new_redlines_since", return_value=([rl], True)), \
         _patch("plugin.writer.edit_review.string_skipping_redline", return_value=""):
        result = session.record_mutation(apply_fn)

    assert result == "result"      # the edit ran
    assert applied["n"] == 1
    assert session.changes == []   # but nothing was registered/tagged


def test_record_mutation_does_not_register_when_anchor_span_fails():
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    applied = {"n": 0}

    def apply_fn():
        applied["n"] += 1
        return "r"

    start, end = _anchor_pair(span_error=RuntimeError("anchor span failed"))
    rl = _FakeRl("a", start=start, end=end)

    with (
        _patch.object(session, "_redline_idents", return_value=(set(), True)),
        _patch("plugin.writer.review_scan.new_redlines_since", return_value=([rl], True)),
        _patch("plugin.writer.edit_review._tag_new_redlines", return_value=(True, 0)),
        _patch("plugin.writer.edit_review.string_skipping_redline", return_value=""),
    ):
        result = session.record_mutation(apply_fn)

    assert result == "r" and applied["n"] == 1
    assert session.changes == []


def test_record_mutation_missing_anchor_still_untags_and_does_not_register_orphan():
    # The clear is still attempted. orphans>0 (token left on the redline) does not become
    # a ChangeRecord, and _outcome is not given a missing-anchor special case.
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    start, end = _anchor_pair(span_error=RuntimeError("anchor span failed"))
    rl = _FakeRl("a", start=start, end=end)
    calls: list[str] = []

    def tag(redlines, token):
        calls.append(token)
        if token == "":
            return False, 1
        for item in redlines:
            item.comment = token
        return True, 0

    with (
        _patch.object(session, "_redline_idents", return_value=(set(), True)),
        _patch("plugin.writer.review_scan.new_redlines_since", return_value=([rl], True)),
        _patch("plugin.writer.edit_review._tag_new_redlines", side_effect=tag),
        _patch("plugin.writer.edit_review.string_skipping_redline", return_value=""),
    ):
        result = session.record_mutation(lambda: "r")

    assert result == "r"
    assert session.changes == []
    assert calls == [make_agent_token(session.session_id, 0), ""]
    assert rl.comment == make_agent_token(session.session_id, 0)


@pytest.mark.parametrize("failure_mode", ["mutate_then_throw", "missing_anchor"])
def test_next_registered_change_does_not_reuse_orphan_tag_index(failure_mode):
    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True

    if failure_mode == "mutate_then_throw":
        rl1 = _MutateThenThrow("a")
        with (
            patch.object(session, "_redline_idents", return_value=(set(), True)),
            patch("plugin.writer.review_scan.new_redlines_since", return_value=([rl1], True)),
        ):
            result1 = session.record_mutation(lambda: "r1")
    else:
        calls: list[str] = []

        def tag_missing(redlines, token):
            calls.append(token)
            if token == "":
                return False, 1
            for item in redlines:
                item.comment = token
            return True, 0

        start1, end1 = _anchor_pair(span_error=RuntimeError("anchor span failed"))
        rl1 = _FakeRl("a", start=start1, end=end1)
        with (
            patch.object(session, "_redline_idents", return_value=(set(), True)),
            patch("plugin.writer.review_scan.new_redlines_since", return_value=([rl1], True)),
            patch("plugin.writer.edit_review._tag_new_redlines", side_effect=tag_missing),
            patch("plugin.writer.edit_review.string_skipping_redline", return_value=""),
        ):
            result1 = session.record_mutation(lambda: "r1")
        assert calls == [make_agent_token(session.session_id, 0), ""]

    assert result1 == "r1"
    assert session.changes == []
    assert rl1.comment == make_agent_token(session.session_id, 0)

    start2, end2 = _anchor_pair()
    rl2 = _FakeRl("b", start=start2, end=end2)

    def tag2(redlines, token):
        for item in redlines:
            item.comment = token
        return True, 0

    with (
        patch.object(session, "_redline_idents", return_value=(set(), True)),
        patch("plugin.writer.review_scan.new_redlines_since", return_value=([rl2], True)),
        patch("plugin.writer.edit_review._tag_new_redlines", side_effect=tag2),
        patch("plugin.writer.edit_review.string_skipping_redline", return_value=""),
    ):
        result2 = session.record_mutation(lambda: "r2")

    assert result2 == "r2"
    assert len(session.changes) == 1
    assert session.changes[0].token == make_agent_token(session.session_id, 1)
    assert session.changes[0].anchor is start2.getText().createTextCursorByRange.return_value
    assert rl1.comment == make_agent_token(session.session_id, 0)

    session.doc = _redlines_doc([_FakeRl("orphan", comment=rl1.comment)])
    result = session.wait_for_review(timeout=0.2, poll=0.05)
    assert result["complete"] is True
    assert result["timed_out"] is False
    assert [change["id"] for change in result["changes"]] == [make_agent_token(session.session_id, 1)]


# ----------------------------------------------- discard_changes_since (partial-batch rollback)

def _session_with_changes(doc, tokens):
    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(doc, MagicMock(), enabled=True)
    session._active = True
    session.changes = [ChangeRecord(t, MagicMock(), "", "", "", "") for t in tokens]
    return session


def test_discard_changes_since_drops_records():
    doc = MagicMock()
    session = _session_with_changes(doc, ["t0", "t1", "t2"])

    session.discard_changes_since(1)

    assert [c.token for c in session.changes] == ["t0"]


def test_discard_changes_since_noop_when_count_at_or_beyond_length():
    doc = MagicMock()
    session = _session_with_changes(doc, ["t0"])

    session.discard_changes_since(1)   # nothing recorded after index 1
    session.discard_changes_since(9)   # out of range
    session.discard_changes_since(-1)  # guarded against negative slice

    assert [c.token for c in session.changes] == ["t0"]


class _SkipPortion:
    def __init__(self, portion_type, redline_type=None, text="x", boom=None):
        self._portion_type = portion_type
        self._redline_type = redline_type
        self._text = text
        self._boom = boom

    def getPropertyValue(self, name):
        if self._boom == name:
            raise RuntimeError(name)
        if name == "TextPortionType":
            return self._portion_type
        if name == "RedlineType":
            return self._redline_type
        raise RuntimeError(name)

    def getString(self):
        if self._boom == "getString":
            raise RuntimeError("getString")
        return self._text


class _SkipPara:
    def __init__(self, portions):
        self._portions = list(portions)

    def createEnumeration(self):
        return FakeUnoEnum(self._portions)

    def getString(self):
        return "RAW"


class _SkipRange:
    def __init__(self, paragraphs):
        self._paragraphs = list(paragraphs)

    def createEnumeration(self):
        return FakeUnoEnum(self._paragraphs)

    def getString(self):
        return "WHOLE"


def test_string_skipping_redline_unreadable_type_returns_prefix():
    # On an unreadable portion mid-span, return the accepted prefix accumulated before the error,
    # not the whole range string with deleted text glued in.
    from plugin.writer.edit_review import string_skipping_redline

    span = _SkipRange([_SkipPara([
        _SkipPortion("Text", text="keep"),
        _SkipPortion("Redline", boom="RedlineType"),
        _SkipPortion("Text", text="gone"),
        _SkipPortion("Redline", "Delete"),
    ])])
    assert string_skipping_redline(span, "Delete") == "keep"


def test_string_skipping_redline_unreadable_portion_type_returns_prefix():
    from plugin.writer.edit_review import string_skipping_redline

    span = _SkipRange([_SkipPara([
        _SkipPortion("Text", text="keep", boom="TextPortionType"),
    ])])
    assert string_skipping_redline(span, "Delete") == ""


def test_string_skipping_redline_closed_portion_raises():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.edit_review import string_skipping_redline

    class _ClosedPortion(_SkipPortion):
        def getPropertyValue(self, name):
            raise DisposedException("closed")

    span = _SkipRange([_SkipPara([_ClosedPortion("Text", text="x")])])
    with pytest.raises(DocumentDisposedError):
        string_skipping_redline(span, "Delete")


def test_record_mutation_multi_text_anchors_in_changing_cell():
    from unittest.mock import patch as _patch
    from plugin.writer.edit_review import EditReviewSession

    text_unchanged = MagicMock()
    text_changed = MagicMock()
    cur_unchanged = MagicMock()
    cur_changed = MagicMock()
    cur_unchanged.getText.return_value = text_unchanged
    cur_changed.getText.return_value = text_changed
    text_unchanged.createTextCursorByRange.return_value = cur_unchanged
    text_changed.createTextCursorByRange.return_value = cur_changed

    s1, e1 = MagicMock(), MagicMock()
    s1.getText.return_value = text_unchanged
    e1.getText.return_value = text_unchanged
    s2, e2 = MagicMock(), MagicMock()
    s2.getText.return_value = text_changed
    e2.getText.return_value = text_changed

    rl1 = MagicMock()
    rl1.getPropertyValue.side_effect = lambda p: s1 if p == "RedlineStart" else (e1 if p == "RedlineEnd" else None)
    rl2 = MagicMock()
    rl2.getPropertyValue.side_effect = lambda p: s2 if p == "RedlineStart" else (e2 if p == "RedlineEnd" else None)

    doc = MagicMock()
    session = EditReviewSession(doc, MagicMock(), enabled=True)
    session._active = True

    def fake_skip(span, skip_type):
        if span is cur_changed:
            return "" if skip_type == "Delete" else "old"
        return "same"

    with (
        _patch.object(session, "_redline_idents", return_value=([], True)),
        _patch("plugin.writer.edit_review._tag_new_change", return_value=("wa-review:s:0", [rl1, rl2])),
        _patch("plugin.writer.edit_review.string_skipping_redline", side_effect=fake_skip),
        _patch("plugin.writer.edit_review.refresh_review_toolbar"),
    ):
        session.record_mutation(lambda: None)

    assert len(session.changes) == 1
    assert session.changes[0].accepted_text == ""
    assert session.changes[0].rejected_text == "old"
    assert session.changes[0].anchor is cur_changed


def test_record_mutation_failed_rollback_raises_rollback_failed():
    from plugin.doc.compound_undo import RollbackFailedError
    from plugin.tests.testing_utils import FakeUndoManager
    from plugin.writer.edit_review import EditReviewSession

    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    fake_undo = FakeUndoManager(undo_error=RuntimeError("undo broke"))
    doc.getUndoManager.return_value = fake_undo
    session = EditReviewSession(doc, MagicMock(), enabled=False)

    def failing_apply():
        fake_undo.record()
        raise RuntimeError("apply boom")

    with pytest.raises(RollbackFailedError) as exc_info:
        session.record_mutation(failing_apply)

    assert "undo broke" in str(exc_info.value)
    assert "apply boom" in str(exc_info.value)


@pytest.mark.parametrize(
    "has_ranges,foreign",
    [
        (False, False),
        (True, False),
        (True, True),
    ],
)
def test_session_author_follows_format_ranges(has_ranges, foreign):
    from plugin.writer.edit_review import EditReviewSession

    doc = MagicMock()
    ctx = MagicMock()
    ranges = [MagicMock()] if has_ranges else None

    @contextmanager
    def fake_record_changes(_doc, _val):
        yield False

    with (
        patch("plugin.writer.edit_review.record_changes", side_effect=fake_record_changes),
        patch("plugin.writer.edit_review.is_recording_changes", return_value=True),
        patch("plugin.writer.edit_review.overlaps_foreign_insertion", return_value=foreign) as mock_overlap,
        patch("plugin.writer.edit_review.review_authors") as mock_authors,
    ):
        session = EditReviewSession(doc, ctx, enabled=True, format_ranges=ranges)
        with session:
            assert session._active is True
            if has_ranges:
                mock_overlap.assert_called_once_with(doc, ranges, mock_authors.INSERT_AUTHOR)
            else:
                mock_overlap.assert_not_called()
            if has_ranges and foreign:
                mock_authors.begin.assert_not_called()
            else:
                mock_authors.begin.assert_called_once_with(ctx)
        mock_authors.end.assert_called_once()


def test_left_tracked_changes_false_when_edit_left_no_redline():
    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    keys = {("a", "Insert", "WriterAgent", None, "")}
    with (
        patch.object(session, "_redline_idents", side_effect=[(keys, True), (keys, True)]),
        patch("plugin.writer.edit_review._review_scan.new_redlines_since", return_value=([], True)),
    ):
        session.record_mutation(lambda: None)
        assert session.left_tracked_changes() is False


def test_left_tracked_changes_true_for_untagged_stacked_redline():
    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    before = {("a", "Insert", "Unknown Author", None, "")}
    after = before | {("a", "Delete", "WriterAgent (deletions)", None, "")}
    with (
        patch.object(session, "_redline_idents", side_effect=[(before, True), (after, True)]),
        patch("plugin.writer.edit_review._review_scan.new_redlines_since", return_value=([], True)),
    ):
        session.record_mutation(lambda: None)
        assert session.changes == []
        assert session.left_tracked_changes() is True


def test_left_tracked_changes_true_on_unreliable_scan():
    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    keys = {("a", "Insert", "WriterAgent", None, "")}
    with (
        patch.object(session, "_redline_idents", side_effect=[(keys, True), (keys, False)]),
        patch("plugin.writer.edit_review._review_scan.new_redlines_since", return_value=([], True)),
    ):
        session.record_mutation(lambda: None)
        assert session.left_tracked_changes() is True


def test_left_tracked_changes_false_when_inert_and_not_recording():
    from plugin.writer.edit_review import EditReviewSession

    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda n: False if n == "RecordChanges" else None
    session = EditReviewSession(doc, MagicMock(), enabled=False, track_inert_snapshot=True)
    session.record_mutation(lambda: None)
    assert session.left_tracked_changes() is False


def test_left_tracked_changes_true_for_inert_session_while_user_records():
    from plugin.writer.edit_review import EditReviewSession

    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda n: True if n == "RecordChanges" else None
    session = EditReviewSession(doc, MagicMock(), enabled=False, track_inert_snapshot=True)
    before = {("a", "Insert", "Unknown Author", None, "")}
    after = before | {("a", "Delete", "Unknown Author", None, "")}
    with patch.object(session, "_redline_idents", side_effect=[(before, True), (after, True)]) as mock_scan:
        session.record_mutation(lambda: None)
        session.record_mutation(lambda: None)
        assert session.left_tracked_changes() is True
    assert mock_scan.call_count == 2


def test_left_tracked_changes_keeps_first_snapshot_across_mutations():
    from plugin.writer.edit_review import EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    before = {("a", "Insert", "Unknown Author", None, "")}
    after = before | {("a", "Delete", "WriterAgent (deletions)", None, "")}
    with (
        patch.object(session, "_redline_idents", side_effect=[(before, True), (after, True), (after, True)]),
        patch("plugin.writer.edit_review._review_scan.new_redlines_since", return_value=([], True)),
    ):
        session.record_mutation(lambda: None)
        session.record_mutation(lambda: None)
        assert session.changes == []
        assert session.left_tracked_changes() is True


def test_string_skipping_redline_inside_content_control():
    from plugin.writer.edit_review import string_skipping_redline
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    para = FakeUnoPara([
        FakeUnoPortion("Text", "xx "),
        FakeUnoPortion(
            "ContentControl",
            inner=[
                FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
                FakeUnoPortion("Text", "OLD"),
                FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
                FakeUnoPortion("Redline", redline_type="Insert", is_start=True),
                FakeUnoPortion("Text", "NEW"),
                FakeUnoPortion("Redline", redline_type="Insert", is_start=False),
            ],
        ),
        FakeUnoPortion("Text", " yy"),
    ])
    text_range = MagicMock()
    text_range.createEnumeration.side_effect = lambda: FakeUnoEnum([para])

    assert string_skipping_redline(text_range, "Delete") == "xx NEW yy"
    assert string_skipping_redline(text_range, "Insert") == "xx OLD yy"


def test_string_skipping_redline_across_paragraphs():
    from plugin.writer.edit_review import string_skipping_redline
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    p1 = FakeUnoPara([
        FakeUnoPortion("Text", "Start "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
        FakeUnoPortion("Text", "gone1"),
    ])
    p2 = FakeUnoPara([FakeUnoPortion("Text", "gone2")])
    p3 = FakeUnoPara([
        FakeUnoPortion("Text", "gone3 "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
        FakeUnoPortion("Text", "End"),
    ])
    text_range = MagicMock()
    text_range.createEnumeration.side_effect = lambda: FakeUnoEnum([p1, p2, p3])

    # Accepting a deletion that spans paragraph marks joins the paragraphs (DeleteAndJoin).
    assert string_skipping_redline(text_range, "Delete") == "Start End"
    assert string_skipping_redline(text_range, "Insert") == "Start gone1\ngone2\ngone3 End"


@pytest.mark.parametrize(
    ("make_paras", "skip_type", "expected"),
    [
        (
            lambda P, R: [
                P([R("Text", "A"), R("Redline", redline_type="Delete", is_start=True)]),
                P([R("Redline", redline_type="Delete", is_start=False), R("Text", "B")]),
            ],
            "Delete",
            "AB",
        ),
        (
            lambda P, R: [
                P([R("Text", "A"), R("Redline", redline_type="Delete", is_start=True)]),
                P([R("Redline", redline_type="Delete", is_start=False), R("Text", "B")]),
            ],
            "Insert",
            "A\nB",
        ),
        (
            lambda P, R: [
                P([R("Text", "A")]),
                P([
                    R("Redline", redline_type="Delete", is_start=True),
                    R("Text", "xx"),
                    R("Redline", redline_type="Delete", is_start=False),
                ]),
                P([R("Text", "B")]),
            ],
            "Delete",
            "A\n\nB",
        ),
        (
            lambda P, R: [
                P([R("Text", "Start "), R("Redline", redline_type="Insert", is_start=True), R("Text", "new1")]),
                P([R("Text", "new2 "), R("Redline", redline_type="Insert", is_start=False), R("Text", "End")]),
            ],
            "Insert",
            "Start End",
        ),
        (
            lambda P, R: [
                P([R("Text", "Start "), R("Redline", redline_type="Insert", is_start=True), R("Text", "new1")]),
                P([R("Text", "new2 "), R("Redline", redline_type="Insert", is_start=False), R("Text", "End")]),
            ],
            "Delete",
            "Start new1\nnew2 End",
        ),
    ],
)
def test_string_skipping_redline_paragraph_breaks(make_paras, skip_type, expected):
    from plugin.writer.edit_review import string_skipping_redline
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    text_range = MagicMock()
    text_range.createEnumeration.side_effect = lambda: FakeUnoEnum(make_paras(FakeUnoPara, FakeUnoPortion))
    assert string_skipping_redline(text_range, skip_type) == expected


def test_session_enter_failure_restores_record_changes_and_author():
    from plugin.writer.edit_review import EditReviewSession

    doc = MagicMock()
    doc.RecordChanges = False

    def _get_prop(name):
        if name == "RecordChanges":
            return doc.RecordChanges
        return None

    def _set_prop(name, val):
        if name == "RecordChanges":
            doc.RecordChanges = val

    doc.getPropertyValue.side_effect = _get_prop
    doc.setPropertyValue.side_effect = _set_prop

    ctx = MagicMock()
    with (
        patch("plugin.writer.edit_review.overlaps_foreign_insertion", side_effect=RuntimeError("overlap boom")),
        patch("plugin.writer.edit_review.review_authors") as mock_authors,
    ):
        session = EditReviewSession(doc, ctx, enabled=True, format_ranges=[MagicMock()])
        with pytest.raises(RuntimeError, match="overlap boom"):
            session.__enter__()
    assert doc.RecordChanges is False
    mock_authors.begin.assert_not_called()

    # Stands in for any post-begin() failure in __enter__ so author restoration is exercised.
    with (
        patch("plugin.writer.edit_review._force_show_changes", side_effect=RuntimeError("show boom")),
        patch("plugin.writer.edit_review.review_authors") as mock_authors,
    ):
        mock_authors.begin.return_value = ("Alice", "Smith", "")
        session = EditReviewSession(doc, ctx, enabled=True)
        with pytest.raises(RuntimeError, match="show boom"):
            session.__enter__()
    assert doc.RecordChanges is False
    mock_authors.end.assert_called_once_with(ctx, ("Alice", "Smith", ""))
