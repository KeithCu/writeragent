"""SUM follows Calc (ScSum / IterateParameters in interpr6.cxx).

Cells reach =PY() as int or float for a number (a TRUE() cell is 1), str for text, bool for
the text TRUE or FALSE, and None for a blank or "" (checked in LibreOffice 26.8). SUM adds the
numbers and skips the rest. A logical argument or a computed comparison counts TRUE as 1. A
direct text argument stays native, because Calc converts it by the document's setting.
"""

from __future__ import annotations

import math
import time

import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.calc.spreadsheet_import.translate import translate_formula
from tests.calc.import_data import with_blank_flags
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_util import NA_NAN, nan_error_code


def run(formula: str, data=None):
    res = translate_formula(formula, "Z1")
    assert res.ok, res.reason
    locs = {"data": with_blank_flags(res, [] if data is None else data), "np": np, "calc": calc, "math": math}
    exec(f"result = {res.code}", locs)
    return locs["result"]


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        # B1 =TRUE(), B2 ="TRUE", B3 '5, B4 2.5, B5 ="", B6 blank: Calc gives 3.5.
        pytest.param("=SUM(A1:A6)", CalcRange([[1], [True], ["5"], [2.5], [None], [None]]), 3.5, id="range_skips_text_and_blanks"),
        pytest.param("=SUM(A1)", CalcRange([[1]]), 1.0, id="true_formula_cell_counts"),
        pytest.param("=SUM(A1)", CalcRange([[True]]), 0.0, id="text_true_cell_is_skipped"),
        pytest.param("=SUM(A1)", CalcRange([["5"]]), 0.0, id="numeric_text_cell_is_skipped"),
        pytest.param("=SUM(A1)", CalcRange([[0]]), 0.0, id="blank_cell"),
        pytest.param("=SUM(TRUE();2)", None, 3.0, id="logical_argument_counts"),
        pytest.param("=SUM(A1:A3>0)", CalcRange([[1.0], [-1.0], [2.0]]), 2.0, id="comparison_array_counts"),
        pytest.param("=SUM(A1:A3*2)", CalcRange([[1.0], [None], [2.0]]), 6.0, id="arithmetic_array"),
        pytest.param("=SUM(0.1;0.2;0.3)", None, 0.6, id="compensated_sum"),
        # Probed in LibreOffice 26.8.
        pytest.param("=SUM(IF(A1>0;TRUE();FALSE()))", CalcRange([[1.0]]), 1.0, id="logical_if_counts"),
        pytest.param(
            "=SUM(A1:A3)", CalcRange([[1.0], [float("nan")], [2.0]]), 3.0, id="plain_nan_blank_in_a_numeric_range"
        ),
    ],
)
def test_sum_matches_calc(formula, data, expected):
    assert float(run(formula, data)) == expected


def test_sum_returns_a_computed_error():
    assert nan_error_code(calc.sum_(np.array([1.0, NA_NAN]))) == nan_error_code(NA_NAN)


def test_sum_overflow_is_an_error():
    assert math.isnan(calc.sum_(CalcRange([[1e308], [1e308]])))


def test_sum_returns_the_leftmost_error():
    # SUM(NA();ROUND("abc";1)) is #N/A in Calc, so IFNA around it is 0.
    assert nan_error_code(run('=SUM(NA();ROUND("abc";1))')) == nan_error_code(NA_NAN)


def test_sum_keeps_a_computed_error_token():
    # SUM(INDEX(A1:A2;3);1) is #REF! in Calc; calc.index returns the token.
    assert nan_error_code(run("=SUM(INDEX(A1:A2;3);1)", CalcRange([[1.0], [2.0]]))) == 524
    # Text in a cell is text, even when it spells an error.
    assert calc.sum_(CalcRange([["#REF!"], [2.0]])) == 2.0


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        # Probed in LibreOffice 26.8 (A1=1, B1="txt", E1=7).
        pytest.param("=SUM(IF(A1>0;TRUE();2))", CalcRange([[1.0]]), 1.0, id="mixed_if_selects_true"),
        pytest.param("=SUM(IF(A1>0;TRUE();0))", CalcRange([[1.0]]), 1.0, id="mixed_if_true_or_zero"),
        pytest.param("=SUM(IF(A1>0;TRUE();2))", CalcRange([[0.0]]), 2.0, id="mixed_if_selects_number"),
        pytest.param(
            "=SUM(VLOOKUP(1;A1:E1;5;0))", CalcRange([[1.0, "txt", "#REF!", None, 7.0]]), 7.0, id="lookup_number"
        ),
        pytest.param("=SUM(INDEX(A1:B1;1;2))", CalcRange([[1.0, "txt"]]), 0.0, id="index_is_a_reference"),
        pytest.param("=SUM(IF(A1>0;B1;0))", [CalcRange([[1.0]]), CalcRange([["txt"]])], 0.0, id="if_of_a_reference"),
    ],
)
def test_sum_tells_references_from_computed_values(formula, data, expected):
    assert float(run(formula, data)) == expected


@pytest.mark.parametrize(
    ("formula", "data"),
    [
        # Computed text is #VALUE! in Calc; text reached through a reference is skipped.
        pytest.param("=SUM(BASE(10;2))", None, id="text_function"),
        pytest.param("=SUM(LEFT(A1;1))", CalcRange([["x"]]), id="left"),
        pytest.param('=SUM(A1&"1")', CalcRange([[1]]), id="join"),
        pytest.param('=SUM(IF(A1>0;"x";0))', CalcRange([[1.0]]), id="if_text_branch"),
        pytest.param("=SUM(VLOOKUP(1;A1:B1;2;0))", CalcRange([[1.0, "txt"]]), id="lookup_text"),
    ],
)
def test_sum_of_computed_text_is_value_error(formula, data):
    assert nan_error_code(run(formula, data)) == 519


def test_sum_text_in_a_one_cell_reference_is_skipped():
    # A cell holding the text "#REF!" is text, not an error: SUM(C1) is 0 in Calc.
    assert calc.sum_(CalcRange([["#REF!"]])) == 0.0
    assert run("=SUM(C1;A1)", [CalcRange([["#REF!"]]), CalcRange([[1.0]])]) == 1.0


def test_sum_keeps_the_leftmost_error_when_an_argument_raises():
    # IFNA(SUM(NA();1/0);0) is 0 in Calc: SUM's error is #N/A, not #DIV/0!.
    assert run("=IFNA(SUM(NA();1/0);0)") == 0
    assert nan_error_code(run("=SUM(1/0;NA())")) == 532


def test_sum_keeps_the_leftmost_error_when_a_function_raises():
    # LEFT("x";"bad") raises in Python; Calc's SUM still returns its leftmost error.
    assert nan_error_code(run('=SUM(NA();LEFT("x";"bad"))')) == nan_error_code(NA_NAN)
    assert nan_error_code(run('=SUM(1/0;LEFT("x";"bad"))')) == 532
    assert run('=IFNA(SUM(NA();INDEX(A1:A2;1/0));0)', CalcRange([[1.0], [2.0]])) == 0


def test_sum_of_a_quoted_error_spelling_is_text():
    # "#N/A" in quotes is text: SUM gives #VALUE!, so IFNA does not catch it (LibreOffice 26.8).
    assert nan_error_code(run('=SUM(IF(A1>0;"#N/A";0))', CalcRange([[1]]))) == 519
    assert nan_error_code(run('=IFNA(SUM(IF(A1>0;"#N/A";0));5)', CalcRange([[1]]))) == 519
    assert nan_error_code(run("=SUM(IF(A1>0;NA();0))", CalcRange([[1]]))) == nan_error_code(NA_NAN)


def test_sum_of_an_index_among_several_arguments_skips_its_text():
    assert run("=SUM(INDEX(A1:B1;1;2);2)", CalcRange([[1.0, "txt"]])) == 2.0


# B1 '5 (text). Calc: SUM(IF(A1>0;"x";B1)) is #VALUE! when "x" is taken and 0 when B1 is.
@pytest.mark.parametrize("formula", ['=SUM("3";A1:A3)', '=SUM(IFERROR(A1;"none"))', '=SUM(IF(A1>0;"x";B1))', '=SUM(IF(A1>0;B1;TRUE()))'])
def test_sum_of_text_arguments_stays_native(formula):
    assert not translate_formula(formula, "Z1").ok


def test_sum_of_a_large_range_is_fast():
    big = CalcRange([[float(i)] for i in range(200_000)])
    start = time.perf_counter()
    assert calc.sum_(big) == float(sum(range(200_000)))
    assert time.perf_counter() - start < 1.0
