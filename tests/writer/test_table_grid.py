# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Writer table grid, column-band, and cell-name helpers."""
from unittest.mock import MagicMock

import pytest

from plugin.writer.range_copy import writer_cell_position
from plugin.writer.table_grid import _column_band_cells, wide_box, writer_named_cells
from tests.writer.table_fakes import FakeTable


def test_writer_named_cells_raises_on_a_failed_read() -> None:
    """A failed getCellNames raises immediately so callers fail closed."""
    table = MagicMock()
    table.getCellNames.side_effect = RuntimeError("bridge")
    with pytest.raises(RuntimeError, match="bridge"):
        writer_named_cells(table)


@pytest.mark.parametrize(
    "cell_names,seps_by_row,idx,expected",
    [
        pytest.param(
            ["A1", "B1", "A2", "B2", "C2"],
            {0: [6667], 1: [3333, 6667]},
            0,
            {"A1", "A2", "B2"},
            id="first_row_merge_A1_B1",
        ),
        pytest.param(
            ["A1", "B1", "A2", "B2", "C2"],
            {0: [3333], 1: [3333, 6667]},
            1,
            {"B1", "B2", "C2"},
            id="first_row_merge_B1_C1",
        ),
        pytest.param(
            ["A1", "B1", "C1", "A2", "B2"],
            {0: [3333, 6667], 1: [3333]},
            1,
            {"B1", "C1", "B2"},
            id="later_row_merge_B2_C2",
        ),
    ],
)
def test_column_band_cells_merged_rows(cell_names, seps_by_row, idx, expected):
    table = FakeTable(2, 3, cell_names=cell_names, seps_by_row=seps_by_row)
    assert set(_column_band_cells(table, idx)) == expected


def _grid_from_seps(seps_per_row, cell_names):
    by_pos = {pos: name for name in cell_names if (pos := writer_cell_position(name)) is not None}
    grid = []
    for r_idx, seps in enumerate(seps_per_row):
        edges = [0, *seps, 10000]
        grid.append([
            (by_pos.get((c_idx, r_idx)), edges[c_idx], edges[c_idx + 1])
            for c_idx in range(len(edges) - 1)
        ])
    return grid


@pytest.mark.parametrize(
    ("seps_per_row", "cell_names", "idx", "expected"),
    [
        # Header merge A1:B1 in 3-col table, deleting col 0 -> A1 spans 2 cols
        ([[6666], [3333, 6666], [3333, 6666]], ["A1", "B1", "A2", "B2", "C2", "A3", "B3", "C3"], 0, ("A1", 2, 2)),
        # Lower merge A3:B3 in 3-col table, deleting col 0 -> A3 spans 2 cols
        ([[3333, 6666], [3333, 6666], [6666]], ["A1", "B1", "C1", "A2", "B2", "C2", "A3", "B3"], 0, ("A3", 2, 2)),
        # Full-width row A3:C3 in 3-col table, deleting col 1 -> A3 spans 3 cols
        ([[3333, 6666], [3333, 6666], []], ["A1", "B1", "C1", "A2", "B2", "C2", "A3"], 1, ("A3", 3, 3)),
        # Rectangular 3x3 table -> None
        ([[3333, 6666], [3333, 6666], [3333, 6666]], ["A1", "B1", "C1", "A2", "B2", "C2", "A3", "B3", "C3"], 0, None),
        # A1:B1 merged in 2-col table, deleting idx 1 (beyond row 0's 1-cell count) -> None
        ([[], [5000]], ["A1", "A2", "B2"], 1, None),
        # Staggered B1:C1 and C2:D2 in 5-col table, deleting col 1 -> B1 spans 2, 3 cols deleted
        (
            [[2000, 6000, 8000], [2000, 4000, 8000], [2000, 4000, 6000, 8000]],
            ["A1", "B1", "C1", "D1", "A2", "B2", "C2", "D2", "A3", "B3", "C3", "D3", "E3"],
            1,
            ("B1", 2, 3),
        ),
        # A1:B1 and B2:C2 in 4-col table, deleting col 1 -> B2 is the spanning cell (2 cols)
        (
            [[5000, 7500], [2500, 7500], [2500, 5000, 7500]],
            ["A1", "B1", "C1", "A2", "B2", "C2", "A3", "B3", "C3", "D3"],
            1,
            ("B2", 2, 2),
        ),
        # Covered box [7199, 10000] beside B3 [6399, 7199] with B1 [6399, 10000] -> B1 spans 2 cols
        (
            [[6399], [7199], [6399, 7199]],
            ["A1", "B1", "A2", "B2", "A3", "B3"],
            1,
            ("B1", 2, 2),
        ),
        # Plain vertical merge B2:B3 without horizontal span -> None
        (
            [[3333, 6666], [3333, 6666], [3333, 6666]],
            ["A1", "B1", "C1", "A2", "B2", "C2", "A3", "C3"],
            1,
            None,
        ),
    ],
)
def test_wide_box(seps_per_row, cell_names, idx, expected):
    grid = _grid_from_seps(seps_per_row, cell_names)
    wide = wide_box(grid, idx)
    if expected is None:
        assert wide is None
    else:
        assert wide is not None
        row, col, span, doomed = wide
        assert (grid[row][col][0], span, doomed) == expected
