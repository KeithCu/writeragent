"""CEILING.XCL and FLOOR.XCL: the Excel CEILING and FLOOR an .xlsx opens with (ScCeil_MS and
ScFloor_MS, interpr2.cxx). Expected values are from LibreOffice 26.8.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.calc.spreadsheet_import.translate import translate_formula
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_util import nan_error_code


def run(formula: str, data=None):
    res = translate_formula(formula, "Z1")
    assert res.ok, res.reason
    locs = {"data": [] if data is None else data, "np": np, "calc": calc, "math": math}
    exec(f"result = {res.code}", locs)
    return locs["result"]


def check(got, expected):
    if isinstance(expected, int) and expected >= 500:
        assert nan_error_code(float(got)) == expected
    else:
        assert float(got) == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("=CEILING.XCL(2.5;2)", 4.0),
        ("=CEILING.XCL(-2.5;2)", -2.0),
        ("=CEILING.XCL(-2.5;-2)", -4.0),
        ("=CEILING.XCL(2.5;-2)", 502),
        ("=CEILING.XCL(2.5;0)", 0.0),
        ("=CEILING.XCL(10.123456;0.23)", 10.35),
        ("=CEILING.XCL(213.33;1)", 214.0),
        ('=CEILING.XCL("3";2)', 4.0),
        ("=CEILING.XCL(TRUE();0.23)", 1.15),
        ("=FLOOR.XCL(2.5;2)", 2.0),
        ("=FLOOR.XCL(-2.5;2)", -4.0),
        ("=FLOOR.XCL(-2.5;-2)", -2.0),
        ("=FLOOR.XCL(2.5;-2)", 502),
        ("=FLOOR.XCL(2.5;0)", 502),
        ("=FLOOR.XCL(0;0)", 0.0),
        # Calc tests the product: a positive one too small for a double is Err:502.
        ("=CEILING.XCL(1E-200;1E-200)", 502),
        ("=FLOOR.XCL(1E-200;1E-200)", 502),
        ("=CEILING.XCL(-1E-200;-1E-200)", -1e-200),
        # EXP(1000) overflows to infinity in Python; Calc shows #NUM!.
        ("=CEILING.XCL(EXP(1000);0)", 503),
        ("=FLOOR.XCL(0;EXP(1000))", 503),
        ("=FLOOR.XCL(10.123456;0.23)", 10.120000000000001),
        # A rounded result past the largest double is #NUM!, not infinity.
        ("=CEILING.XCL(1E308;9E307)", 503),
        ("=FLOOR.XCL(-1E308;9E307)", 503),
        # The text TRUE or FALSE is 1 or 0.
        ('=CEILING.XCL("TRUE";1)', 1.0),
        ('=FLOOR.XCL("FALSE";1)', 0.0),
    ],
)
def test_ceiling_and_floor_xcl_match_calc(formula, expected):
    check(run(formula), expected)


def test_ceiling_xcl_of_a_cell():
    assert run("=CEILING.XCL(A1;0.5)", CalcRange([[1.2]])) == 1.5
    # A blank cell is 0.
    assert run("=FLOOR.XCL(A1;2)", CalcRange([[0]])) == 0.0
