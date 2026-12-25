# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for shared Calc tabular egress."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from plugin.calc.tabular_egress import format_tabular_helper_for_calc, insert_tabular_result_into_calc
from plugin.framework.errors import CalcError
from plugin.tests.testing_utils import FakeUndoManager


@pytest.fixture(autouse=True)
def _editable_destination():
    """Mock documents read as read-only; test_manipulator_uno.py covers the refusals on a real sheet."""
    with patch("plugin.calc.tabular_egress.check_editable"):
        yield


def test_truncated_table_shows_total_on_the_sheet():
    grid = format_tabular_helper_for_calc(
        {
            "status": "ok",
            "helper": "clean_and_prepare",
            "tables": [
                {
                    "name": "cleaned_data",
                    "columns": ["x"],
                    "rows": [[1]],
                    "truncated": True,
                    "total_rows": 250,
                }
            ],
        },
        domain_label="Analysis",
        default_helper="analysis",
        failed_message="failed",
    )
    flat = [str(cell) for row in grid for cell in row]
    assert any("250 total" in cell for cell in flat)


def test_error_result_is_error_grid():
    grid = format_tabular_helper_for_calc(
        {"status": "error", "code": "X", "message": "boom"},
        domain_label="Analysis",
        default_helper="analysis",
        failed_message="failed",
    )
    assert grid == [["Analysis error (X)"], ["boom"]]


def test_missing_context_uses_helper_as_title():
    grid = format_tabular_helper_for_calc(
        {"status": "ok", "helper": "describe_data"},
        domain_label="Analysis",
        default_helper="analysis",
        failed_message="failed",
    )
    assert grid[0] == ["describe_data"]


def test_metrics_flags_and_tables_keep_blank_row_separation():
    grid = format_tabular_helper_for_calc(
        {
            "status": "ok",
            "helper": "describe_data",
            "metrics": {"mean": 10},
            "flags": ["high_variance"],
            "tables": [
                {
                    "name": "table",
                    "columns": ["col"],
                    "rows": [[1]],
                }
            ],
        },
        domain_label="Analysis",
        default_helper="analysis",
        failed_message="failed",
    )
    expected = [
        ["describe_data"],
        [],
        ["Metrics"],
        ["Key", "Value"],
        ["mean", 10],
        [],
        ["Flags"],
        ["high_variance"],
        [],
        ["table"],
        ["col"],
        [1],
    ]
    assert grid == expected


def test_multiple_tables_and_truncation_note_without_total():
    grid = format_tabular_helper_for_calc(
        {
            "status": "ok",
            "helper": "inspect_tables",
            "tables": [
                {
                    "name": "t1",
                    "columns": ["a"],
                    "rows": [[1]],
                    "truncated": True,
                    "total_rows": 5,
                },
                {
                    "name": "t2",
                    "columns": ["b"],
                    "rows": [[2]],
                    "truncated": True,
                },
            ],
        },
        domain_label="Analysis",
        default_helper="analysis",
        failed_message="failed",
    )
    assert ["t1"] in grid
    assert ["(showing first rows; 5 total)"] in grid
    assert [] in grid
    assert ["t2"] in grid
    assert ["(truncated)"] in grid
    t1_note_idx = grid.index(["(showing first rows; 5 total)"])
    t2_idx = grid.index(["t2"])
    assert t2_idx == t1_note_idx + 2
    assert grid[t1_note_idx + 1] == []


def test_non_list_row_becomes_one_cell():
    grid = format_tabular_helper_for_calc(
        {
            "status": "ok",
            "helper": "describe_data",
            "tables": [
                {
                    "name": "t",
                    "columns": ["c"],
                    "rows": [["a"], "b"],
                }
            ],
        },
        domain_label="Analysis",
        default_helper="analysis",
        failed_message="failed",
    )
    assert ["a"] in grid
    assert ["b"] in grid


def test_no_tabular_output_placeholder():
    grid = format_tabular_helper_for_calc(
        {"status": "ok"},
        domain_label="Analysis",
        default_helper="analysis",
        failed_message="failed",
    )
    assert grid[-1] == ["(no tabular output)"]


@patch("plugin.calc.tabular_egress.CellManipulator")
@patch("plugin.calc.tabular_egress.CalcBridge")
def test_insert_pads_ragged_grid_and_uses_data_mode(mock_bridge, mock_manipulator_cls):
    manipulator = MagicMock()
    mock_manipulator_cls.return_value = manipulator
    doc = MagicMock()
    grid = [["title"], [], ["a", "b"]]
    rows = insert_tabular_result_into_calc(doc, grid, start_col=0, start_row=0)
    assert rows == 3
    manipulator.write_formula_range.assert_called_once()
    call_args = manipulator.write_formula_range.call_args
    assert call_args.args[1] == [["title", ""], ["", ""], ["a", "b"]]
    assert call_args.kwargs["data_text"] is True


@pytest.mark.parametrize("grid", [[], [[]]])
@patch("plugin.calc.tabular_egress.CellManipulator")
@patch("plugin.calc.tabular_egress.CalcBridge")
def test_insert_empty_grid_writes_nothing(mock_bridge, mock_manipulator_cls, grid):
    assert insert_tabular_result_into_calc(MagicMock(), grid, start_col=0, start_row=0) == 0
    mock_manipulator_cls.return_value.write_formula_range.assert_not_called()


@patch("plugin.calc.tabular_egress.CellManipulator")
@patch("plugin.calc.tabular_egress.CalcBridge")
def test_insert_quotes_sheet_name(mock_bridge, mock_manipulator_cls):
    manipulator = MagicMock()
    mock_manipulator_cls.return_value = manipulator
    doc = MagicMock()
    grid = [["a"]]
    insert_tabular_result_into_calc(doc, grid, sheet_name="O'Brien", start_col=0, start_row=0)
    manipulator.write_formula_range.assert_called_once()
    addr = manipulator.write_formula_range.call_args.args[0]
    assert addr == "'O''Brien'.A1"


@patch("plugin.calc.tabular_egress.CellManipulator")
@patch("plugin.calc.tabular_egress.CalcBridge")
def test_insert_tabular_result_refuses_when_target_occupied(mock_bridge, mock_manipulator_cls):
    manipulator = MagicMock()
    mock_manipulator_cls.return_value = manipulator
    fake_undo = FakeUndoManager()
    doc = MagicMock()
    doc.getUndoManager.return_value = fake_undo
    sheet = MagicMock()
    mock_bridge.return_value.sheet_or_active.return_value = sheet

    # Cell at A1 is occupied with existing user data
    sheet.getCellRangeByPosition.return_value.getFormulaArray.return_value = (("user data", ""), ("", ""))

    grid = [["differentiate"], ["Result", "2*x"]]
    with pytest.raises(CalcError, match=r"The result needs A1:B2, but 1 cell\(s\) there are not empty \(first: A1\)\. Nothing was written; clear them or start elsewhere\."):
        insert_tabular_result_into_calc(doc, grid, start_col=0, start_row=0)

    sheet.getCellRangeByPosition.assert_called_with(0, 0, 1, 1)
    sheet.getCellByPosition.assert_not_called()
    # Invariant: non-empty target must not be overwritten
    manipulator.write_formula_range.assert_not_called()
    assert fake_undo.entered == []


@patch("plugin.calc.tabular_egress.CellManipulator")
@patch("plugin.calc.tabular_egress.CalcBridge")
def test_insert_tabular_result_succeeds_when_target_empty(mock_bridge, mock_manipulator_cls):
    manipulator = MagicMock()
    mock_manipulator_cls.return_value = manipulator
    doc = MagicMock()
    sheet = MagicMock()
    mock_bridge.return_value.sheet_or_active.return_value = sheet

    sheet.getCellRangeByPosition.return_value.getFormulaArray.return_value = (("", ""), ("", ""))

    grid = [["differentiate"], ["Result", "2*x"]]
    rows = insert_tabular_result_into_calc(doc, grid, start_col=0, start_row=0)
    assert rows == 2
    manipulator.write_formula_range.assert_called_once()


@patch("plugin.calc.tabular_egress.CellManipulator")
@patch("plugin.calc.tabular_egress.CalcBridge")
def test_insert_failure_undoes_partial_grid(mock_bridge, mock_manipulator_cls):
    manipulator = MagicMock()
    manipulator.write_formula_range.side_effect = CalcError("write boom")
    mock_manipulator_cls.return_value = manipulator
    fake_undo = FakeUndoManager()
    doc = MagicMock()
    doc.getUndoManager.return_value = fake_undo
    sheet = MagicMock()
    mock_bridge.return_value.sheet_or_active.return_value = sheet

    cell = MagicMock()
    cell.getFormula.return_value = ""
    cell.getString.return_value = ""
    sheet.getCellByPosition.return_value = cell

    with pytest.raises(CalcError, match="write boom"):
        insert_tabular_result_into_calc(doc, [["a", "b"], [1, 2]], start_col=0, start_row=0)

    assert fake_undo.entered == ["WriterAgent: Insert result"]
    assert fake_undo.undone == 1
