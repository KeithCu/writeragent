# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for streamed Writer selection edits (no UNO)."""

from unittest.mock import MagicMock, patch

import pytest

from plugin.writer.streamed_edit import (
    TrackedChangesInSelection,
    WriterStreamedAppendSession,
    WriterStreamedRewriteSession,
)
from tests.writer.streamed_fakes import (
    BoomCursor,
    MockDoc,
    MutableTextRange,
    Portion,
    PortionCursor,
)


def test_empty_append_finish_closes_undo():
    from plugin.writer.streamed_edit import WriterStreamedAppendSession

    undo = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.writer.streamed_edit.refuse_streamed_selection"),
        patch("plugin.writer.streamed_edit.WriterCompoundUndo", return_value=undo),
    ):
        session = WriterStreamedAppendSession(doc, MagicMock(), "orig")
    undo.reset_mock()
    session.finish()
    undo.close.assert_called()


def test_strip_echoed_edit_scaffolding_removes_completion_markers():
    from plugin.writer.streamed_edit import strip_echoed_edit_scaffolding

    raw = "Fixed text\nEND OF DOCUMENT"
    assert strip_echoed_edit_scaffolding(raw) == "Fixed text"
    assert strip_echoed_edit_scaffolding("EDITED VERSION:\nHello") == "Hello"


def test_replace_range_collapses_doubled_newlines_between_paragraphs():
    from plugin.writer.streamed_edit import _replace_range_with_paragraph_text

    text_obj = MagicMock()
    text_range = MagicMock()
    text_range.getText.return_value = text_obj
    cursor = MagicMock()
    text_obj.createTextCursorByRange.return_value = cursor

    _replace_range_with_paragraph_text(text_range, "Alpha\n\nBeta\n\nGamma", collapse_blank_paragraph_lines=True)

    assert text_obj.insertControlCharacter.call_count == 2


def test_streamed_retarget_failure_returns_warning_without_fallback_set_string():
    doc = MagicMock()
    text_range = MagicMock()
    undo = MagicMock()
    preview_cursor = text_range.getText.return_value.createTextCursorByRange.return_value

    def _fail(*_args, **_kwargs):
        preview_cursor.setString.reset_mock()
        raise RuntimeError("boom")

    with (
        patch("plugin.writer.streamed_edit.headings_if_touched", return_value=[(1, "Old")]),
        patch("plugin.writer.streamed_edit.refuse_streamed_selection"),
        patch("plugin.writer.streamed_edit.WriterCompoundUndo", return_value=undo),
        patch("plugin.writer.streamed_edit.retarget_renamed_links", side_effect=_fail),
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
        patch("plugin.writer.streamed_edit.headings_if_touched", return_value=[(1, "Old")]),
        patch("plugin.writer.streamed_edit.refuse_streamed_selection"),
        patch("plugin.writer.streamed_edit.WriterCompoundUndo", return_value=undo),
        patch("plugin.writer.streamed_edit.retarget_renamed_links", return_value=(1, {})) as mock_retarget,
    ):
        session = WriterStreamedRewriteSession(doc, text_range, "Old", track_reviewable=False)
        session.generated_text = "New"
        session.last_write_error = RuntimeError("chunk failed")
        warning = session.finish()
    mock_retarget.assert_called_once()
    assert warning is None


@pytest.mark.parametrize("preserve_paragraph_breaks", [False, True])
def test_streamed_rewrite_rejects_lone_surrogate_chunk(preserve_paragraph_breaks: bool) -> None:
    from plugin.framework.errors import WriterAgentException
    from plugin.writer.streamed_edit import WriterStreamedRewriteSession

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
    from plugin.writer.streamed_edit import WriterStreamedAppendSession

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


def test_writer_streamed_rewrite_session_abort_empty_does_not_undo_previous_edit():
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")

    # If the context was empty and discarded by LibreOffice leaveUndoContext,
    # the top undo title is the user's previous action, not the session title.
    doc.undo.discard_empty_context = True
    doc.undo.titles = ["Typing: hello"]
    session.append_chunk("Partial")
    session.abort_and_restore()

    assert doc.undo.undone is False
    assert doc.undo.titles == ["Typing: hello"]
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_rewrite_session_abort_does_not_undo_prior_same_title_on_stack():
    """Top title matching our session title is not enough; the stack must have changed."""
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    doc.undo.discard_empty_context = True
    doc.undo.titles = ["WriterAgent: Edit selection"]

    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    session.append_chunk("Partial")
    session.abort_and_restore()

    assert doc.undo.undone is False
    assert doc.undo.titles == ["WriterAgent: Edit selection"]
    assert text_range._buf.text == "Original"


def test_writer_streamed_rewrite_session_fallback_keeps_generated_text():
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")

    session.append_chunk("Generated")
    text_range._buf.fail_once_on = "Generated"
    warning = session.finish()

    assert warning is not None
    assert "generated text was kept" in warning
    assert text_range._buf.text == "Generated"
    assert doc.getPropertyValue("RecordChanges") is False
    assert doc.undo.left is True


def test_writer_streamed_rewrite_session_finish_without_tracking_leaves_undo_context():
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")

    assert doc.undo.entered is True
    assert session.finish() is None
    assert doc.undo.left is True
    assert doc.undo.undone is True


def test_writer_streamed_rewrite_session_abort_fallback_when_compound_undo_never_opened():
    class NoUndoDoc(MockDoc):
        def getUndoManager(self):
            return None

    doc = NoUndoDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    assert text_range._buf.text == ""

    session.abort_and_restore()
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_rewrite_session_abort_fallback_when_undo_raises():
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    assert text_range._buf.text == ""

    def failing_undo():
        raise RuntimeError("undo failed")

    doc.undo.undo = failing_undo
    session.abort_and_restore()
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_rewrite_session_empty_finish_fallback_when_undo_fails():
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    assert text_range._buf.text == ""

    def failing_undo():
        raise RuntimeError("undo failed")

    doc.undo.undo = failing_undo
    assert session.finish() is None
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_rewrite_session_whitespace_chunk_is_kept():
    """Whitespace the model sent is a real rewrite, not an empty result."""
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")

    session.append_chunk(" ")
    assert session.finish() is None
    assert text_range._buf.text == " "
    assert doc.getPropertyValue("RecordChanges") is False


def test_streamed_session_refuses_portion_level_insert():
    doc = MockDoc(recording=True)
    text_range = PortionCursor([
        Portion("Text", text="Hello"),
        Portion("Redline", "Insert"),
        Portion("Text", text="x"),
        Portion("Redline", "Insert"),
    ])
    with pytest.raises(TrackedChangesInSelection):
        WriterStreamedAppendSession(doc, text_range, "Hellox")
    assert text_range.set_calls == []
    assert doc.writes == []
    assert doc.undo.entered is False


def test_streamed_session_refuses_unreadable_redline_type():
    class _Unreadable(Portion):
        def getPropertyValue(self, name):
            if name == "TextPortionType":
                return "Redline"
            raise RuntimeError("type unreadable")

    doc = MockDoc(recording=True)
    text_range = PortionCursor([Portion("Text", text="Hello"), _Unreadable("Redline")])
    with pytest.raises(TrackedChangesInSelection):
        WriterStreamedRewriteSession(doc, text_range, "Hello")
    assert text_range.set_calls == []
    assert doc.writes == []


def test_streamed_session_refuses_when_portion_walk_fails():
    doc = MockDoc(recording=True)
    text_range = BoomCursor()
    with pytest.raises(TrackedChangesInSelection):
        WriterStreamedRewriteSession(doc, text_range, "Hello")
    assert text_range.set_calls == []
    assert doc.writes == []
    assert doc.undo.entered is False


def test_append_finish_fallback_names_a_failed_setstring(monkeypatch):
    """Fallback setString failures are still named in the finish warning.

    RecordChanges is not part of that report: the property set does not fail
    on a live document, so finish() does not catch it.
    """
    monkeypatch.setattr(
        "plugin.writer.review_scan.snapshot_redline_ids",
        lambda _doc: (set(), True),
    )
    monkeypatch.setattr(
        "plugin.writer.review_authors.begin",
        lambda _ctx: ("prior",),
    )
    monkeypatch.setattr(
        "plugin.writer.review_authors.end",
        lambda _ctx, _prior: None,
    )
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedAppendSession(doc, text_range, "Original", track_reviewable=True)
    session.append_chunk(" more")

    text_range._buf.fail_always_on = " more"
    warning = session.finish()
    assert warning is not None
    assert "setString failed" in warning
    assert "text was kept" not in warning


def test_record_reraises_disposal_on_snapshot_and_tag(monkeypatch):
    from plugin.framework.errors import DocumentDisposedError
    from plugin.tests.testing_utils import DisposedException

    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    monkeypatch.setattr("plugin.writer.review_authors.begin", lambda _ctx: ("prior",))
    monkeypatch.setattr("plugin.writer.review_authors.end", lambda _ctx, _prior: None)

    with (
        patch("plugin.writer.streamed_edit.refuse_streamed_selection"),
        patch("plugin.writer.streamed_edit.WriterCompoundUndo", return_value=MagicMock()),
        patch("plugin.writer.streamed_edit._review_scan.snapshot_redline_ids", side_effect=DisposedException("gone")),
    ):
        session = WriterStreamedAppendSession(doc, text_range, "Original", track_reviewable=True)
        write_mock = MagicMock()
        with pytest.raises(DocumentDisposedError):
            session._record(write_mock)
        write_mock.assert_not_called()

    with (
        patch("plugin.writer.streamed_edit.refuse_streamed_selection"),
        patch("plugin.writer.streamed_edit.WriterCompoundUndo", return_value=MagicMock()),
        patch("plugin.writer.streamed_edit._review_scan.snapshot_redline_ids", return_value=(set(), True)),
        patch("plugin.writer.streamed_edit.tag_agent_redlines", side_effect=DisposedException("gone")),
    ):
        session = WriterStreamedAppendSession(doc, text_range, "Original", track_reviewable=True)
        write_mock = MagicMock()
        with pytest.raises(DocumentDisposedError):
            session._record(write_mock)
        write_mock.assert_called_once()


def test_record_falls_back_on_non_disposal_tagging_errors(monkeypatch):
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    monkeypatch.setattr("plugin.writer.review_authors.begin", lambda _ctx: ("prior",))
    monkeypatch.setattr("plugin.writer.review_authors.end", lambda _ctx, _prior: None)

    with (
        patch("plugin.writer.streamed_edit.refuse_streamed_selection"),
        patch("plugin.writer.streamed_edit.WriterCompoundUndo", return_value=MagicMock()),
        patch("plugin.writer.streamed_edit._review_scan.snapshot_redline_ids", side_effect=RuntimeError("boom")),
    ):
        session = WriterStreamedAppendSession(doc, text_range, "Original", track_reviewable=True)
        write_mock = MagicMock()
        session._record(write_mock)
        write_mock.assert_called_once()

    with (
        patch("plugin.writer.streamed_edit.refuse_streamed_selection"),
        patch("plugin.writer.streamed_edit.WriterCompoundUndo", return_value=MagicMock()),
        patch("plugin.writer.streamed_edit._review_scan.snapshot_redline_ids", return_value=(set(), True)),
        patch("plugin.writer.streamed_edit.tag_agent_redlines", side_effect=RuntimeError("boom")),
    ):
        session = WriterStreamedAppendSession(doc, text_range, "Original", track_reviewable=True)
        write_mock = MagicMock()
        session._record(write_mock)
        write_mock.assert_called_once()
