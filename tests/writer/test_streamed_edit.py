# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for streamed Writer selection edits (no UNO)."""

from unittest.mock import MagicMock, patch

import pytest

from plugin.tests.testing_utils import DisposedException
from plugin.writer.streamed_edit import WriterStreamedRewriteSession


def test_portion_type_does_not_fall_back_to_attribute():
    from plugin.writer.streamed_edit import _portion_type

    class _AttrOnly:
        TextPortionType = "Redline"

        def getPropertyValue(self, name):
            raise RuntimeError(name)

    assert _portion_type(_AttrOnly()) is None


def test_portion_type_closed_document_raises():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.streamed_edit import _portion_type

    class _Closed:
        def getPropertyValue(self, name):
            raise DisposedException("closed")

    with pytest.raises(DocumentDisposedError):
        _portion_type(_Closed())


def test_portion_type_missing_property_is_not_a_redline():
    from plugin.writer.streamed_edit import _portion_type

    class _Paragraph:
        def getPropertyValue(self, name):
            raise RuntimeError("paragraph has no %s" % name)

    assert _portion_type(_Paragraph()) is None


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


def _failing_enum_range(exc: Exception) -> MagicMock:
    class _FailingEnum:
        def hasMoreElements(self):
            raise exc

    text_range = MagicMock()
    text_range.getText.return_value.compareRegionStarts.return_value = 0
    text_range.createEnumeration.return_value = _FailingEnum()
    return text_range


def test_range_has_redline_closed_document_raises():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.streamed_edit import range_has_redline

    text_range = _failing_enum_range(DisposedException("closed"))
    with pytest.raises(DocumentDisposedError):
        range_has_redline(MagicMock(), text_range)


def test_range_has_redline_walk_failure_refuses():
    from plugin.writer.streamed_edit import range_has_redline

    text_range = _failing_enum_range(RuntimeError("broken"))
    assert range_has_redline(MagicMock(), text_range) is True


def test_range_contains_table_closed_document_raises():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer.streamed_edit import range_contains_table

    text_range = _failing_enum_range(DisposedException("closed"))
    with pytest.raises(DocumentDisposedError):
        range_contains_table(text_range)


def test_range_contains_table_walk_failure_refuses():
    from plugin.writer.streamed_edit import range_contains_table

    text_range = _failing_enum_range(RuntimeError("broken"))
    assert range_contains_table(text_range) is True
