"""COUNT, COUNTA and PRODUCT read their arguments as Calc does (ScCount, ScCount2 and ScProduct,
interpr6.cxx). Expected values are from LibreOffice 26.8.

H1:H6 hold 1, "x", the text TRUE, =TRUE(), an empty cell and ="". In =PY() the text TRUE
arrives as a logical, =TRUE() as 1, and the last two as None.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.calc.spreadsheet_import.translate import translate_formula
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_util import nan_error_code

H = CalcRange([[1], ["x"], [True], [1], [None], [None]])
EMPTY = CalcRange([[None]])


def run(formula: str, data=None):
    res = translate_formula(formula, "Z1")
    assert res.ok, res.reason
    return eval(res.code, {"calc": calc, "np": np, "math": math, "data": data})


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        # A reference counts its number cells only.
        ("=COUNT(H1:H6)", H, 2),
        ("=COUNT(H1:H6;I1)", [H, CalcRange([[2]])], 3),
        # An empty single cell is passed as H5:H5, so it is not a 0.
        ("=COUNT(H5)", EMPTY, 0),
        ("=COUNT(H3)", CalcRange([[True]]), 0),
        ("=COUNT(H4)", CalcRange([[1]]), 1),
        # A computed value counts when it is a number, a logical or numeric text; an error does not.
        ('=COUNT(TRUE();"1";"x";1)', None, 3),
        ('=COUNT("TRUE")', None, 1),
        ('=COUNT(" 2 ")', None, 1),
        ("=COUNT(1/0;2)", None, 1),
        ('=COUNT(1;"x";NA())', None, 1),
        # COUNTA counts every non-empty cell and every computed value, even "" or an error.
        ("=COUNTA(H1:H5)", CalcRange([[1], ["x"], [True], [1], [None]]), 4),
        ('=COUNTA("";1)', None, 2),
        ("=COUNTA(1/0)", None, 1),
        ("=COUNTA(H5)", EMPTY, 0),
        # PRODUCT multiplies the numbers; text and blanks in a reference are skipped.
        ("=PRODUCT(H1:H6)", H, 1),
        ("=PRODUCT(H1:H4;3)", CalcRange([[1], ["x"], [True], [1]]), 3),
        ("=PRODUCT(H5;2)", EMPTY, 2),
        ("=PRODUCT(H3;2)", CalcRange([[True]]), 2),
        ("=PRODUCT(TRUE();3)", None, 3),
        # With no number at all the product is 0.
        ("=PRODUCT(H2:H3)", CalcRange([["x"], [True]]), 0),
        ("=PRODUCT(H5)", EMPTY, 0),
    ],
)
def test_count_and_product_match_calc(formula, data, expected):
    assert run(formula, data) == expected


def test_product_returns_the_leftmost_error():
    assert nan_error_code(run("=PRODUCT(1/0;NA())")) == 532


def test_product_overflow_is_num():
    assert nan_error_code(run("=PRODUCT(1E200;1E200)")) == 503


@pytest.mark.parametrize(
    "formula",
    [
        # Calc converts a direct text argument by the document's conversion setting.
        '=PRODUCT("2";3)',
        # Outside an array formula Calc intersects H1:H6>0 with the formula's row first.
        "=COUNT(H1:H6>0)",
        "=COUNTA((A1:A3>0)*1)",
        # A named range may be one empty cell, which would arrive as 0.
        "=COUNT(Total)",
        # A range inside a function is intersected too.
        "=COUNT(ABS(A1:A3))",
        "=COUNT(IF(TRUE();A1:A3>0;0))",
        # INDEX returns a reference, and COUNTA does not count an empty cell it returns.
        "=COUNTA(INDEX(A1:A2;1))",
    ],
)
def test_shapes_that_stay_native(formula):
    assert not translate_formula(formula, "Z1").ok


def test_single_cells_are_passed_as_one_cell_ranges():
    res = translate_formula("=PRODUCT(A1;B2)", "Z1")
    assert res.data_ranges == ["A1:A1", "B2:B2"]


def test_count_skips_number_text_that_overflows():
    # "1e999" is not a finite number, so COUNT does not count it.
    assert calc.count("1e999", 2) == 1.0


def test_count_of_a_computed_single_cell_still_converts():
    assert translate_formula("=COUNT(A1*2;3)", "Z1").ok
