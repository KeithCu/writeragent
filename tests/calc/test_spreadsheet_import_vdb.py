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
    ],
)
def test_vdb_matches_calc(formula, expected):
    check(run(formula), expected)


def test_vdb_of_cells():
    assert run("=VDB(A1;B1;10;0;1)", [CalcRange([[2400.0]]), CalcRange([[300.0]])]) == 480.0
