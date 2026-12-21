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
        ("=SUMX2PY2(J1:J2;J1:J2)", CalcRange([[1e308], [1e308]]), 503),
        ("=IFNA(SUMX2PY2(J1:J2;J1:J2);0)", CalcRange([[1e308], [1e308]]), 503),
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


K = CalcRange([[1], [True], [3]])
H = CalcRange([["#REF!"], [2]])
I2 = CalcRange([[1], [3]])


def test_sumx_single_blank_cell_is_passed_as_a_range():
    # An empty single cell arrives as 0, so it is passed as A1:A1, where it arrives as None.
    for formula in ("=SUMX2MY2(A1;B1)", "=SUMX2PY2(A1;B1)"):
        res = translate_formula(formula, "Z1")
        assert res.ok, res.reason
        assert res.data_ranges == ["A1:A1", "B1:B1"]
    # An empty A1 is not a number, so Calc drops the pair.
    check(run("=SUMX2PY2(A1;B1)", [CalcRange([[None]]), CalcRange([[3]])]), 0.0)
    check(run("=SUMX2MY2(A1;B1)", [CalcRange([[None]]), CalcRange([[3]])]), 0.0)
    # A cell holding the text TRUE is text, not 1.
    check(run("=SUMX2PY2(A1;B1)", [CalcRange([[True]]), CalcRange([[3]])]), 0.0)
    # SUMXMY2 counts an empty cell as 0, so its single cells stay as they are.
    assert translate_formula("=SUMXMY2(A1;B1)", "Z1").data_ranges == ["A1", "B1"]
    # A named range may be one empty cell, which arrives as 0, so it stays native.
    assert not translate_formula("=SUMX2PY2(MyName;B1)", "Z1").ok
    # IF passes a single cell as the cell, so that stays native too.
    assert not translate_formula("=SUMX2PY2(IF(TRUE();K2;D1:D3);D1:D3)", "Z1").ok


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        # INDEX returns a reference, so a cell holding the text TRUE stays text.
        ("=SUMX2PY2(INDEX(K1:K3;0;1);D1:D3)", [K, D3], 50.0),
        ("=SUMX2MY2(INDEX(K1:K3;0;1);D1:D3)", [K, D3], -30.0),
        ("=SUMXMY2(INDEX(K1:K3;0;1);D1:D3)", [K, D3], 19.0),
        ("=SUMX2PY2(INDEX(K1:K3;2;1);D2)", [K, CalcRange([[4]])], 0.0),
        # The text "#REF!" in a cell is text, not an error.
        ("=SUMX2PY2(INDEX(H1:H2;0;1);I1:I2)", [H, I2], 13.0),
        ("=SUMX2MY2(INDEX(H1:H2;0;1);I1:I2)", [H, I2], -5.0),
        ("=SUMXMY2(INDEX(H1:H2;0;1);I1:I2)", [H, I2], 519),
        # INDEX out of bounds is #REF!.
        ("=SUMX2PY2(INDEX(K1:K3;4;1);D2)", [K, CalcRange([[4]])], "#REF!"),
        # A computed value is not a reference: adding 0 turns the text TRUE into 1.
        ("=SUMX2PY2(K1:K3+0;D1:D3)", [K, D3], 67.0),
        # The text TRUE and FALSE are 1 and 0 in SUMXMY2.
        ('=SUMXMY2("TRUE";2)', None, 1.0),
        ('=SUMXMY2("FALSE";2)', None, 4.0),
        ('=SUMXMY2("true ";2)', None, 1.0),
        ('=SUMXMY2("x";2)', None, 519),
    ],
)
def test_sumx_reference_cells_and_logical_text(formula, data, expected):
    got = run(formula, data)
    if isinstance(expected, str):
        assert got == expected
    else:
        check(got, expected)


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        # INDEX of a computed array returns computed values, not a reference: TRUE and FALSE are 1 and 0.
        ("=SUMX2PY2(INDEX(A1:A2>0;0;1);B1:B2)", [CalcRange([[1], [0]]), CalcRange([[2], [3]])], 14.0),
        ("=SUMX2MY2(INDEX(A1:A2>0;0;1);B1:B2)", [CalcRange([[1], [0]]), CalcRange([[2], [3]])], -12.0),
        ("=SUMXMY2(INDEX(A1:A2>0;0;1);B1:B2)", [CalcRange([[1], [0]]), CalcRange([[2], [3]])], 10.0),
        ("=SUMX2PY2(INDEX(A1:A2*2;0;1);B1:B2)", [CalcRange([[1], [0]]), CalcRange([[2], [3]])], 17.0),
        ("=SUMX2PY2(IF(TRUE();INDEX(A1:A2>0;0;1);B1:B2);B1:B2)", [CalcRange([[1], [0]]), CalcRange([[2], [3]])], 14.0),
        ("=SUMX2PY2(INDEX(A1:A2>0;1;1);B1)", [CalcRange([[1], [0]]), CalcRange([[2]])], 5.0),
        # INDEX of a parenthesized range is still a reference.
        ("=SUMX2PY2(INDEX((K1:K3);0;1);D1:D3)", [K, D3], 50.0),
        # One cell from INDEX that holds the text "#REF!" is text, not an error.
        ("=SUMX2PY2(INDEX(H1:H2;1;1);I1)", [H, CalcRange([[1]])], 0.0),
        ("=SUMX2MY2(INDEX(H1:H2;1;1);I1)", [H, CalcRange([[1]])], 0.0),
        ("=SUMXMY2(INDEX(H1:H2;1;1);I1)", [H, CalcRange([[1]])], 519),
        # INDEX out of bounds is still #REF!.
        ("=SUMX2PY2(INDEX(H1:H2;5;1);I1)", [H, CalcRange([[1]])], "#REF!"),
        ("=INDEX(H1:H2;5;1)", H, "#REF!"),
    ],
)
def test_sumx_index_of_computed_array_and_single_text_cell(formula, data, expected):
    got = run(formula, data)
    if isinstance(expected, str):
        assert got == expected
    else:
        check(got, expected)
