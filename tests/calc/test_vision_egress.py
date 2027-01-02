# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Calc vision egress (Docling HTML)."""

from __future__ import annotations

from types import SimpleNamespace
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


_ROWS, _COLS, _ROW_HEIGHT = 100, 10, 500


def _doc_and_shape(col, row, *, height=300, filled=()):
    """A sheet with equal rows and a shape at the top of cell (col, row); *filled* lists (col, row) cells.

    The shape's BoundRect height counts both end points, as LibreOffice does.
    """
    doc = MagicMock()
    sheet = doc.getSheets.return_value.getByIndex.return_value
    sheet.getName.return_value = "Sheet1"
    sheet.getRows.return_value.getCount.return_value = _ROWS
    sheet.getColumns.return_value.getCount.return_value = _COLS

    def cell(c, r):
        assert 0 <= c < _COLS and 0 <= r < _ROWS
        return SimpleNamespace(Position=SimpleNamespace(Y=r * _ROW_HEIGHT))

    def block(c1, r1, c2, r2):
        cell(c1, r1)
        cell(c2, r2)
        found = [SimpleNamespace(EndRow=r) for c, r in filled if c1 <= c <= c2 and r1 <= r <= r2]
        return MagicMock(RangeAddress=SimpleNamespace(EndRow=r2), **{"queryContentCells.return_value.getRangeAddresses.return_value": tuple(found)})

    sheet.getCellByPosition.side_effect = cell
    sheet.getCellRangeByPosition.side_effect = block
    sheet.createCursorByRange.side_effect = lambda area: area
    shape = MagicMock()
    shape.getPropertyValue.return_value.getCellAddress.return_value = MagicMock(Sheet=0, Column=col, Row=row)
    shape.BoundRect = SimpleNamespace(Y=row * _ROW_HEIGHT, Height=height + 1)
    return doc, shape


def test_calc_output_anchor_short_image_uses_next_row():
    doc, shape = _doc_and_shape(2, 4)

    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=shape):
        sheet_name, col, row = calc_output_anchor_from_graphic(doc)
    assert (sheet_name, col, row) == ("Sheet1", 2, 5)


@pytest.mark.parametrize(
    ("height", "columns", "filled", "expected"),
    [
        (1200, 1, (), 7),  # bottom falls inside row 6
        (1000, 1, (), 6),  # bottom is exactly the top of row 6
        (1200, 1, [(2, 5), (2, 20), (2, 9)], 22),
        (1200, 1, [(2, 5), (3, 20)], 7),  # behind the shape, or beside the output
        (1200, 3, [(2, 20), (4, 9)], 22),
        (1200, 3, [(4, 9)], 11),
        (10**6, 1, (), _ROWS - 1),
    ],
)
def test_calc_output_anchor_clears_shape_and_filled_cells(height, columns, filled, expected):
    doc, shape = _doc_and_shape(2, 4, height=height, filled=filled)
    assert calc_output_anchor_from_graphic(doc, graphic=shape, columns=columns) == ("Sheet1", 2, expected)


def test_calc_output_anchor_refuses_when_no_free_rows():
    # 50 columns run past the sheet's right edge; the filled cell sits in its last column.
    doc, shape = _doc_and_shape(2, 4, height=1200, filled=[(9, 98)])
    with pytest.raises(ToolExecutionError):
        calc_output_anchor_from_graphic(doc, graphic=shape, columns=50)


def test_calc_output_anchor_uses_named_graphic_not_selection():
    doc, shape = _doc_and_shape(0, 1)
    with patch("plugin.doc.visual_helpers.get_graphic_object_by_name", return_value=shape) as by_name, patch(
        "plugin.doc.visual_helpers.selected_graphic_object"
    ) as selected:
        sheet_name, col, row = calc_output_anchor_from_graphic(doc, image_name="Photo1")
    assert (sheet_name, col, row) == ("Sheet1", 0, 2)
    by_name.assert_called_once()
    selected.assert_not_called()


def _capture_measured_insert(html_width: int = 1):
    """Fake insert_html_at_measured_anchor that calls its resolver with *html_width* and records (address, html)."""
    calls: list[tuple[str, str]] = []

    def _fake(_doc, _ctx, html, resolve_anchor):
        calls.append((resolve_anchor(html_width), html))
        return ""

    return calls, _fake


def test_insert_html_activates_anchor_sheet():
    doc = MagicMock()
    ctx = MagicMock()
    bridge = MagicMock()
    mock_sheet = MagicMock()
    bridge.get_sheet.return_value = mock_sheet
    shape = MagicMock()
    calls, fake_insert = _capture_measured_insert(1)

    with patch("plugin.calc.vision_egress.CalcBridge", return_value=bridge), patch(
        "plugin.calc.vision_egress.find_image", return_value=shape
    ), patch(
        "plugin.calc.vision_egress.insert_html_at_measured_anchor", side_effect=fake_insert
    ), patch(
        "plugin.calc.vision_egress.calc_output_anchor_from_graphic", return_value=("Sheet1", 1, 3)
    ) as mock_anchor:
        insert_vision_html_into_calc(doc, ctx, "<p>hello</p>")
    mock_anchor.assert_called_once_with(doc, graphic=shape, columns=1)
    bridge.get_sheet.assert_called_once_with("Sheet1")
    doc.getCurrentController.return_value.setActiveSheet.assert_called_once_with(mock_sheet)
    assert calls == [("B4", "<p>hello</p>")]


def test_insert_html_passes_columns_to_placement():
    doc, shape = _doc_and_shape(1, 3, filled=[(3, 10)])
    ctx = MagicMock()
    calls, fake_insert = _capture_measured_insert(1)
    with patch("plugin.calc.vision_egress.CalcBridge"), patch(
        "plugin.calc.vision_egress.insert_html_at_measured_anchor", side_effect=fake_insert
    ):
        insert_vision_html_into_calc(doc, ctx, "<p>hello</p>", graphic=shape, columns=3)
    assert calls == [("B13", "<p>hello</p>")]


@pytest.mark.parametrize(
    ("columns", "html_width", "expected"),
    [
        (1, 3, "B13"),
        (1, 1, "B5"),
        (3, 2, "B13"),
    ],
)
def test_insert_html_uses_wider_of_columns_and_html_width(columns, html_width, expected):
    doc, shape = _doc_and_shape(1, 3, filled=[(3, 10)])
    calls, fake_insert = _capture_measured_insert(html_width)
    with patch("plugin.calc.vision_egress.CalcBridge"), patch(
        "plugin.calc.vision_egress.insert_html_at_measured_anchor", side_effect=fake_insert
    ):
        insert_vision_html_into_calc(doc, MagicMock(), "<p>hello</p>", graphic=shape, columns=columns)
    assert calls == [(expected, "<p>hello</p>")]


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<p>=SUM of all items</p>", "<p>&nbsp;=SUM of all items</p>"),
        ('<td style="border: 1px solid">\n =1</td><th>=2</th>', '<td style="border: 1px solid">\n &nbsp;=1</td><th>&nbsp;=2</th>'),
        ("<h1>=1</h1><h6>=2</h6><li>=3</li>", "<h1>&nbsp;=1</h1><h6>&nbsp;=2</h6><li>&nbsp;=3</li>"),
        ("<pre><code>=1</code></pre><code>=2</code>", "<pre><code>&nbsp;=1</code></pre><code>&nbsp;=2</code>"),
        ('<p><b>=1</b></p><p><span class="x"><strong> =2</strong></span></p>', '<p><b>&nbsp;=1</b></p><p><span class="x"><strong> &nbsp;=2</strong></span></p>'),
        ("<div>=1</div>", "<div>&nbsp;=1</div>"),
        ("<table><caption>=1</caption></table>", "<table><caption>&nbsp;=1</caption></table>"),
        ("<figure><figcaption>=1</figcaption></figure>", "<figure><figcaption>&nbsp;=1</figcaption></figure>"),
        ("<pre><code>" + " " * 40 + "return x</code></pre>", "<pre><code>" + " " * 40 + "return x</code></pre>"),
        ('<p class="x">a = 1</p><p><b>b</b>=2</p><p>=3</p>', '<p class="x">a = 1</p><p><b>b</b>=2</p><p>&nbsp;=3</p>'),
    ],
)
def test_insert_html_guards_leading_equals(html, expected):
    calls, fake_insert = _capture_measured_insert(1)
    with patch("plugin.calc.vision_egress.CalcBridge"), patch(
        "plugin.calc.vision_egress.find_image", return_value=MagicMock()
    ), patch(
        "plugin.calc.vision_egress.insert_html_at_measured_anchor", side_effect=fake_insert
    ), patch(
        "plugin.calc.vision_egress.calc_output_anchor_from_graphic", return_value=("Sheet1", 1, 3)
    ):
        insert_vision_html_into_calc(MagicMock(), MagicMock(), html)
    assert calls[0][1] == expected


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
    doc, kept_shape = _doc_and_shape(1, 3)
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
