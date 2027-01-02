# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Calc rich HTML cell insert."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
from plugin.tests.testing_utils import DisposedException, FakeUndoManager, mark_calc


@pytest.fixture(autouse=True)
def _reset_idle_writers(monkeypatch):
    import plugin.framework.scratch_writer as scratch_writer
    from plugin.calc import rich_html as rh

    monkeypatch.setattr(rh, "_idle_writers", [])
    monkeypatch.setattr(scratch_writer, "_scratch_uids", set())
    monkeypatch.setattr(scratch_writer, "_scratch_loads", 0)
    monkeypatch.setattr(scratch_writer, "_after_loads", [])


def _make_hidden_writer(uid: str = "901"):
    writer_ctrl = MagicMock()
    writer_ctrl.getTransferable.return_value = MagicMock(getTransferDataFlavors=MagicMock(return_value=()))
    text_state = [""]
    body = MagicMock()
    body.getString.side_effect = lambda: text_state[0]
    body.setString.side_effect = lambda s: text_state.__setitem__(0, s)
    sel = MagicMock()
    body.createTextCursor.return_value = sel
    temp_doc = MagicMock()
    temp_doc.RuntimeUID = uid
    temp_doc.getText.return_value = body
    temp_doc.getCurrentController.return_value = writer_ctrl
    temp_doc.getTextTables.return_value.getElementNames.return_value = ()
    temp_doc.getTextTables.return_value.getCount.return_value = 0
    temp_doc.getTextFrames.return_value.getElementNames.return_value = ()
    temp_doc.getTextFrames.return_value.getCount.return_value = 0
    temp_doc.getDrawPage.return_value.getCount.return_value = 0
    return temp_doc, writer_ctrl


def _cell_and_docs():
    """Minimal Calc + hidden Writer mocks for ``insert_cell_html_rich``."""
    cell = MagicMock()
    cell.getText.return_value = MagicMock()
    cell.getPropertyValues.side_effect = lambda names: ("",) * len(names)
    cell.getCellAddress.return_value.Column = 0
    cell.getCellAddress.return_value.Row = 0

    calc_ctrl = MagicMock()
    active_sheet = MagicMock()
    active_sheet.isProtected.return_value = False
    active_sheet.NamedRanges.hasByName.return_value = False
    active_sheet.getCellByPosition.return_value = cell
    active_sheet.getColumns.return_value.getCount.return_value = 1024
    active_sheet.getRows.return_value.getCount.return_value = 1048576
    active_sheet.createCursorByRange.return_value.getIsMerged.return_value = False
    used = MagicMock()
    used.EndColumn = 0
    used.EndRow = 0
    sheet_cursor = MagicMock()
    sheet_cursor.getRangeAddress.return_value = used
    active_sheet.createCursor.return_value = sheet_cursor
    empty_formulas = MagicMock()
    empty_formulas.getRangeAddresses.return_value = ()
    active_sheet.getCellRangeByPosition.return_value.queryContentCells.return_value = empty_formulas
    cell.getSpreadsheet.return_value = active_sheet
    calc_ctrl.getActiveSheet.return_value = active_sheet
    calc_doc = mark_calc(MagicMock())
    calc_doc.isReadonly.return_value = False
    calc_doc.NamedRanges.hasByName.return_value = False
    calc_doc.getCurrentController.return_value = calc_ctrl

    temp_doc, writer_ctrl = _make_hidden_writer()

    desktop = MagicMock()
    desktop.loadComponentFromURL.return_value = temp_doc
    return calc_doc, cell, desktop, temp_doc, calc_ctrl, writer_ctrl


def test_insert_cell_html_rich_keeps_temp_writer_registered_as_scratch():
    """After a successful paste, the retained temp Writer remains a registered scratch doc."""
    import plugin.framework.scratch_writer as scratch_writer
    from plugin.calc.rich_html import insert_cell_html_rich

    calc_doc, cell, desktop, temp_doc, _calc_ctrl, _writer_ctrl = _cell_and_docs()

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
    ):
        mock_bridge = mock_bridge_cls.return_value
        mock_bridge.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html

        insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "Plain <b>BoldBit</b> tail")

    temp_doc.close.assert_not_called()
    assert scratch_writer.is_scratch_document(temp_doc) is True


def test_insert_cell_html_rich_error_names_the_last_step():
    from plugin.calc.rich_html import insert_cell_html_rich

    calc_doc, cell, desktop, _temp_doc, _calc_ctrl, writer_ctrl = _cell_and_docs()
    writer_ctrl.getTransferable.side_effect = RuntimeError("no transferable")

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
        pytest.raises(ToolExecutionError, match="get transferable"),
    ):
        mock_bridge = mock_bridge_cls.return_value
        mock_bridge.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "<b>x</b>")


def test_failed_paste_keeps_the_writer_for_the_next_one():
    """A failing paste keeps the Writer in the idle list and reuses it on the next paste."""
    from plugin.calc.rich_html import insert_cell_html_rich

    calc_doc, cell, desktop, temp_doc, _calc_ctrl, writer_ctrl = _cell_and_docs()

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
    ):
        mock_bridge = mock_bridge_cls.return_value
        mock_bridge.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html

        writer_ctrl.getTransferable.side_effect = RuntimeError("no transferable")
        with pytest.raises(ToolExecutionError):
            insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "<b>x</b>")

        writer_ctrl.getTransferable.side_effect = None
        writer_ctrl.getTransferable.return_value = MagicMock(getTransferDataFlavors=MagicMock(return_value=()))
        insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "<b>y</b>")

        assert desktop.loadComponentFromURL.call_count == 1
        temp_doc.close.assert_not_called()


def test_insert_cell_html_rich_raises_when_hidden_writer_stays_dirty():
    from plugin.calc.rich_html import insert_cell_html_rich

    calc_doc, cell, desktop, temp_doc, _calc_ctrl, _writer_ctrl = _cell_and_docs()

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
        patch("plugin.calc.rich_html.clear_writer_body", return_value=False),
        pytest.raises(ToolExecutionError, match="Could not create temporary Writer document"),
    ):
        mock_bridge = mock_bridge_cls.return_value
        mock_bridge.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "<b>x</b>")

    temp_doc.close.assert_not_called()


def test_second_paste_reuses_the_hidden_writer():
    from plugin.calc import rich_html as rh

    calc_doc, cell, desktop, _temp_doc, _calc_ctrl, _writer_ctrl = _cell_and_docs()
    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html

        rh.insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "<b>one</b>")
        rh.insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "<b>two</b>")

    assert desktop.loadComponentFromURL.call_count == 1
    assert len(rh._idle_writers) == 1


def test_closed_kept_writer_is_replaced():
    from plugin.calc import rich_html as rh

    calc_doc, cell, desktop, doc1, _calc_ctrl, _writer_ctrl = _cell_and_docs()
    doc2, _ctrl2 = _make_hidden_writer("902")
    desktop.loadComponentFromURL.side_effect = [doc1, doc2]

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html

        rh.insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "<b>one</b>")
        doc1.RuntimeUID = ""
        rh.insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "<b>two</b>")

    assert desktop.loadComponentFromURL.call_count == 2
    assert len(rh._idle_writers) == 1
    assert rh._idle_writers[0] is doc2


def test_nested_paste_gets_its_own_writer():
    from plugin.calc import rich_html as rh

    calc_doc, cell, desktop, doc1, _calc_ctrl, _writer_ctrl = _cell_and_docs()
    doc2, _ctrl2 = _make_hidden_writer("902")
    desktop.loadComponentFromURL.side_effect = [doc1, doc2]
    uno_ctx = MagicMock()
    entered = [False]

    def _nested_import(*_a, **_k):
        if not entered[0]:
            entered[0] = True
            rh.insert_cell_html_rich(calc_doc, uno_ctx, "Z98", "<b>inner</b>")

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        mock_fmt.insert_html_fragment_at_cursor.side_effect = _nested_import

        rh.insert_cell_html_rich(calc_doc, uno_ctx, "Z99", "<b>outer</b>")

    assert desktop.loadComponentFromURL.call_count == 2
    assert len(rh._idle_writers) == 2


def test_idle_writer_with_leftover_text_is_dropped():
    from plugin.calc import rich_html as rh

    calc_doc, cell, desktop, doc1, _calc_ctrl, _writer_ctrl = _cell_and_docs()
    doc2, _ctrl2 = _make_hidden_writer("902")
    desktop.loadComponentFromURL.side_effect = [doc1, doc2]

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html

        rh.insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "<b>one</b>")
        doc1.getText().getString.side_effect = lambda: "xleftover"
        rh.insert_cell_html_rich(calc_doc, MagicMock(), "Z99", "<b>two</b>")

    assert desktop.loadComponentFromURL.call_count == 2
    doc1.close.assert_not_called()
    assert rh._idle_writers == [doc2]


def test_insert_cell_html_rich_empty_html_raises():
    from plugin.calc.rich_html import insert_cell_html_rich

    with pytest.raises(ToolExecutionError, match="HTML content is empty"):
        insert_cell_html_rich(MagicMock(), MagicMock(), "A1", "   ")


def test_release_clipboard_if_holds_only_when_ours():
    from plugin.calc.rich_html import _release_clipboard_if_holds

    xfer = object()
    clip = MagicMock()
    clip.getContents.return_value = xfer
    smgr = MagicMock()
    smgr.createInstanceWithContext.return_value = clip
    ctx = MagicMock()
    ctx.getServiceManager.return_value = smgr
    ctx.ServiceManager = smgr

    _release_clipboard_if_holds(ctx, xfer)
    clip.setContents.assert_called_once_with(None, None)

    clip.reset_mock()
    clip.getContents.return_value = object()
    _release_clipboard_if_holds(ctx, xfer)
    clip.setContents.assert_not_called()


def test_insert_cell_html_rich_releases_clipboard_and_keeps_writer():
    """Drop SwTransferable from SystemClipboard and return the Writer to the idle list."""
    from plugin.calc.rich_html import insert_cell_html_rich

    calc_doc, cell, desktop, temp_doc, _calc_ctrl, writer_ctrl = _cell_and_docs()
    xfer = MagicMock(getTransferDataFlavors=MagicMock(return_value=()))
    writer_ctrl.getTransferable.return_value = xfer
    order: list[str] = []
    temp_doc.close.side_effect = lambda *_a, **_k: order.append("close")
    clip = MagicMock()
    clip.getContents.return_value = xfer
    clip.setContents.side_effect = lambda *_a, **_k: order.append("setContents")
    smgr = MagicMock()
    smgr.createInstanceWithContext.return_value = clip
    uno_ctx = MagicMock()
    uno_ctx.getServiceManager.return_value = smgr
    uno_ctx.ServiceManager = smgr

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
    ):
        mock_bridge = mock_bridge_cls.return_value
        mock_bridge.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        insert_cell_html_rich(calc_doc, uno_ctx, "Z99", "<b>x</b>")

    assert order == ["setContents"]
    temp_doc.close.assert_not_called()


def test_insert_cell_html_rich_passes_sheet_prefix_to_bridge():
    from plugin.calc.rich_html import insert_cell_html_rich

    calc_doc, cell, desktop, _temp_doc, _calc_ctrl, _writer_ctrl = _cell_and_docs()
    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
    ):
        mock_bridge = mock_bridge_cls.return_value
        mock_bridge.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        mock_fmt.insert_html_fragment_at_cursor.return_value = None
        insert_cell_html_rich(calc_doc, MagicMock(), "Sheet2.A1", "<b>x</b>")
    mock_bridge.get_cell_by_address.assert_called_once_with("Sheet2.A1")


def test_failed_paste_undoes_the_clear():
    from plugin.calc.rich_html import insert_cell_html_rich

    calc_doc, cell, desktop, _temp_doc, calc_ctrl, _writer_ctrl = _cell_and_docs()
    fake_undo = FakeUndoManager()
    calc_doc.getUndoManager.return_value = fake_undo
    calc_ctrl.insertTransferable.side_effect = RuntimeError("paste boom")

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        with pytest.raises(ToolExecutionError, match="insert transferable"):
            insert_cell_html_rich(calc_doc, MagicMock(), "A1", "<b>x</b>")

    assert fake_undo.entered == ["WriterAgent: Insert HTML"]
    assert fake_undo.undone == 1


def test_disposed_document_mid_insert_is_document_disposed():
    from types import SimpleNamespace
    from plugin.calc.cells import InsertCellHtml
    from plugin.calc.rich_html import insert_cell_html_rich

    calc_doc, cell, desktop, _temp_doc, calc_ctrl, _writer_ctrl = _cell_and_docs()
    fake_undo = FakeUndoManager()
    calc_doc.getUndoManager.return_value = fake_undo
    calc_ctrl.insertTransferable.side_effect = DisposedException("gone")

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
        patch("plugin.calc.cells.refuse_while_user_types"),
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        with pytest.raises(DocumentDisposedError):
            insert_cell_html_rich(calc_doc, MagicMock(), "A1", "<b>x</b>")
        assert fake_undo.undone == 0

        ctx = SimpleNamespace(doc=calc_doc, ctx=MagicMock())
        res = InsertCellHtml().execute_safe(ctx, cell="A1", html="<b>x</b>")
        assert res["status"] == "error"
        assert res["code"] == "DOCUMENT_DISPOSED"


def test_insert_cell_html_rich_restores_active_sheet_and_selection():
    from plugin.calc.rich_html import insert_cell_html_rich

    calc_doc, cell, desktop, _temp_doc, calc_ctrl, _writer_ctrl = _cell_and_docs()
    prior_sheet = MagicMock(name="Sales")
    prior_sel = MagicMock(name="Sales.C3")
    calc_ctrl.getActiveSheet.return_value = prior_sheet
    calc_ctrl.getSelection.return_value = prior_sel

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        insert_cell_html_rich(calc_doc, MagicMock(), "Costs.A1", "<b>x</b>")

    calc_ctrl.setActiveSheet.assert_called_once_with(prior_sheet)
    assert calc_ctrl.select.call_args_list[-1].args == (prior_sel,)

    calc_ctrl.setActiveSheet.reset_mock()
    calc_ctrl.select.reset_mock()
    calc_ctrl.insertTransferable.side_effect = RuntimeError("paste failed")
    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
        pytest.raises(ToolExecutionError),
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        insert_cell_html_rich(calc_doc, MagicMock(), "Costs.A1", "<b>y</b>")

    calc_ctrl.setActiveSheet.assert_called_once_with(prior_sheet)
    assert calc_ctrl.select.call_args_list[-1].args == (prior_sel,)


def test_clean_rtf_transferable_strips_falt_and_drops_embed_source():
    from types import SimpleNamespace

    from plugin.calc.rich_html import _CleanRtfTransferable

    embed = SimpleNamespace(MimeType='application/x-openoffice-embed-source-xml;windows_formatname="Star Embed Source (XML)"')
    rtf = SimpleNamespace(MimeType="text/rtf")
    richtext = SimpleNamespace(MimeType="text/richtext")
    html = SimpleNamespace(MimeType="text/html")
    sample = (
        rb"{\rtf1{\fonttbl{\f4\fswiss\fprq2\fcharset0 Liberation Sans{\*\falt Arial};}"
        rb"{\f3\froman\fprq2\fcharset0 Liberation Serif{\*\falt Times New Roman};}}hello}"
    )

    inner = MagicMock()
    inner.getTransferDataFlavors.return_value = (embed, rtf, richtext, html)
    inner.getTransferData.return_value = SimpleNamespace(value=sample)

    with patch("plugin.calc.rich_html.uno.ByteSequence", side_effect=lambda b: SimpleNamespace(value=b)):
        wrapped = _CleanRtfTransferable(inner)
        assert [f.MimeType for f in wrapped.getTransferDataFlavors()] == ["text/rtf", "text/richtext"]
        assert wrapped.isDataFlavorSupported(rtf) is True
        assert wrapped.isDataFlavorSupported(embed) is False
        cleaned = wrapped.getTransferData(rtf).value
    assert b"Liberation Sans;" in cleaned
    assert b"Liberation Serif;" in cleaned
    assert rb"\falt" not in cleaned


class _FakeEnum:
    def __init__(self, items):
        self._items = list(items)
        self._index = 0

    def hasMoreElements(self) -> bool:
        return self._index < len(self._items)

    def nextElement(self):
        item = self._items[self._index]
        self._index += 1
        return item


class _FakeFrame:
    def __init__(self, elements) -> None:
        self._elements = list(elements)

    def getText(self):
        return _FakeCell(self._elements)


class _FakePortion:
    def __init__(self, kind: str, contents=()) -> None:
        self._kind = kind
        self._contents = list(contents)

    def getPropertyValue(self, name: str):
        return self._kind if name == "TextPortionType" else None

    def createContentEnumeration(self, _service: str) -> _FakeEnum:
        return _FakeEnum(self._contents)


class _FakePara:
    def __init__(self, text: str = "", *, frames=(), portions=()) -> None:
        self._text = text
        self._frames = list(frames)
        self._portions = list(portions)

    def getString(self) -> str:
        return self._text

    def createContentEnumeration(self, _service: str) -> _FakeEnum:
        return _FakeEnum(self._frames)

    def createEnumeration(self) -> _FakeEnum:
        return _FakeEnum(self._portions)


class _FakeCell:
    def __init__(self, elements) -> None:
        self._elements = list(elements)

    def createEnumeration(self) -> _FakeEnum:
        return _FakeEnum(self._elements)


def _seps(*positions: int):
    return tuple(SimpleNamespace(Position=p) for p in positions)


class _FakeTable:
    def __init__(self, rows, separators=None, width: int = 10000) -> None:
        self._rows = rows
        self._separators = separators or [()] * len(rows)
        self._width = width
        self._cells = {}
        names = []
        for r_idx, row in enumerate(rows):
            for c_idx, cell in enumerate(row):
                name = f"{chr(ord('A') + c_idx)}{r_idx + 1}"
                names.append(name)
                self._cells[name] = cell
        self._names = tuple(names)

    def getPropertyValue(self, name: str):
        if name == "Width":
            return self._width
        raise KeyError(name)

    def getRows(self):
        rows = self._rows
        separators = self._separators

        class _Rows:
            def getCount(self_inner):
                return len(rows)

            def getByIndex(self_inner, index):
                row = MagicMock()
                row.getPropertyValue.return_value = separators[index]
                return row

        return _Rows()

    def getCellNames(self):
        return self._names

    def getCellByName(self, name: str):
        return self._cells[name]


def test_paste_footprint_counts_paragraphs_and_leading_table():
    from plugin.calc.rich_html import _paste_footprint

    para1, para2 = _FakePara("one"), _FakePara("two")
    tbl = _FakeTable(
        [
            [_FakeCell([_FakePara("a")])],
            [_FakeCell([_FakePara("b")])],
            [_FakeCell([_FakePara("c")])],
        ],
        separators=[(), _seps(2500, 5000, 7500), _seps(5000)],
    )
    staggered = _FakeTable(
        [[_FakeCell([_FakePara("a")])], [_FakeCell([_FakePara("c")])]],
        separators=[_seps(6667), _seps(3333)],
    )
    run_a = _FakeTable([[_FakeCell([_FakePara("a")])]], separators=[_seps(7000)], width=10000)
    run_b = _FakeTable([[_FakeCell([_FakePara("b")])]], separators=[_seps(3000, 6000)], width=10000)
    other_w = _FakeTable([[_FakeCell([_FakePara("b")])]], separators=[_seps(3000, 6000)], width=8000)

    with (
        patch("plugin.calc.rich_html.is_text_table", side_effect=lambda el: isinstance(el, _FakeTable)),
        patch("plugin.calc.rich_html.supports_service", side_effect=lambda obj, svc: isinstance(obj, _FakeFrame) and svc == "com.sun.star.text.TextFrame"),
    ):
        assert _paste_footprint([]) == (1, 1)
        assert _paste_footprint([para1, para2]) == (1, 2)
        assert _paste_footprint([tbl]) == (4, 4)
        assert _paste_footprint([para1, tbl]) == (4, 4)
        assert _paste_footprint([staggered]) == (3, 3)
        # Back-to-back equal-width tables combine edges; a paragraph or width change ends the run.
        assert _paste_footprint([run_a, run_b]) == (4, 3)
        assert _paste_footprint([run_a, para1, run_b]) == (3, 4)
        assert _paste_footprint([run_a, other_w]) == (3, 3)


def test_paste_footprint_counts_rows_under_nested_table():
    from plugin.calc.rich_html import _paste_footprint

    nested = _FakeTable(
        [
            [_FakeCell([_FakePara("n1")])],
            [_FakeCell([_FakePara("n2")])],
            [_FakeCell([_FakePara("n3")])],
        ]
    )
    leading = _FakeTable([[_FakeCell([nested, _FakePara("")])]])
    with_host = _FakeTable([[_FakeCell([_FakePara("caption"), nested, _FakePara("")])]])
    nested_then_row = _FakeTable(
        [
            [_FakeCell([nested, _FakePara("")])],
            [_FakeCell([_FakePara("bottom")])],
        ]
    )
    para = _FakePara("after")

    with (
        patch("plugin.calc.rich_html.is_text_table", side_effect=lambda el: isinstance(el, _FakeTable)),
        patch("plugin.calc.rich_html.supports_service", side_effect=lambda obj, svc: isinstance(obj, _FakeFrame) and svc == "com.sun.star.text.TextFrame"),
    ):
        # Leading table: one blank row, the three nested rows, then the empty
        # paragraph Writer leaves after the nested table.
        assert _paste_footprint([leading]) == (1, 5)
        # Host text before the nested table flattens it into the outer row.
        assert _paste_footprint([with_host]) == (1, 2)
        # Nested rows, the empty paragraph after them, then the following outer row.
        assert _paste_footprint([nested_then_row]) == (1, 6)
        # A paragraph after the table sits below that empty nested-table row.
        assert _paste_footprint([leading, para]) == (1, 6)
        # A nested table whose first cell holds three list paragraphs occupies
        # those extra rows, so the leading outer table covers six Calc rows.
        bullets = _FakeTable(
            [
                [_FakeCell([_FakePara("a"), _FakePara("b"), _FakePara("c")])],
                [_FakeCell([_FakePara("d")])],
            ]
        )
        listed = _FakeTable([[_FakeCell([bullets, _FakePara("")])]])
        assert _paste_footprint([listed]) == (1, 6)


def test_paste_footprint_and_top_level_elements_count_floating_tables():
    from plugin.calc.rich_html import _paste_footprint, _top_level_elements

    frame_tbl = _FakeTable(
        [
            [_FakeCell([_FakePara("L1")])],
            [_FakeCell([_FakePara("L2")])],
        ],
        separators=[_seps(3333, 6667), _seps(3333, 6667)],
    )
    nested_3 = _FakeTable(
        [
            [_FakeCell([_FakePara("n1")])],
            [_FakeCell([_FakePara("n2")])],
            [_FakeCell([_FakePara("n3")])],
        ]
    )
    top_aligned = _FakePara("z", frames=[_FakeFrame([frame_tbl])])
    empty_with_frame = _FakePara("", frames=[_FakeFrame([frame_tbl])])
    trailing_empty = _FakePara("")
    two_frames = _FakePara("z", frames=[_FakeFrame([frame_tbl]), _FakeFrame([frame_tbl])])
    at_char_nested = _FakeTable(
        [[_FakeCell([_FakePara("host", portions=[_FakePortion("Frame", [_FakeFrame([nested_3])])])])]]
    )
    after_table = _FakeTable([[_FakeCell([_FakePara("", frames=[_FakeFrame([nested_3])])])]])
    plain_table = _FakeTable([[_FakeCell([_FakePara("t1")])]])
    in_col2 = _FakeTable(
        [[_FakeCell([_FakePara("a")]), _FakeCell([_FakePara("", frames=[_FakeFrame([nested_3])])])]],
        separators=[_seps(5000)],
    )
    nested_in_frame = _FakeTable(
        [[_FakeCell([_FakePara("", frames=[_FakeFrame([frame_tbl])])])]]
    )
    outer_with_inline = _FakeTable([[_FakeCell([nested_in_frame, _FakePara("")])]])
    caption_in_frame = _FakePara("z", frames=[_FakeFrame([_FakePara("cap"), frame_tbl])])
    inline_in_frame = _FakePara(
        "z",
        frames=[_FakeFrame([_FakeTable([[_FakeCell([nested_3, _FakePara("")])]])])],
    )
    frame_in_floating_cell = _FakePara(
        "z",
        frames=[
            _FakeFrame(
                [_FakeTable([[_FakeCell([_FakePara("", frames=[_FakeFrame([frame_tbl])])])]])]
            )
        ],
    )

    fake_doc = MagicMock()
    fake_doc.getText.return_value.createEnumeration.return_value = _FakeEnum(
        [_FakePara("x"), _FakePara("before"), empty_with_frame, trailing_empty]
    )

    with (
        patch("plugin.calc.rich_html.is_text_table", side_effect=lambda el: isinstance(el, _FakeTable)),
        patch("plugin.calc.rich_html.supports_service", side_effect=lambda obj, svc: isinstance(obj, _FakeFrame) and svc == "com.sun.star.text.TextFrame"),
    ):
        els = _top_level_elements(fake_doc)
        assert els[-1] is empty_with_frame
        assert _paste_footprint([top_aligned]) == (3, 3)
        assert _paste_footprint([empty_with_frame]) == (3, 4)
        assert _paste_footprint([two_frames]) == (3, 5)
        assert _paste_footprint([at_char_nested]) == (1, 5)
        assert _paste_footprint([plain_table, after_table]) == (1, 6)
        assert _paste_footprint([in_col2]) == (2, 5)
        assert _paste_footprint([outer_with_inline]) == (3, 5)
        assert _paste_footprint([caption_in_frame]) == (3, 4)
        assert _paste_footprint([inline_in_frame]) == (1, 5)
        assert _paste_footprint([frame_in_floating_cell]) == (3, 4)


def test_top_level_floating_table_skips_direct_write_and_checks_locked_footprint():
    from types import SimpleNamespace

    from plugin.calc.cells import InsertCellHtml

    calc_doc, cell, desktop, _temp_doc, calc_ctrl, _writer_ctrl = _cell_and_docs()
    sheet = cell.getSpreadsheet()
    sheet.isProtected.return_value = True
    sheet.getName.return_value = "Sheet1"
    empty_formulas = MagicMock()
    empty_formulas.getRangeAddresses.return_value = ()
    direct_range = MagicMock()
    direct_range.getSpreadsheet.return_value = sheet
    direct_range.AbsoluteName = "$Sheet1.$A$1"
    direct_range.queryContentCells.return_value = empty_formulas
    footprint_range = MagicMock()
    footprint_range.getSpreadsheet.return_value = sheet
    footprint_range.AbsoluteName = "$Sheet1.$A$1:$A$3"
    footprint_range.queryContentCells.return_value = empty_formulas
    sheet.getCellRangeByPosition.side_effect = (
        lambda c1, r1, c2, r2: footprint_range if (c1, r1, c2, r2) == (0, 0, 0, 2) else direct_range
    )
    fake_undo = FakeUndoManager()
    calc_doc.getUndoManager.return_value = fake_undo

    frame_tbl = _FakeTable([[_FakeCell([_FakePara("L1")])], [_FakeCell([_FakePara("L2")])]])
    para_with_frame = _FakePara("z", frames=[_FakeFrame([frame_tbl])])

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
        patch("plugin.calc.rich_html._top_level_elements", return_value=[para_with_frame]),
        patch("plugin.calc.rich_html.is_text_table", side_effect=lambda el: isinstance(el, _FakeTable)),
        patch("plugin.calc.rich_html.supports_service", side_effect=lambda obj, svc: isinstance(obj, _FakeFrame) and svc == "com.sun.star.text.TextFrame"),
        patch("plugin.calc.rich_html.range_has_locked_cell", side_effect=lambda rng: rng is footprint_range),
        patch("plugin.calc.manipulator.range_has_locked_cell", side_effect=lambda rng: rng is footprint_range),
        patch("plugin.calc.cells.refuse_while_user_types"),
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        ctx = SimpleNamespace(doc=calc_doc, ctx=MagicMock())
        res = InsertCellHtml().execute_safe(ctx, cell="C5", html='<table align="left"><tr><td>L1</td></tr><tr><td>L2</td></tr></table><p>z</p>')
        assert res["status"] == "error"
        assert res["code"] == "CELLS_PROTECTED"
        assert sheet.getCellRangeByPosition.call_args.args == (0, 0, 0, 2)
        assert not cell.setPropertyValue.called
        assert not calc_ctrl.insertTransferable.called
        assert fake_undo.entered == []


def test_protected_sheet_refuses_locked_paste_footprint_without_clearing_anchor():
    from types import SimpleNamespace

    from plugin.calc.cells import InsertCellHtml

    calc_doc, cell, desktop, _temp_doc, calc_ctrl, _writer_ctrl = _cell_and_docs()
    sheet = cell.getSpreadsheet()
    sheet.isProtected.return_value = True
    sheet.getName.return_value = "Sheet1"
    footprint_range = MagicMock()
    footprint_range.getSpreadsheet.return_value = sheet
    footprint_range.AbsoluteName = "$Sheet1.$A$1:$A$2"
    empty_formulas = MagicMock()
    empty_formulas.getRangeAddresses.return_value = ()
    footprint_range.queryContentCells.return_value = empty_formulas
    sheet.getCellRangeByPosition.return_value = footprint_range
    fake_undo = FakeUndoManager()
    calc_doc.getUndoManager.return_value = fake_undo

    para1, para2 = _FakePara("one"), _FakePara("two")

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
        patch("plugin.calc.rich_html._top_level_elements", return_value=[para1, para2]),
        patch("plugin.calc.rich_html.range_has_locked_cell", side_effect=lambda rng: rng is footprint_range),
        patch("plugin.calc.manipulator.range_has_locked_cell", side_effect=lambda rng: rng is footprint_range),
        patch("plugin.calc.cells.refuse_while_user_types"),
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        ctx = SimpleNamespace(doc=calc_doc, ctx=MagicMock())
        res = InsertCellHtml().execute_safe(ctx, cell="C5", html="<p>one</p><p>two</p>")
        assert res["status"] == "error"
        assert res["code"] == "CELLS_PROTECTED"
        assert not cell.getText().setString.called
        assert not calc_ctrl.insertTransferable.called
        assert fake_undo.entered == []


def test_insert_html_at_measured_anchor_returns_writer_on_refusal():
    from plugin.calc import rich_html as rh

    calc_doc, _cell, desktop, temp_doc, _calc_ctrl, _writer_ctrl = _cell_and_docs()

    def _refuse(_width: int) -> str:
        raise ToolExecutionError("There are no free rows below the image.")

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
        patch("plugin.calc.rich_html._top_level_elements", return_value=[MagicMock()]),
        patch("plugin.calc.rich_html._paste_footprint", return_value=(3, 4)),
    ):
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        with pytest.raises(ToolExecutionError, match="no free rows"):
            rh.insert_html_at_measured_anchor(calc_doc, MagicMock(), "<table></table>", _refuse)

    assert rh._idle_writers == [temp_doc]
    mock_bridge_cls.return_value.get_cell_by_address.assert_not_called()


def test_insert_cell_html_protected_sheet_refuses_covered_merged_cell():
    from plugin.calc.cells import InsertCellHtml

    calc_doc, cell, desktop, _temp_doc, calc_ctrl, _writer_ctrl = _cell_and_docs()
    sheet = cell.getSpreadsheet()
    sheet.isProtected.return_value = True
    sheet.getName.return_value = "Sheet1"
    # Anchor B4 (col=1, row=3) sits inside merged range A3:B4 (anchor col=0, row=2).
    cell.getCellAddress.return_value.Column = 1
    cell.getCellAddress.return_value.Row = 3
    merged_cursor = MagicMock()
    merged_cursor.getRangeAddress.return_value = SimpleNamespace(StartColumn=0, StartRow=2, EndColumn=1, EndRow=3)
    sheet.createCursorByRange.return_value = merged_cursor
    fake_undo = FakeUndoManager()
    calc_doc.getUndoManager.return_value = fake_undo

    with (
        patch("plugin.calc.rich_html.get_desktop", return_value=desktop),
        patch("plugin.calc.rich_html.CalcBridge") as mock_bridge_cls,
        patch("plugin.calc.rich_html.html_import") as mock_fmt,
        patch("plugin.calc.rich_html._top_level_elements", return_value=[_FakePara("HiddenText")]),
        patch("plugin.calc.rich_html.range_has_locked_cell", return_value=False),
        patch("plugin.calc.manipulator.range_has_locked_cell", return_value=False),
        patch("plugin.calc.cells.refuse_while_user_types"),
    ):
        mock_bridge_cls.return_value.get_cell_by_address.return_value = cell
        mock_fmt.ensure_html_linebreaks.side_effect = lambda html: html
        ctx = SimpleNamespace(doc=calc_doc, ctx=MagicMock())
        res = InsertCellHtml().execute_safe(ctx, cell="B4", html="<p>HiddenText</p>")

    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "covered merged cell" in res["message"]
    assert not cell.getText().setString.called
    assert not calc_ctrl.insertTransferable.called
    assert fake_undo.entered == []
