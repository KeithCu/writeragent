# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for agent edit review config helpers (no UNO)."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from plugin.writer.edit_review import (
    WriterStreamedRewriteSession,
    edit_review_wait_seconds,
    flag_style_unreviewed,
    flag_tracked,
    flag_untracked_delete,
    get_agent_edit_review_mode,
    review_recording_enabled,
)
from plugin.writer.review_scan import make_agent_token, session_token_prefix
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("off", "off"),
        ("record", "record"),
        ("wait", "wait"),
        ("RECORD", "record"),
        (" Wait ", "wait"),
        ("bogus", "off"),
        ("", "off"),
        (None, "off"),
    ],
)
def test_get_agent_edit_review_mode(raw, expected):
    with patch("plugin.framework.config.get_config", return_value=raw):
        assert get_agent_edit_review_mode() == expected


@pytest.mark.parametrize(
    "mode,recording",
    [
        ("off", False),
        ("record", True),
        ("wait", True),
    ],
)
def test_review_recording_enabled(mode, recording):
    with patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value=mode):
        assert review_recording_enabled() is recording


@pytest.mark.parametrize(
    "mode,timeout,expected",
    [
        ("off", 900, 0),
        ("record", 900, 0),
        ("wait", 900, 900),
        ("wait", 0, 0),
        ("wait", -5, 0),
    ],
)
def test_edit_review_wait_seconds(mode, timeout, expected):
    with patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value=mode), \
         patch("plugin.framework.config.get_config", return_value=timeout):
        assert edit_review_wait_seconds() == expected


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
         _patch("plugin.writer.edit_review._string_skipping_redline", return_value=""):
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
         _patch("plugin.writer.edit_review._string_skipping_redline", return_value=""):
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


def test_review_payload_reports_real_outcome_on_reliable_snapshot():
    # Control: a RELIABLE empty snapshot still classifies the change normally (no over-conservatism).
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    session.changes = [ChangeRecord("t", "bm", "ACCEPTED", "REJECTED", "", "")]
    with _patch.object(session, "_pending_tokens", return_value=(set(), True)), \
         _patch.object(session, "_change_text_at_anchor", return_value="ACCEPTED"):
        payload = session._review_payload(complete=True, timed_out=False)
    assert payload["changes"][0]["outcome"] == "accepted"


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
         _patch("plugin.writer.edit_review._string_skipping_redline", return_value=""):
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


def test_wait_for_review_completes_on_reliable_empty():
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    session.changes = [ChangeRecord("t", None, "", "", "", "")]
    with _patch.object(session, "_pending_tokens", return_value=(set(), True)):
        result = session.wait_for_review(timeout=1.0, poll=0.01)
    assert result["complete"] is True and result["timed_out"] is False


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


def test_wait_for_review_aborts_on_cancelled_scope():
    from plugin.framework.send_cancellation import SendCancellation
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
    scope = SendCancellation()
    scope.cancel()
    result = session.wait_for_review(timeout=0.2, poll=0.01, cancel=scope)
    assert result["complete"] is False
    assert result["timed_out"] is False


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
         _patch("plugin.writer.edit_review._string_skipping_redline", return_value=""):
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
        _patch("plugin.writer.edit_review._string_skipping_redline", return_value=""),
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
        _patch("plugin.writer.edit_review._string_skipping_redline", return_value=""),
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
            patch("plugin.writer.edit_review._string_skipping_redline", return_value=""),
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
        patch("plugin.writer.edit_review._string_skipping_redline", return_value=""),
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



def test_wait_for_review_aborts_immediately_when_document_disposed():
    from unittest.mock import patch as _patch

    from plugin.writer.edit_review import ChangeRecord, EditReviewSession

    session = EditReviewSession(MagicMock(), MagicMock(), enabled=True)
    session._active = True
    session.changes = [ChangeRecord("t", MagicMock(), "NEW", "OLD", "OLD", "NEW")]

    with (
        _patch("plugin.writer.edit_review.document_is_disposed", return_value=True),
        _patch("plugin.writer.edit_review.time.sleep") as sleep_mock,
    ):
        result = session.wait_for_review(timeout=2.0, poll=0.01)
    sleep_mock.assert_not_called()
    session.doc.getRedlines.assert_not_called()
    assert result == {
        "complete": False,
        "timed_out": False,
        "changes": [
            {
                "id": "t",
                "outcome": "pending",
                "original_preview": "OLD",
                "proposed_preview": "NEW",
                "final_text": "",
            }
        ],
    }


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


def test_portion_type_does_not_fall_back_to_attribute():
    from plugin.writer.edit_review import _portion_type

    class _AttrOnly:
        TextPortionType = "Redline"

        def getPropertyValue(self, name):
            raise RuntimeError(name)

    assert _portion_type(_AttrOnly()) is None


def test_portion_type_closed_document_raises():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.edit_review import _portion_type

    class _Closed:
        def getPropertyValue(self, name):
            raise DisposedException("closed")

    with pytest.raises(DocumentDisposedError):
        _portion_type(_Closed())


def test_portion_type_missing_property_is_not_a_redline():
    from plugin.writer.edit_review import _portion_type

    class _Paragraph:
        def getPropertyValue(self, name):
            raise RuntimeError("paragraph has no %s" % name)

    assert _portion_type(_Paragraph()) is None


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
    from plugin.writer.edit_review import _string_skipping_redline

    span = _SkipRange([_SkipPara([
        _SkipPortion("Text", text="keep"),
        _SkipPortion("Redline", boom="RedlineType"),
        _SkipPortion("Text", text="gone"),
        _SkipPortion("Redline", "Delete"),
    ])])
    assert _string_skipping_redline(span, "Delete") == "keep"


def test_string_skipping_redline_unreadable_portion_type_returns_prefix():
    from plugin.writer.edit_review import _string_skipping_redline

    span = _SkipRange([_SkipPara([
        _SkipPortion("Text", text="keep", boom="TextPortionType"),
    ])])
    assert _string_skipping_redline(span, "Delete") == ""


def test_string_skipping_redline_closed_portion_raises():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.edit_review import _string_skipping_redline

    class _ClosedPortion(_SkipPortion):
        def getPropertyValue(self, name):
            raise DisposedException("closed")

    span = _SkipRange([_SkipPara([_ClosedPortion("Text", text="x")])])
    with pytest.raises(DocumentDisposedError):
        _string_skipping_redline(span, "Delete")


class _BlockPortion:
    def __init__(self, portion_type, text="", *, kind="", author="", is_start=True):
        self.TextPortionType = portion_type
        self._text = text
        self.RedlineType = kind
        self.RedlineAuthor = author
        self.IsStart = is_start

    def getString(self):
        return self._text


class _BlockPara:
    def __init__(self, portions):
        self._portions = [
            p if isinstance(p, _BlockPortion) else _BlockPortion(p) for p in portions
        ]

    def supportsService(self, name):
        return name == "com.sun.star.text.Paragraph"

    def createEnumeration(self):
        return FakeUnoEnum(self._portions)


class _Block:
    def __init__(self, para_portions):
        self._paras = [_BlockPara(p) for p in para_portions]

    def getString(self):
        raise AssertionError("_block_redline_spans must not walk the block text")

    def createEnumeration(self):
        return FakeUnoEnum(self._paras)


def test_block_redline_spans_clean_multi_para_and_field():
    from plugin.writer.edit_review import _block_redline_spans

    assert _block_redline_spans(_Block([[_BlockPortion("Text", "hello "), _BlockPortion("Text", "world")]])) == []
    assert _block_redline_spans(_Block([["Text"], ["Text"]])) is None
    assert _block_redline_spans(_Block([["Text", "TextField", "Text"]])) is None
    assert _block_redline_spans(_Block([["Text", "Annotation", "Text"]])) is None
    assert _block_redline_spans(_Block([["Text", "Footnote", "Text"]])) is None
    assert _block_redline_spans(_Block([["Text", "Frame", "Text"]])) is None


def test_block_redline_spans_ignores_zero_length_bookmarks():
    from plugin.writer.edit_review import _BlockChange, _block_redline_spans

    bookmarked = _Block([[
        _BlockPortion("Text", "See "),
        _BlockPortion("Bookmark", ""),
        _BlockPortion("Text", "Definitions"),
        _BlockPortion("Bookmark", ""),
        _BlockPortion("Text", " here."),
    ]])
    # Tracked mode (bookmark_offsets=None) keeps bookmarked blocks on the whole-block path.
    assert _block_redline_spans(bookmarked) is None
    bm_offsets: set[int] = set()
    assert _block_redline_spans(bookmarked, bookmark_offsets=bm_offsets) == []
    assert bm_offsets == {4, 15}

    with_redline = _Block([[
        _BlockPortion("Bookmark", ""),
        _BlockPortion("Text", "Alpha "),
        _BlockPortion("Bookmark", ""),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=True),
        _BlockPortion("Text", "BETA"),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=False),
    ]])
    bm_offsets2: set[int] = set()
    assert _block_redline_spans(with_redline, bookmark_offsets=bm_offsets2) == [
        _BlockChange(6, 10, "Insert", "Alice")
    ]
    assert bm_offsets2 == {0, 6}


def test_trim_bookmark_sub_edit_routing():
    from plugin.writer.edit_review import _trim_bookmark_sub_edit
    from plugin.writer.word_diff_split import SubEdit

    bm_offsets = {27, 36}
    # Punctuation append at interior bookmark end trims to pure insertion and stays surgical.
    assert _trim_bookmark_sub_edit(SubEdit(31, 36, "Goods", "Goods,"), bm_offsets, 50) == (
        SubEdit(36, 36, "", ","),
        False,
    )
    # Alphanumeric append at interior bookmark end routes to _whole() to expand the mark.
    assert _trim_bookmark_sub_edit(SubEdit(31, 36, "Goods", "Goods123"), bm_offsets, 50) == (
        SubEdit(31, 36, "Goods", "Goods123"),
        True,
    )
    # Unrelated edit or non-append word replacement stays surgical.
    assert _trim_bookmark_sub_edit(SubEdit(0, 3, "The", "This"), bm_offsets, 50) == (
        SubEdit(0, 3, "The", "This"),
        False,
    )
    assert _trim_bookmark_sub_edit(SubEdit(31, 36, "Goods", "Products"), bm_offsets, 50) == (
        SubEdit(31, 36, "Goods", "Products"),
        False,
    )
    # Pure insertion of punctuation at interior bookmark offset stays surgical; edge insertion goes to _whole().
    assert _trim_bookmark_sub_edit(SubEdit(36, 36, "", ","), bm_offsets, 50) == (
        SubEdit(36, 36, "", ","),
        False,
    )
    assert _trim_bookmark_sub_edit(SubEdit(9, 9, "", " and Services"), {0, 9}, 9) == (
        SubEdit(9, 9, "", " and Services"),
        True,
    )
    # Half-open deletion bound: a point bookmark strictly at old_end < old_len survives in Writer
    # and stays surgical; at old_start, strictly inside, or at old_end == old_len routes to _whole().
    assert _trim_bookmark_sub_edit(SubEdit(3, 7, "not ", ""), {7}, 20) == (
        SubEdit(3, 7, "not ", ""),
        False,
    )
    assert _trim_bookmark_sub_edit(SubEdit(3, 7, "not ", ""), {3}, 20) == (
        SubEdit(3, 7, "not ", ""),
        True,
    )
    assert _trim_bookmark_sub_edit(SubEdit(14, 20, "today.", ""), {20}, 20) == (
        SubEdit(14, 20, "today.", ""),
        True,
    )


def test_block_redline_spans_tracks_insert_delete_and_clipped_boundaries():
    from plugin.writer.edit_review import _BlockChange, _block_redline_spans

    block = _Block([[
        _BlockPortion("Text", "Alpha "),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=True),
        _BlockPortion("Text", "BETA"),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=False),
        _BlockPortion("Redline", kind="Delete", author="Alice", is_start=True),
        _BlockPortion("Text", "beta"),
        _BlockPortion("Redline", kind="Delete", author="Alice", is_start=False),
        _BlockPortion("Text", " tail"),
    ]])
    assert _block_redline_spans(block) == [
        _BlockChange(6, 10, "Insert", "Alice"),
        _BlockChange(10, 14, "Delete", "Alice"),
    ]

    # End marker before any start (change started before range) -> starts at 0;
    # unclosed start marker (change ends after range) -> runs to end.
    clipped = _Block([[
        _BlockPortion("Text", "ETA"),
        _BlockPortion("Redline", kind="Insert", author="Alice", is_start=False),
        _BlockPortion("Redline", kind="Delete", author="Alice", is_start=True),
        _BlockPortion("Text", "be"),
    ]])
    assert _block_redline_spans(clipped) == [
        _BlockChange(0, 3, "Insert", "Alice"),
        _BlockChange(3, 5, "Delete", "Alice"),
    ]


def test_visible_sub_edits_maps_offsets_across_deletions():
    from plugin.writer.edit_review import _BlockChange, _visible_sub_edits
    from plugin.writer.word_diff_split import SubEdit, split_change

    raw = "Alpha BETAbeta gamma delta epsilon."
    spans = [_BlockChange(6, 10, "Insert", "Alice"), _BlockChange(10, 14, "Delete", "Alice")]

    res_delta = _visible_sub_edits(raw, "Alpha BETA gamma DELTA epsilon.", spans, 0.6)
    assert res_delta.sub_edits == [SubEdit(21, 26, "delta", "DELTA")]

    res_gamma = _visible_sub_edits(raw, "Alpha BETA GAMMA delta epsilon.", spans, 0.6)
    assert res_gamma.sub_edits == [SubEdit(15, 20, "gamma", "GAMMA")]

    res_beta = _visible_sub_edits(raw, "Alpha BETAX gamma delta epsilon.", spans, 0.6)
    assert res_beta.sub_edits == [SubEdit(6, 10, "BETA", "BETAX")]

    # Start-side seam: non-empty sub-edit right after a Delete maps after the struck run.
    res_seam = _visible_sub_edits(
        "Alpha old gamma delta.", "Alpha GAMMA delta.", [_BlockChange(6, 10, "Delete", "Alice")], 0.6
    )
    assert res_seam.sub_edits == [SubEdit(10, 15, "gamma", "GAMMA")]

    no_spans = _visible_sub_edits(raw, "Alpha BETAX gamma delta epsilon.", [], 0.6)
    direct = split_change(raw, "Alpha BETAX gamma delta epsilon.", 0.6)
    assert (no_spans.mode, no_spans.fraction_changed, no_spans.sub_edits) == (
        direct.mode,
        direct.fraction_changed,
        direct.sub_edits,
    )


def test_touches_pending_change_boundaries_and_authors():
    from plugin.writer.edit_review import _BlockChange, _touches_pending_change
    from plugin.writer.review_authors import DELETE_AUTHOR, INSERT_AUTHOR
    from plugin.writer.word_diff_split import SubEdit

    foreign_del = [_BlockChange(10, 14, "Delete", "Alice")]
    foreign_ins = [_BlockChange(6, 10, "Insert", "Alice")]
    # Abutting a foreign change stays surgical; sharing a character falls back.
    assert _touches_pending_change(SubEdit(14, 19, "gamma", "GAMMA"), foreign_del) is False
    assert _touches_pending_change(SubEdit(13, 19, "dgamma", "DGAMMA"), foreign_del) is True
    assert _touches_pending_change(SubEdit(0, 6, "Alpha ", "ALPHA "), foreign_ins) is False
    assert _touches_pending_change(SubEdit(0, 7, "Alpha B", "ALPHA B"), foreign_ins) is True
    assert _touches_pending_change(SubEdit(14, 14, "", "X"), foreign_del) is False
    assert _touches_pending_change(SubEdit(8, 8, "", "X"), foreign_ins) is True

    own_ins = [_BlockChange(6, 10, "Insert", INSERT_AUTHOR)]
    assert _touches_pending_change(SubEdit(6, 10, "BETA", "GAMMA"), own_ins) is False

    own_del = [_BlockChange(10, 14, "Delete", DELETE_AUTHOR)]
    assert _touches_pending_change(SubEdit(8, 16, "x", "y"), own_del) is True
    assert _touches_pending_change(SubEdit(14, 19, "gamma", "GAMMA"), own_del) is False


def test_empty_append_finish_closes_undo():
    from plugin.writer.edit_review import WriterStreamedAppendSession

    undo = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.writer.edit_review.refuse_streamed_selection"),
        patch("plugin.writer.edit_review.WriterCompoundUndo", return_value=undo),
    ):
        session = WriterStreamedAppendSession(doc, MagicMock(), "orig")
    undo.reset_mock()
    session.finish()
    undo.close.assert_called()


def test_empty_rewrite_finish_closes_undo():
    from plugin.writer.edit_review import WriterStreamedRewriteSession

    undo = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.writer.edit_review.refuse_streamed_selection"),
        patch("plugin.writer.edit_review.WriterCompoundUndo", return_value=undo),
    ):
        session = WriterStreamedRewriteSession(doc, MagicMock(), "orig")
    undo.reset_mock()
    session.finish()
    undo.close.assert_called()


def test_strip_echoed_edit_scaffolding_removes_completion_markers():
    from plugin.writer.edit_review import strip_echoed_edit_scaffolding

    raw = "Fixed text\nEND OF DOCUMENT"
    assert strip_echoed_edit_scaffolding(raw) == "Fixed text"
    assert strip_echoed_edit_scaffolding("EDITED VERSION:\nHello") == "Hello"


def test_rewrite_session_preserves_paragraph_breaks_on_finish():
    from plugin.writer.edit_review import _replace_range_with_paragraph_text

    text_obj = MagicMock()
    text_range = MagicMock()
    text_range.getText.return_value = text_obj
    cursor = MagicMock()
    text_obj.createTextCursorByRange.return_value = cursor

    _replace_range_with_paragraph_text(text_range, "Alpha\nBeta\nGamma")

    assert cursor.setString.call_args_list[0].args[0] == ""
    assert cursor.setString.call_args_list[1].args[0] == "Alpha"
    assert text_obj.insertControlCharacter.call_count == 2


def test_replace_range_collapses_doubled_newlines_between_paragraphs():
    from plugin.writer.edit_review import _replace_range_with_paragraph_text

    text_obj = MagicMock()
    text_range = MagicMock()
    text_range.getText.return_value = text_obj
    cursor = MagicMock()
    text_obj.createTextCursorByRange.return_value = cursor

    _replace_range_with_paragraph_text(text_range, "Alpha\n\nBeta\n\nGamma", collapse_blank_paragraph_lines=True)

    assert text_obj.insertControlCharacter.call_count == 2


# R1 (robustness): a successful edit result must carry the CURRENT review status per-call,
# so the model is correct even if the initialize manual is stale (manual is sent once at
# connect; toggling the mode later doesn't update it).
def _flag_tracked_with_mode(mode, result):
    out = dict(result)
    with patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value=mode):
        flag_tracked(out)
    return out


def test_off_mode_recorded_edit_carries_note():
    out = _flag_tracked_with_mode("off", {"status": "ok", "message": "Replaced 1 occurrence."})
    assert out["tracked"] is True
    assert out["pending_review"] is True
    assert "review_mode" not in out
    assert out["message"].startswith("Replaced 1 occurrence. ")
    assert len(out["message"]) > len("Replaced 1 occurrence. ")


def test_record_mode_marks_pending():
    out = _flag_tracked_with_mode("record", {"status": "ok", "message": "Replaced 1 occurrence."})
    assert out["tracked"] is True
    assert out["pending_review"] is True
    assert out["review_mode"] == "record"
    assert out["message"] != "Replaced 1 occurrence."


def test_wait_mode_also_annotated():
    out = _flag_tracked_with_mode("wait", {"status": "ok", "message": "x"})
    assert out["tracked"] is True
    assert out["pending_review"] is True and out["review_mode"] == "wait"
    assert out["message"] != "x"


@pytest.mark.parametrize("mode", ["off", "record"])
def test_flag_tracked_without_message_has_no_leading_space(mode):
    out = _flag_tracked_with_mode(mode, {"status": "ok"})
    assert out["message"]
    assert not out["message"].startswith(" ")


def test_flag_untracked_replaced_pending_survives_mode_off():
    from plugin.writer.edit_review import flag_untracked

    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: False if name == "RecordChanges" else None
    with (
        patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"),
        patch("plugin.writer.edit_review.is_writer", return_value=True),
    ):
        with_pending = {"status": "ok"}
        flag_untracked(with_pending, doc, "replaced pending", replaced_pending=True)
        assert with_pending == {
            "status": "ok",
            "pending_review": True,
            "tracked": False,
            "warning": "replaced pending Do not accept or reject it yourself.",
        }

        without_pending = {"status": "ok"}
        flag_untracked(without_pending, doc, "not recording", replaced_pending=False)
        assert without_pending == {"status": "ok"}


@pytest.mark.parametrize(
    "mode,recording,pass_doc,expected",
    [
        pytest.param("off", True, True, True, id="off_recording_doc_flags"),
        pytest.param("off", False, True, False, id="off_nonrecording_doc_does_not_flag"),
        pytest.param("off", False, False, False, id="off_no_doc_does_not_flag"),
        pytest.param("record", False, False, True, id="record_no_doc_flags"),
    ],
)
def test_flag_style_unreviewed(mode, recording, pass_doc, expected):
    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: recording if name == "RecordChanges" else None
    result = {"status": "ok"}
    with patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value=mode):
        flag_style_unreviewed(result, doc if pass_doc else None)
    assert ("style_unreviewed" in result) is expected


@pytest.mark.parametrize(
    "mode,recording,is_writer_doc,expected",
    [
        pytest.param("off", False, True, False, id="off_nonrecording_writer"),
        pytest.param("off", True, True, True, id="off_recording_writer"),
        pytest.param("record", False, True, True, id="record_writer"),
        pytest.param("wait", False, True, True, id="wait_writer"),
        pytest.param("record", True, False, False, id="record_non_writer"),
    ],
)
def test_flag_untracked_delete(mode, recording, is_writer_doc, expected):
    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: recording if name == "RecordChanges" else None
    result = {"status": "ok"}
    with (
        patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value=mode),
        patch("plugin.writer.edit_review.is_writer", return_value=is_writer_doc),
    ):
        flag_untracked_delete(result, doc, "chart")
    assert (result.get("tracked") is False and "warning" in result) is expected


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
        _patch("plugin.writer.edit_review._string_skipping_redline", side_effect=fake_skip),
        _patch("plugin.writer.edit_review.refresh_review_toolbar"),
    ):
        session.record_mutation(lambda: None)

    assert len(session.changes) == 1
    assert session.changes[0].accepted_text == ""
    assert session.changes[0].rejected_text == "old"
    assert session.changes[0].anchor is cur_changed


def test_record_html_atomically_clear_first_runs_in_undo_group_and_rolls_back():
    from plugin.writer.edit_review import record_html_atomically

    events = []
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_title = None

    def enter_ctx(title):
        nonlocal undo_title
        undo_title = title
        events.append("enter_undo")

    undo_mgr.enterUndoContext.side_effect = enter_ctx
    undo_mgr.getAllUndoActionTitles.side_effect = lambda: [undo_title]
    doc = MagicMock()
    doc.getUndoManager.return_value = undo_mgr

    session = MagicMock()
    session.record_mutation.side_effect = lambda fn, **_kw: (events.append("record"), fn())[1]

    def clear_ok():
        events.append("clear")

    def mutate_ok():
        events.append("mutate")
        return "done"

    assert record_html_atomically(session, doc, mutate_ok, clear_first=clear_ok) == "done"
    assert events == ["enter_undo", "clear", "record", "mutate"]

    events.clear()
    undo_mgr.undo.reset_mock()

    def clear_boom():
        events.append("clear_boom")
        raise RuntimeError("clear failed")

    with pytest.raises(RuntimeError, match="clear failed"):
        record_html_atomically(session, doc, mutate_ok, clear_first=clear_boom)
    assert events == ["enter_undo", "clear_boom"]
    undo_mgr.undo.assert_called_once()


def test_record_html_atomically_failed_rollback_reports_rollback_failed():
    from plugin.doc.compound_undo import RollbackFailedError
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.edit_review import record_html_atomically

    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_title = None

    def enter_ctx(title):
        nonlocal undo_title
        undo_title = title

    undo_mgr.enterUndoContext.side_effect = enter_ctx
    undo_mgr.getAllUndoActionTitles.side_effect = lambda: [undo_title]
    undo_mgr.undo.side_effect = RuntimeError("undo boom")
    doc = MagicMock()
    doc.getUndoManager.return_value = undo_mgr

    session = MagicMock()
    session.changes = []
    session.record_mutation.side_effect = lambda fn, **_kw: fn()

    def mutate_boom():
        raise ValueError("mutate failed")

    with pytest.raises(ToolExecutionError) as exc_info:
        record_html_atomically(session, doc, mutate_boom)

    assert isinstance(exc_info.value, RollbackFailedError)
    assert exc_info.value.code == "ROLLBACK_FAILED"
    assert "undo boom" in str(exc_info.value)


def test_record_preserve_replace_leave_failure_raises_undo_context_leak():
    from plugin.doc.compound_undo import UndoContextLeakError
    from plugin.writer.edit_review import record_preserve_replace

    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_mgr.leaveUndoContext.side_effect = RuntimeError("leave failed")
    doc.getUndoManager.return_value = undo_mgr

    found = MagicMock()
    found.getString.return_value = "old text"
    session = MagicMock()
    session.changes = []
    session.record_mutation.side_effect = lambda fn, **_kw: fn()

    with patch("plugin.writer.edit_review.review_authors.split_author_colors", return_value=True), \
         patch("plugin.writer.edit_review._block_redline_spans", return_value=None), \
         patch("plugin.writer.edit_review.whole_replace_keeps_formatting", return_value=True), \
         patch("plugin.writer.edit_review.replace_preserving_format"):
        with pytest.raises(UndoContextLeakError) as exc_info:
            record_preserve_replace(session, doc, found, "new text", review=True)

    assert exc_info.value.code == "UNDO_CONTEXT_LEAK"
    assert "leave failed" in str(exc_info.value)
    undo_mgr.undo.assert_not_called()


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


def test_paragraph_redline_author_uses_agent_in_review_and_office_when_off():
    from plugin.writer.edit_review import paragraph_redline_author

    ctx = MagicMock()
    with (
        patch("plugin.writer.edit_review.review_recording_enabled", return_value=True),
        patch("plugin.writer.edit_review.review_authors.office_author", return_value="Alice Smith"),
    ):
        assert paragraph_redline_author(ctx) == "WriterAgent"

    with (
        patch("plugin.writer.edit_review.review_recording_enabled", return_value=False),
        patch("plugin.writer.edit_review.review_authors.office_author", return_value="Alice Smith"),
    ):
        assert paragraph_redline_author(ctx) == "Alice Smith"


def test_streamed_retarget_failure_returns_warning_without_fallback_set_string():
    doc = MagicMock()
    text_range = MagicMock()
    undo = MagicMock()
    preview_cursor = text_range.getText.return_value.createTextCursorByRange.return_value

    def _fail(*_args, **_kwargs):
        preview_cursor.setString.reset_mock()
        raise RuntimeError("boom")

    with (
        patch("plugin.writer.edit_review.headings_if_touched", return_value=[(1, "Old")]),
        patch("plugin.writer.edit_review.refuse_streamed_selection"),
        patch("plugin.writer.edit_review.WriterCompoundUndo", return_value=undo),
        patch("plugin.writer.edit_review.retarget_renamed_links", side_effect=_fail),
    ):
        session = WriterStreamedRewriteSession(doc, text_range, "Old", track_reviewable=True)
        session.generated_text = "New"
        warning = session.finish()
    assert warning is not None and "boom" in warning
    preview_cursor.setString.assert_not_called()


def test_streamed_plain_mode_retargets_even_after_write_error():
    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    text_range = MagicMock()
    undo = MagicMock()
    with (
        patch("plugin.writer.edit_review.headings_if_touched", return_value=[(1, "Old")]),
        patch("plugin.writer.edit_review.refuse_streamed_selection"),
        patch("plugin.writer.edit_review.WriterCompoundUndo", return_value=undo),
        patch("plugin.writer.edit_review.retarget_renamed_links", return_value=(1, {})) as mock_retarget,
    ):
        session = WriterStreamedRewriteSession(doc, text_range, "Old", track_reviewable=False)
        session.generated_text = "New"
        session.last_write_error = RuntimeError("chunk failed")
        warning = session.finish()
    mock_retarget.assert_called_once()
    assert warning is None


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
    from plugin.writer.edit_review import _string_skipping_redline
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

    assert _string_skipping_redline(text_range, "Delete") == "xx NEW yy"
    assert _string_skipping_redline(text_range, "Insert") == "xx OLD yy"


def test_string_skipping_redline_across_paragraphs():
    from plugin.writer.edit_review import _string_skipping_redline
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
    assert _string_skipping_redline(text_range, "Delete") == "Start End"
    assert _string_skipping_redline(text_range, "Insert") == "Start gone1\ngone2\ngone3 End"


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
    from plugin.writer.edit_review import _string_skipping_redline
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    text_range = MagicMock()
    text_range.createEnumeration.side_effect = lambda: FakeUnoEnum(make_paras(FakeUnoPara, FakeUnoPortion))
    assert _string_skipping_redline(text_range, skip_type) == expected


def test_record_write_non_writer_runs_apply_without_touching_record_changes():
    from plugin.writer.edit_review import record_write

    doc = MagicMock()
    doc.supportsService.return_value = False
    apply_fn = MagicMock(return_value="calc-result")

    with patch("plugin.writer.edit_review.review_recording_enabled", return_value=True):
        result, recording = record_write(doc, MagicMock(), apply_fn)

    assert result == "calc-result"
    assert recording is False
    apply_fn.assert_called_once_with()
    doc.setPropertyValue.assert_not_called()


def test_record_write_skips_redline_snapshot_while_user_records():
    from plugin.writer.edit_review import record_write

    doc = MagicMock()
    doc.supportsService.return_value = True
    doc.getPropertyValue.side_effect = lambda name: name == "RecordChanges"
    apply_fn = MagicMock(return_value="written")

    with (
        patch("plugin.writer.edit_review.review_recording_enabled", return_value=False),
        patch("plugin.writer.edit_review.is_recording_changes", return_value=True),
        patch("plugin.writer.edit_review._review_scan.snapshot_redline_ids") as snap,
    ):
        result, recording = record_write(doc, MagicMock(), apply_fn)

    assert result == "written"
    assert recording is True
    apply_fn.assert_called_once_with()
    snap.assert_not_called()


def test_run_in_review_session_skips_redline_snapshot_while_user_records():
    from plugin.writer.edit_review import run_in_review_session

    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: name == "RecordChanges"
    apply_fn = MagicMock(return_value="done")

    with (
        patch("plugin.writer.edit_review.review_recording_enabled", return_value=False),
        patch("plugin.writer.edit_review.is_recording_changes", return_value=True),
        patch("plugin.writer.edit_review._review_scan.snapshot_redline_ids") as snap,
    ):
        result, recording = run_in_review_session(
            doc, MagicMock(), lambda review: review.record_mutation(apply_fn)
        )

    assert result == "done"
    assert recording is True
    apply_fn.assert_called_once_with()
    snap.assert_not_called()


def test_edit_is_recorded_uses_review_snapshot():
    from plugin.writer.edit_review import edit_is_recorded

    doc = MagicMock()
    with (
        patch("plugin.writer.edit_review.review_recording_enabled", return_value=False),
        patch("plugin.writer.edit_review.is_recording_changes", return_value=False),
    ):
        assert edit_is_recorded(doc, review=True) is True
        assert edit_is_recorded(doc, review=None) is False

    with (
        patch("plugin.writer.edit_review.review_recording_enabled", return_value=True),
        patch("plugin.writer.edit_review.is_recording_changes", return_value=False),
    ):
        assert edit_is_recorded(doc, review=False) is False


def test_record_mutation_refuses_when_undo_locked():
    from plugin.doc.compound_undo import undo_unavailable_message
    from plugin.framework.errors import ToolExecutionError
    from plugin.tests.testing_utils import FakeUndoManager
    from plugin.writer.edit_review import EditReviewSession

    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    fake_undo = FakeUndoManager(locked=True)
    doc.getUndoManager.return_value = fake_undo
    session = EditReviewSession(doc, MagicMock(), enabled=False)
    apply_fn = MagicMock()

    with pytest.raises(ToolExecutionError) as exc_info:
        session.record_mutation(apply_fn)

    assert exc_info.value.code == "UNDO_UNAVAILABLE"
    assert str(exc_info.value) == undo_unavailable_message("this edit")
    apply_fn.assert_not_called()
    assert fake_undo.entered == []


def test_record_preserve_replace_projects_lenient_diff_and_skips_identity():
    from plugin.tests.testing_utils import FakeUndoManager
    from plugin.writer import html_import_styles
    from plugin.writer.edit_review import EditReviewSession, record_preserve_replace

    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    doc.getUndoManager.return_value = FakeUndoManager()
    session = EditReviewSession(doc, MagicMock(), enabled=False)

    doc_text = "\u201cSupplier\u201d means Acme\u2019s parent, 2020\u20132021."
    old_needle = '"Supplier" means Acme\'s parent, 2020-2021.'
    new_edited = '"Supplier" means Beta\'s parent, 2020-2021.'

    found = MagicMock()
    found.getString.return_value = doc_text
    found.createEnumeration.return_value = FakeUnoEnum([])

    # Identity on a folded match writes nothing and returns FORMATTING_UNCHANGED.
    with patch("plugin.writer.edit_review.replace_preserving_format") as mock_rep:
        outcome_id = record_preserve_replace(
            session, doc, found, old_needle, review=False, old_text=old_needle
        )
    assert outcome_id == html_import_styles.FORMATTING_UNCHANGED
    mock_rep.assert_not_called()

    # Whole-block fallback also receives the projected text (quotes/dashes preserved).
    written: list[str] = []
    with patch(
        "plugin.writer.edit_review.replace_preserving_format",
        side_effect=lambda _d, _f, text, **_kw: written.append(text),
    ), patch("plugin.writer.edit_review.whole_replace_keeps_formatting", return_value=True):
        outcome_edit = record_preserve_replace(
            session, doc, found, new_edited, review=False, old_text=old_needle
        )
    assert outcome_edit == html_import_styles.FORMATTING_KEPT
    assert written == ["\u201cSupplier\u201d means Beta\u2019s parent, 2020\u20132021."]

    # When the whole-block replace returns False (nothing written because raw text matched),
    # record_preserve_replace reports FORMATTING_UNCHANGED.
    with patch(
        "plugin.writer.edit_review.replace_preserving_format",
        return_value=False,
    ), patch("plugin.writer.edit_review.whole_replace_keeps_formatting", return_value=True):
        outcome_noop = record_preserve_replace(
            session, doc, found, new_edited, review=False, old_text=old_needle
        )
    assert outcome_noop == html_import_styles.FORMATTING_UNCHANGED


def test_record_preserve_replace_surgical_only_touches_changed_word_on_lenient_match():
    from plugin.tests.testing_utils import FakeUndoManager
    from plugin.writer import html_import_styles
    from plugin.writer.edit_review import EditReviewSession, record_preserve_replace

    doc_str = "\u201cSupplier\u201d means Acme\u2019s parent, 2020\u20132021."
    old_needle = '"Supplier" means Acme\'s parent, 2020-2021.'
    new_edited = '"Supplier" means Beta\'s parent, 2020-2021.'

    class _SliceCursor:
        def __init__(self, start=0, end=0):
            self.start = start
            self.end = end

        def goRight(self, n, expand):
            if expand:
                self.end += n
            else:
                self.start += n
                self.end = self.start
            return True

        def getString(self):
            return doc_str[self.start : self.end]

    text_obj = MagicMock()
    text_obj.createTextCursorByRange.side_effect = lambda _a: _SliceCursor()
    found = _Block([[_BlockPortion("Text", doc_str)]])
    found.getString = lambda: doc_str  # type: ignore[method-assign]
    found.getText = lambda: text_obj  # type: ignore[attr-defined]
    found.getStart = lambda: MagicMock()  # type: ignore[attr-defined]

    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    doc.getUndoManager.return_value = FakeUndoManager()
    session = EditReviewSession(doc, MagicMock(), enabled=False)

    edits: list[tuple[str, str]] = []
    with patch(
        "plugin.writer.edit_review.replace_preserving_format",
        side_effect=lambda _d, sub, new_s, **_kw: edits.append((sub.getString(), new_s)),
    ):
        outcome = record_preserve_replace(
            session, doc, found, new_edited, review=False, old_text=old_needle
        )
    assert outcome == html_import_styles.FORMATTING_KEPT
    assert edits == [("Acme\u2019s", "Beta\u2019s")]


@pytest.mark.parametrize("preserve_paragraph_breaks", [False, True])
def test_streamed_rewrite_rejects_lone_surrogate_chunk(preserve_paragraph_breaks: bool) -> None:
    from plugin.framework.errors import WriterAgentException
    from plugin.writer.edit_review import WriterStreamedRewriteSession

    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    doc.getUndoManager.return_value = MagicMock()
    text_range = MagicMock()
    preview = MagicMock()
    text_range.getText.return_value.createTextCursorByRange.return_value = preview

    session = WriterStreamedRewriteSession(
        doc,
        text_range,
        "Old",
        track_reviewable=False,
        preserve_paragraph_breaks=preserve_paragraph_breaks,
    )
    session.append_chunk("Valid ")
    preview.setString.reset_mock()

    with pytest.raises(WriterAgentException) as exc_info:
        session.append_chunk("bad \ud800 chunk")

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert "U+D800" in exc_info.value.message
    assert session.generated_text == "Valid "
    preview.setString.assert_not_called()


def test_streamed_append_rejects_lone_surrogate_chunk() -> None:
    from plugin.framework.errors import WriterAgentException
    from plugin.writer.edit_review import WriterStreamedAppendSession

    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    doc.getUndoManager.return_value = MagicMock()
    text_range = MagicMock()
    preview = MagicMock()
    text_range.getText.return_value.createTextCursorByRange.return_value = preview

    session = WriterStreamedAppendSession(doc, text_range, "Old", track_reviewable=False)
    session.append_chunk("Valid ")
    preview.setString.reset_mock()

    with pytest.raises(WriterAgentException) as exc_info:
        session.append_chunk("bad \udfff chunk")

    assert exc_info.value.code == "VALIDATION_ERROR"
    assert "U+DFFF" in exc_info.value.message
    assert session.appended_text == "Valid "
    preview.setString.assert_not_called()
