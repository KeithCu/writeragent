# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for CellInspector unified cell classification (no soffice)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from plugin.calc.calc_utils import FORMULA
from plugin.calc.inspector import CellInspector, grid_to_cells, grid_to_rows, text_needs_write_apostrophe


def test_range_read_types_cells_by_formula_query():
    cell_range = MagicMock()
    cell_range.getRangeAddress.return_value = SimpleNamespace(
        StartColumn=0, EndColumn=2, StartRow=0, EndRow=0
    )
    cell_range.getDataArray.return_value = ((None, "=abc", 5.0),)
    cell_range.getFormulaArray.return_value = (("=1/0", "=abc", "{=B9:B10}"),)
    formula_addrs = (
        SimpleNamespace(StartColumn=0, EndColumn=0, StartRow=0, EndRow=0),
        SimpleNamespace(StartColumn=2, EndColumn=2, StartRow=0, EndRow=0),
    )
    cell_range.queryContentCells.return_value.getRangeAddresses.return_value = formula_addrs

    bridge = MagicMock()
    bridge.resolve_range_or_address.return_value = cell_range

    row = CellInspector(bridge).read_range("A1:C1")[0]
    assert row[0] == {"address": "A1", "value": None, "formula": "=1/0", "type": "formula"}
    assert row[1] == {"address": "B1", "value": "=abc", "formula": None, "type": "text"}
    assert row[2] == {"address": "C1", "value": 5.0, "formula": "{=B9:B10}", "type": "formula"}
    cell_range.queryContentCells.assert_called_once_with(16)


def test_single_cell_error_formula_reads_none():
    cell = MagicMock()
    cell.getRangeAddress.return_value = SimpleNamespace(Sheet=0, StartColumn=0, EndColumn=0, StartRow=0, EndRow=0)
    cell.getCellByPosition.return_value = cell
    cell.getType.return_value = FORMULA
    cell.getDataArray.return_value = ((None,),)
    cell.getFormulaArray.return_value = (("=1/0",),)

    bridge = MagicMock()
    bridge.resolve_range_or_address.return_value = cell

    res = CellInspector(bridge).read_cell("A1")
    assert res == {"address": "A1", "value": None, "formula": "=1/0", "type": "formula"}


def test_wire_escaping_prefixes_only_reparsed_text_cells():
    grid = [
        [
            {"address": "A1", "value": "= EBIT*(1-tax rate)", "formula": None, "type": "text"},
            {"address": "B1", "value": "2025-01-31", "formula": None, "type": "text"},
            {"address": "C1", "value": "08:30", "formula": None, "type": "text"},
            {"address": "D1", "value": "PT30H", "formula": None, "type": "text"},
            {"address": "E1", "value": "'90s", "formula": None, "type": "text"},
        ],
        [
            {"address": "A2", "value": "004300123456789012345", "formula": None, "type": "text"},
            {"address": "B2", "value": "2025-01-31", "formula": None, "type": "date", "format_category": "date"},
            {"address": "C2", "value": "PT30H", "formula": None, "type": "duration", "format_category": "duration"},
            {"address": "D2", "value": "=A1", "formula": '="=A1"', "type": "formula"},
            {"address": "E2", "value": "plain", "formula": None, "type": "text"},
        ],
    ]

    assert text_needs_write_apostrophe("=A1") is True
    assert text_needs_write_apostrophe("'90s") is True
    assert text_needs_write_apostrophe("2025-01-31") is True
    assert text_needs_write_apostrophe("PT30H") is True
    assert text_needs_write_apostrophe("004300123456789012345") is False

    rows_payload = grid_to_rows(grid, range_name="A1:E2")
    assert rows_payload["rows"] == [
        ["'= EBIT*(1-tax rate)", "'2025-01-31", "'08:30", "'PT30H", "''90s"],
        ["004300123456789012345", "2025-01-31", "PT30H", "=A1", "plain"],
    ]

    cells_payload = grid_to_cells(grid)
    assert [c["value"] for c in cells_payload[0]] == [
        "'= EBIT*(1-tax rate)",
        "'2025-01-31",
        "'08:30",
        "'PT30H",
        "''90s",
    ]
    assert [c["value"] for c in cells_payload[1]] == [
        "004300123456789012345",
        "2025-01-31",
        "PT30H",
        "=A1",
        "plain",
    ]
    # Does not mutate the original inspector grid.
    assert grid[0][0]["value"] == "= EBIT*(1-tax rate)"
