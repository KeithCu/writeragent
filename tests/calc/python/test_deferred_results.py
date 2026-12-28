# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pair stored =PY() results with the cells that calculated them."""

from __future__ import annotations

from typing import Any

import pytest

from plugin.calc.python.deferred_results import (
    DeferredResult,
    _PRECISION_AS_SHOWN,
    _UNREADABLE_ARGUMENT,
    _arg_digest,
    _settle,
    results_for_cells,
)
from plugin.calc.python.formula_locator_cache import FormulaOrigin
from plugin.calc.python.workbook_state import WorkbookState
from plugin.tests.testing_utils import CalcDocStub, CalcSheetStub


def _origin(sheet: Any, row: int, col: int, formula: str, shown: Any) -> FormulaOrigin:
    cell = sheet.getCellByPosition(col, row)
    cell.setFormula(formula)
    cell.show_result(shown)
    return FormulaOrigin(sheet, cell, sheet.getName(), row, col)


def _result(args: tuple[Any, ...], shown: Any, grid: list[list[Any]] | None = None) -> DeferredResult:
    return DeferredResult(tuple(_arg_digest(a) for a in args), shown, grid if grid is not None else [[shown]], [])


def test_two_cells_with_different_data_each_get_their_own() -> None:
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet])
    sheet.getCellByPosition(0, 0).setValue(10)
    sheet.getCellByPosition(0, 1).setValue(20)
    o1 = _origin(sheet, 0, 1, '=PY("data*2";A1)', 20.0)
    o2 = _origin(sheet, 1, 1, '=PY("data*2";A2)', 40.0)
    r1 = _result((10.0,), 20.0, [[20.0], [21.0]])
    r2 = _result((20.0,), 40.0, [[40.0], [41.0]])
    paired = list(results_for_cells(doc, [o1, o2], [r1, r2]))
    assert [(o.row, r.shown) for o, r in paired] == [(0, 20.0), (1, 40.0)]
    assert paired[0][1].grid == [[20.0], [21.0]]
    assert paired[1][1].grid == [[40.0], [41.0]]


def test_same_call_hands_each_cell_its_own_grid() -> None:
    """Two cells with the same formula and shown value each keep one of the stored grids."""
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet])
    formula = '=PY("[[1, random.random()]]")'
    o1 = _origin(sheet, 0, 0, formula, 1.0)
    o2 = _origin(sheet, 1, 0, formula, 1.0)
    r1 = _result((), 1.0, [[1.0, 0.3]])
    r2 = _result((), 1.0, [[1.0, 0.7]])
    paired = list(results_for_cells(doc, [o1, o2], [r1, r2]))
    assert {tuple(r.grid[0]) for _o, r in paired if r.grid} == {(1.0, 0.3), (1.0, 0.7)}


def test_equal_data_gives_both_the_result() -> None:
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet])
    sheet.getCellByPosition(0, 0).setValue(10)
    sheet.getCellByPosition(0, 1).setValue(10)
    o1 = _origin(sheet, 0, 1, '=PY("data*2";A1)', 20.0)
    o2 = _origin(sheet, 1, 1, '=PY("data*2";A2)', 20.0)
    result = _result((10.0,), 20.0, [[20.0], [21.0]])
    paired = list(results_for_cells(doc, [o1, o2], [result]))
    assert [o.row for o, _r in paired] == [0, 1]
    assert all(r is result for _o, r in paired)


def test_same_shown_value_different_data() -> None:
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet])
    sheet.getCellByPosition(0, 0).setValue(10)
    sheet.getCellByPosition(0, 1).setValue(20)
    o1 = _origin(sheet, 0, 1, '=PY("data+10";A1)', 20.0)
    o2 = _origin(sheet, 1, 1, '=PY("data+10";A2)', 30.0)
    r1 = _result((10.0,), 20.0, [[20.0]])
    r2 = _result((20.0,), 30.0, [[30.0]])
    # Same shown 20 would be ambiguous without the arguments.
    paired = {o.row: r.shown for o, r in results_for_cells(doc, [o1, o2], [r1, r2])}
    assert paired == {0: 20.0, 1: 30.0}


def test_cell_not_recalculated_is_left_alone() -> None:
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet])
    sheet.getCellByPosition(0, 0).setValue(10)
    sheet.getCellByPosition(0, 1).setValue(20)
    o1 = _origin(sheet, 0, 1, '=PY("data*2";A1)', 20.0)
    o2 = _origin(sheet, 1, 1, '=PY("data*2";A2)', 99.0)
    r1 = _result((10.0,), 20.0)
    paired = list(results_for_cells(doc, [o1, o2], [r1]))
    assert [o.row for o, _r in paired] == [0]


def test_unreadable_arguments_clear_when_ambiguous() -> None:
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet])
    o1 = _origin(sheet, 0, 1, '=PY("data*2";A1*2)', 20.0)
    o2 = _origin(sheet, 1, 1, '=PY("data*2";A2*2)', 20.0)
    result = _result((10.0,), 20.0, [[20.0], [21.0]])
    paired = list(results_for_cells(doc, [o1, o2], [result]))
    assert len(paired) == 2
    assert all(r.grid == [] for _o, r in paired)


def test_empty_cell_and_negative_numbers() -> None:
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet])
    # Empty A1 is passed to the add-in as 0.0 and read back from getDataArray as "".
    o_empty = _origin(sheet, 0, 1, '=PY("data";A1)', 0.0)
    sheet.getCellByPosition(0, 1).setValue(-1)
    sheet.getCellByPosition(0, 2).setValue(-2)
    o_neg1 = _origin(sheet, 1, 1, '=PY("data";A2)', -1.0)
    o_neg2 = _origin(sheet, 2, 1, '=PY("data";A3)', -2.0)
    r_empty = DeferredResult((_arg_digest(0.0),), 0.0, [[0.0]], [])
    r_neg1 = _result((-1.0,), -1.0)
    r_neg2 = _result((-2.0,), -2.0)
    paired = {o.row: r.shown for o, r in results_for_cells(doc, [o_empty, o_neg1, o_neg2], [r_empty, r_neg1, r_neg2])}
    assert paired == {0: 0.0, 1: -1.0, 2: -2.0}
    assert _arg_digest(-1.0) != _arg_digest(-2.0)
    assert _arg_digest("") == _arg_digest(0.0)


def test_300_cells_sharing_a_range_read_it_once() -> None:
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet])
    for row in range(10):
        sheet.getCellByPosition(0, row).setValue(float(row + 1))
    origins = [
        _origin(sheet, row, 1, '=PY("sum(data)";$A$1:$A$10)', float(row))
        for row in range(300)
    ]
    reads = {"n": 0}
    real_range = sheet.getCellRangeByName

    def counting(name: str) -> Any:
        rng = real_range(name)
        real_get = rng.getDataArray

        def _get() -> Any:
            reads["n"] += 1
            return real_get()

        rng.getDataArray = _get
        return rng

    sheet.getCellRangeByName = counting
    results = [_result((((1.0,), (2.0,), (3.0,), (4.0,), (5.0,), (6.0,), (7.0,), (8.0,), (9.0,), (10.0,)),), float(row)) for row in range(300)]
    paired = list(results_for_cells(doc, origins, results))
    assert len(paired) == 300
    # The counter only counts range reads; the shared $A$1:$A$10 range is read once.
    assert reads["n"] == 1


def test_no_matching_call_yields_nothing() -> None:
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet])
    sheet.getCellByPosition(0, 0).setValue(10)
    origin = _origin(sheet, 0, 1, '=PY("data*2";A1)', 20.0)
    other = _result((99.0,), 198.0)
    assert list(results_for_cells(doc, [origin], [other])) == []


def test_precision_as_shown_clears_several_cells() -> None:
    sheet = CalcSheetStub("Sheet1")
    doc = CalcDocStub(sheets=[sheet], props={"CalcAsShown": True})
    sheet.getCellByPosition(0, 0).setValue(10)
    sheet.getCellByPosition(0, 1).setValue(20)
    o1 = _origin(sheet, 0, 1, '=PY("data*2";A1)', 20.0)
    o2 = _origin(sheet, 1, 1, '=PY("data*2";A2)', 40.0)
    r1 = _result((10.0,), 20.0, [[20.0], [21.0]])
    r2 = _result((20.0,), 40.0, [[40.0], [41.0]])
    paired = list(results_for_cells(doc, [o1, o2], [r1, r2]))
    assert len(paired) == 2
    assert all(r.grid == [] for _o, r in paired)


def test_withheld_plot_note_is_written_after_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plot whose image was withheld keeps a note that names why, written after the old plot is cleared."""
    monkeypatch.setattr("plugin.framework.queue_executor.main.is_current", lambda: True)
    code = "plot(data)"
    img = [{"png": "x"}]

    def _run(*, rounds: bool, reason: str) -> None:
        sheet = CalcSheetStub("Sheet1")
        props = {"RuntimeUID": "uid-withheld-plot", "CalcAsShown": rounds}
        doc = CalcDocStub(sheets=[sheet], props=props)
        for row, formula in (
            (0, f'=PY("{code}";A1:A3*2)'),
            (1, f'=PY("{code}";B1:B3*2)'),
        ):
            sheet.getCellByPosition(2, row).setFormula(formula)
            sheet.getCellByPosition(2, row).show_result("Image inserted")
        r1 = DeferredResult((_arg_digest(((2.0,), (4.0,))),), "Image inserted", [], img)
        r2 = DeferredResult((_arg_digest(((6.0,), (8.0,))),), "Image inserted", [], img)
        paired = list(results_for_cells(doc, [
            FormulaOrigin(sheet, sheet.getCellByPosition(2, 0), "Sheet1", 0, 2),
            FormulaOrigin(sheet, sheet.getCellByPosition(2, 1), "Sheet1", 1, 2),
        ], [r1, r2]))
        assert [r.images for _o, r in paired] == [[], []]
        assert [r.withheld for _o, r in paired] == [reason, reason]

        order: list[tuple[str, int, str]] = []
        monkeypatch.setattr(
            "plugin.calc.python.deferred_results.image_egress_cells",
            lambda _doc: {("Sheet1", 0, 2), ("Sheet1", 1, 2)},
        )
        monkeypatch.setattr(
            "plugin.calc.python.deferred_results.clear_image_results_on_sheet",
            lambda _doc, origin: order.append(("clear", origin.row, "")),
        )
        monkeypatch.setattr(
            "plugin.calc.python.deferred_results.set_image_cell_annotation",
            lambda _doc, origin, text: order.append(("note", origin.row, text)),
        )
        state = WorkbookState.for_doc(doc)
        assert state is not None
        try:
            state.deferred_results[code] = [r1, r2]
            _settle(None, doc, state, code)
        finally:
            WorkbookState.forget_key(state.key)
        assert order == [
            ("clear", 0, ""),
            ("note", 0, f"plot not placed: {reason}"),
            ("clear", 1, ""),
            ("note", 1, f"plot not placed: {reason}"),
        ]

    _run(rounds=False, reason=_UNREADABLE_ARGUMENT)
    WorkbookState.reset_for_tests()
    _run(rounds=True, reason=_PRECISION_AS_SHOWN)
