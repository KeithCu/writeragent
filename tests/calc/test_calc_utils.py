# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.calc.calc_utils — merged cell geometry and sheet resolution."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from plugin.calc.calc_utils import (
    NumberFormatCategories,
    PreserveCalcView,
    cell_value_and_type,
    classify_array_cell,
    elapsed_format_key,
    get_cell_geometry,
    query_interface,
    refuse_while_user_types,
    resolve_document_locale,
    resolve_sheet_and_cell,
    selection_top_left_cell,
    standard_temporal_format_keys,
)
from plugin.framework.errors import CalcError, DocumentDisposedError
from plugin.tests.testing_utils import CalcDocStub, DisposedException, mark_calc


class TestGetCellGeometry:
    """get_cell_geometry should collapse merged areas before reading Position/Size."""

    def test_unmerged_cell_returns_own_geometry(self):
        cell = SimpleNamespace(IsMerged=False, Position=(0, 0), Size=(100, 50))
        sheet = MagicMock()
        pos, size = get_cell_geometry(sheet, cell)
        assert pos == (0, 0)
        assert size == (100, 50)
        sheet.createCursorByRange.assert_not_called()

    def test_merged_cell_returns_collapsed_geometry(self):
        cell = SimpleNamespace(IsMerged=True, Position=(0, 0), Size=(100, 50))
        cursor = MagicMock()
        cursor.Position = (0, 0)
        cursor.Size = (300, 100)
        sheet = MagicMock()
        sheet.createCursorByRange.return_value = cursor

        pos, size = get_cell_geometry(sheet, cell)

        sheet.createCursorByRange.assert_called_once_with(cell)
        cursor.collapseToMergedArea.assert_called_once()
        assert pos == (0, 0)
        assert size == (300, 100)

    def test_merged_cell_propagates_exception(self):
        cell = SimpleNamespace(IsMerged=True, Position=(5, 10), Size=(80, 40))
        sheet = MagicMock()
        sheet.createCursorByRange.side_effect = RuntimeError("UNO error")

        with pytest.raises(RuntimeError):
            get_cell_geometry(sheet, cell)

    def test_cell_without_ismerged_attribute(self):
        cell = SimpleNamespace(Position=(1, 2), Size=(10, 20))
        sheet = MagicMock()
        pos, size = get_cell_geometry(sheet, cell)
        assert pos == (1, 2)
        assert size == (10, 20)


class TestSheetAndCellResolution:
    """Tests for query_interface and resolve_sheet_and_cell."""

    def test_query_interface_none_object(self):
        assert query_interface(None, "com.sun.star.sheet.XSheetCondition") is None

    def test_query_interface_object_without_method(self):
        obj = object()
        assert query_interface(obj, "com.sun.star.sheet.XSheetCondition") is None

    def test_resolve_sheet_and_cell_with_sheet_prefix(self):
        doc = CalcDocStub()
        sheet = doc.getSheets().getByName("Sheet1")
        # No active controller path for prefixed addresses — still resolves via getSheets.
        doc.CurrentController = None
        doc._controller = None

        resolved = resolve_sheet_and_cell(doc, "Sheet1.B2")
        assert resolved is not None
        got_sheet, col, row = resolved
        assert got_sheet is sheet
        assert col == 1
        assert row == 1

    def test_resolve_sheet_and_cell_valid(self):
        mock_sheet = MagicMock()
        doc = mark_calc(MagicMock())
        controller = MagicMock()
        controller.getActiveSheet.return_value = mock_sheet
        doc.getCurrentController.return_value = controller

        resolved = resolve_sheet_and_cell(doc, "B5")
        assert resolved == (mock_sheet, 1, 4)

    def test_resolve_sheet_and_cell_with_prefix(self):
        mock_sheet = MagicMock()
        mock_sheets = MagicMock()
        mock_sheets.hasByName.return_value = True
        mock_sheets.getByName.return_value = mock_sheet
        mock_sheets.getElementNames.return_value = ("Data",)

        doc = MagicMock()
        doc.getSheets.return_value = mock_sheets

        resolved = resolve_sheet_and_cell(doc, "Data.C10")
        assert resolved == (mock_sheet, 2, 9)

    def test_resolve_sheet_and_cell_apostrophe_sheet_prefix(self):
        from tests.doc_stubs import CalcSheetStub

        doc = CalcDocStub(sheets=[CalcSheetStub("Sheet1"), CalcSheetStub("Bob's list")])
        resolved = resolve_sheet_and_cell(doc, "Bob's list.B2")
        assert resolved is not None
        got_sheet, col, row = resolved
        assert got_sheet.getName() == "Bob's list"
        assert col == 1
        assert row == 1

    def test_resolve_sheet_and_cell_invalid_address(self):
        doc = MagicMock()
        assert resolve_sheet_and_cell(doc, "") is None
        assert resolve_sheet_and_cell(doc, "InvalidAddress") is None
        assert resolve_sheet_and_cell(None, "A1") is None

    def test_resolve_sheet_and_cell_document_without_sheets_returns_none(self):
        class _NoSheets:
            pass

        assert resolve_sheet_and_cell(_NoSheets(), "Sheet1.B2") is None

    def test_resolve_sheet_and_cell_disposal_propagates(self):
        doc = mark_calc(MagicMock())
        doc.getCurrentController.side_effect = DisposedException("disposed")
        doc.getSheets.side_effect = DisposedException("disposed")

        with pytest.raises(DocumentDisposedError):
            resolve_sheet_and_cell(doc, "A1")


class TestCellValueAndType:
    def test_empty_returns_none(self):
        cell = MagicMock()
        cell.getType.return_value = 0  # EMPTY
        val, type_name = cell_value_and_type(cell)
        assert val is None
        assert type_name == "empty"

    def test_empty_not_as_none_returns_get_string(self):
        cell = MagicMock()
        cell.getType.return_value = 0  # EMPTY
        cell.getString.return_value = ""
        val, type_name = cell_value_and_type(cell, empty_as_none=False)
        assert val == ""
        assert type_name == "empty"
        cell.getString.assert_called_once()

    def test_value_returns_get_value(self):
        cell = MagicMock()
        cell.getType.return_value = 1  # VALUE
        cell.getValue.return_value = 42.5
        val, type_name = cell_value_and_type(cell)
        assert val == 42.5
        assert type_name == "value"

    def test_text_returns_get_string(self):
        cell = MagicMock()
        cell.getType.return_value = 2  # TEXT
        cell.getString.return_value = "hello"
        val, type_name = cell_value_and_type(cell)
        assert val == "hello"
        assert type_name == "text"

    def test_formula_with_zero_error_uses_formula_cell_result(self):
        cell = MagicMock()
        cell.getType.return_value = 3  # FORMULA
        cell.getError.return_value = 0
        cell.getValue.return_value = 100.0
        val, type_name = cell_value_and_type(cell)
        assert val == 100.0
        assert type_name == "formula"

    def test_formula_with_nonzero_error_returns_get_string(self):
        cell = MagicMock()
        cell.getType.return_value = 3  # FORMULA
        cell.getError.return_value = 502
        cell.getString.return_value = "#VALUE!"
        val, type_name = cell_value_and_type(cell)
        assert val == "#VALUE!"
        assert type_name == "formula"

    def test_formula_error_as_string_false_does_not_touch_get_error(self):
        cell = MagicMock()
        cell.getType.return_value = 3  # FORMULA
        cell.getValue.return_value = 12.0
        val, type_name = cell_value_and_type(cell, formula_error_as_string=False)
        assert val == 12.0
        assert type_name == "formula"
        cell.getError.assert_not_called()

    def test_value_with_enum_type(self):
        from plugin.calc.calc_utils import VALUE
        cell = MagicMock()
        cell.getType.return_value = VALUE
        cell.getValue.return_value = 99.0
        val, type_name = cell_value_and_type(cell)
        assert val == 99.0
        assert type_name == "value"


def test_classify_array_cell():
    assert classify_array_cell(None, "=1/0", True) == (None, "formula", "=1/0")
    assert classify_array_cell("=abc", "=abc", False) == ("=abc", "text", None)
    assert classify_array_cell(5.0, "{=A1:A2}", True) == (5.0, "formula", "{=A1:A2}")
    assert classify_array_cell("", "", False) == (None, "empty", None)
    assert classify_array_cell(0.0, "0", False) == (0.0, "value", None)


def test_resolve_document_locale(monkeypatch):
    monkeypatch.setattr(
        "plugin.calc.calc_utils.uno.createUnoStruct",
        lambda _name, **kw: SimpleNamespace(**kw),
    )
    de_locale = SimpleNamespace(Language="de", Country="DE", Variant="")
    doc = MagicMock()
    doc.getPropertyValue.return_value = de_locale
    assert resolve_document_locale(doc) is de_locale

    doc.getPropertyValue.return_value = SimpleNamespace(Language="", Country="", Variant="")
    fallback = resolve_document_locale(doc)
    assert fallback.Language == "en"
    assert fallback.Country == "US"

    doc.getPropertyValue.side_effect = KeyError("CharLocale")
    fallback_err = resolve_document_locale(doc)
    assert fallback_err.Language == "en"
    assert fallback_err.Country == "US"

    doc.getPropertyValue.side_effect = DisposedException("disposed")
    with pytest.raises(DisposedException):
        resolve_document_locale(doc)


def test_elapsed_format_key_falls_back_to_query_key():
    locale = SimpleNamespace(Language="en", Country="US", Variant="")
    formats = MagicMock()
    formats.getFormatIndex.return_value = 64
    assert elapsed_format_key(formats, locale) == 64

    formats.getFormatIndex.side_effect = RuntimeError("no index")
    formats.queryKey.return_value = -1
    formats.addNew.return_value = 123
    assert elapsed_format_key(formats, locale) == 123
    formats.queryKey.assert_called_once_with("[HH]:MM:SS", locale, False)
    formats.addNew.assert_called_once_with("[HH]:MM:SS", locale)


def test_standard_temporal_format_keys():
    locale = SimpleNamespace(Language="en", Country="US", Variant="")
    formats = MagicMock()
    formats.getStandardFormat.side_effect = lambda fmt_type, _loc: {2: 37, 4: 63, 6: 70}[fmt_type]
    formats.getFormatIndex.return_value = 64
    assert standard_temporal_format_keys(formats, locale) == {
        "date": 37,
        "time": 63,
        "datetime": 70,
        "duration": 64,
    }


def test_number_format_categories_reads_each_key_once():
    props = MagicMock()
    props.getPropertyValue.side_effect = lambda name: 3 if name == "Type" else "YYYY-MM-DD"
    formats = MagicMock()
    formats.getByKey.return_value = props

    categories = NumberFormatCategories(formats)
    assert categories.lookup(40) == ("date", "YYYY-MM-DD")
    assert categories.lookup(40) == ("date", "YYYY-MM-DD")
    assert categories.category(40) == "date"
    formats.getByKey.assert_called_once_with(40)


def test_number_format_categories_does_not_remember_a_failed_read():
    props = MagicMock()
    props.getPropertyValue.side_effect = lambda name: 3 if name == "Type" else "YYYY-MM-DD"
    formats = MagicMock()
    formats.getByKey.side_effect = [RuntimeError("transient"), props]

    categories = NumberFormatCategories(formats)
    with pytest.raises(RuntimeError, match="transient"):
        categories.lookup(40)

    assert categories.category(40) == "date"
    assert formats.getByKey.call_count == 2


def test_selection_top_left_cell():
    target = MagicMock()
    sheet = MagicMock()
    sheet.getCellByPosition.return_value = target
    controller = MagicMock()
    controller.getSelection.return_value = SimpleNamespace(
        getRangeAddress=lambda: SimpleNamespace(StartColumn=2, StartRow=4)
    )

    assert selection_top_left_cell(controller, sheet) is target
    sheet.getCellByPosition.assert_called_once_with(2, 4)

    shape_controller = MagicMock()
    shape_controller.getSelection.return_value = SimpleNamespace()
    assert selection_top_left_cell(shape_controller, sheet) is None


def test_preserve_calc_view_tolerates_controller_without_sheet_or_selection():
    class _PreviewController:
        """Controller without getActiveSheet/getSelection/select, like ScPreviewObj."""

    doc = SimpleNamespace(getCurrentController=lambda: _PreviewController())
    ran = False
    with PreserveCalcView(doc):
        ran = True
    assert ran is True


def _insert_mode_ctx(
    *,
    insert_mode: bool = False,
    select_all: bool = True,
    toggle_relative: bool = True,
    dispatch: object | None = True,
) -> tuple[MagicMock, MagicMock, MagicMock]:
    """Mock UNO context, document, and per-command dispatch for refuse_while_user_types."""
    enabled = {
        ".uno:InsertMode": insert_mode,
        ".uno:SelectAll": select_all,
        ".uno:ToggleRelative": toggle_relative,
    }
    transformer = MagicMock()
    transformer.parseStrict.side_effect = lambda url: (True, url)
    uno_ctx = MagicMock()
    uno_ctx.getServiceManager.return_value.createInstanceWithContext.return_value = transformer

    frame = MagicMock()
    listener_dispatch = MagicMock()
    if dispatch is None:
        frame.queryDispatch.return_value = None
    else:
        def _add(listener: Any, url: Any) -> None:
            listener.statusChanged(SimpleNamespace(IsEnabled=enabled[url.Complete]))

        listener_dispatch.addStatusListener.side_effect = _add
        frame.queryDispatch.return_value = listener_dispatch

    controller = MagicMock()
    controller.getFrame.return_value = frame
    doc = MagicMock()
    doc.getCurrentController.return_value = controller
    return uno_ctx, doc, listener_dispatch


def test_refuse_while_user_types_raises_when_insert_mode_is_enabled():
    uno_ctx, doc, dispatch = _insert_mode_ctx(insert_mode=True)
    with pytest.raises(CalcError) as raised:
        refuse_while_user_types(uno_ctx, doc)
    assert raised.value.code == "USER_IS_TYPING"
    assert "or ask the user to press Enter" in str(raised.value)
    dispatch.removeStatusListener.assert_called()


def test_refuse_while_user_types_allows_when_insert_mode_is_disabled():
    uno_ctx, doc, dispatch = _insert_mode_ctx(insert_mode=False)
    refuse_while_user_types(uno_ctx, doc)
    dispatch.removeStatusListener.assert_called()


def test_refuse_while_user_types_allows_when_nobody_can_be_asked():
    uno_ctx, doc, _dispatch = _insert_mode_ctx(insert_mode=True)
    doc.getCurrentController.return_value = None
    refuse_while_user_types(uno_ctx, doc)

    uno_ctx, doc, _dispatch = _insert_mode_ctx(insert_mode=True, dispatch=None)
    refuse_while_user_types(uno_ctx, doc)


def test_refuse_while_user_types_raises_when_pointing_in_formula_mode():
    uno_ctx, doc, dispatch = _insert_mode_ctx(
        insert_mode=False, select_all=False, toggle_relative=True
    )
    with pytest.raises(CalcError) as raised:
        refuse_while_user_types(uno_ctx, doc)
    assert raised.value.code == "USER_IS_TYPING"
    dispatch.removeStatusListener.assert_called()


def test_refuse_while_user_types_allows_when_select_all_and_toggle_relative_are_off():
    uno_ctx, doc, dispatch = _insert_mode_ctx(
        insert_mode=False, select_all=False, toggle_relative=False
    )
    refuse_while_user_types(uno_ctx, doc)
    dispatch.removeStatusListener.assert_called()
