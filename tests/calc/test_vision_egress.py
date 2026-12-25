# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Calc vision egress (Docling HTML)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from plugin.calc.vision_egress import (
    calc_output_anchor_from_graphic,
    insert_vision_html_into_calc,
)
from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
from plugin.tests.testing_utils import DisposedException


def test_calc_output_anchor_from_graphic_no_selection():
    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=None):
        with pytest.raises(ToolExecutionError) as exc:
            calc_output_anchor_from_graphic(MagicMock())
        assert exc.value.code == "NO_IMAGE_SELECTED"


def test_calc_output_anchor_from_graphic_returns_row_below():
    doc = MagicMock()
    doc.getSheets.return_value.getByIndex.return_value.getName.return_value = "Sheet1"
    shape = MagicMock()
    anchor = MagicMock()
    anchor.getCellAddress.return_value = MagicMock(Sheet=0, Column=2, Row=4)
    shape.getPropertyValue.return_value = anchor

    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=shape):
        sheet_name, col, row = calc_output_anchor_from_graphic(doc)
    assert (sheet_name, col, row) == ("Sheet1", 2, 5)


def test_calc_output_anchor_uses_named_graphic_not_selection():
    doc = MagicMock()
    doc.getSheets.return_value.getByIndex.return_value.getName.return_value = "Sheet1"
    shape = MagicMock()
    anchor = MagicMock()
    anchor.getCellAddress.return_value = MagicMock(Sheet=0, Column=0, Row=1)
    shape.getPropertyValue.return_value = anchor
    with patch("plugin.doc.visual_helpers.get_graphic_object_by_name", return_value=shape) as by_name, patch(
        "plugin.doc.visual_helpers.selected_graphic_object"
    ) as selected:
        sheet_name, col, row = calc_output_anchor_from_graphic(doc, image_name="Photo1")
    assert (sheet_name, col, row) == ("Sheet1", 0, 2)
    by_name.assert_called_once()
    selected.assert_not_called()


def test_insert_html_activates_anchor_sheet():
    doc = MagicMock()
    ctx = MagicMock()
    bridge = MagicMock()
    mock_sheet = MagicMock()
    bridge.get_sheet.return_value = mock_sheet

    with patch("plugin.calc.vision_egress.CalcBridge", return_value=bridge), patch(
        "plugin.calc.vision_egress.check_editable"
    ), patch(
        "plugin.calc.vision_egress.insert_cell_html_rich"
    ) as mock_rich, patch(
        "plugin.calc.vision_egress.calc_output_anchor_from_graphic", return_value=("Sheet1", 1, 3)
    ):
        insert_vision_html_into_calc(doc, ctx, "<p>hello</p>")
    bridge.get_sheet.assert_called_once_with("Sheet1")
    doc.getCurrentController.return_value.setActiveSheet.assert_called_once_with(mock_sheet)
    mock_rich.assert_called_once_with(doc, ctx, "B4", "<p>hello</p>")


def test_calc_output_anchor_missing_name_raises_image_not_found():
    with patch("plugin.doc.visual_helpers.get_graphic_object_by_name", return_value=None):
        with pytest.raises(ToolExecutionError) as exc:
            calc_output_anchor_from_graphic(MagicMock(), image_name="Missing")
    assert exc.value.code == "IMAGE_NOT_FOUND"


def test_calc_anchor_disposed_property_raises_document_disposed():
    shape = MagicMock()
    shape.getPropertyValue.side_effect = DisposedException("gone")
    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=shape):
        with pytest.raises(DocumentDisposedError):
            calc_output_anchor_from_graphic(MagicMock())


def test_calc_anchor_disposed_cell_address_is_not_no_output_anchor():
    shape = MagicMock()
    anchor = MagicMock()
    anchor.getCellAddress.side_effect = DisposedException("gone")
    shape.getPropertyValue.return_value = anchor
    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=shape):
        with pytest.raises(DocumentDisposedError):
            calc_output_anchor_from_graphic(MagicMock())


class _AnchorRuntimeException(Exception):
    pass


@pytest.mark.parametrize(
    ("target", "exc_factory"),
    [
        ("address", lambda: ValueError("not a cell")),
        ("property", lambda: _AnchorRuntimeException("fail")),
        ("address", lambda: _AnchorRuntimeException("fail")),
    ],
)
def test_calc_anchor_non_disposed_error_stays_no_output_anchor(target, exc_factory):
    shape = MagicMock()
    if target == "property":
        shape.getPropertyValue.side_effect = exc_factory()
    else:
        anchor = MagicMock()
        anchor.getCellAddress.side_effect = exc_factory()
        shape.getPropertyValue.return_value = anchor
    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=shape):
        with pytest.raises(ToolExecutionError) as exc:
            calc_output_anchor_from_graphic(MagicMock())
    assert exc.value.code == "NO_OUTPUT_ANCHOR"


def test_calc_output_anchor_uses_kept_graphic_not_selection():
    doc = MagicMock()
    doc.getSheets.return_value.getByIndex.return_value.getName.return_value = "Sheet1"
    kept_shape = MagicMock()
    anchor = MagicMock()
    anchor.getCellAddress.return_value = MagicMock(Sheet=0, Column=1, Row=3)
    kept_shape.getPropertyValue.return_value = anchor
    other_shape = MagicMock()

    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=other_shape) as mock_selected:
        sheet_name, col, row = calc_output_anchor_from_graphic(doc, graphic=kept_shape)

    assert (sheet_name, col, row) == ("Sheet1", 1, 4)
    mock_selected.assert_not_called()


def test_calc_output_anchor_deleted_kept_shape_raises_no_output_anchor():
    shape = MagicMock()
    shape.getPropertyValue.return_value = None
    with pytest.raises(ToolExecutionError) as exc_info:
        calc_output_anchor_from_graphic(MagicMock(), graphic=shape)
    assert exc_info.value.code == "NO_OUTPUT_ANCHOR"
