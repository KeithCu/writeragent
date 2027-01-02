# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.writer.html_replace."""

import itertools
from unittest.mock import MagicMock, patch
import uuid

import pytest

from plugin.tests.testing_utils import DisposedException, FakeUnoEnum
import plugin.writer.html_block_replace as html_block_replace
import plugin.writer.html_import as html_import_mod
import plugin.writer.html_replace as html_replace
import plugin.writer.html_ruby as html_ruby
from tests.writer.test_html_import import (
    HTML_PREP_CORPUS,
    _HTML_SHELL,
    _PREP_FIXED_UUID_STR,
    make_finish_capture,
)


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

    # Inline replacement returns property names from skipped inline tags and restores paragraph_format
    saved_fmt = {"ParaStyleName": "Heading 1", "ParaAdjust": 3}
    with patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"), \
         patch.object(html_import, "paragraph_format", return_value=saved_fmt), \
         patch.object(html_import, "restore_paragraph_format") as mock_restore, \
         patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch("plugin.writer.record_changes.is_recording_changes", return_value=False):
        rep_inline = html_replace.replace_single_range_with_content(
            model, text_range, '<span data-lo-para="text-align:center; font-size:10pt">inline</span>', ctx
        )
    assert rep_inline.unapplied_para == ["text-align"]
    assert rep_inline.style_skips == []
    mock_restore.assert_called_once()
    assert mock_restore.call_args.args[2] == saved_fmt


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
        side_effect=lambda cursor, prepared, **kw: imported.append(prepared) or [],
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
        side_effect=lambda cursor, prepared, **kw: imported.append(prepared) or [],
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
    model.getDrawPage.return_value.getCount.return_value = 0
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

        def createContentEnumeration(self, _service):
            return FakeUnoEnum([])

        def getEnd(self):
            return object()

        def getPropertySetInfo(self):
            return None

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
    model.getDrawPage.return_value.getCount.return_value = 0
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
    model.getDrawPage.return_value.getCount.return_value = 0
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


_REPLACE_XTEXT_GOLDENS: dict[str, str] = {
    "plain_paragraphs": _HTML_SHELL.format(body="<p>First</p><p>Second</p>"),
    "plain_text_newlines": _HTML_SHELL.format(body="<p>Line 1<br>\nLine 2</p>"),
    "empty_paragraph": _HTML_SHELL.format(body="<p>[[WA-EMPTY:11223344]]</p>"),
    "field_span": _HTML_SHELL.format(
        body="<p>Page [[WA-FIELD:11223344:page-number]] of [[WA-FIELD:11223344:page-count|numbering_type=ROMAN_UPPER]]</p>"
    ),
    "ruby": _HTML_SHELL.format(body="<p>前[[WA-RUBY:11223344:0]]漢字後</p>"),
    "tab_br_escape": _HTML_SHELL.format(
        body="<p>a[[WA-TAB:11223344]]b</p><p>a<br/>b</p><p>a<br/>[[WA-EMPTY:11223344]]</p><p>a\nb</p>"
    ),
    "astral": _HTML_SHELL.format(body="<p>char [[WA-CHR:11223344:2000b]] end</p>"),
    "bookmarks": _HTML_SHELL.format(
        body='<p><a id="Pt1"/>point [[WA-BM:11223344:S:0]]span[[WA-BM:11223344:E:0]]</p>'
    ),
    "list_auto_id": _HTML_SHELL.format(body="<ul><li>Item 1</li><li>Item 2</li></ul>"),
    "table": _HTML_SHELL.format(body="<table><tr><td>Cell</td></tr></table>"),
    "data_lo_blocks": _HTML_SHELL.format(body="<p>Title</p>"),
    "tex": _HTML_SHELL.format(body="<p>Formula $x^2$ here</p>"),
}


def _capture_replace_xtext(html: str) -> tuple[str, list[html_ruby.ImportRubySpan]]:
    model = _undo_model()
    model.getBookmarks.return_value.hasByName.return_value = False
    text = MagicMock()
    text.getString.return_value = ""
    imported: list[str] = []
    ruby_batches: list[list[html_ruby.ImportRubySpan]] = []

    with (
        patch.object(uuid, "uuid4", return_value=uuid.UUID(_PREP_FIXED_UUID_STR)),
        patch.object(html_import_mod, "insert_html_fragment_at_cursor", side_effect=lambda c, s, **kw: imported.append(s) or []),
        patch.object(html_import_mod, "finish_html_import", side_effect=make_finish_capture(ruby_batches)),
        patch("plugin.writer.html_import_styles.apply_block_lo_styles", return_value=[]),
    ):
        html_replace.replace_xtext_with_html(text, html, model=model)
    return imported[0], ruby_batches[0]


def _capture_insert_mixed(html: str) -> tuple[str, list[html_ruby.ImportRubySpan]]:
    model = MagicMock()
    model.getBookmarks.return_value.hasByName.return_value = False
    model.getTextTables.return_value.getCount.side_effect = itertools.count()
    cursor = MagicMock()
    imported: list[str] = []
    ruby_batches: list[list[html_ruby.ImportRubySpan]] = []

    with (
        patch.object(uuid, "uuid4", return_value=uuid.UUID(_PREP_FIXED_UUID_STR)),
        patch.object(html_import_mod, "insert_html_fragment_at_cursor", side_effect=lambda c, s, **kw: imported.append(s) or []),
        patch.object(html_import_mod, "drop_empty_paragraph_before_table"),
        patch.object(html_import_mod, "finish_html_import", side_effect=make_finish_capture(ruby_batches)),
        patch.object(html_import_mod, "place_formulas", return_value=[]),
        patch("plugin.writer.html_import_styles.apply_block_lo_styles", return_value=[]),
    ):
        html_import_mod.insert_mixed_or_plain_html(model, MagicMock(), cursor, html)
    return imported[0], ruby_batches[0]


@pytest.mark.parametrize(("case_id", "html"), HTML_PREP_CORPUS, ids=[c[0] for c in HTML_PREP_CORPUS])
def test_replace_xtext_with_html_prepared_html_unchanged(case_id: str, html: str) -> None:
    imported, _ruby_spans = _capture_replace_xtext(html)
    assert imported == _REPLACE_XTEXT_GOLDENS[case_id]


_NON_TEX_AND_RUBY_TAB: list[tuple[str, str]] = [
    *(item for item in HTML_PREP_CORPUS if item[0] != "tex"),
    ("ruby_with_tab", "<p><ruby>漢\t字<rt>かんじ</rt></ruby></p>"),
]


@pytest.mark.parametrize(
    ("case_id", "html"), _NON_TEX_AND_RUBY_TAB, ids=[c[0] for c in _NON_TEX_AND_RUBY_TAB]
)
def test_header_and_insert_paths_prepare_identically(case_id: str, html: str) -> None:
    header_imported, header_ruby = _capture_replace_xtext(html)
    body_imported, body_ruby = _capture_insert_mixed(html)
    assert header_imported == body_imported
    assert header_ruby == body_ruby


def test_replace_xtext_ruby_base_matches_tokenized_text() -> None:
    imported, ruby_spans = _capture_replace_xtext("<p><ruby>漢\t字<rt>かんじ</rt></ruby></p>")
    assert len(ruby_spans) == 1
    assert f"[[WA-RUBY:11223344:0]]{ruby_spans[0].base}" in imported


def _fake_table(
    name: str,
    rows: int,
    cols: int,
    cell_names: tuple[str, ...],
    *,
    formatted: bool,
    cell_type: str = "TEXT",
    nested_table: bool = False,
    table_back_color: int | None = None,
    row_back_color: int = -1,
    cell_back_color: int = -1,
    cell_border_width: int = 0,
    cell_borders: dict[str, tuple[int, int, int, int]] | None = None,
    is_width_relative: bool = False,
    relative_width: int = 0,
    hori_orient: int = 3,
    vert_orient: int = 2,
    header_row_count: int = 0,
    collapsing_borders: bool = True,
) -> MagicMock:
    tbl = MagicMock()
    tbl.getName.return_value = name
    tbl.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextTable"
    tbl.getRows.return_value.getCount.return_value = rows
    tbl.getColumns.return_value.getCount.return_value = cols
    tbl.getCellNames.return_value = cell_names
    row_props = {
        "BackColor": row_back_color,
        "BackTransparent": row_back_color == -1,
        "SizeType": 0,
        "Height": 0,
        "IsSplitAllowed": True,
        "TableColumnSeparators": (),
    }
    row_obj = MagicMock()
    row_obj.getPropertyValue.side_effect = lambda prop: row_props.get(prop)
    tbl.getRows.return_value.getByIndex.return_value = row_obj
    def _make_border(width: int) -> MagicMock:
        ln = MagicMock()
        ln.OuterLineWidth = width
        ln.InnerLineWidth = 0
        return ln

    uniform_border = _make_border(cell_border_width) if cell_border_width > 0 else None
    nested_el = MagicMock()
    nested_el.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextTable"
    cells: dict[str, MagicMock] = {}
    for cname in cell_names:
        if cell_borders is not None:
            top, bottom, left, right = (_make_border(w) for w in cell_borders[cname])
        else:
            top = bottom = left = right = uniform_border
        cprops = {
            "BackColor": cell_back_color,
            "BackTransparent": cell_back_color == -1,
            "TopBorder": top,
            "BottomBorder": bottom,
            "LeftBorder": left,
            "RightBorder": right,
            "TopBorderDistance": 0,
            "BottomBorderDistance": 0,
            "LeftBorderDistance": 0,
            "RightBorderDistance": 0,
            "VertOrient": vert_orient,
            "WritingMode": 4,
            "IsProtected": False,
        }
        cell_obj = MagicMock()
        cell_obj.getString.return_value = ""
        cell_obj.getType.return_value.value = cell_type
        cell_obj.createEnumeration.side_effect = lambda: FakeUnoEnum([nested_el] if nested_table else [])
        cell_obj.getPropertyValue.side_effect = lambda prop, p=cprops: p[prop]
        cells[cname] = cell_obj
    tbl.getCellByName.side_effect = cells.__getitem__
    tbl_bg = (0xFFEECC if formatted else -1) if table_back_color is None else table_back_color
    props = {
        "TableTemplateName": "",
        "TableBorder2": MagicMock() if formatted else None,
        "TableBorderDistances": None,
        "TableColumnSeparators": (),
        "IsWidthRelative": is_width_relative,
        "RelativeWidth": relative_width,
        "BackColor": tbl_bg,
        "BackTransparent": tbl_bg == -1,
        "HoriOrient": hori_orient,
        "TopMargin": 0,
        "BottomMargin": 0,
        "LeftMargin": 0,
        "RightMargin": 0,
        "Width": 4000,
        "CollapsingBorders": collapsing_borders,
        "ShadowFormat": None,
        "KeepTogether": False,
        "Split": True,
        "HeaderRowCount": header_row_count,
        "RepeatHeadline": False,
    }
    tbl.getPropertyValue.side_effect = lambda prop: props.get(prop, 0)
    return tbl


def test_replace_xtext_refuses_dropping_formatted_table_before_clear() -> None:
    from plugin.framework.errors import ToolExecutionError

    model = _undo_model()
    text = MagicMock()
    text.getString.return_value = ""
    tbl = _fake_table("Letterhead", 1, 2, ("A1", "B1"), formatted=True)
    text.createEnumeration.side_effect = lambda: FakeUnoEnum([tbl])

    with pytest.raises(ToolExecutionError) as exc_info:
        html_replace.replace_xtext_with_html(text, "<p>Plain</p>", model=model)
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert "Letterhead" in str(exc_info.value)
    assert "table_manage_structure" in str(exc_info.value)
    assert "page_replace_header_footer_text" in str(exc_info.value)
    text.removeTextContent.assert_not_called()
    text.setString.assert_not_called()


def test_replace_xtext_refuses_nested_table_and_value_formula_cells_before_clear() -> None:
    from plugin.framework.errors import ToolExecutionError

    for kwargs, expected in (
        ({"nested_table": True}, "nested table"),
        ({"cell_type": "FORMULA"}, "value or formula"),
        ({"cell_type": "VALUE"}, "value or formula"),
    ):
        model = _undo_model()
        text = MagicMock()
        text.getString.return_value = ""
        tbl = _fake_table("Outer", 1, 2, ("A1", "B1"), formatted=False, **kwargs)
        text.createEnumeration.side_effect = lambda: FakeUnoEnum([tbl])

        with pytest.raises(ToolExecutionError) as exc_info:
            html_replace.replace_xtext_with_html(text, "<table><tr><td>a</td><td>b</td></tr></table>", model=model)
        assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
        assert "Outer" in str(exc_info.value)
        assert expected in str(exc_info.value)
        text.removeTextContent.assert_not_called()
        text.setString.assert_not_called()

        # Blank content still clears the region.
        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"):
            html_replace.replace_xtext_with_html(text, "", model=_undo_model())


def test_replace_xtext_table_look_refuses_mismatch_and_restores_matching() -> None:
    from plugin.framework.errors import ToolExecutionError

    def _run_with_imported(old_tbl: MagicMock, new_tbls: list[MagicMock]) -> None:
        model = _undo_model()
        text = MagicMock()
        text.getString.return_value = ""
        text.getText.return_value = text
        text.createTextCursorByRange.return_value = text
        cleared: list[bool] = []
        text.setString.side_effect = lambda _s: cleared.append(True)
        text.createEnumeration.side_effect = lambda: FakeUnoEnum(new_tbls if cleared else [old_tbl])
        tables_by_name = {t.getName(): t for t in new_tbls}
        tables_obj = model.getTextTables.return_value
        tables_obj.getElementNames.return_value = ()
        tables_obj.getByName.side_effect = lambda name: tables_by_name[name]
        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"):
            html_replace.replace_xtext_with_html(text, "<table><tr><td>x</td></tr></table>", model=model)

    # Shape mismatch refuses without mutating the imported table.
    wrong_tbl = _fake_table("Table1", 1, 3, ("A1", "B1", "C1"), formatted=False)
    with pytest.raises(ToolExecutionError) as exc_info:
        _run_with_imported(_fake_table("T1", 1, 2, ("A1", "B1"), formatted=True), [wrong_tbl])
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert "table_manage_structure" in str(exc_info.value)
    wrong_tbl.setPropertyValue.assert_not_called()

    # Count mismatch (more tables) refuses.
    t_a = _fake_table("Table1", 1, 2, ("A1", "B1"), formatted=False)
    t_b = _fake_table("Table2", 1, 1, ("A1",), formatted=False)
    with pytest.raises(ToolExecutionError) as exc_info2:
        _run_with_imported(_fake_table("T1", 1, 2, ("A1", "B1"), formatted=True), [t_a, t_b])
    assert exc_info2.value.code == "OBJECT_IN_REPLACE_RANGE"

    # Matching shape applies saved properties and restores table name.
    good_tbl = _fake_table("Table1", 1, 2, ("A1", "B1"), formatted=False)
    _run_with_imported(_fake_table("T1", 1, 2, ("A1", "B1"), formatted=True), [good_tbl])
    set_calls = {call.args[0]: call.args[1] for call in good_tbl.setPropertyValue.call_args_list}
    assert set_calls["Width"] == 4000
    assert set_calls["BackColor"] == 0xFFEECC
    good_tbl.setName.assert_called_with("T1")

    # Per-group override: requested relative width skips Width and HoriOrient=FULL; the old
    # TableBorder2 is restored first and requested cell borders are overlaid last; requested
    # table/cell BackColor, HoriOrient=CENTER, VertOrient!=2, and HeaderRowCount>0 stay.
    override_tbl = _fake_table(
        "Table1",
        1,
        2,
        ("A1", "B1"),
        formatted=False,
        cell_back_color=0xFF0000,
        cell_border_width=9,
        is_width_relative=True,
        relative_width=50,
        hori_orient=2,
        vert_orient=3,
        header_row_count=1,
    )
    _run_with_imported(
        _fake_table("T1", 1, 2, ("A1", "B1"), formatted=True, hori_orient=6, vert_orient=0),
        [override_tbl],
    )
    tbl_props_written = {call.args[0] for call in override_tbl.setPropertyValue.call_args_list}
    assert "Width" not in tbl_props_written
    assert "HoriOrient" not in tbl_props_written
    assert "HeaderRowCount" not in tbl_props_written
    assert "TableBorder2" in tbl_props_written
    assert "BackColor" in tbl_props_written  # table BackColor was -1, so old table bg restored
    cell_calls = override_tbl.getCellByName("A1").setPropertyValue.call_args_list
    cell_props_written = {call.args[0] for call in cell_calls}
    assert "BackColor" not in cell_props_written
    assert "BackTransparent" not in cell_props_written
    assert "VertOrient" not in cell_props_written
    assert "WritingMode" in cell_props_written
    assert "IsProtected" in cell_props_written
    last_bottom = [call.args[1] for call in cell_calls if call.args[0] == "BottomBorder"][-1]
    assert last_bottom.OuterLineWidth == 9

    # Requested table BackColor suppresses restoring old row and cell fills.
    green_tbl = _fake_table("Table1", 1, 2, ("A1", "B1"), formatted=False, table_back_color=0x00FF00)
    _run_with_imported(
        _fake_table("T1", 1, 2, ("A1", "B1"), formatted=True, cell_back_color=0x0000FF, row_back_color=0x0000FF),
        [green_tbl],
    )
    assert "BackColor" not in {c.args[0] for c in green_tbl.setPropertyValue.call_args_list}
    assert "BackColor" not in {c.args[0] for c in green_tbl.getRows().getByIndex(0).setPropertyValue.call_args_list}
    assert "BackColor" not in {c.args[0] for c in green_tbl.getCellByName("A1").setPropertyValue.call_args_list}


def test_pair_cell_paragraph_indices() -> None:
    pair = html_replace._pair_cell_paragraph_indices
    # Equal counts map 1:1 whether trailing lines match or all lines changed.
    assert pair(["a", "b"], ["a", "b"]) == [0, 1]
    assert pair(["x", "y"], ["a", "b"]) == [0, 1]
    assert pair(["x", "b"], ["a", "b"]) == [0, 1]
    # Longer: appended or all-changed lines clamp to the last old index; prepended lines preserve trailing matches.
    assert pair(["Acme", "1 High St", "555"], ["Acme", "1 High St"]) == [0, 1, 1]
    assert pair(["Acme Ltd", "2 High St", "555"], ["Acme", "1 High St"]) == [0, 1, 1]
    assert pair(["Est. 1990", "Acme", "1 High St"], ["Acme", "1 High St"]) == [0, 0, 1]
    # Shorter: unchanged trailing lines keep their old index; otherwise match by position.
    assert pair(["1 High St"], ["Acme", "1 High St"]) == [1]
    assert pair(["Acme"], ["Acme", "1 High St"]) == [0]
    assert pair(["Other"], ["Acme", "1 High St"]) == [0]
    assert pair(["x", "z"], ["x", "y", "z"]) == [0, 2]
    # Repeated lines match from the tail.
    assert pair(["", "", ""], ["", ""]) == [0, 0, 1]
    assert pair(["b", "b"], ["a", "b", "b"]) == [1, 2]
    # Empty old list yields no pairings.
    assert pair(["a"], []) == []


def test_apply_table_look_full_grid_vs_partial_borders() -> None:
    def _last_border_width(tbl: MagicMock, cname: str, bprop: str) -> int:
        calls = tbl.getCellByName(cname).setPropertyValue.call_args_list
        return int([c.args[1] for c in calls if c.args[0] == bprop][-1].OuterLineWidth)

    # Single-side border-bottom on every cell of a 1x2 table keeps the old 53-wide top border.
    old_1x2 = _fake_table("T", 1, 2, ("A1", "B1"), formatted=True, cell_borders={"A1": (53, 0, 0, 0), "B1": (53, 0, 0, 0)})
    new_1x2 = _fake_table("T", 1, 2, ("A1", "B1"), formatted=True, cell_borders={"A1": (0, 9, 0, 0), "B1": (0, 9, 0, 0)})
    html_replace._apply_table_look(MagicMock(), new_1x2, html_replace._snapshot_table_look(old_1x2))
    for cname in ("A1", "B1"):
        assert _last_border_width(new_1x2, cname, "TopBorder") == 53
        assert _last_border_width(new_1x2, cname, "BottomBorder") == 9

    # Missing first-row top border is not a full grid even when left, right, and bottom are visible.
    old_notop = _fake_table("T", 1, 2, ("A1", "B1"), formatted=True, cell_borders={"A1": (53, 0, 0, 0), "B1": (53, 0, 0, 0)})
    new_notop = _fake_table("T", 1, 2, ("A1", "B1"), formatted=True, cell_borders={"A1": (0, 9, 9, 9), "B1": (9, 9, 2, 9)})
    html_replace._apply_table_look(MagicMock(), new_notop, html_replace._snapshot_table_look(old_notop))
    assert _last_border_width(new_notop, "A1", "TopBorder") == 53

    # Full 2x2 border='1' grid (lower-row TopBorder=0) replaces every side, including empty lower tops.
    grid_cells = ("A1", "B1", "A2", "B2")
    old_2x2 = _fake_table("T", 2, 2, grid_cells, formatted=True, cell_borders={c: (53, 53, 53, 53) for c in grid_cells})
    new_2x2 = _fake_table(
        "T",
        2,
        2,
        grid_cells,
        formatted=True,
        cell_borders={"A1": (9, 2, 9, 9), "B1": (9, 2, 2, 9), "A2": (0, 9, 9, 9), "B2": (0, 9, 2, 9)},
    )
    html_replace._apply_table_look(MagicMock(), new_2x2, html_replace._snapshot_table_look(old_2x2))
    assert _last_border_width(new_2x2, "A2", "TopBorder") == 0
    assert _last_border_width(new_2x2, "B2", "TopBorder") == 0
    assert _last_border_width(new_2x2, "A1", "TopBorder") == 9

    # Unmerged 2x2 partial edit clears the opposing neighbour side on redrawn inner edges only.
    old_part = _fake_table("T", 2, 2, grid_cells, formatted=True, cell_borders={c: (53, 53, 53, 53) for c in grid_cells})
    new_part = _fake_table("T", 2, 2, grid_cells, formatted=True, cell_borders={c: (0, 2, 0, 0) for c in grid_cells})
    html_replace._apply_table_look(MagicMock(), new_part, html_replace._snapshot_table_look(old_part))
    assert _last_border_width(new_part, "A2", "TopBorder") == 0
    assert _last_border_width(new_part, "B2", "TopBorder") == 0
    assert _last_border_width(new_part, "A1", "TopBorder") == 53
    assert _last_border_width(new_part, "A1", "LeftBorder") == 53

    # Merged table (rowspan on A1: A1, B1, B2, A3, B3 in 3x2) skips the neighbour-edge pass.
    merged_cells = ("A1", "B1", "B2", "A3", "B3")
    old_merged = _fake_table("T", 3, 2, merged_cells, formatted=True, cell_borders={c: (53, 0, 0, 0) for c in merged_cells})
    new_merged = _fake_table(
        "T",
        3,
        2,
        merged_cells,
        formatted=True,
        cell_borders={
            "A1": (0, 0, 0, 0),
            "B1": (0, 2, 0, 0),
            "B2": (0, 2, 0, 0),
            "A3": (0, 2, 0, 0),
            "B3": (0, 2, 0, 0),
        },
    )
    html_replace._apply_table_look(MagicMock(), new_merged, html_replace._snapshot_table_look(old_merged))
    assert _last_border_width(new_merged, "A3", "TopBorder") == 53
    assert _last_border_width(new_merged, "B3", "TopBorder") == 53

    # Separate borders: each cell draws its own line, so the neighbour's old line stays.
    col_cells = ("A1", "A2")
    old_sep = _fake_table("T", 2, 1, col_cells, formatted=True, collapsing_borders=False, cell_borders={"A1": (0, 0, 0, 0), "A2": (53, 0, 0, 0)})
    new_sep = _fake_table("T", 2, 1, col_cells, formatted=True, cell_borders={"A1": (0, 2, 0, 0), "A2": (0, 0, 0, 0)})
    html_replace._apply_table_look(MagicMock(), new_sep, html_replace._snapshot_table_look(old_sep))
    assert _last_border_width(new_sep, "A1", "BottomBorder") == 2
    assert _last_border_width(new_sep, "A2", "TopBorder") == 53


@pytest.mark.parametrize(
    ("prev_text", "prev_at_para", "last_at_para", "should_delete"),
    [
        ("", True, False, False),
        ("Intro", False, True, True),
        ("Intro", True, False, True),
        ("", False, False, True),
    ],
)
def test_replace_xtext_trailing_empty_para_preserves_at_para_frames(
    prev_text: str, prev_at_para: bool, last_at_para: bool, should_delete: bool
) -> None:
    """Trailing empty paragraph cleanup skips the delete only when two empty paragraphs are the whole text."""

    def _make_para(content: str, at_para: bool) -> MagicMock:
        para = MagicMock()
        para.getString.return_value = content
        para.supportsService.return_value = False
        para.createContentEnumeration.side_effect = lambda _svc: FakeUnoEnum([object()] if at_para else [])
        para.createEnumeration.side_effect = lambda: FakeUnoEnum([])
        return para

    prev = _make_para(prev_text, prev_at_para)
    last = _make_para("", last_at_para)
    text = MagicMock()
    text.getString.return_value = ""
    text.createEnumeration.side_effect = lambda: FakeUnoEnum([prev, last])
    del_cursor = MagicMock()
    del_cursor.isCollapsed.return_value = not prev_text
    text.createTextCursorByRange.return_value = del_cursor

    with (
        patch("plugin.writer.html_replace._uncarried_shapes", return_value=[]),
        patch("plugin.writer.html_replace.bookmarks_in_range", return_value=[]),
        patch("plugin.writer.html_replace.image_placeholders.capture_region_images", return_value=("<p>x</p>", [])),
        patch("plugin.writer.html_replace.image_placeholders.restore_region_images"),
        patch("plugin.writer.html_replace.html_import.insert_html_fragment_at_cursor", return_value=[]),
        patch("plugin.writer.html_replace.html_import.clear_html_paragraph_space"),
        patch("plugin.writer.html_replace.html_import.paragraph_has_non_text_portion", return_value=False),
        patch("plugin.writer.html_replace.host_para_props.hosts_have_props", return_value=False),
    ):
        html_replace.replace_xtext_with_html(text, "<p>x</p>", model=_undo_model())

    if should_delete:
        del_cursor.setString.assert_called_once_with("")
    else:
        del_cursor.setString.assert_not_called()


@pytest.mark.parametrize("covers_whole", [False, True])
def test_replace_single_range_passes_unshown_frames_range_only_for_partial_range(covers_whole: bool) -> None:
    """Partial untracked search replaces pass unshown_frames_range; whole-text replaces leave it to guard_whole_text."""
    from plugin.writer import html_import, write_report

    model = MagicMock()
    text_range = MagicMock()
    text_obj = MagicMock()
    text_obj.getString.return_value = ""
    text_range.getText.return_value = text_obj
    text_obj.createTextCursorByRange.return_value = MagicMock()

    with (
        patch("plugin.writer.record_changes.is_recording_changes", return_value=False),
        patch("plugin.writer.html_replace.range_covers_whole_text", return_value=covers_whole),
        patch("plugin.writer.html_replace.guard_whole_text", return_value=(text_range, None)),
        patch("plugin.writer.html_replace.raise_if_range_hosts_nested_table"),
        patch("plugin.writer.html_replace.image_placeholders.keep_placeholder_images") as keep_imgs,
        patch.object(html_import, "insert_mixed_or_plain_html", return_value=write_report.WriteReport()),
        patch.object(html_block_replace, "lo_style_for_replaced_range", return_value=(False, None)),
    ):
        keep_imgs.return_value.__enter__.return_value = "<p>New</p>"
        html_replace.replace_single_range_with_content(model, text_range, "<p>New</p>", MagicMock())

    expected_unshown = None if covers_whole else text_range
    assert keep_imgs.call_args.kwargs["unshown_frames_range"] is expected_unshown


def test_restore_kept_shapes_by_text_pairs_and_respects_page_positioned() -> None:
    """Kept shapes follow surviving text, fall back to index when none survives, and respect header_footer_write."""
    from plugin.writer import host_para_props

    def _para(text: str) -> MagicMock:
        p = MagicMock()
        p.getString.return_value = text
        p.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.Paragraph"
        return p

    old_hosts = (
        host_para_props.HostPara("Standard", {}, "Hdr1"),
        host_para_props.HostPara("Standard", {}, "Hdr2"),
        host_para_props.HostPara("Standard", {}, "Hdr3"),
    )
    shape = MagicMock()
    anchor = html_replace._ShapeAnchor(para=1, offset=0, anchor_type="AT_PARAGRAPH", page_positioned=False)
    page_anchor = html_replace._ShapeAnchor(para=1, offset=0, anchor_type="AT_PARAGRAPH", page_positioned=True)
    text_obj = MagicMock()
    model = MagicMock()

    # 1. Prepended line: Hdr2 moves from index 1 to 2.
    text_obj.createEnumeration.return_value = FakeUnoEnum(
        [_para("NEW hdr"), _para("Hdr1"), _para("Hdr2"), _para("Hdr3")]
    )
    with (
        patch("plugin.writer.html_replace._restore_kept_shape_anchors") as restore_mock,
        patch("plugin.writer.html_replace._moved_shapes", return_value=[]) as moved_mock,
    ):
        assert html_replace._restore_kept_shapes_by_text(
            model, text_obj, [(shape, "Box", anchor)], old_hosts, header_footer_write=True
        ) == []
    assert restore_mock.call_args.args[2] == [(shape, "Box", anchor._replace(para=2))]
    assert moved_mock.call_args.args[1] == [(shape, "Box", 2)]

    # 2. Deleted host line while other lines survive: header/footer puts it back on its old index,
    # while whole-text apply_content leaves the import's placement. Both report against _UNPAIRED_HOST_PARA.
    for header_footer_write, expected_restore in ((True, [(shape, "Box", anchor)]), (False, [])):
        text_obj.createEnumeration.return_value = FakeUnoEnum([_para("Hdr1"), _para("Hdr3")])
        with (
            patch("plugin.writer.html_replace._restore_kept_shape_anchors") as restore_mock,
            patch("plugin.writer.html_replace._moved_shapes", return_value=["Box"]) as moved_mock,
        ):
            assert html_replace._restore_kept_shapes_by_text(
                model, text_obj, [(shape, "Box", anchor)], old_hosts, header_footer_write=header_footer_write
            ) == ["Box"]
        assert restore_mock.call_args.args[2] == expected_restore
        assert moved_mock.call_args.args[1] == [(shape, "Box", html_replace._UNPAIRED_HOST_PARA)]

    # 3. No text survives: fall back to the original paragraph index (1).
    text_obj.createEnumeration.return_value = FakeUnoEnum([_para("Totally"), _para("Different")])
    with (
        patch("plugin.writer.html_replace._restore_kept_shape_anchors") as restore_mock,
        patch("plugin.writer.html_replace._moved_shapes", return_value=[]) as moved_mock,
    ):
        html_replace._restore_kept_shapes_by_text(
            model, text_obj, [(shape, "Box", anchor)], old_hosts, header_footer_write=True
        )
    assert restore_mock.call_args.args[2] == [(shape, "Box", anchor)]
    assert moved_mock.call_args.args[1] == [(shape, "Box", 1)]

    # 4. Page-positioned shape stays page_positioned in headers, becomes False in whole-text apply_content.
    for header_footer_write, expected_page_pos in ((True, True), (False, False)):
        text_obj.createEnumeration.return_value = FakeUnoEnum(
            [_para("NEW hdr"), _para("Hdr1"), _para("Hdr2"), _para("Hdr3")]
        )
        with (
            patch("plugin.writer.html_replace._restore_kept_shape_anchors") as restore_mock,
            patch("plugin.writer.html_replace._moved_shapes", return_value=[]),
        ):
            html_replace._restore_kept_shapes_by_text(
                model, text_obj, [(shape, "Wm", page_anchor)], old_hosts, header_footer_write=header_footer_write
            )
        restored_anchor = restore_mock.call_args.args[2][0][2]
        assert restored_anchor.para == 2
        assert restored_anchor.page_positioned is expected_page_pos
