"""VDB (ScVDB, interpr2.cxx): declining balance that switches to straight line, with partial
periods. Expected values are from LibreOffice 26.8.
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
        assert math.isnan(float(got))
        assert nan_error_code(float(got)) == expected
    else:
        assert float(got) == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("=VDB(2400;300;10;0;0.3234;1.5)", 116.424),
        ("=VDB(2400;300;10;0;0.3234;2.5)", 194.04000000000002),
        ("=VDB(35000;7500;36;10;20;2)", 8603.802453723974),
        ("=VDB(2400;300;10;0;1)", 480.0),
        ("=VDB(2400;300;10;6;10)", 329.1456000000003),
        ("=VDB(2400;300;10;0;10;2;1)", 2100.0),
        ("=VDB(2400;300;10;3;7;1.5;1)", 704.5149881250001),
        ("=VDB(2400;300;10;3;7;1.5;0)", 720.030871875),
        # The text TRUE or FALSE is 1 or 0, as in Calc.
        ('=VDB(2400;300;10;3;7;1.5;"FALSE")', 720.030871875),
        ("=VDB(2400;300;10;0;0.875;1.5)", 315.0),
        ("=VDB(1000;0;5;2.5;3.7)", 147.6),
        ("=VDB(1000;100;5.5;0;5.5)", 900.0),
        ('=VDB("1000";0;5;0;1)', 400.0),
        ("=VDB(2400;300;10;8;20)", 502),
        ("=VDB(2400;300;10;5;4)", 502),
        ("=VDB(2400;3000;10;0;1)", 502),
        ("=VDB(2400;300;10;-1;1)", 502),
        ("=VDB(2400;300;10;0;1;0)", 502),
        ('=VDB(1000;0;5;0;1;2;"x")', 519),
        # A quoted text that spells an error is text in every argument, so it is #VALUE!.
        ('=VDB("#N/A";0;5;0;1)', 519),
        ('=VDB(1000;"#N/A";5;0;1)', 519),
        ('=VDB(1000;0;"Err:502";0;1)', 519),
        ('=VDB(1000;0;5;"#N/A";1)', 519),
        ('=VDB(1000;0;5;0;"#REF!")', 519),
        ('=VDB(1000;0;5;0;1;"#DIV/0!")', 519),
        ('=VDB(1000;0;5;0;1;2;"#N/A")', 519),
        ('=IFNA(VDB(1000;0;5;0;1;2;"#N/A");123)', 519),
        # Calc pops the arguments last first and keeps the first error set, so the last
        # argument's error wins over the #VALUE! of an earlier text argument.
        ('=VDB("x";0;5;0;1;2;NA())', 32767),
        ('=VDB("x";0;5;0;1;NA())', 32767),
        ('=VDB(NA();0;5;0;1;2;"x")', 32767),
        # A bound that rounds to a whole period is that whole period (rtl::math::approxEqual).
        ('=VDB(1E15;0;5;1.000000000000004;1.000000000000004)', 0.0),
        ('=VDB(1E15;0;5;1.000000000000004;2)', 240000000000000.0),
        ('=VDB(1E15;0;5;0;1.000000000000004)', 400000000000000.0),
    ],
)
def test_vdb_matches_calc(formula, expected):
    check(run(formula), expected)


def test_vdb_error_in_cell_still_propagates():
    # Only a quoted text is wrapped; an error in a cell keeps its error.
    got = run('=VDB(1000;0;5;0;1;2;A1)', [CalcRange([["#N/A"]])])
    assert nan_error_code(float(np.asarray(got).ravel()[0])) == 32767


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        # An infinite result is #NUM! (a plain NaN), which IFERROR replaces.
        ("=VDB(1E308;-1E308;1;0;1)", "#NUM!"),
        ("=IFERROR(VDB(1E308;-1E308;1;0;1);-1)", -1.0),
    ],
)
def test_vdb_infinite_result_is_num(formula, expected):
    got = run(formula)
    if expected == "#NUM!":
        assert math.isnan(float(got)) and nan_error_code(float(got)) == 0
    else:
        check(got, expected)


def test_vdb_of_cells():
    assert run("=VDB(A1;B1;10;0;1)", [CalcRange([[2400.0]]), CalcRange([[300.0]])]) == 480.0


@pytest.mark.parametrize(
    "formula",
    [
        # A quoted "#N/A" in an IF or CHOOSE branch is text too, so VDB gives #VALUE!, not #N/A.
        '=VDB(IF(TRUE();"#N/A";"x");0;5;0;1)',
        '=VDB(IF(FALSE();"x";"#N/A");0;5;0;1)',
        '=VDB(CHOOSE(1;"#N/A";"x");0;5;0;1)',
        '=VDB(IF(TRUE();IF(TRUE();"#N/A";1);"x");0;5;0;1)',
        '=VDB(IFERROR("#N/A";1);0;5;0;1)',
        '=VDB(1000;IF(TRUE();"#REF!";1);5;0;1)',
    ],
)
def test_vdb_error_spelled_text_in_branch_is_value(formula):
    check(run(formula), 519)


def test_vdb_real_na_in_branch_stays_na():
    check(run('=VDB(IF(TRUE();NA();1);0;5;0;1)'), 32767)
