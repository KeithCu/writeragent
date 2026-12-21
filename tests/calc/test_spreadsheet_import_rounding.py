"""ROUND/ROUNDUP/ROUNDDOWN and ODF CEILING/FLOOR follow Calc (ScRound, ScCeil, ScFloor in interpr2.cxx).

Calc rounds the 15-significant-digit value it shows, so 2.675 rounds to 2.68 and 0.1+0.2
rounds up to 0.3, not 0.4. ODF CEILING/FLOOR give 0 for a zero value or significance,
Err:502 for opposite signs, and round a negative value toward zero unless mode is non-zero.
Expected values were checked in LibreOffice 26.8.
"""

from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.calc.spreadsheet_import.translate import translate_formula
from plugin.calc.spreadsheet_import.vectorize import is_elementwise_code
from plugin.scripting.venv.calc_functions_util import nan_error_code


def run(formula: str, data=None):
    res = translate_formula(formula, "A1")
    assert res.ok, res.reason
    locs = {"data": [] if data is None else data, "np": np, "calc": calc, "math": math, "dt": dt}
    exec(f"result = {res.code}", locs)
    return locs["result"]


def err(value) -> int | None:
    if isinstance(value, float) and math.isnan(value):
        return nan_error_code(value)
    return None


@pytest.mark.parametrize(
    "formula, expected",
    [
        pytest.param("=ROUND(2.675;2)", 2.68, id="round_shown_value_half_up"),
        pytest.param("=ROUND(1.005;2)", 1.01, id="round_1_005"),
        pytest.param("=ROUND(-2.5;0)", -3.0, id="round_half_away_from_zero"),
        pytest.param("=ROUND(1234.5;-2)", 1200.0, id="round_negative_places"),
        pytest.param("=ROUND(2.5;0.9)", 3.0, id="round_places_truncated"),
        pytest.param("=ROUND(3.0000000000000004;15)", 3.0, id="round_past_15_digits"),
        pytest.param("=ROUNDUP(0.1+0.2;1)", 0.3, id="roundup_shown_value"),
        pytest.param("=ROUNDUP(-1.21;1)", -1.3, id="roundup_away_from_zero"),
        pytest.param("=ROUNDDOWN(-1.29;1)", -1.2, id="rounddown_toward_zero"),
        pytest.param("=ROUNDDOWN(0.7*3;1)", 2.1, id="rounddown_shown_value"),
        pytest.param("=CEILING(-11;-2)", -10.0, id="ceiling_both_negative"),
        pytest.param("=CEILING(-2.5;-2)", -2.0, id="ceiling_negative_toward_zero"),
        pytest.param("=CEILING(-2.5;-2;1)", -4.0, id="ceiling_negative_mode_away"),
        pytest.param("=CEILING(5;0)", 0.0, id="ceiling_zero_significance"),
        pytest.param("=CEILING(4.2)", 5.0, id="ceiling_one_arg"),
        pytest.param("=CEILING(0.1*3;0.1)", 0.3, id="ceiling_shown_quotient"),
        pytest.param("=FLOOR(-11;-2)", -12.0, id="floor_both_negative"),
        pytest.param("=FLOOR(-2.5;-2)", -4.0, id="floor_negative_away_from_zero"),
        pytest.param("=FLOOR(-2.5;-2;1)", -2.0, id="floor_negative_mode_toward_zero"),
        pytest.param("=FLOOR(5;0)", 0.0, id="floor_zero_significance"),
        pytest.param("=FLOOR(4.7)", 4.0, id="floor_one_arg"),
        pytest.param('=ROUND("1.25";1)', 1.3, id="round_numeric_text"),
        pytest.param('=ROUND("TRUE";0)', 1.0, id="round_logical_text_true"),
        pytest.param('=ROUND("FALSE";0)', 0.0, id="round_logical_text_false"),
    ],
)
def test_rounding_matches_calc(formula, expected):
    assert run(formula) == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize(
    "formula, code",
    [
        pytest.param("=CEILING(-2.5;2)", 502, id="ceiling_opposite_signs"),
        pytest.param("=CEILING(2.5;-2;1)", 502, id="ceiling_opposite_signs_mode"),
        pytest.param("=FLOOR(2.5;-2)", 502, id="floor_opposite_signs"),
        pytest.param('=ROUND("abc";1)', 519, id="round_text_is_value_error"),
        pytest.param('=CEILING("x";1)', 519, id="ceiling_text_is_value_error"),
    ],
)
def test_rounding_errors_match_calc(formula, code):
    assert err(run(formula)) == code


def test_rounding_column_maps_each_row():
    out = run("=ROUND(A1:A4;2)", np.array([2.675, 1.005, None, -2.5], dtype=object))
    assert list(out) == [2.68, 1.01, 0.0, -2.5]


@pytest.mark.parametrize("name", ["round_", "roundup", "rounddown", "ceiling", "floor"])
def test_rounding_helpers_stay_vectorized(name):
    assert is_elementwise_code(f"calc.{name}(data, 2)")


@pytest.mark.parametrize(
    "formula, helper",
    [
        ("=ROUND(A1;2)", "calc.round_("),
        ("=ROUNDUP(A1;2)", "calc.roundup("),
        ("=ROUNDDOWN(A1;2)", "calc.rounddown("),
        ("=CEILING(A1;2)", "calc.ceiling("),
        ("=FLOOR(A1;2)", "calc.floor("),
    ],
)
def test_rounding_emits_calc_helper(formula, helper):
    res = translate_formula(formula, "A1")
    assert res.ok
    assert helper in res.code


def test_rounding_empty_text_cell_is_value_error():
    # A blank one-cell reference arrives as 0; =\"\" arrives as None and is #VALUE! in Calc.
    from plugin.scripting.calc_range import CalcRange

    assert err(calc.round_(CalcRange([[None]]), 1)) == 519
    assert err(calc.ceiling(CalcRange([[None]]), 1)) == 519
    assert calc.round_(CalcRange([[0]]), 1) == 0.0


def test_rounding_returns_the_error_inside_a_range():
    from plugin.scripting.calc_range import CalcRange
    from plugin.scripting.venv.calc_functions_util import NA_NAN

    rng = CalcRange([[1.5], [NA_NAN]])
    for fn in (calc.round_, calc.roundup, calc.rounddown, calc.ceiling, calc.floor):
        assert err(fn(rng)) == nan_error_code(NA_NAN)


def test_rounding_keeps_each_rows_error_in_a_computed_column():
    # A vectorized column passes arrays: one row's error must not change the other rows.
    nested = calc.round_(calc.ceiling(np.array([1.0, -1.0], dtype=object), 1), 2)
    assert list(np.asarray(nested).ravel()[:1]) == [1.0]
    assert err(float(np.asarray(nested).ravel()[1])) == 502
    with np.errstate(invalid="ignore"):
        rooted = calc.round_(np.sqrt(np.array([4.0, -1.0])), 2)
    assert float(rooted[0]) == 2.0
    assert math.isnan(float(rooted[1]))


@pytest.mark.parametrize(("text", "expected"), [("50%", 1.0), ("1,000", 1001.0)])
def test_ceiling_reads_numeric_text(text, expected):
    assert calc.ceiling(text, 1 if text == "50%" else 7) == expected


def test_ceiling_and_floor_read_a_blank_significance_as_zero():
    from plugin.scripting.calc_range import CalcRange

    for fn in (calc.ceiling, calc.floor):
        assert list(np.asarray(fn(5, CalcRange([[0], [None]]))).ravel()) == [0.0, 0.0]


def test_ceiling_and_floor_keep_mode_with_the_default_significance():
    assert calc.ceiling(-2.5, mode=1) == -3.0
    assert calc.floor(-2.5, mode=1) == -2.0


def test_opposite_tiny_signs_are_err502():
    assert err(calc.ceiling(1e-200, -1e-200)) == 502
    assert err(calc.floor(1e-200, -1e-200)) == 502


@pytest.mark.parametrize(
    "formula, expected",
    [
        # Values below come from LibreOffice 26.8.
        pytest.param("=ROUNDUP(8.06-8;2)", 0.06, id="roundup_12_digits_first"),
        pytest.param("=ROUNDUP(0.06000000000005;2)", 0.06, id="roundup_drops_13th_digit"),
        pytest.param("=ROUNDUP(0.0600000000005;2)", 0.07, id="roundup_keeps_12th_digit"),
        pytest.param("=ROUNDUP(600000.0000005;0)", 600000.0, id="roundup_large_drops_13th_digit"),
        pytest.param("=ROUNDUP(600000.000005;0)", 600001.0, id="roundup_large_keeps_12th_digit"),
        pytest.param("=ROUNDUP(0.0600000000000005;12)", 0.060000000001, id="roundup_12_places_skips"),
        pytest.param("=ROUNDUP(-8.06+8;2)", -0.07, id="roundup_negative_skips"),
        pytest.param("=ROUNDUP(5.000000000001)", 6.0, id="roundup_one_argument_skips"),
        pytest.param("=ROUNDUP(5.000000000007;0)", 5.0, id="roundup_cuts_not_rounds"),
        pytest.param("=ROUNDUP(5.000000000015;0)", 6.0, id="roundup_keeps_12_digits"),
        pytest.param("=ROUNDUP(1.15;11)", 1.15, id="roundup_shown_value_first"),
        pytest.param("=ROUNDDOWN(5.9999999999995;0)", 5.0, id="rounddown_skips"),
        pytest.param("=ROUNDDOWN(2.999999999999999;0)", 3.0, id="rounddown_15_digits"),
    ],
)
def test_roundup_rounds_to_12_digits_first_like_calc(formula, expected):
    assert run(formula) == pytest.approx(expected, rel=0, abs=0)


def test_a_plain_nan_blank_in_a_referenced_range_is_zero():
    from plugin.scripting.calc_range import CalcRange

    # A blank in a large numeric range arrives as a plain NaN (docs/calc/py-data-shapes.md).
    rng = CalcRange([[1.4], [float("nan")], [2.6]])
    assert list(np.asarray(calc.round_(rng, 0)).ravel()) == [1.0, 0.0, 3.0]
    assert list(np.asarray(calc.ceiling(rng, 1)).ravel()) == [2.0, 0.0, 3.0]


def test_overflow_is_num_error_for_that_element_only():
    out = np.asarray(calc.ceiling(np.array([1.0, 1e308]), 1e-100)).ravel()
    assert out[0] == pytest.approx(1.0)
    assert err(float(out[1])) == 503


def test_error_token_text_keeps_its_error():
    # CEILING(INDEX(A1:A2;3);1) gets "#REF!" from calc.index; Calc shows #REF!.
    for fn in (calc.ceiling, calc.floor, calc.round_):
        assert err(fn("#REF!", 1)) == 524
    assert err(calc.ceiling("abc", 1)) == 519


def test_a_blank_significance_from_a_helper_is_zero():
    # CEILING(5;INDEX(B1:B3;3)) with B3 blank is 0 in Calc.
    assert calc.ceiling(5, None) == 0.0
    assert calc.floor(5, None) == 0.0
    assert calc.ceiling(5) == 5.0
