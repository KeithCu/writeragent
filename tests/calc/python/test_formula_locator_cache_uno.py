# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for formula locator with contiguous formulas and array formulas."""

from __future__ import annotations

from plugin.calc.python.formula_locator_cache import locate_formula_origins
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc


@native_test
@with_native_doc("calc")
def test_locate_fill_down_ambiguous_and_array_formula_unique(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)

    # 1. Fill A1:A3 with the same =PY() formula -> locate returns every fill-down cell
    code_fill = "result = 10"
    formula_fill = f'=PY("{code_fill}")'
    for r in range(3):
        sheet.getCellByPosition(0, r).setFormula(formula_fill)

    located_fill = locate_formula_origins(doc, code_fill)
    assert [(o.row, o.col) for o in located_fill] == [(0, 0), (1, 0), (2, 0)], located_fill

    # 2. Enter an array formula over A5:B6 -> locate must return top-left A5 (col=0, row=4)
    code_arr = "result = [[1, 2], [3, 4]]"
    formula_arr = f'=PY("{code_arr}")'
    arr_range = sheet.getCellRangeByPosition(0, 4, 1, 5)
    arr_range.setArrayFormula(formula_arr)

    located_arr = locate_formula_origins(doc, code_arr)
    assert len(located_arr) == 1, located_arr
    assert (located_arr[0].row, located_arr[0].col) == (4, 0)


@native_test
@with_native_doc("calc")
def test_locate_split_array_formula_is_one_origin(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)

    # One-row array A1:B1 plus =1+1 in A2. queryContentCells returns A1:A2 and B1
    # (ScMarkData::FillRangeListWithMarks, sc/source/core/data/markdata.cxx:397-411).
    code_row = "result = [10, 20]"
    sheet.getCellRangeByPosition(0, 0, 1, 0).setArrayFormula(f'=PY("{code_row}")')
    sheet.getCellByPosition(0, 1).setFormula("=1+1")
    located_row = locate_formula_origins(doc, code_row)
    assert [(o.row, o.col) for o in located_row] == [(0, 0)], located_row

    # Two-row array D1:E2 plus =1+1 in D3. queryContentCells returns D1:D3 and E1:E2.
    code_block = "result = [[1, 2], [3, 4]]"
    sheet.getCellRangeByPosition(3, 0, 4, 1).setArrayFormula(f'=PY("{code_block}")')
    sheet.getCellByPosition(3, 2).setFormula("=1+1")
    located_block = locate_formula_origins(doc, code_block)
    assert [(o.row, o.col) for o in located_block] == [(0, 3)], located_block
