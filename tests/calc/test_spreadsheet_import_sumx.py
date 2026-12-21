"""SUMX2MY2, SUMX2PY2 and SUMXMY2 (interpr5.cxx). Expected values are from LibreOffice 26.8.

A1:A4 = 1, 2, "t", 4 and B1:B4 = 3, blank, 5, =TRUE() (which arrives as 1).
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


A = CalcRange([[1], [2], ["t"], [4]])
B = CalcRange([[3], [None], [5], [1]])
C = CalcRange([[1], [2], [3]])
D3 = CalcRange([[2], [4], [6]])
D4 = CalcRange([[2], [4], [6], [8]])


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        # Only pairs where both cells are numbers count.
        ("=SUMX2MY2(A1:A4;B1:B4)", [A, B], 7.0),
        ("=SUMX2PY2(A1:A4;B1:B4)", [A, B], 27.0),
        ("=SUMX2MY2(C1:C3;D1:D3)", [C, D3], -42.0),
        ("=SUMX2PY2(C1:C3;D1:D3)", [C, D3], 70.0),
        ("=SUMXMY2(C1:C3;D1:D3)", [C, D3], 14.0),
        # SUMXMY2 subtracts first: text is #VALUE!, a blank is 0, numeric text and the text TRUE count.
        ("=SUMXMY2(A1:A4;B1:B4)", [A, B], 519),
        ("=SUMXMY2(J1:J3;D1:D3)", [CalcRange([[1], [None], [3]]), D3], 26.0),
        ("=SUMXMY2(K1:K3;D1:D3)", [CalcRange([[1], [True], [3]]), D3], 19.0),
        ("=SUMXMY2(L1:L3;D1:D3)", [CalcRange([[1], ["5"], [3]]), D3], 11.0),
        ("=SUMX2PY2(K1:K3;D1:D3)", [CalcRange([[1], [True], [3]]), D3], 50.0),
        # The two arguments must have the same rows and columns.
        ("=SUMX2MY2(C1:C3;D1:D4)", [C, D4], 519),
        ("=SUMXMY2(A1:A2;A1:B1)", [CalcRange([[1], [2]]), CalcRange([[1, 3]])], 519),
        ("=SUMX2MY2(A1:B2;D1:E2)", [CalcRange([[1, 3], [2, None]]), CalcRange([[2, 1], [4, 1]])], -7.0),
        # The text "#REF!" in a cell is text, not an error: that pair is skipped.
        ("=SUMX2PY2(H1:H2;I1:I2)", [CalcRange([["#REF!"], [2]]), CalcRange([[1], [3]])], 13.0),
        ("=SUMX2MY2(H1:H2;I1:I2)", [CalcRange([["#REF!"], [2]]), CalcRange([[1], [3]])], -5.0),
        ("=SUMXMY2(H1:H2;I1:I2)", [CalcRange([["#REF!"], [2]]), CalcRange([[1], [3]])], 519),
        # Squares past the largest double are #NUM!, and IFNA keeps it.
        ("=SUMX2PY2(J1:J2;J1:J2)", [CalcRange([[1e308], [1e308]]), CalcRange([[1e308], [1e308]])], 503),
        ("=IFNA(SUMX2PY2(J1:J2;J1:J2);0)", [CalcRange([[1e308], [1e308]]), CalcRange([[1e308], [1e308]])], 503),
        ("=SUMX2MY2(J1:J2;K1:K2)", [CalcRange([[1e200], [0]]), CalcRange([[0], [1e200]])], 503),
    ],
)
def test_sumx_functions_match_calc(formula, data, expected):
    check(run(formula, data), expected)


def test_sumx_of_numbers():
    check(run("=SUMX2MY2(2;3)"), -5.0)
    check(run("=SUMX2PY2(2;3)"), 13.0)
    check(run("=SUMXMY2(2;3)"), 1.0)
    # A computed TRUE is the number 1.
    check(run("=SUMX2MY2(TRUE();2)"), -3.0)
