# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for streamed Writer selection edits (no UNO)."""

from unittest.mock import MagicMock, patch

import pytest

from plugin.writer.streamed_edit import (
    TableInSelection,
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


def test_replace_range_collapses_doubled_newlines_between_paragraphs():
    from plugin.writer.streamed_edit import _replace_range_with_paragraph_text

    text_obj = MagicMock()
    text_range = MagicMock()
    text_range.getText.return_value = text_obj
    cursor = MagicMock()
    cursor.getText.return_value = text_obj
    text_obj.createTextCursorByRange.return_value = cursor

    _replace_range_with_paragraph_text(text_range, "Alpha\n\nBeta\n\nGamma", collapse_blank_paragraph_lines=True)

    assert text_obj.insertControlCharacter.call_count == 2


@pytest.mark.parametrize(
    ("keep_blank_paragraphs", "expected_breaks", "expected_parts"),
    [
        (True, 4, ["", "", "Alpha", "", "Beta", "", "Gamma"]),
        (False, 2, ["", "", "Alpha", "Beta", "Gamma"]),
    ],
    ids=["keep_blanks", "collapse_blanks"],
)
def test_streamed_rewrite_keep_blank_paragraphs_controls_paragraph_breaks(
    keep_blank_paragraphs: bool, expected_breaks: int, expected_parts: list[str],
):
    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    text_obj = MagicMock()
    text_range = MagicMock()
    text_range.getText.return_value = text_obj
    text_range.getString.return_value = "Alpha\n\nBeta\n\nGamma"
    cursor = MagicMock()
    cursor.getText.return_value = text_obj
    text_obj.createTextCursorByRange.return_value = cursor
    undo = MagicMock()

    with (
        patch("plugin.writer.streamed_edit.refuse_streamed_selection"),
        patch("plugin.writer.streamed_edit.WriterCompoundUndo", return_value=undo),
        patch("plugin.writer.streamed_edit.headings_if_touched", return_value=[]),
        patch("plugin.writer.streamed_edit.retarget_renamed_links", return_value=(0, {})),
    ):
        session = WriterStreamedRewriteSession(
            doc,
            text_range,
            "Alpha\n\nBeta\n\nGamma",
            track_reviewable=False,
            preserve_paragraph_breaks=True,
            keep_blank_paragraphs=keep_blank_paragraphs,
        )
        session.append_chunk("Alpha\n\nBeta\n\nGamma")
        cursor.setString.reset_mock()
        text_obj.insertControlCharacter.reset_mock()
        assert session.finish() is None

    assert text_obj.insertControlCharacter.call_count == expected_breaks
    assert [call.args[0] for call in cursor.setString.call_args_list] == expected_parts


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

    doc = MagicMock()
    doc.getPropertyValue.return_value = False
    doc.getUndoManager.return_value = MagicMock()
    text_range = MagicMock()
    text_range.getString.return_value = "Old"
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


def test_writer_streamed_rewrite_session_abort_fallback_when_compound_undo_never_opened():
    class NoUndoDoc(MockDoc):
        def getUndoManager(self):
            return None

    doc = NoUndoDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    session.append_chunk("Partial")
    assert text_range._buf.text == "Partial"

    session.abort_and_restore()
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_rewrite_session_abort_fallback_when_undo_raises():
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    session.append_chunk("Partial")
    assert text_range._buf.text == "Partial"

    def failing_undo():
        raise RuntimeError("undo failed")

    doc.undo.undo = failing_undo
    session.abort_and_restore()
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False


def test_writer_streamed_rewrite_session_empty_finish_leaves_original():
    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    assert text_range._buf.text == "Original"

    assert session.finish() is None
    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False
    assert doc.undo.left is True


def test_writer_streamed_rewrite_abort_when_leave_raises_disposed_restores():
    """leaveUndoContext can raise DisposedException while the document is still open."""
    from plugin.tests.testing_utils import DisposedException

    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    session.append_chunk("Partial")
    assert text_range._buf.text == "Partial"

    orig_leave = doc.undo.leaveUndoContext
    calls = {"n": 0}

    def leave_once_disposed():
        calls["n"] += 1
        if calls["n"] == 1:
            raise DisposedException("gone")
        orig_leave()

    def failing_undo():
        raise RuntimeError("undo failed")

    doc.undo.leaveUndoContext = leave_once_disposed
    doc.undo.undo = failing_undo
    session.abort_and_restore()

    assert text_range._buf.text == "Original"
    assert doc.getPropertyValue("RecordChanges") is False
    assert doc.undo.left is True
    assert doc.undo._open is False


def test_writer_streamed_rewrite_finish_when_leave_raises_disposed_keeps_text():
    """leaveUndoContext raising while the document is open must not undo a finished rewrite."""
    from plugin.tests.testing_utils import DisposedException

    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    session.append_chunk("New")
    assert text_range._buf.text == "New"

    orig_leave = doc.undo.leaveUndoContext
    calls = {"n": 0}

    def leave_once_disposed():
        calls["n"] += 1
        if calls["n"] == 1:
            raise DisposedException("gone")
        orig_leave()

    doc.undo.leaveUndoContext = leave_once_disposed
    assert session.finish() is None
    assert text_range._buf.text == "New"
    assert doc.undo.undone is False
    assert doc.undo.left is True
    assert doc.undo._open is False


def test_writer_streamed_rewrite_abort_when_undo_raises_disposed_restores():
    """undo() raising DisposedException on an open document must still restore the original."""
    from plugin.tests.testing_utils import DisposedException

    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    session = WriterStreamedRewriteSession(doc, text_range, "Original")
    session.append_chunk("Partial")
    assert text_range._buf.text == "Partial"

    def failing_undo():
        raise DisposedException("gone")

    doc.undo.undo = failing_undo
    session.abort_and_restore()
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


@pytest.mark.parametrize("failing_call", ["snapshot", "tag"])
@pytest.mark.parametrize("exc_cls,expect_disposed", [("disposed", True), ("runtime", False)])
def test_finish_reraises_disposal_and_falls_back_on_tagging_error(monkeypatch, failing_call, exc_cls, expect_disposed):
    from plugin.framework.errors import DocumentDisposedError
    from plugin.tests.testing_utils import DisposedException

    doc = MockDoc(recording=False)
    text_range = MutableTextRange(doc, "Original")
    monkeypatch.setattr("plugin.writer.review_authors.begin", lambda _ctx: ("prior",))
    monkeypatch.setattr("plugin.writer.review_authors.end", lambda _ctx, _prior: None)

    exc = DisposedException("gone") if exc_cls == "disposed" else RuntimeError("boom")
    snapshot_patch = (
        patch("plugin.writer.streamed_edit._review_scan.snapshot_redline_ids", side_effect=exc)
        if failing_call == "snapshot"
        else patch("plugin.writer.streamed_edit._review_scan.snapshot_redline_ids", return_value=(set(), True))
    )
    tag_patch = (
        patch("plugin.writer.streamed_edit.tag_agent_redlines", side_effect=exc)
        if failing_call == "tag"
        else patch("plugin.writer.streamed_edit.tag_agent_redlines", return_value=None)
    )

    with snapshot_patch, tag_patch:
        session = WriterStreamedAppendSession(doc, text_range, "Original", track_reviewable=True)
        session.append_chunk(" more")
        if expect_disposed:
            with pytest.raises(DocumentDisposedError):
                session.finish()
        else:
            assert session.finish() is None
            assert text_range._buf.text == "Original more"


def test_streamed_refusal_messages_are_translated():
    """Drain-path refusals show the translated constructor text, not the English msgid."""
    with patch("plugin.writer.streamed_edit._", side_effect=lambda message: "T:" + message):
        assert str(TrackedChangesInSelection()).startswith("T:")
        assert str(TableInSelection()).startswith("T:")
