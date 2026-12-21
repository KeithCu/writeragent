"""TRUNC with digits (ScTrunc) and ISO.CEILING (ScCeil_Precise), interpr1.cxx and interpr2.cxx.
Expected values are from LibreOffice 26.8.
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
        ("=TRUNC(2.324;2)", 2.32),
        ("=TRUNC(-2.324;2)", -2.32),
        ("=TRUNC(234.23423;-2)", 200.0),
        ("=TRUNC(234.23423;-1.7)", 230.0),
        ("=TRUNC(2.324;1.7)", 2.3),
        ("=TRUNC(1.15;2)", 1.15),
        ("=TRUNC(5.000000000007;15)", 5.000000000007),
        ("=TRUNC(5.000000000007;2)", 5.0),
        ('=TRUNC("2.5";0)', 2.0),
        ('=TRUNC(2.324;"1")', 2.3),
        ("=ISO.CEILING(2.5)", 3.0),
        ("=ISO.CEILING(-2.5)", -2.0),
        ("=ISO.CEILING(2.5;1.3)", 2.6),
        ("=ISO.CEILING(2.5;-2.2)", 4.4),
        ("=ISO.CEILING(-7;-2.2)", -6.6000000000000005),
        ("=ISO.CEILING(213.33;0)", 0.0),
        ('=ISO.CEILING("3";2)', 4.0),
        ("=ISO.CEILING(TRUE();1.3)", 1.3),
        # The text TRUE is 1, and a result past the largest double is #NUM!.
        ('=ISO.CEILING("TRUE";1)', 1.0),
        ('=TRUNC("TRUE";0)', 1.0),
        ("=ISO.CEILING(1E308;9E307)", 503),
        ("=ISO.CEILING(EXP(1000);1)", 503),
    ],
)
def test_trunc_and_iso_ceiling_match_calc(formula, expected):
    check(run(formula), expected)


def test_trunc_and_iso_ceiling_of_cells():
    assert run("=TRUNC(A1;1)", CalcRange([[-3.789]])) == -3.7
    # A blank cell is 0.
    assert run("=ISO.CEILING(A1;2)", CalcRange([[0]])) == 0.0
