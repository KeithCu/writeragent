# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.writer.html_replace."""

import itertools
from unittest.mock import MagicMock, patch

import pytest

from plugin.tests.testing_utils import DisposedException, FakeUnoEnum
import plugin.writer.html_block_replace as html_block_replace
import plugin.writer.html_replace as html_replace


def test_replace_single_range_block_html_in_cell_raises_coded_error():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    model = MagicMock()
    text_range = MagicMock()
    cell_cursor = MagicMock()
    cell_cursor.getPropertyValue.return_value = MagicMock()  # TextTable is not None
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = cell_cursor
    text_range.getText.return_value = text_obj

    with patch.object(html_import, "insert_mixed_or_plain_html", side_effect=RuntimeError("nested xtext failure")), \
         patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"):
        with pytest.raises(ToolExecutionError) as exc_info:
            html_replace.replace_single_range_with_content(model, text_range, "<p>block</p>", MagicMock())
        assert exc_info.value.code == "TABLE_BLOCK_IN_CELL"
        assert "Rich/block HTML can't be inserted inside a table cell" in str(exc_info.value)


_FRAME = ('<div data-lo-style="Standard"><div style="float:left" class="graphic-fr1" id="Assinatura">'
          '<img style="height:1cm" alt="" src=""/></div><div style="clear:both; line-height:0;">&nbsp;</div>'
          'Pelotas.</div>')


def test_full_document_refuses_before_deleting_anything():
    from plugin.framework.errors import ToolExecutionError
    from tests.writer.test_image_placeholders import _graphics_doc

    model = _graphics_doc()
    with pytest.raises(ToolExecutionError):
        html_replace.replace_full_document(model, None, _FRAME)
    model.getText.assert_not_called()


def test_replace_single_range_returns_failures_and_inline_skipped():
    from plugin.writer import html_import, write_report

    model = MagicMock()
    ctx = MagicMock()
    text_range = MagicMock()
    text_obj = MagicMock()
    text_obj.getString.return_value = ""
    text_range.getText.return_value = text_obj
    cursor = MagicMock()
    text_obj.createTextCursorByRange.return_value = cursor

    # Block replacement returns failures from insert_mixed_or_plain_html
    fake_report = write_report.WriteReport(unapplied_para=["font-size"])
    with patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"), \
         patch.object(html_import, "insert_mixed_or_plain_html", return_value=fake_report) as mock_ins, \
         patch.object(html_block_replace, "lo_style_for_replaced_range", return_value=(True, None)):
        rep = html_replace.replace_single_range_with_content(
            model, text_range, '<p data-lo-para="font-size:12pt">text</p>', ctx
        )
    assert rep.unapplied_para == ["font-size"]
    assert rep.style_skips == []
    mock_ins.assert_called_once()

    # Inline replacement returns property names from skipped inline tags
    cursor.getPropertyValue.return_value = "Standard"
    with patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"), \
         patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch("plugin.writer.record_changes.is_recording_changes", return_value=False):
        rep_inline = html_replace.replace_single_range_with_content(
            model, text_range, '<span data-lo-para="text-align:center; font-size:10pt">inline</span>', ctx
        )
    assert rep_inline.unapplied_para == ["text-align", "font-size"]
    assert rep_inline.style_skips == []


def test_replace_single_range_in_cell_preserves_markup_in_control():
    from plugin.framework.errors import ToolExecutionError

    model = MagicMock()
    text_obj = MagicMock()
    start_cursor = MagicMock()
    start_cursor.getPropertyValue.return_value = MagicMock()  # TextTable is not None -> in_table_cell
    text_obj.createTextCursorByRange.return_value = start_cursor

    text_range = MagicMock()
    text_range.getText.return_value = text_obj
    text_range.getString.return_value = "old"

    with (
        patch("plugin.writer.html_import.image_placeholders.keep_placeholder_images") as keep_imgs,
        patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"),
        patch("plugin.writer.html_import.range_covers_whole_paragraphs", return_value=False),
        patch("plugin.writer.html_block_replace.lo_style_for_replaced_range", return_value=(False, None)),
        patch(
            "plugin.writer.html_import.insert_mixed_or_plain_html",
            side_effect=ToolExecutionError("cannot insert inside control", code="MARKUP_IN_CONTROL"),
        ),
    ):
        keep_imgs.return_value.__enter__.return_value = "<p>block</p>"
        with pytest.raises(ToolExecutionError) as exc_info:
            html_replace.replace_single_range_with_content(model, text_range, "<p>block</p>", MagicMock())
    assert exc_info.value.code == "MARKUP_IN_CONTROL"


def _undo_model():
    model = MagicMock()
    model.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    model.getUndoManager.return_value = undo_mgr
    model.getTextTables.return_value.getCount.side_effect = itertools.count()  # a table import adds one
    return model


def test_replace_xtext_with_html_applies_and_reports_data_lo_attrs():
    """Header/footer writes strip data-lo-* before the import and apply them after it."""
    text = MagicMock()
    text.getString.return_value = ""
    imported: list[str] = []
    html = (
        '<p data-lo-style="Header" data-lo-para="margin-left:1cm; font-weight:bold">H</p>'
        '<table><tr><td><p data-lo-para="margin-top:1cm">c</p></td></tr></table>'
    )
    with patch(
        "plugin.writer.html_import.insert_html_fragment_at_cursor",
        side_effect=lambda cursor, prepared, **kw: imported.append(prepared),
    ), patch(
        "plugin.writer.html_import_styles.apply_block_lo_styles", return_value=["font-weight"],
    ) as apply_styles:
        failed = html_replace.replace_xtext_with_html(text, html, model=_undo_model())

    assert "data-lo-" not in imported[0]
    args, kwargs = apply_styles.call_args
    assert args[1] is text
    assert [(r.style, r.para) for r in args[3]] == [("Header", "margin-left:1cm; font-weight:bold")]
    # The table-cell declaration is never applied, so it is reported.
    assert failed.unapplied_para == ["margin-top", "font-weight"]


def test_replace_xtext_with_html_preserves_tex_backslashes_and_expands_prose():
    """Header/footer writes expand prose escapes outside TeX while keeping TeX backslashes."""
    text = MagicMock()
    text.getString.return_value = ""
    imported: list[str] = []
    html = r"<p>Rate $\nu$ \(\tau\) a\nb</p>"
    with patch(
        "plugin.writer.html_import.insert_html_fragment_at_cursor",
        side_effect=lambda cursor, prepared, **kw: imported.append(prepared),
    ):
        html_replace.replace_xtext_with_html(text, html, model=_undo_model())

    assert len(imported) == 1
    assert r"$\nu$" in imported[0]
    assert r"\(\tau\)" in imported[0]
    assert "a\nb" in imported[0]


def test_replace_xtext_with_html_leave_failure_raises_undo_context_leak():
    from plugin.doc.compound_undo import UndoContextLeakError

    text = MagicMock()
    text.getString.return_value = ""
    text.createTextCursor.return_value = MagicMock()
    model = MagicMock()
    model.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_mgr.leaveUndoContext.side_effect = RuntimeError("leave failed")
    model.getUndoManager.return_value = undo_mgr

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"), \
         patch("plugin.writer.field_restore.restore_field_placeholders"):
        with pytest.raises(UndoContextLeakError) as exc_info:
            html_replace.replace_xtext_with_html(text, "<p>New</p>", model=model)

    assert exc_info.value.code == "UNDO_CONTEXT_LEAK"
    assert "leave failed" in str(exc_info.value)
    undo_mgr.undo.assert_not_called()


def test_replace_xtext_with_html_undo_manager_locked_refuses_clear():
    from plugin.doc.compound_undo import undo_unavailable_message
    from plugin.framework.errors import ToolExecutionError

    text = MagicMock()
    cursor = MagicMock()
    text.createTextCursor.return_value = cursor

    model = MagicMock()
    model.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = True
    model.getUndoManager.return_value = undo_mgr

    with pytest.raises(ToolExecutionError) as exc_info:
        html_replace.replace_xtext_with_html(text, "<p>New</p>", model=model)

    assert exc_info.value.code == "UNDO_UNAVAILABLE"
    assert str(exc_info.value) == undo_unavailable_message("this header or footer rewrite")
    text.setString.assert_not_called()


def test_replace_xtext_with_html_rollback_failure_keeps_code():
    from plugin.framework.errors import ToolExecutionError

    text = MagicMock()
    cursor = MagicMock()
    cursor.insertDocumentFromURL.side_effect = RuntimeError("import boom")
    text.createTextCursor.return_value = cursor

    model = MagicMock()
    model.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_title = None

    def enter_ctx(title):
        nonlocal undo_title
        undo_title = title

    undo_mgr.enterUndoContext.side_effect = enter_ctx
    undo_mgr.getAllUndoActionTitles.side_effect = lambda: [undo_title]
    undo_mgr.undo.side_effect = RuntimeError("undo boom")
    model.getUndoManager.return_value = undo_mgr

    with pytest.raises(ToolExecutionError, match="Rollback failed") as exc_info:
        html_replace.replace_xtext_with_html(text, "<p>New</p>", model=model)

    assert exc_info.value.code == "ROLLBACK_FAILED"
    assert "import boom" in str(exc_info.value)
    assert "undo boom" in str(exc_info.value)


def test_trailing_paragraph_not_deleted_when_portion_walk_fails():
    """A failed portion inspection is not 'empty'. Deleting can drop a frame."""

    class _Para:
        def __init__(self, text, boom=None):
            self._text = text
            self._boom = boom

        def getString(self):
            return self._text

        def supportsService(self, _service):
            return False

        def createEnumeration(self):
            if self._boom is not None:
                raise self._boom
            raise AssertionError("only the empty paragraph is walked")

    deleted = []

    class _Text:
        def getString(self):
            return ""

        def setString(self, _s):
            pass

        def createTextCursor(self):
            cursor = MagicMock()
            cursor.getString.return_value = "Old"
            return cursor

        def getStart(self):
            return MagicMock()

        def createEnumeration(self):
            return FakeUnoEnum([_Para("kept"), _Para("", boom=RuntimeError("portion"))])

        def createTextCursorByRange(self, _para):
            deleted.append("delete")
            return MagicMock()

    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.findFirst.return_value = None
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    model.getUndoManager.return_value = undo_mgr

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"):
        html_replace.replace_xtext_with_html(_Text(), "<p>New</p>", model=model)
    assert deleted == []


def test_trailing_paragraph_still_deleted_when_walk_is_empty_text():
    class _Portion:
        def getString(self):
            return ""

        def getPropertyValue(self, name):
            assert name == "TextPortionType"
            return "Text"

    class _Para:
        def __init__(self, text, walk):
            self._text = text
            self._walk = walk

        def getString(self):
            return self._text

        def supportsService(self, _service):
            return False

        def createEnumeration(self):
            return FakeUnoEnum(self._walk)

        def getEnd(self):
            return object()

    deleted = []

    class _Text:
        def getString(self):
            return ""

        def setString(self, _s):
            pass

        def createTextCursor(self):
            cursor = MagicMock()
            cursor.getString.return_value = "Old"
            return cursor

        def getStart(self):
            return MagicMock()

        def createEnumeration(self):
            return FakeUnoEnum([_Para("kept", []), _Para("", [_Portion()])])

        def createTextCursorByRange(self, _para):
            cursor = MagicMock()
            deleted.append("delete")
            return cursor

    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.findFirst.return_value = None
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    model.getUndoManager.return_value = undo_mgr

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"):
        html_replace.replace_xtext_with_html(_Text(), "<p>New</p>", model=model)
    assert deleted == ["delete"]


def test_trailing_paragraph_disposal_is_not_success():
    from plugin.framework.errors import DocumentDisposedError

    class _Para:
        def getString(self):
            return ""

        def supportsService(self, _service):
            return False

        def createEnumeration(self):
            raise DisposedException("gone")

    class _Text:
        def getString(self):
            return ""

        def setString(self, _s):
            pass

        def createTextCursor(self):
            cursor = MagicMock()
            cursor.getString.return_value = "Old"
            return cursor

        def getStart(self):
            return MagicMock()

        def createEnumeration(self):
            return FakeUnoEnum([_Para(), _Para()])

    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.findFirst.return_value = None
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_title = None

    def enter_ctx(title):
        nonlocal undo_title
        undo_title = title

    undo_mgr.enterUndoContext.side_effect = enter_ctx
    undo_mgr.getAllUndoActionTitles.side_effect = lambda: [undo_title]
    model.getUndoManager.return_value = undo_mgr

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"):
        with pytest.raises(DocumentDisposedError):
            html_replace.replace_xtext_with_html(_Text(), "<p>New</p>", model=model)
