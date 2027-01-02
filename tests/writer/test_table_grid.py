# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Writer table grid, column-band, and cell-name helpers."""
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from com.sun.star.util import NotNumericException

from plugin.writer.range_copy import writer_cell_position
from plugin.writer.table_grid import (
    CellValueBackup,
    TableFormulaRefresh,
    WordTotalsZeroGuard,
    _range_excludes_inserted_band,
    band_cell_names,
    band_insert_formula_notes,
    finish_formulas_after_band_delete,
    has_refreshable_table_formula,
    is_table_cell,
    parse_cell_number,
    bind_other_table_formulas,
    merge_block_cell_names,
    prepare_formulas_for_band_delete,
    prepare_formulas_for_table_delete,
    protected_merge_covers_band,
    refresh_table_formulas,
    _table_geom,
    rewrite_formula_for_band_delete,
    warnings_after_band_delete,
    warnings_after_refused_band_delete,
    wide_box,
    writer_named_cells,
)
from tests.testing_utils import FakeUnoEnum
from tests.writer.table_fakes import FakeTable, FakeTables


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
    assert set(band_cell_names(table, "column", idx)) == expected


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


def test_is_table_cell() -> None:
    assert is_table_cell(SimpleNamespace(getImplementationName=lambda: "SwXCell")) is True
    assert is_table_cell(SimpleNamespace(getImplementationName=lambda: "SwXBodyText")) is False
    assert is_table_cell(None) is False


def test_refresh_table_formulas_only_when_refreshable_formula_present() -> None:
    def _make_doc(
        cell_type: str,
        field_services: tuple[str, ...] = (),
        *,
        recording: bool = False,
    ) -> tuple[SimpleNamespace, MagicMock, list[bool]]:
        table = FakeTable(1, 1, cells={"A1": "10"})
        cell = SimpleNamespace(getType=lambda: SimpleNamespace(value=cell_type))
        table.getCellByName = lambda _name: cell
        fields = MagicMock()
        uno_fields = [
            SimpleNamespace(supportsService=lambda svc, own=own: svc == own)
            for own in field_services
        ]
        fields.createEnumeration.side_effect = lambda: FakeUnoEnum(uno_fields)
        rec_state = [recording]
        rec_during_refresh: list[bool] = []
        fields.refresh.side_effect = lambda: rec_during_refresh.append(rec_state[0])
        doc = SimpleNamespace(
            getTextTables=lambda: FakeTables({"Table1": table}),
            getTextFields=lambda: fields,
            getPropertyValue=lambda name: rec_state[0] if name == "RecordChanges" else None,
            setPropertyValue=lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None,
        )
        return doc, fields, rec_during_refresh

    plain_doc, plain_fields, _ = _make_doc("TEXT", ("com.sun.star.text.TextField.DateTime",))
    assert has_refreshable_table_formula(plain_doc) is False
    assert refresh_table_formulas(plain_doc) is False
    plain_fields.refresh.assert_not_called()

    box_doc, box_fields, box_rec = _make_doc("FORMULA", recording=True)
    assert has_refreshable_table_formula(box_doc) is True
    assert refresh_table_formulas(box_doc) is True
    box_fields.refresh.assert_called_once_with()
    assert box_rec == [False]
    assert box_doc.getPropertyValue("RecordChanges") is True

    # A Word TableFormula field disqualifies refresh even when a LibreOffice FORMULA cell also exists.
    field_doc, field_fields, _ = _make_doc("TEXT", ("com.sun.star.text.TextField.TableFormula",))
    assert has_refreshable_table_formula(field_doc) is False
    assert refresh_table_formulas(field_doc) is False
    field_fields.refresh.assert_not_called()

    mixed_doc, mixed_fields, _ = _make_doc("FORMULA", ("com.sun.star.text.TextField.TableFormula",))
    assert has_refreshable_table_formula(mixed_doc) is False
    assert refresh_table_formulas(mixed_doc) is False
    mixed_fields.refresh.assert_not_called()

    # TableFormulaRefresh skips while Track Changes is recording, scans once on first before_write,
    # and does nothing when before_write is never called.
    rec_doc, rec_fields, _ = _make_doc("FORMULA", recording=True)
    with TableFormulaRefresh(rec_doc) as refresh:
        refresh.before_write()
        refresh.before_write()
    rec_fields.refresh.assert_not_called()

    ok_doc, ok_fields, _ = _make_doc("FORMULA", recording=False)
    with TableFormulaRefresh(ok_doc) as refresh:
        refresh.before_write()
        refresh.before_write()
    assert ok_fields.createEnumeration.call_count == 1
    ok_fields.refresh.assert_called_once_with()

    idle_doc, idle_fields, _ = _make_doc("FORMULA", recording=False)
    with TableFormulaRefresh(idle_doc):
        pass
    assert idle_fields.createEnumeration.call_count == 0
    idle_fields.refresh.assert_not_called()


def _rewrite(table, formula, host, edited, axis, idx):
    band = set(band_cell_names(table, axis, idx))
    return rewrite_formula_for_band_delete(formula, host, edited, axis, band, _table_geom(table))


@pytest.mark.parametrize(
    "formula,host,edited,axis,idx,expected,broken",
    [
        ("sum <B2:B4>", "Items", "Items", "row", 1, "sum <B3:B4>", False),
        ("sum <B2:B4>", "Items", "Items", "row", 2, "sum <B2:B4>", False),
        ("sum <B2:B4>", "Items", "Items", "row", 3, "sum <B2:B3>", False),
        ("sum <Items.B2:B4>", "Other", "Items", "row", 1, "sum <Items.B3:B4>", False),
        ("sum <B4:B2>", "Items", "Items", "row", 1, "sum <B4:B3>", False),
        ("sum <B2:D2>", "Items", "Items", "column", 1, "sum <C2:D2>", False),
        ("sum <B2:D2>", "Items", "Items", "column", 3, "sum <B2:C2>", False),
        ("sum <B2:D3>", "Items", "Items", "row", 1, "sum <B3:D3>", False),
        ("sum (<B2:B4>)", "Items", "Items", "row", 1, "sum (<B3:B4>)", False),
        ("SUM(<B2:B4>)-(<B6>+<B7>)", "Items", "Items", "row", 1, "SUM(<B3:B4>)-(<B6>+<B7>)", False),
        ("<B2>*2", "Items", "Items", "row", 1, "<B2>*2", True),
        ("sum <B2:B2>", "Items", "Items", "row", 1, "sum <B2:B2>", True),
        ("sum <C2:C4>", "Items", "Items", "row", 1, "sum <C3:C4>", False),
        ("sum <Other.B2:B4>", "Items", "Items", "row", 1, "sum <Other.B2:B4>", False),
        ("sum <?:B4>", "Items", "Items", "row", 1, "sum <?:B4>", False),
    ],
)
def test_rewrite_formula_for_band_delete(formula, host, edited, axis, idx, expected, broken) -> None:
    """A lost range end shrinks to the nearest remaining cell inside the range edges; a lone deleted cell stays broken."""
    rows, cols = (7, 4) if "B6" in formula or "D3" in formula else (5, 4)
    table = FakeTable(rows, cols, name=edited)
    new_formula, is_broken = _rewrite(table, formula, host, edited, axis, idx)
    assert (new_formula, is_broken) == (expected, broken)


def test_rewrite_formula_uses_band_cell_names_under_a_merged_header() -> None:
    """A merged header makes body cells use later letters than the first-row column index."""
    table = FakeTable(
        2,
        6,
        cell_names=["A1", "B1", "C1", "D1", "E1", "A2", "B2", "C2", "D2", "E2", "F2"],
        seps_by_row={0: [3333, 5000, 6667, 8333], 1: [1667, 3333, 5000, 6667, 8333]},
    )
    new_formula, broken = _rewrite(table, "sum <C2:E2>", "T", "T", "column", 1)
    assert (new_formula, broken) == ("sum <D2:E2>", False)
    lone, lone_broken = _rewrite(table, "<C2>*2", "T", "T", "column", 1)
    assert (lone, lone_broken) == ("<C2>*2", True)


def test_rewrite_formula_row_delete_uses_horizontal_neighbour() -> None:
    """A merged neighbour row names the surviving cell by position, not by the deleted cell's letter."""
    table = FakeTable(
        5,
        4,
        cell_names=[
            "A1", "B1", "C1", "D1",
            "A2", "B2", "C2", "D2",
            "A3", "B3", "C3",
            "A4", "B4", "C4", "D4",
            "A5", "B5", "C5", "D5",
        ],
        seps_by_row={
            0: [2500, 5000, 7500],
            1: [2500, 5000, 7500],
            2: [5000, 7500],
            3: [2500, 5000, 7500],
            4: [2500, 5000, 7500],
        },
    )
    price, price_broken = _rewrite(table, "sum <C2:C4>", "T", "T", "row", 3)
    assert (price, price_broken) == ("sum <C2:B3>", False)
    amount, amount_broken = _rewrite(table, "sum <D2:D4>", "T", "T", "row", 3)
    assert (amount, amount_broken) == ("sum <D2:C3>", False)


def test_rewrite_skips_full_width_merge_and_keeps_block_merge() -> None:
    """A full-width subheading is skipped; a merge that stays inside a block range is kept."""
    heading = FakeTable(
        5,
        4,
        cell_names=[
            "A1", "B1", "C1", "D1",
            "A2", "B2", "C2", "D2",
            "A3",
            "A4", "B4", "C4", "D4",
            "A5", "B5", "C5", "D5",
        ],
        seps_by_row={0: [2500, 5000, 7500], 1: [2500, 5000, 7500], 2: [], 3: [2500, 5000, 7500], 4: [2500, 5000, 7500]},
    )
    last, last_broken = _rewrite(heading, "sum <D2:D4>", "T", "T", "row", 3)
    assert (last, last_broken) == ("sum <D2:D2>", False)
    first, first_broken = _rewrite(heading, "sum <D2:D4>", "T", "T", "row", 1)
    assert (first, first_broken) == ("sum <D4:D4>", False)

    block = FakeTable(
        5,
        5,
        cell_names=[
            "A1", "B1", "C1", "D1", "E1",
            "A2", "B2", "C2", "D2", "E2",
            "A3", "B3", "E3",
            "A4", "B4", "C4", "D4", "E4",
            "A5", "B5", "C5", "D5", "E5",
        ],
        seps_by_row={
            0: [2000, 4000, 6000, 8000],
            1: [2000, 4000, 6000, 8000],
            2: [2000, 8000],
            3: [2000, 4000, 6000, 8000],
            4: [2000, 4000, 6000, 8000],
        },
    )
    kept, kept_broken = _rewrite(block, "sum <B2:D4>", "T", "T", "row", 3)
    assert (kept, kept_broken) == ("sum <B2:B3>", False)


def test_rewrite_warns_when_neighbour_reaches_outside_the_range() -> None:
    """A merged neighbour that LibreOffice would count, or a column neighbour outside the range, stays broken."""
    price = FakeTable(
        5,
        4,
        cell_names=[
            "A1", "B1", "C1", "D1",
            "A2", "B2", "C2", "D2",
            "A3", "B3", "C3",
            "A4", "B4", "C4", "D4",
            "A5", "B5", "C5", "D5",
        ],
        seps_by_row={0: [2500, 5000, 7500], 1: [2500, 5000, 7500], 2: [2500, 5000], 3: [2500, 5000, 7500], 4: [2500, 5000, 7500]},
    )
    formula, broken = _rewrite(price, "sum <C2:C4>", "T", "T", "row", 3)
    assert (formula, broken) == ("sum <C2:C4>", True)

    cols = FakeTable(
        4,
        5,
        cell_names=[
            "A1", "B1", "C1", "D1", "E1",
            "A2", "B2", "C2", "D2", "E2",
            "A3", "B3", "C3", "D3", "E3",
            "A4", "B4", "C4",
        ],
        seps_by_row={0: [2000, 4000, 6000, 8000], 1: [2000, 4000, 6000, 8000], 2: [2000, 4000, 6000, 8000], 3: [6000, 8000]},
    )
    col_formula, col_broken = _rewrite(cols, "sum <B2:B4>", "T", "T", "column", 3)
    assert (col_formula, col_broken) == ("sum <B2:B4>", True)


def test_rewrite_walks_past_vertical_merge_cover_in_deleted_row() -> None:
    """Deleting the start of an empty vertical merge still finds the next remaining cell."""
    table = FakeTable(
        6,
        2,
        cell_names=["A1", "B1", "A2", "B2", "A3", "A4", "B4", "A5", "B5", "A6", "B6"],
        seps_by_row={0: [5000], 1: [5000], 2: [5000], 3: [5000], 4: [5000], 5: [5000]},
    )
    formula, broken = _rewrite(table, "sum <B2:B5>", "T", "T", "row", 1)
    assert (formula, broken) == ("sum <B4:B5>", False)


@pytest.mark.parametrize(
    "formula,axis,inserted,expected",
    [
        ("sum <B2:B6>", "row", 2, False),
        ("sum <B6:B2>", "row", 2, False),
        ("sum <B2:E2>", "column", 2, False),
        ("sum <B2:B5>", "row", 5, True),
        ("sum <B5:B2>", "row", 5, True),
        ("sum <B2:D2>", "column", 4, True),
        ("sum <B3:D3>", "row", 3, False),
        ("sum <B2:B5>", "column", 2, False),
    ],
)
def test_range_excludes_inserted_band_uses_axis_end(formula, axis, inserted, expected) -> None:
    """A note fires only when the range's last cell along the axis sits immediately before the new band."""
    table = FakeTable(7, 6, name="T")
    band = set(band_cell_names(table, axis, inserted))
    assert _range_excludes_inserted_band(formula, "T", "T", axis, band, _table_geom(table)) is expected


def test_range_excludes_inserted_band_ragged_column_total() -> None:
    """A column total whose row edges sit a few units apart still counts as the same column."""
    table = FakeTable(6, 4, name="T", seps_by_row={4: [2503, 5003, 7503]})
    geom = _table_geom(table)
    band = set(band_cell_names(table, "column", 2))
    assert _range_excludes_inserted_band("sum <B2:B5>", "T", "T", "column", band, geom) is False
    after_c = set(band_cell_names(table, "column", 3))
    assert _range_excludes_inserted_band("sum <B2:C5>", "T", "T", "column", after_c, geom) is True


def test_band_insert_formula_notes_skips_running_total() -> None:
    """A running total already ends on its own row, so appending a row does not note it."""
    running = FakeTable(6, 3, name="T")
    with patch(
        "plugin.writer.table_grid._iter_formulas_referring_to",
        return_value=[("T", "C5", None, "sum <B2:B5>", False, None)],
    ):
        assert band_insert_formula_notes(None, running, "T", "row", 5) == []
    below = FakeTable(6, 2, name="T")
    with patch(
        "plugin.writer.table_grid._iter_formulas_referring_to",
        return_value=[("T", "B6", None, "sum <B2:B5>", False, None)],
    ):
        notes = band_insert_formula_notes(None, below, "T", "row", 5)
    assert notes and "B6" in notes[0] and "B2:B5" in notes[0]


def _make_formatter_ctx(converted: dict[tuple[int, str], float], formatted: dict[tuple[int, float], str]) -> MagicMock:
    formatter = MagicMock()

    def _to_num(key: int, text: str) -> float:
        if (key, text) not in converted:
            raise NotNumericException()
        return converted[(key, text)]

    formatter.convertStringToNumber.side_effect = _to_num
    formatter.convertNumberToString.side_effect = lambda key, val: formatted[(key, val)]
    uno_ctx = MagicMock()
    uno_ctx.getServiceManager.return_value.createInstanceWithContext.return_value = formatter
    return uno_ctx


def test_parse_cell_number_requires_exact_roundtrip() -> None:
    """parse_cell_number accepts exact round-trips and rejects rounding, rescaling, currency swaps, and blanks."""
    uno_ctx = _make_formatter_ctx(
        {
            (101, "USD 1,300.00"): 1300.0,
            (101, "$1,300.00"): 1300.0,
            (102, "15"): 15.0,
            (102, "15%"): 0.15,
            (103, "77.5"): 77.5,
        },
        {
            (101, 1300.0): "USD 1,300.00",
            (102, 15.0): "1500%",
            (102, 0.15): "15%",
            (103, 77.5): "78",
        },
    )
    doc = MagicMock()
    assert parse_cell_number(doc, uno_ctx, 101, "USD 1,300.00") == 1300.0
    assert parse_cell_number(doc, uno_ctx, 101, "$1,300.00") is None
    assert parse_cell_number(doc, uno_ctx, 102, "15") is None
    assert parse_cell_number(doc, uno_ctx, 102, "15%") == 0.15
    assert parse_cell_number(doc, uno_ctx, 103, "77.5") is None
    assert parse_cell_number(doc, uno_ctx, 101, "") is None
    assert parse_cell_number(doc, uno_ctx, -1, "USD 1,300.00") is None
    assert parse_cell_number(doc, uno_ctx, 101, "TBD") is None


def test_cell_value_backup_skips_restore_when_not_applied() -> None:
    """A backup whose write never ran leaves the cell untouched on Undo."""
    cell = MagicMock()
    cell.getType.return_value = SimpleNamespace(value="FORMULA")
    cell.getPropertyValue.return_value = 100
    cell.getFormula.return_value = "sum <B2:B3>"
    cell.getString.return_value = "60"
    um = MagicMock()
    um.isLocked.return_value = False
    actions: list[object] = []
    um.addUndoAction.side_effect = actions.append
    doc = MagicMock()
    doc.getUndoManager.return_value = um
    doc.getPropertyValue.return_value = False
    doc.getTextTables.return_value.getByName.return_value.getCellByName.return_value = cell

    with patch("plugin.writer.table_grid.plain_text_blockers", return_value=[]):
        backup = CellValueBackup.capture(doc, cell, table_name="T", cell_name="B4")
    assert backup is not None
    backup.record_undo()
    assert len(actions) == 1
    actions[0].undo()  # type: ignore[union-attr]
    cell.setFormula.assert_not_called()


def test_cell_value_backup_uses_recorded_set_string_when_inexact() -> None:
    """Cells with paragraph-anchored objects or multiple paragraphs bypass UndoLock and keep Undo recorded."""
    cell = MagicMock()
    cell.getType.return_value = SimpleNamespace(value="VALUE")
    cell.getPropertyValue.return_value = 100
    cell.getValue.return_value = 500.0
    cell.getString.return_value = "500"
    um = MagicMock()
    um.isLocked.return_value = False
    doc = MagicMock()
    doc.getUndoManager.return_value = um
    doc.getPropertyValue.return_value = False

    with patch("plugin.writer.table_grid.plain_text_blockers", return_value=["multiple paragraphs"]):
        backup = CellValueBackup.capture(doc, cell, table_name="T", cell_name="A1")
        assert backup is not None
        backup.record_undo()
        kept = backup.write(MagicMock(), cell, "TBD")
    assert kept is False
    cell.setString.assert_called_once_with("TBD")
    um.lock.assert_not_called()
    # Only the pre-write undo-only action was added (no redo action); _applied stayed False.
    assert um.addUndoAction.call_count == 1
    um.addUndoAction.call_args.args[0].undo()
    cell.setValue.assert_not_called()


class _FakeWordFormulaField:
    def __init__(self, table_name: str, cell_name: str, content: str, presentation: str, *, zero_on_refresh: bool = False):
        self.Content = content
        self._presentation = presentation
        self._zero_on_refresh = zero_on_refresh
        self._cell = SimpleNamespace(CellName=cell_name)
        self._table = SimpleNamespace(getName=lambda: table_name)

    def supportsService(self, service: str) -> bool:
        return service == "com.sun.star.text.TextField.TableFormula"

    def getAnchor(self) -> SimpleNamespace:
        return SimpleNamespace(
            getPropertyValue=lambda prop: self._cell if prop == "Cell" else (self._table if prop == "TextTable" else None)
        )

    def getPresentation(self, _show_command: bool) -> str:
        return self._presentation

    def on_refresh(self) -> None:
        if self._zero_on_refresh:
            self._presentation = "0"


def _make_band_delete_doc(
    tables: dict[str, FakeTable],
    word_fields: list[_FakeWordFormulaField],
    *,
    field_auto_update: bool = True,
) -> tuple[SimpleNamespace, MagicMock, list[Any]]:
    fields = MagicMock()
    fields.createEnumeration.side_effect = lambda: FakeUnoEnum(list(word_fields))

    def _refresh() -> None:
        for tf in word_fields:
            tf.on_refresh()

    fields.refresh.side_effect = _refresh
    undo_actions: list[Any] = []
    um = SimpleNamespace(
        isLocked=lambda: False,
        addUndoAction=undo_actions.append,
        getParent=lambda: None,
    )
    rec_state = [False]
    settings = SimpleNamespace(FieldAutoUpdate=field_auto_update)
    doc = SimpleNamespace(
        getTextTables=lambda: FakeTables(tables),
        getTextFields=lambda: fields,
        getUndoManager=lambda: um,
        getCurrentController=lambda: SimpleNamespace(getPropertyValue=lambda _p: 1),
        createInstance=lambda svc: settings if svc == "com.sun.star.document.Settings" else None,
        getPropertyValue=lambda name: rec_state[0] if name == "RecordChanges" else None,
        setPropertyValue=lambda name, val: rec_state.__setitem__(0, bool(val)) if name == "RecordChanges" else None,
    )
    return doc, fields, undo_actions


def test_unrelated_word_totals_warn_when_zeroed_by_band_delete() -> None:
    """Deleting a band from a plain table warns when refresh zeroes unrelated Word totals, with no undo action added."""
    plain = FakeTable(4, 2, name="Plain")
    currency = _FakeWordFormulaField("Totals", "B4", "sum (<B2:B3>)", "$1,500.50", zero_on_refresh=True)
    numeric = _FakeWordFormulaField("Numbers", "B4", "sum (<B2:B3>)", "30", zero_on_refresh=False)
    already_zero = _FakeWordFormulaField("Empty", "B4", "sum (<B2:B3>)", "0", zero_on_refresh=True)
    doc, fields, undo_actions = _make_band_delete_doc(
        {"Plain": plain},
        [currency, numeric, already_zero],
        field_auto_update=True,
    )

    state = prepare_formulas_for_band_delete(doc, plain, "Plain", "row", ["A2", "B2"])
    assert state is not None
    assert state.has_referring is False
    assert undo_actions == []
    finish_formulas_after_band_delete(doc, state)
    fields.refresh.assert_called_once_with()
    assert undo_actions == []
    warnings = warnings_after_band_delete(state, "row")
    assert len(warnings) == 1
    assert "B4" in warnings[0] and "Totals" in warnings[0] and "$1,500.50" in warnings[0] and "now 0" in warnings[0]


def test_unrelated_word_totals_quiet_when_field_auto_update_off() -> None:
    """With FieldAutoUpdate off, unrelated Word totals are not refreshed and no warning fires."""
    plain = FakeTable(4, 2, name="Plain")
    currency = _FakeWordFormulaField("Totals", "B4", "sum (<B2:B3>)", "$1,500.50", zero_on_refresh=True)
    doc, fields, undo_actions = _make_band_delete_doc({"Plain": plain}, [currency], field_auto_update=False)

    state = prepare_formulas_for_band_delete(doc, plain, "Plain", "row", ["A2", "B2"])
    finish_formulas_after_band_delete(doc, state)
    fields.refresh.assert_not_called()
    assert undo_actions == []
    assert warnings_after_band_delete(state, "row") == []
    assert currency.getPresentation(False) == "$1,500.50"


def test_refused_band_delete_warns_only_when_native_setformula_ran() -> None:
    """A refused delete refreshes and warns only when prepare_formulas_for_band_delete called setFormula."""
    calc = FakeTable(4, 2, name="Calc")
    formula_text = ["sum <B2:B3>"]
    formula_cell = SimpleNamespace(
        CellName="B4",
        getType=lambda: SimpleNamespace(value="FORMULA"),
        getFormula=lambda: formula_text[0],
        setFormula=lambda v: formula_text.__setitem__(0, v),
    )
    orig_get_cell = calc.getCellByName
    calc.getCellByName = lambda name: formula_cell if name == "B4" else orig_get_cell(name)

    currency = _FakeWordFormulaField("Totals", "B4", "sum (<B2:B3>)", "$1,500.50", zero_on_refresh=True)
    doc, fields, _undo_actions = _make_band_delete_doc({"Calc": calc}, [currency], field_auto_update=True)

    # Deleting row 0 does not touch B2:B3, so no setFormula runs and a refusal does not refresh.
    no_rewrite = prepare_formulas_for_band_delete(doc, calc, "Calc", "row", ["A1", "B1"])
    assert no_rewrite is not None and no_rewrite.native_rewrote is False
    assert warnings_after_refused_band_delete(no_rewrite) == []
    fields.refresh.assert_not_called()

    # Deleting row 2 shrinks B2:B3 -> B2:B2 via setFormula, so a refusal warns after refresh.
    rewrote = prepare_formulas_for_band_delete(doc, calc, "Calc", "row", ["A3", "B3"])
    assert rewrote is not None and rewrote.native_rewrote is True
    warnings = warnings_after_refused_band_delete(rewrote)
    fields.refresh.assert_called_once_with()
    assert len(warnings) == 1
    assert "B4" in warnings[0] and "Totals" in warnings[0] and "$1,500.50" in warnings[0]


def test_prepare_formulas_rewrites_cross_table_native_formula_without_doc_refresh() -> None:
    """Deleting a middle row rewrites an unchanged cross-table native formula via setFormula, never doc refresh."""
    src = FakeTable(5, 2, name="Src")
    src_set_calls: list[str] = []
    src_formula = SimpleNamespace(
        CellName="B5",
        getType=lambda: SimpleNamespace(value="FORMULA"),
        getFormula=lambda: "sum <B2:B4>",
        setFormula=src_set_calls.append,
    )
    orig_src_cell = src.getCellByName
    src.getCellByName = lambda name: src_formula if name == "B5" else orig_src_cell(name)

    other = FakeTable(1, 1, name="Other")
    other_set_calls: list[str] = []
    other_formula = SimpleNamespace(
        CellName="A1",
        getType=lambda: SimpleNamespace(value="FORMULA"),
        getFormula=lambda: "sum <Src.B2:B4>",
        setFormula=other_set_calls.append,
    )
    other.getCellByName = lambda _name: other_formula

    currency = _FakeWordFormulaField("Totals", "B4", "sum (<B2:B3>)", "$1,500.50", zero_on_refresh=True)
    doc, fields, _undo_actions = _make_band_delete_doc(
        {"Src": src, "Other": other},
        [currency],
        field_auto_update=False,
    )

    state = prepare_formulas_for_band_delete(doc, src, "Src", "row", ["A3", "B3"])
    assert state is not None
    assert state.native_rewrote is True
    assert other_set_calls == ["sum <Src.B2:B4>"]
    assert src_set_calls == []
    fields.refresh.assert_not_called()
    assert currency.getPresentation(False) == "$1,500.50"


def test_bind_other_table_formulas_rewrites_only_referring_native_cells() -> None:
    """Insert/merge/split convert other tables' referring native formulas via setFormula, not the edited table."""
    src = FakeTable(5, 2, name="Src")
    src_set_calls: list[str] = []
    src_formula = SimpleNamespace(
        CellName="B5",
        getType=lambda: SimpleNamespace(value="FORMULA"),
        getFormula=lambda: "sum <B2:B4>",
        setFormula=src_set_calls.append,
    )
    orig_src_cell = src.getCellByName
    src.getCellByName = lambda name: src_formula if name == "B5" else orig_src_cell(name)

    other = FakeTable(1, 1, name="Other")
    other_set_calls: list[str] = []
    other_formula = SimpleNamespace(
        CellName="A1",
        getType=lambda: SimpleNamespace(value="FORMULA"),
        getFormula=lambda: "sum <Src.B2:B4>",
        setFormula=other_set_calls.append,
    )
    other.getCellByName = lambda _name: other_formula

    unrelated = FakeTable(1, 1, name="Unrelated")
    unrelated_set_calls: list[str] = []
    unrelated_formula = SimpleNamespace(
        CellName="A1",
        getType=lambda: SimpleNamespace(value="FORMULA"),
        getFormula=lambda: "sum <A1:A1>",
        setFormula=unrelated_set_calls.append,
    )
    unrelated.getCellByName = lambda _name: unrelated_formula

    doc, fields, _undo_actions = _make_band_delete_doc(
        {"Src": src, "Other": other, "Unrelated": unrelated},
        [],
        field_auto_update=False,
    )
    assert bind_other_table_formulas(doc, "Src") is True
    assert other_set_calls == ["sum <Src.B2:B4>"]
    assert src_set_calls == []
    assert unrelated_set_calls == []
    fields.refresh.assert_not_called()
    assert bind_other_table_formulas(doc, "Nobody") is False


def test_protected_merge_covers_band_detects_covered_protected_row() -> None:
    """A deleted row is refused only when one of its own boxes is protected, including a covered box."""
    # Protect then merge: PrepareMerge copies the merged format onto the covered box.
    table = FakeTable(
        3,
        2,
        name="Covered",
        cell_names=["A1", "B1", "A2", "B2", "B3"],
        row_spans={"A2": 2},
        protected={"A2", "A3"},
        covered={"A3"},
    )
    assert protected_merge_covers_band(table, 2) is True
    assert protected_merge_covers_band(table, 1) is True
    # Merge then protect: the origin gets a private format and the covered box stays unprotected.
    table_after = FakeTable(
        3,
        2,
        name="After",
        cell_names=["A1", "B1", "A2", "B2", "B3"],
        row_spans={"A2": 2},
        protected={"A2"},
        covered={"A3"},
    )
    assert protected_merge_covers_band(table_after, 2) is False
    assert protected_merge_covers_band(table_after, 1) is True
    table_open = FakeTable(3, 2, name="Open")
    assert protected_merge_covers_band(table_open, 1) is False


def test_word_totals_zero_guard_excludes_and_respects_field_auto_update() -> None:
    """WordTotalsZeroGuard skips excluded tables/cells and only refreshes when FieldAutoUpdate is on."""
    doomed = _FakeWordFormulaField("Doomed", "B4", "sum (<B2:B3>)", "$900.00", zero_on_refresh=True)
    in_band = _FakeWordFormulaField("Edited", "B2", "sum (<B1:B1>)", "$100.00", zero_on_refresh=True)
    survivor = _FakeWordFormulaField("Totals", "B4", "sum (<B2:B3>)", "$1,500.50", zero_on_refresh=True)
    already_zero = _FakeWordFormulaField("Empty", "B4", "sum (<B2:B3>)", "0", zero_on_refresh=True)
    doc_on, fields_on, _u1 = _make_band_delete_doc(
        {}, [doomed, in_band, survivor, already_zero], field_auto_update=True
    )

    # Whole-table exclusion skips Doomed.
    guard_table = WordTotalsZeroGuard.capture(doc_on, exclude_table="Doomed")
    assert guard_table.warnings(refresh=False) == []
    fields_on.refresh.assert_not_called()
    warns = guard_table.warnings()
    fields_on.refresh.assert_called_once_with()
    assert len(warns) == 2
    assert all("Doomed" not in w and "Empty" not in w for w in warns)

    # Band-cell exclusion skips Edited.B2; with FieldAutoUpdate off, refresh does not run,
    # but a field already zeroed (e.g. by setFormula's table-local UpdateTableFields) is still reported.
    survivor2 = _FakeWordFormulaField("Totals", "B4", "sum (<B2:B3>)", "$1,500.50", zero_on_refresh=True)
    in_band2 = _FakeWordFormulaField("Edited", "B2", "sum (<B1:B1>)", "$100.00", zero_on_refresh=True)
    doc_off, fields_off, _u2 = _make_band_delete_doc({}, [in_band2, survivor2], field_auto_update=False)
    guard_off = WordTotalsZeroGuard.capture(doc_off, exclude_table="Edited", exclude_cells={"B2"})
    assert guard_off.warnings() == []
    fields_off.refresh.assert_not_called()
    assert survivor2.getPresentation(False) == "$1,500.50"

    survivor2.on_refresh()  # Simulate table-local recalculation while FieldAutoUpdate is off.
    warns_off = guard_off.warnings()
    fields_off.refresh.assert_not_called()
    assert len(warns_off) == 1
    assert "B4" in warns_off[0] and "Totals" in warns_off[0] and "$1,500.50" in warns_off[0] and "now 0" in warns_off[0]


def test_merge_block_cell_names_expands_horizontal_and_vertical_merges() -> None:
    """merge_block_cell_names follows corner horizontal edges and downward RowSpan, including covered boxes."""
    horiz = FakeTable(
        2,
        3,
        name="H",
        cell_names=["A1", "B1", "A2", "B2", "C2"],
        seps_by_row={0: [6666], 1: [3333, 6666]},
    )
    assert merge_block_cell_names(horiz, "A1", "A2") == ["A1", "A2", "B2"]

    vert = FakeTable(
        3,
        2,
        name="V",
        cell_names=["A1", "B1", "B2", "A3", "B3"],
        row_spans={"A1": 2},
        covered={"A2"},
    )
    assert merge_block_cell_names(vert, "A1", "B1") == ["A1", "B1", "A2", "B2"]


def test_prepare_formulas_for_table_delete_warns_restores_and_skips_nested_child() -> None:
    """Whole-table delete saves referring native formulas (including refs to nested children) once, warns, and skips formulas inside deleted tables."""

    def _formula_table(name: str, initial: str) -> tuple[FakeTable, list[str]]:
        state = [initial]
        cell = SimpleNamespace(
            CellName="A1",
            getType=lambda: SimpleNamespace(value="FORMULA"),
            getFormula=lambda: state[0],
            setFormula=lambda v: state.__setitem__(0, v),
            getPropertyValue=lambda prop: 1 if prop == "RowSpan" else False,
        )
        tbl = FakeTable(1, 1, name=name)
        tbl.getCellByName = lambda _n: cell
        return tbl, state

    src = FakeTable(2, 1, name="Src")
    summary, sum_formula = _formula_table("Sum", "sum <Src.A1:A2>")
    ref_child, ref_child_formula = _formula_table("RefChild", "sum <Child.A1:A1>")
    ref_both, ref_both_formula = _formula_table("RefBoth", "sum <Src.A1:A2> + sum <Child.A1:A1>")
    child, _child_formula = _formula_table("Child", "sum <Src.A1:A2>")

    doc, fields, undo_actions = _make_band_delete_doc(
        {"Src": src, "Sum": summary, "RefChild": ref_child, "RefBoth": ref_both, "Child": child}, []
    )
    with patch("plugin.writer.table_grid.writer_nesting", return_value=({}, {"Src": {"A1": ["Child"]}}, {})):
        state = prepare_formulas_for_table_delete(doc, "Src")

    assert state is not None
    assert state.has_referring is True
    assert [tbl for _cell, tbl in state.native_broken] == ["Sum", "RefChild", "RefBoth"]
    assert len(undo_actions) == 1

    # Simulate LibreOffice breaking all surviving formulas after deleting Src (and nested Child).
    sum_formula[0] = "sum <Src.?:?>"
    ref_child_formula[0] = "sum <Child.?:?>"
    ref_both_formula[0] = "sum <Src.?:?> + sum <Child.?:?>"
    finish_formulas_after_band_delete(doc, state)
    assert len(undo_actions) == 2
    warns = warnings_after_band_delete(state, "table")
    assert len(warns) == 3
    assert any("Sum" in w and "table" in w for w in warns)
    assert any("RefChild" in w and "Child.?:?" in w for w in warns)
    assert any("RefBoth" in w for w in warns)

    # Undo restores every original formula and refreshes.
    with patch("plugin.writer.table_grid.flush_writer_layout"):
        undo_actions[0].undo()
    assert sum_formula[0] == "sum <Src.A1:A2>"
    assert ref_child_formula[0] == "sum <Child.A1:A1>"
    assert ref_both_formula[0] == "sum <Src.A1:A2> + sum <Child.A1:A1>"
    fields.refresh.assert_called()
