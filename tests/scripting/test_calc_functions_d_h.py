# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Edge cases for calc helpers in calc_functions_d_h.

Expected values were checked against LibreOffice Calc in this environment
and against Excel's published DOLLARDE / EFFECT / DAYS360 examples.
"""

from __future__ import annotations

import datetime as dt
import math
import warnings
from typing import Any

import pytest
import numpy as np

import plugin.scripting.calc_functions as calc
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_util import NA_NAN, nan_error_code


def _serial(year: int, month: int, day: int) -> int:
    return dt.date(year, month, day).toordinal() - 693594


def test_effect_non_positive_nominal_is_num_error():
    # Excel and Calc reject nominal_rate <= 0 (#NUM!). The algebra at 0 is 0.
    assert math.isnan(calc.effect(0, 4))
    assert math.isnan(calc.effect(-0.1, 4))
    assert math.isclose(calc.effect(0.0525, 4), 0.05354266737075819, rel_tol=1e-9)
    with pytest.raises(OverflowError):
        calc.effect(1e6, 1e6)
    assert math.isnan(calc.effect(float("inf"), 2))


def test_dollarde_dollarfr_match_excel_calc_scale():
    # Denominator sets the digit count via ceil(log10), not the typed decimals.
    # DOLLARDE(1.02, 4) is 1.05 in Calc, not 1.5. DOLLARDE(1.1, 32) is Excel's
    # documented 1.3125 (1 and 10/32).
    assert math.isclose(calc.dollarde(1.02, 16), 1.125)
    assert math.isclose(calc.dollarde(1.1, 32), 1.3125)
    assert math.isclose(calc.dollarde(1.02, 4), 1.05)
    assert math.isclose(calc.dollarde(1.03, 3), 1.1)
    assert math.isclose(calc.dollarde(1.02, 1), 1.02)
    assert math.isclose(calc.dollarde(-1.02, 16), -1.125)
    assert math.isclose(calc.dollarfr(1.125, 16), 1.02)
    assert math.isclose(calc.dollarfr(1.5, 4), 1.2)
    assert math.isclose(calc.dollarfr(1.3125, 32), 1.1)
    assert math.isclose(calc.dollarfr(1.02, 1), 1.02)


def test_dollarde_dollarfr_nonfinite_is_nan():
    # math.floor(inf) and int(inf) raise OverflowError. That escaped the
    # (ValueError, TypeError) handler and crashed the formula.
    assert math.isnan(calc.dollarde(1.02, float("inf")))
    assert math.isnan(calc.dollarde(1.02, float("-inf")))
    assert math.isnan(calc.dollarfr(float("inf"), 4))
    assert math.isnan(calc.dollarfr(float("-inf"), 4))
    assert math.isnan(calc.dollarde(float("nan"), 4))
    assert math.isnan(calc.dollarfr(1.5, float("nan")))
    assert math.isclose(calc.dollarde(1.02, 4), 1.05)
    assert math.isclose(calc.dollarfr(1.5, 4), 1.2)


def test_dollarde_dollarfr_text_raises():
    # Text is ValueError, which the =PY() worker maps to #VALUE!. NaN would be #NUM!.
    with pytest.raises(ValueError):
        calc.dollarde("x", 16)
    with pytest.raises(ValueError):
        calc.dollarde("", 16)
    with pytest.raises(ValueError):
        calc.dollarfr("x", 16)
    with pytest.raises(ValueError):
        calc.dollarfr("", 16)


def test_db_period_past_final_stub_is_nan():
    # life+1 is still a real period. Past that, Calc returns #NUM!.
    partial = calc.db(1_000_000, 100_000, 6, 7, 7)
    assert math.isclose(partial, 15845.098473848071, rel_tol=1e-9)
    assert calc.db(10000, 1000, 5, 6, 12) == 0.0
    assert math.isnan(calc.db(10000, 1000, 5, 7, 12))
    assert math.isnan(calc.db(1_000_000, 100_000, 6, 8, 7))
    assert not math.isnan(calc.db(10000, 1000, 5, 1))


def test_db_rate_rounds_half_away_from_zero():
    assert math.isclose(calc.db(1, 0.0635, 1, 1), 0.937)
    assert calc.db(1, 0.0645, 1, 1) == 0.936


def test_disc_zero_redemption_is_nan():
    assert math.isnan(calc.disc(43831, 43983, 95, 0))
    assert math.isfinite(calc.disc(43831, 43983, 95, 100))
    assert math.isnan(calc.disc(45000, 44000, 95, 100))
    assert math.isnan(calc.disc(44000, 44000, 95, 100))
    assert math.isnan(calc.disc(44000, 45000, 0, 100))
    assert math.isnan(calc.disc(44000, 45000, -1, 100))
    assert math.isnan(calc.disc(44000, 45000, 95, -100))
    assert math.isclose(calc.disc(44000, 45000, 95, 100), 0.018237082066869303)
    assert math.isnan(calc.disc(43831, 43983, float("inf"), 100))


def test_dollar_and_fixed_negative_decimals_round_left():
    assert calc.dollar(12345, -2) == "$12,300"
    assert calc.dollar(1234.567) == "$1,234.57"
    assert calc.dollar(1234.567, 1) == "$1,234.6"
    assert calc.fixed(12345, -2) == "12,300"
    assert calc.fixed(12345, -2, True) == "12300"
    assert calc.fixed(-12345.6, -1) == "-12,350"
    assert calc.fixed(1234.567) == "1,234.57"
    assert calc.fixed(1234.567, 1, True) == "1234.6"
    assert calc.fixed(0.5, 40) == "0." + "5" + "0" * 39
    assert calc.dollar(1.5, 40) == "$1." + "5" + "0" * 39
    with pytest.raises(ValueError):
        calc.fixed(0.5, 10**20)
    with pytest.raises(ValueError):
        calc.dollar(1.5, 10**20)


def test_duration_zero_yield_is_the_closed_form_limit():
    # 2018-01-01 to 2023-01-01, semiannual: 10 periods. Zero coupon is n/f.
    # An 8% coupon at 0% yield is the undiscounted cash-flow average, 4.357...
    start = _serial(2018, 1, 1)
    end = _serial(2023, 1, 1)
    assert math.isclose(calc.duration(start, end, 0, 0, 2, 0), 5.0, rel_tol=1e-12)
    assert math.isclose(calc.duration(start, end, 0.08, 0, 2, 0), 30.5 / 7.0, rel_tol=1e-12)
    assert math.isfinite(calc.duration(start, end, 0.08, 0.09, 2, 0))


def test_duration_huge_yield_is_nan():
    start, end = _serial(2018, 1, 1), _serial(2023, 1, 1)
    with pytest.raises(OverflowError):
        calc.duration(start, end, 0.08, 1e308, 2, 0)


def test_growth_rejects_non_positive_known_y():
    assert calc.growth([1.0, 2.0, -1.0], [1.0, 2.0, 3.0], 4) == "Err:502"
    assert calc.growth([1.0, 0.0, 3.0], [1.0, 2.0, 3.0], 4) == "Err:502"
    assert all(math.isnan(v) for v in calc.growth([1.0, 2.0, float("inf")], [1.0, 2.0, 3.0], 4))
    fitted = calc.growth([1.0, 2.0, 4.0], [1.0, 2.0, 3.0], 4)
    assert math.isclose(fitted[0], 8.0, rel_tol=1e-9)
    through_origin = calc.growth([1.0, 2.0, 4.0], [1.0, 2.0, 3.0], 4, False)
    assert len(through_origin) == 1
    assert math.isfinite(through_origin[0])
    # A text "0" is truthy in Python. It must follow the numeric 0 path.
    assert calc.growth([1.0, 2.0, 4.0], [1.0, 2.0, 3.0], 4, "0") == through_origin
    # GROWTH(B1:B3;C1:C3;4;A3) with A3="FALSE" evaluates through origin (4.876...)
    assert calc.growth([1.0, 2.0, 4.0], [1.0, 2.0, 3.0], 4, "FALSE") == through_origin
    # Text "TRUE" keeps intercept (fitted, 8.0)
    assert calc.growth([1.0, 2.0, 4.0], [1.0, 2.0, 3.0], 4, "TRUE") == fitted
    # GROWTH(...;A1) with A1 blank / empty argument evaluates through origin (4.876...)
    assert calc.growth([1.0, 2.0, 4.0], [1.0, 2.0, 3.0], 4, None) == through_origin
    assert calc.growth([1.0, 2.0, 4.0], [1.0, 2.0, 3.0], 4, "") == through_origin
    # Text "abc" fails GetDouble and returns #VALUE!
    assert calc.growth([1.0, 2.0, 4.0], [1.0, 2.0, 3.0], 4, "abc") == "#VALUE!"
    assert calc.growth([]) == "Err:504"
    assert calc.growth([1.0, 2.0], [1.0, 2.0, 3.0], 4) == "Err:502"
    assert calc.growth(5, 3) == "Err:504"
    assert calc.growth(5) == "Err:504"
    assert calc.growth([1, 2, 4], 5, None, False) == "Err:502"
    assert calc.growth([1, 2, 4], 5, [6, 7], False) == "Err:502"
    assert np.shape(calc.growth([[1, 2], [4, 8]], [[1, 2], [3, 4]])) == (2, 2)
    assert math.isclose(calc.growth(5, 3, 4, False)[0], math.exp(math.log(5.0) * 4.0 / 3.0), rel_tol=1e-9)
    assert calc.growth([1.0, 2.0, 4.0], [1.0, 2.0, 3.0], 4) == fitted


def test_growth_multivariate_and_edge_cases():
    y = [3, 5, 20, 25, 90]
    x = [[1, 2], [2, 1], [3, 5], [4, 4], [5, 7]]
    expected = [3.21355929722245, 4.63419579784973, 18.7720997753485, 27.0707890689699, 89.1926991956556]
    assert np.allclose(calc.growth(y, x), expected, rtol=1e-9)

    expected_no_const = [2.810252397287496, 4.285489818390781, 18.102529009635457, 27.60542214386022, 95.11224845211227]
    assert np.allclose(calc.growth(y, x, None, False), expected_no_const, rtol=1e-9)

    pred_const = calc.growth(y, x, [[6, 8]])
    assert len(pred_const) == 1
    assert math.isclose(pred_const[0], 194.418475572597, rel_tol=1e-9)

    assert np.allclose(
        calc.growth(y, [100000001, 100000002, 100000003, 100000004, 100000005]),
        calc.growth(y, [1, 2, 3, 4, 5]),
        rtol=1e-9,
    )
    assert calc.growth([1, 2, 4], [7, 7, 7]) == "#VALUE!"
    assert calc.growth([1, 2, 4], [0, 0, 0], None, False) == "#VALUE!"
    assert calc.growth([1, 2, 4, 8], [[1, 2], [3, 4]]) == "Err:502"
    assert calc.growth([1, 2, 4], [[1, 1], [2, 4], [3, 9]], [6]) == "Err:502"


def test_days360_us_february_month_end():
    # US NASD treats a February month-end start as day 30. European does not.
    assert calc.days360(_serial(2023, 2, 28), _serial(2023, 3, 1), False) == 1.0
    assert calc.days360(_serial(2024, 2, 29), _serial(2024, 3, 1), False) == 1.0
    assert calc.days360(_serial(2024, 2, 28), _serial(2024, 3, 1), False) == 3.0
    assert calc.days360(_serial(2023, 2, 28), _serial(2023, 3, 31), False) == 30.0
    assert calc.days360(_serial(2023, 1, 31), _serial(2023, 2, 28), False) == 28.0
    assert calc.days360(_serial(2023, 2, 28), _serial(2024, 2, 28), False) == 358.0
    assert calc.days360(_serial(2024, 2, 29), _serial(2025, 2, 28), False) == 358.0
    assert calc.days360(_serial(2023, 2, 28), _serial(2023, 3, 1), True) == 3.0
    assert calc.days360(_serial(2024, 2, 29), _serial(2024, 3, 1), True) == 2.0
    assert calc.days360(44927, 45292) == 360.0


def test_days360_method_is_numeric():
    d1 = _serial(2023, 2, 28)
    d2 = _serial(2023, 3, 1)
    assert calc.days360(d1, d2, False) == 1.0
    assert calc.days360(d1, d2, 0) == 1.0
    assert calc.days360(d1, d2, "0") == 1.0
    assert calc.days360(d1, d2, True) == 3.0
    assert calc.days360(d1, d2, 1) == 3.0
    assert calc.days360(d1, d2, "FALSE") == 1.0
    assert calc.days360(d1, d2, "TRUE") == 3.0
    assert math.isnan(calc.days360(d1, d2, "abc"))
    assert calc.days360(d1, d2, "") == 1.0
    assert calc.days360(d1, d2, None) == 1.0


def test_finv_and_gammainv_open_bounds_are_nan():
    assert math.isnan(calc.finv(0, 2, 5))
    assert math.isnan(calc.finv(1e-300, 2, 5))
    assert calc.finv(1, 2, 5) == 0.0
    assert math.isclose(calc.finv(0.05, 5, 10), 3.3258345304130112)
    assert math.isnan(calc.gammainv(1, 2, 1))
    assert calc.gammainv(0, 2, 1) == 0.0
    assert math.isclose(calc.gammainv(0.5, 2, 1), 1.6783469900166612)


# One row per bad input these tests did not already cover.
# "nan" is a returned NaN (#NUM! in the cell). ValueError, TypeError, and
# OverflowError mean the call raises; the =PY() worker maps ValueError and
# TypeError to #VALUE! and OverflowError to #NUM!. A quoted token is the
# string the helper returns. geomean and harmean already have this table.
# DCOUNT, DCOUNTA, DPRODUCT, DSUM, ENCODEURL, and FREQUENCY do not return NaN
# or a spreadsheet error for these inputs. Non-positive or non-finite known y
# is "#NUM!", and a bad const or a shape error is "#VALUE!", both asserted in
# test_growth_rejects_non_positive_known_y.
_DB = [["Tree", "Height"], ["Apple", 18.0], ["Pear", 12.0], ["Apple", 8.0]]
_CRIT = [["Tree"], ["Apple"]]
_NAN = "nan"

_D_H_BAD_INPUTS = [
    ("datedif-blank", "datedif", ("", 44927, "D"), _NAN),
    ("datedif-oor", "datedif", (1e20, 1e20, "D"), _NAN),
    ("datevalue-text", "datevalue", ("not-a-date",), _NAN),
    ("datevalue-blank", "datevalue", ("",), _NAN),
    ("datevalue-zero", "datevalue", (0,), _NAN),
    ("datevalue-oor", "datevalue", ("9999-99-99",), _NAN),
    ("daverage-text", "daverage", ("text", "Height", _CRIT), _NAN),
    ("daverage-blank", "daverage", (None, "Height", _CRIT), _NAN),
    ("daverage-zero", "daverage", (_DB, 0, _CRIT), _NAN),
    ("daverage-oor", "daverage", (_DB, 99, _CRIT), _NAN),
    ("days-text", "days", ("text", 1), ValueError),
    ("days-blank", "days", ("", ""), ValueError),
    ("days360-text", "days360", ("text", 44927), _NAN),
    ("days360-blank", "days360", ("", ""), _NAN),
    ("days360-oor", "days360", (1e12, 1e12), _NAN),
    ("db-text", "db", ("text", 1000, 5, 1), ValueError),
    ("db-blank", "db", ("", 1000, 5, 1), ValueError),
    ("ddb-text", "ddb", ("x", 1000, 5, 1), ValueError),
    ("ddb-blank", "ddb", ("", 1000, 5, 1), ValueError),
    ("ddb-zero", "ddb", (10000, 1000, 0, 1), _NAN),
    ("decimal-text", "decimal", ("zz", 16), _NAN),
    ("decimal-blank", "decimal", ("", 10), _NAN),
    ("decimal-zero", "decimal", ("0", 0), _NAN),
    ("decimal-oor", "decimal", ("10", 1), _NAN),
    ("delta-text", "delta", ("x", 1), ValueError),
    ("delta-blank", "delta", ("", 0), ValueError),
    ("devsq-text", "devsq", (["a", "b"],), _NAN),
    ("devsq-oor", "devsq", ([float("inf"), 1.0],), _NAN),
    ("dget-text", "dget", ("text", "Height", _CRIT), "#VALUE!"),
    ("dget-blank", "dget", (None, "Height", _CRIT), "#VALUE!"),
    ("dget-zero", "dget", (_DB, 0, _CRIT), "#VALUE!"),
    ("dget-oor", "dget", (_DB, "Height", _CRIT), "#NUM!"),
    ("disc-text", "disc", ("x", 43983, 95, 100), ValueError),
    ("disc-blank", "disc", ("", 43983, 95, 100), ValueError),
    ("disc-oor", "disc", (43831, 43983, 95, 100, 9), _NAN),
    ("dmax-text", "dmax", ("text", "Height", _CRIT), _NAN),
    ("dmax-blank", "dmax", (None, "Height", _CRIT), _NAN),
    ("dmax-zero", "dmax", (_DB, 0, _CRIT), _NAN),
    ("dmax-oor", "dmax", (_DB, 99, _CRIT), _NAN),
    ("dmin-text", "dmin", ("text", "Height", _CRIT), _NAN),
    ("dmin-blank", "dmin", (None, "Height", _CRIT), _NAN),
    ("dmin-zero", "dmin", (_DB, 0, _CRIT), _NAN),
    ("dmin-oor", "dmin", (_DB, 99, _CRIT), _NAN),
    ("dollar-text", "dollar", ("abc",), ValueError),
    ("dollar-blank", "dollar", ("",), ValueError),
    ("dollar-oor", "dollar", (1, float("inf")), OverflowError),
    # Native float() ValueError; the worker maps it to #VALUE! centrally (#1577), as Calc does.
    ("dollarde-text", "dollarde", ("x", 16), ValueError),
    ("dollarde-blank", "dollarde", ("", 16), ValueError),
    ("dollarde-zero", "dollarde", (1.02, 0), _NAN),
    ("dollarde-oor", "dollarde", (1.02, float("inf")), _NAN),
    ("dollarfr-zero", "dollarfr", (1.5, 0), _NAN),
    ("dollarfr-oor", "dollarfr", (1.5, float("inf")), _NAN),
    ("dstdev-text", "dstdev", ("text", "Height", _CRIT), _NAN),
    ("dstdev-blank", "dstdev", (None, "Height", _CRIT), _NAN),
    ("dstdev-zero", "dstdev", (_DB, 0, _CRIT), _NAN),
    ("dstdev-oor", "dstdev", (_DB, 99, _CRIT), _NAN),
    ("dstdevp-text", "dstdevp", ("text", "Height", _CRIT), _NAN),
    ("dstdevp-blank", "dstdevp", (None, "Height", _CRIT), _NAN),
    ("dstdevp-zero", "dstdevp", (_DB, 0, _CRIT), _NAN),
    ("dstdevp-oor", "dstdevp", (_DB, 99, _CRIT), _NAN),
    ("duration-text", "duration", ("x", 45000, 0.05, 0.06, 2), ValueError),
    ("duration-blank", "duration", ("", 45000, 0.05, 0.06, 2), ValueError),
    ("duration-zero", "duration", (43831, 45000, 0.05, 0.06, 0), _NAN),
    ("duration-oor", "duration", (43831, 45000, 0.05, 0.06, 2, float("inf")), OverflowError),
    ("dvar-text", "dvar", ("text", "Height", _CRIT), _NAN),
    ("dvar-blank", "dvar", (None, "Height", _CRIT), _NAN),
    ("dvar-zero", "dvar", (_DB, 0, _CRIT), _NAN),
    ("dvar-oor", "dvar", (_DB, 99, _CRIT), _NAN),
    ("dvarp-text", "dvarp", ("text", "Height", _CRIT), _NAN),
    ("dvarp-blank", "dvarp", (None, "Height", _CRIT), _NAN),
    ("dvarp-zero", "dvarp", (_DB, 0, _CRIT), _NAN),
    ("dvarp-oor", "dvarp", (_DB, 99, _CRIT), _NAN),
    ("edate-text", "edate", ("text", 1), _NAN),
    ("edate-oor", "edate", (44927, 100000), _NAN),
    ("effect-text", "effect", ("x", 4), ValueError),
    ("effect-blank", "effect", ("", 4), ValueError),
    ("effect-oor", "effect", (0.05, float("inf")), OverflowError),
    ("eomonth-text", "eomonth", ("text", 1), _NAN),
    ("eomonth-oor", "eomonth", (44927, 100000), _NAN),
    ("erf-text", "erf", ("x",), ValueError),
    ("erf-blank", "erf", ("",), ValueError),
    ("erfc-text", "erfc", ("x",), ValueError),
    ("erfc-blank", "erfc", ("",), ValueError),
    ("euroconvert-text", "euroconvert", ("x", "EUR", "DEM"), ValueError),
    ("euroconvert-blank", "euroconvert", ("", "EUR", "DEM"), ValueError),
    ("euroconvert-oor", "euroconvert", (1e308, "EUR", "BEF"), _NAN),
    ("euroconvert-precision", "euroconvert", (100, "DEM", "ATS", False, float("inf")), _NAN),
    ("even-blank", "even", ("",), ValueError),
    ("expondist-text", "expondist", ("x", 1), ValueError),
    ("expondist-blank", "expondist", ("", 1), ValueError),
    ("expondist-text-flag", "expondist", (1, 1, "abc"), ValueError),
    ("expondist-blank-flag", "expondist", (1, 1, None), 0.36787944117144233),
    ("expondist-omitted-flag", "expondist", (1, 1), 0.6321205588285577),
    ("expondist-zero", "expondist", (1, 0), _NAN),
    ("expondist-oor", "expondist", (-1, 1), 0.0),
    ("expondist-oor-pdf", "expondist", (-1, 1, 0), 0.0),
    ("fact-text", "fact", ("x",), ValueError),
    ("fact-blank", "fact", ("",), ValueError),
    ("fact-oor", "fact", (-1,), _NAN),
    ("fact-huge", "fact", (171,), "#VALUE!"),
    ("factdouble-text", "factdouble", ("x",), ValueError),
    ("factdouble-blank", "factdouble", ("",), ValueError),
    ("factdouble-oor", "factdouble", (-1,), _NAN),
    ("factdouble-huge", "factdouble", (1000,), _NAN),
    ("fdist-text", "fdist", ("x", 2, 5), ValueError),
    ("fdist-blank", "fdist", ("", 2, 5), ValueError),
    ("fdist-zero", "fdist", (1, 0, 5), _NAN),
    ("fdist-oor", "fdist", (-1, 2, 5), _NAN),
    ("filter-text", "filter", ("text", [True]), "Err:504"),
    ("filter-blank", "filter", ([], []), "#VALUE!"),
    ("finv-text", "finv", ("x", 2, 5), ValueError),
    ("finv-blank", "finv", ("", 2, 5), ValueError),
    ("finv-zero", "finv", (0.5, 0, 5), _NAN),
    ("finv-oor", "finv", (1.5, 2, 5), _NAN),
    ("fisher-text", "fisher", ("x",), ValueError),
    ("fisher-blank", "fisher", ("",), ValueError),
    ("fisher-oor", "fisher", (1,), _NAN),
    ("fisherinv-text", "fisherinv", ("x",), ValueError),
    ("fisherinv-blank", "fisherinv", ("",), ValueError),
    ("fixed-text", "fixed", ("abc",), ValueError),
    ("fixed-blank", "fixed", ("",), ValueError),
    ("fixed-oor", "fixed", (1, float("inf")), OverflowError),
    ("forecast-blank", "forecast", ("", [1.0, 2.0], [1.0, 2.0]), ValueError),
    ("forecast-zero", "forecast", (6, [1.0, 2.0], [0.0, 0.0]), _NAN),
    ("fv-blank", "fv", ("", 12, -100), ValueError),
    # An infinite type flag is #NUM!, the same cell result the OverflowError gave.
    ("fv-oor", "fv", (0.01, 12, -100, 0, float("inf")), _NAN),
    ("fvschedule-text", "fvschedule", ("x", [0.1]), ValueError),
    ("fvschedule-blank", "fvschedule", ("", [0.1]), ValueError),
    ("fvschedule-oor", "fvschedule", (100, ["a"]), ValueError),
    ("gamma-text", "gamma", ("x",), ValueError),
    ("gamma-blank", "gamma", ("",), ValueError),
    ("gamma-zero", "gamma", (0,), _NAN),
    ("gamma-oor", "gamma", (200,), OverflowError),
    ("gammadist-text", "gammadist", ("x", 2, 1), ValueError),
    ("gammadist-blank", "gammadist", ("", 2, 1), ValueError),
    ("gammadist-text-flag", "gammadist", (1, 2, 1, "abc"), ValueError),
    ("gammadist-blank-flag", "gammadist", (1, 2, 1, None), 0.36787944117144233),
    ("gammadist-omitted-flag", "gammadist", (1, 2, 1), 0.2642411176571153),
    ("gammadist-zero", "gammadist", (1, 0, 1), _NAN),
    ("gammadist-oor", "gammadist", (-1, 2, 1), 0.0),
    ("gammadist-oor-pdf", "gammadist", (-1, 2, 1, 0), 0.0),
    ("gammainv-text", "gammainv", ("x", 2, 1), ValueError),
    ("gammainv-blank", "gammainv", ("", 2, 1), ValueError),
    ("gammainv-zero", "gammainv", (0.5, 0, 1), _NAN),
    ("gammainv-oor", "gammainv", (1.5, 2, 1), _NAN),
    ("gammaln-text", "gammaln", ("x",), ValueError),
    ("gammaln-blank", "gammaln", ("",), ValueError),
    ("gammaln-zero", "gammaln", (0,), _NAN),
    ("gammaln-oor", "gammaln", (-1,), _NAN),
    ("gauss-text", "gauss", ("x",), ValueError),
    ("gauss-blank", "gauss", ("",), ValueError),
    ("gestep-text", "gestep", ("x", 0), ValueError),
    ("gestep-blank", "gestep", ("", 0), ValueError),
    ("hypgeomdist-text", "hypgeomdist", ("x", 5, 3, 10), ValueError),
    ("hypgeomdist-blank", "hypgeomdist", ("", 5, 3, 10), ValueError),
    ("hypgeomdist-zero", "hypgeomdist", (0, 0, 0, 0), 1.0),
    ("hypgeomdist-oor", "hypgeomdist", (5, 3, 2, 10), _NAN),
    ("hypgeomdist-inf", "hypgeomdist", (float("inf"), 5, 3, 10), OverflowError),
]


@pytest.mark.parametrize(
    ("label", "name", "args", "expected"),
    _D_H_BAD_INPUTS,
    ids=[row[0] for row in _D_H_BAD_INPUTS],
)
def test_d_h_bad_inputs(label: str, name: str, args: tuple[Any, ...], expected: Any) -> None:
    if isinstance(expected, type) and issubclass(expected, BaseException):
        with pytest.raises(expected):
            getattr(calc, name)(*args)
        return
    result = getattr(calc, name)(*args)
    if expected == _NAN:
        assert isinstance(result, float) and math.isnan(result), (label, result)
    else:
        assert result == expected, (label, result)


def test_factdouble_cap():
    val_300 = calc.factdouble(300)
    assert not math.isnan(val_300) and val_300 > 0
    assert math.isnan(calc.factdouble(301))
    assert math.isnan(calc.factdouble(500))


def test_fixed_and_dollar_half_up_and_negative():
    assert calc.fixed(2.5, 0) == "3"
    assert calc.fixed(-2.5, 0) == "-3"
    assert calc.fixed(1.25, 1) == "1.3"
    assert calc.fixed(-1.25, 1) == "-1.3"
    assert calc.fixed(1234.56, 1, True) == "1234.6"
    assert calc.fixed(1234.56, 1, False) == "1,234.6"
    # A rounded zero has no sign, so Decimal('-0.00') formats as "0.00", not "-0.00".
    assert calc.fixed(-0.001, 2) == "0.00"
    assert calc.fixed(-1.235, 2) == "-1.24"

    # DOLLAR negative formatting: sign before dollar sign
    assert calc.dollar(-1234.567, 2) == "-$1,234.57"
    assert calc.dollar(1234.567, 2) == "$1,234.57"
    assert calc.dollar(-2.5, 0) == "-$3"
    assert calc.dollar(2.5, 0) == "$3"
    assert calc.dollar(-0.001, 2) == "$0.00"


def test_euroconvert_half_up_and_tables():
    # 1 DEM in EUR is 1 / 1.95583 = 0.51129... rounds to 0.51
    assert calc.euroconvert(1.0, "DEM", "EUR") == 0.51
    # 1 EUR in DEM is 1.95583 rounds to 1.96
    assert calc.euroconvert(1.0, "EUR", "DEM") == 1.96
    # LibreOffice applies triangulation precision when the target is EUR.
    # 100/1.95583 rounded to 3 significant digits is 51.1, then to cents.
    assert calc.euroconvert(100, "DEM", "EUR", False, 3) == 51.1


def test_filter_vector_includes():
    grid = [[1, 2], [3, 4], [5, 6]]
    # Column vector include (3, 1)
    col_mask = [[True], [False], [True]]
    filtered = calc.filter(grid, col_mask)
    assert filtered == [[1.0, 2.0], [5.0, 6.0]]

    # Row vector include (1, 2) filtering columns of (2, 2)
    grid_2x2 = [[10, 20], [30, 40]]
    row_mask = [[True, False]]
    filtered_cols = calc.filter(grid_2x2, row_mask)
    assert filtered_cols == [[10.0], [30.0]]

    # Shape mismatch is Err:504; 2D include returns #VALUE!
    assert calc.filter(grid, [[True], [False]]) == "Err:504"
    assert calc.filter(grid, [True, False, True, False]) == "Err:504"
    assert calc.filter(grid_2x2, [[True, False], [False, True]]) == "#VALUE!"
    assert calc.filter([1, 2, 3, 4], [[True, False], [False, True]]) == "#VALUE!"

    # No match with omitted if_empty returns NESTED_ARRAY_NAN (Err:533); explicit None/"" preserved
    import struct
    no_match = calc.filter([1, 2], [0, 0])
    assert isinstance(no_match, float) and math.isnan(no_match)
    assert struct.unpack("Q", struct.pack("d", no_match))[0] & 0xFFFFFFFF == 533
    assert calc.filter([1, 2], [0, 0], None) is None
    assert calc.filter([1, 2], [0, 0], "") == ""


def test_days_integer_truncation():
    # DAYS truncates serials to integers before subtracting
    assert calc.days(45000.9, 45000.1) == 0.0
    assert calc.days(45001.2, 45000.9) == 1.0


def test_db_and_ddb_period_and_validation():
    # DDB period bounds 1 <= period <= life
    assert math.isnan(calc.ddb(1000, 100, 10, 0))
    assert math.isnan(calc.ddb(1000, 100, 10, 11))
    assert math.isnan(calc.ddb(-1000, 100, 10, 1))
    assert math.isnan(calc.ddb(0, 0, 10, 1, float("inf")))
    val_ddb = calc.ddb(1000, 100, 10, 1)
    assert not math.isnan(val_ddb) and val_ddb > 0

    # DB period bounds 1 <= period <= life + 1
    assert math.isnan(calc.db(10000, 1000, 5, 0, 12))
    assert math.isnan(calc.db(10000, 1000, 5, 7, 12))
    val_db = calc.db(10000, 1000, 5, 1, 12)
    assert not math.isnan(val_db) and val_db > 0


def test_decimal_validation():
    # Valid radix conversions
    assert calc.decimal("1F", 16) == 31.0
    assert calc.decimal("1010", 2) == 10.0

    # Invalid characters, prefixes, signs, underscores return NaN
    assert math.isnan(calc.decimal("0x1F", 16))
    assert math.isnan(calc.decimal("-10", 10))
    assert math.isnan(calc.decimal("+10", 10))
    assert math.isnan(calc.decimal("10_000", 10))
    assert math.isnan(calc.decimal("123", 2))  # '2' and '3' are invalid in base 2
    # An integral numeric cell arrives as 111.0. str(111.0) is "111.0".
    assert calc.decimal(111.0, 10) == 111.0
    assert calc.decimal("111", 10) == 111.0
    assert math.isnan(calc.decimal(10.5, 10))
    assert math.isnan(calc.decimal("\u212a", 21))  # U+212A Kelvin sign


def test_database_functions_no_match_returns_zero():
    # Valid database with headers and rows
    db = [["Name", "Score"], ["Alice", 10], ["Bob", 20]]
    # Criteria matching nobody
    crit = [["Name"], ["Charlie"]]

    assert calc.dmax(db, "Score", crit) == 0.0
    assert calc.dmin(db, "Score", crit) == 0.0
    assert calc.dproduct(db, "Score", crit) == 0.0
    assert calc.dsum(db, "Score", crit) == 0.0

    # Invalid db/field returns NaN
    assert math.isnan(calc.dmax("not_a_db", "Score", crit))
    assert math.isnan(calc.dmin(db, 99, crit))


def test_d_functions_skip_text_and_reject_unknown_headers():
    # Text is not a number (mbSkipString). TRUE is a numeric cell. NaN is missing.
    db = [["Name", "Score"], ["A", "5"], ["B", True], ["C", 2.0], ["D", float("nan")], ["E", ""]]
    crit = [["Name"], ["A"], ["B"], ["C"], ["D"], ["E"]]
    assert calc.dsum(db, "Score", crit) == 3.0
    assert calc.dcount(db, "Score", crit) == 2.0
    assert calc.dcounta(db, "Score", crit) == 3.0
    text_only = [["Name", "Score"], ["A", "5"]]
    assert calc.dsum(text_only, "Score", [["Name"], ["A"]]) == 0.0
    assert calc.dcount(text_only, "Score", [["Name"], ["A"]]) == 0.0
    # A criteria header that is not in the database is IllegalParameter, not match-all.
    assert math.isnan(calc.dsum(db, "Score", [["Nope"], ["A"]]))
    assert math.isnan(calc.dcount(db, "Score", [["Tree", ""], ["A", ""]]))


def test_datedif_unknown_unit_is_nan_unless_dates_match():
    # ScGetDateDif returns 0 for equal dates before it checks the unit.
    # Any other unknown unit is an illegal argument, not the day count.
    assert math.isnan(calc.datedif(44927, 45000, "X"))
    assert calc.datedif(44927, 44927, "X") == 0.0
    assert calc.datedif(44927, 45000, "D") == 73.0


def test_gammaln_huge_input_is_nan():
    # math.lgamma(1e308) raises OverflowError. That is #NUM!, same as gamma.
    with pytest.raises(OverflowError):
        calc.gammaln(1e308)
    assert calc.gammaln(1) == 0.0


def test_frequency_bincount():
    data = [1, 2, 2, 3, 4, 7, 9]
    bins = [3, 6, 10]
    # <=3: 1, 2, 2, 3 (count 4)
    # >3 and <=6: 4 (count 1)
    # >6 and <=10: 7, 9 (count 2)
    # >10: count 0
    freqs = calc.frequency(data, bins)
    assert freqs == [[4], [1], [2], [0]]
    assert calc.frequency([], []) == [[0]]
    assert calc.frequency([1, 2, 3], []) == [[3]]
    assert calc.frequency([], [1, 2]) == [[0], [0], [0]]
    assert calc.frequency(["a"], []) == [[0]]


def test_frequency_conversion_error_raises():
    class BadArray:
        def __array__(self, *args: Any, **kwargs: Any) -> Any:
            raise ValueError("conversion failed")

    with pytest.raises(ValueError, match="conversion failed"):
        calc.frequency(BadArray(), [1, 2])


def test_filter_criteria_truthiness():
    import struct
    from plugin.scripting.venv.calc_functions_util import NA_NAN, _formula_error_nan

    assert calc.filter([1, 2], ["#DIV/0!", 1]) == "#DIV/0!"
    assert calc.filter([1, 2], [" Err:502 ", 1]) == "Err:502"
    assert calc.filter([1, 2], ["#N/A", 1]) == "#N/A"
    assert calc.filter([1, 2], ["x", _formula_error_nan(532)]) == "#VALUE!"
    assert calc.filter([1, 2], ["0", 1]) == "#VALUE!"
    assert calc.filter([1, 2], ["1", 1]) == "#VALUE!"
    assert calc.filter([1, 2], ["text", 1]) == "#VALUE!"
    assert calc.filter([[1, 2], [3, 4]], ["0", 1]) == "#VALUE!"
    assert calc.filter([[1, 2], [3, 4]], [["0"], [1]]) == "#VALUE!"

    assert calc.filter([1, 2, 3], [-1, 1, 0]) == [2]
    assert calc.filter([1, 2, 3], [0.5, 0, -0.5]) == [1]
    assert calc.filter([1, 2], [None, 1]) == [2]
    assert calc.filter([1, 2], ["", 1]) == [2]
    assert calc.filter([1, 2], np.array([False, True])) == [2]

    nan_res = calc.filter([1, 2], [float("nan"), 1])
    assert isinstance(nan_res, float) and math.isnan(nan_res)

    na_res = calc.filter([1, 2], [NA_NAN, 1])
    assert isinstance(na_res, float) and math.isnan(na_res)
    assert struct.unpack("Q", struct.pack("d", na_res))[0] & 0xFFFFFFFF == 0x7FFF

    cr_include = CalcRange([[None], [1.0]])
    assert calc.filter([[10], [20]], cr_include) == [[20]]
    assert calc.filter([], [], "none") == "#VALUE!"


def test_gammadist_zero_density():
    import struct

    res = calc.gammadist(0, 0.5, 1, 0)
    assert isinstance(res, float) and math.isnan(res)
    assert struct.unpack("Q", struct.pack("d", res))[0] & 0xFFFF == 532
    assert math.isclose(calc.gammadist(0, 1, 2, 0), 0.5)
    assert calc.gammadist(0, 2, 1, 0) == 0.0
    assert calc.gammadist(0, 0.5, 1, 1) == 0.0


def test_duration_and_mduration_excel_doc_examples():
    from plugin.scripting.venv.calc_functions_i_m import mduration

    d1 = _serial(2008, 1, 1)
    d2 = _serial(2016, 1, 1)
    d = calc.duration(d1, d2, 0.08, 0.09, 2, 1)
    md = mduration(d1, d2, 0.08, 0.09, 2, 1)
    assert math.isclose(d, 5.993775, rel_tol=1e-6)
    assert math.isclose(md, 5.735670, rel_tol=1e-6)


def test_round_sig_and_euroconvert_precision():
    from plugin.scripting.venv.calc_functions_util import round_sig

    assert math.isnan(round_sig(float("nan"), 3))
    assert math.isinf(round_sig(float("inf"), 3))
    assert math.isnan(calc.euroconvert(100, "DEM", "ATS", False, 109))
    assert math.isnan(calc.euroconvert(100, "DEM", "ATS", False, 2))
    assert math.isnan(calc.euroconvert(100, "DEM", "ATS", False, -1))


def test_dget_zero_row_database():
    assert calc.dget([], "x", [["x"], [1]]) == "#VALUE!"
    assert calc.dget([[]], "x", [["x"], [1]]) == "#VALUE!"


def test_dget_and_dsum_unwrap_one_cell_field():
    db = [["A", "B"], [1, 10], [2, 20]]
    crit = [["A"], [">0"]]
    # TRUE is a header label. Selecting column A would match two rows (#NUM!).
    assert calc.dget(db, CalcRange([[True]]), crit) == "#VALUE!"
    assert calc.dget(db, True, crit) == "#VALUE!"
    # A blank is not the header text "None". That column's two matches would be #NUM!.
    named = [["None", "Height"], ["Apple", 10], ["Pear", 15]]
    height = [["Height"], [">0"]]
    assert calc.dget(named, CalcRange([[None]]), height) == "#VALUE!"
    assert calc.dget(named, None, height) == "#VALUE!"
    assert calc.dsum(named, CalcRange([["Height"]]), height) == 25.0
    assert calc.dsum(db, CalcRange([[2]]), crit) == 30.0


def test_hypgeomdist_count_above_int64():
    # scipy.stats rejects a Python int above int64; the count is passed as a float.
    # Calc returns K/N = 1e-20 here. scipy gives NaN for a count this size.
    got = calc.hypgeomdist(1, 1, 1, 1e20)
    assert math.isnan(got) and nan_error_code(got) == 0


def test_dsum_error_criterion_matches_every_row():
    db = [["K", "V"], ["Err:502", 1], ["#DIV/0!", 2], [None, 4], [3, 8], ["x", 16]]
    assert calc.dsum(db, "V", [["K"], ["Err:502"]]) == 31.0
    assert calc.dsum(db, "V", [["K"], ["#DIV/0!"]]) == 31.0


def test_d_h_approx_floor_counts_and_df():
    assert math.isnan(calc.hypgeomdist(-0.5, 2, 3, 10))
    assert math.isnan(calc.hypgeomdist(1, -0.5, 3, 10))
    assert math.isnan(calc.hypgeomdist(0, 2, -0.5, 10))
    assert calc.hypgeomdist(0.5, 2, 3, 10) == calc.hypgeomdist(0, 2, 3, 10)

    assert math.isclose(calc.fdist(1, 2.5, 5), 0.4312011503716921)
    assert calc.fdist(1, 0.29 * 100, 5) == calc.fdist(1, 29, 5)
    for bad in (calc.fdist(1, 1e10, 5), calc.fdist(1, 5, 1e20), calc.finv(0.5, 1e10, 5)):
        assert math.isnan(bad) and nan_error_code(bad) == 502
    assert math.isclose(calc.fdist(1, 9999999999.9, 5), 0.584119812943469)
    assert calc.finv(0.5, 2.5, 5) == calc.finv(0.5, 2, 5)

    assert calc.decimal("11", 1.9999999999999998) == 3.0
    bad_radix = calc.decimal("10", 37)
    assert math.isnan(bad_radix) and nan_error_code(bad_radix) == 502


def test_fact_floor_and_limits():
    assert calc.fact(170.5) == float(math.factorial(170))
    assert calc.fact(2.9999999999999996) == 6.0
    neg = calc.fact(-1e-17)
    assert math.isnan(neg) and nan_error_code(neg) == 502


def test_hypgeomdist_impossible_draw_is_zero():
    assert calc.hypgeomdist(0, 2, 9, 10) == 0.0
    assert calc.hypgeomdist(3, 5, 2, 10) == 0.0


def test_filter_no_match_and_errors_before_shape():
    assert calc.filter([1, 2, 3], [0, 0], "none") == "none"
    assert calc.filter([1, 2, 3], ["#N/A", 0]) == "#N/A"
    assert calc.filter([5], [1]) == "Err:504"
    assert calc.filter([1, 2, 3], True) == "Err:504"


def test_db_domain_and_fractional_period():
    for bad in (
        calc.db(1000, 2000, 6, 1),
        calc.db(1000000, 100000, 1201, 1),
        calc.db(1000000, 100000, 6, 7.1),
    ):
        assert math.isnan(bad) and nan_error_code(bad) == 502
    assert calc.db(1000000, 100000, 6, 0.5) == 0.0
    assert math.isclose(calc.db(1000000, 100000, 6, 2.5), 217239.0)
    assert math.isclose(calc.db(1000000, 100000, 6, 1.9999999999999998), 217239.0)
    assert math.isclose(calc.db(1000000, 100000, 6, 6.5, 7), 15845.098473848071)


def test_d_number_criterion_matches_text():
    db = [["K", "V"], ["1", 1], [1, 10], [True, 100], ["TRUE", 1000], [2, 10000], ["1.0", 100000]]
    assert calc.dsum(db, "V", [["K"], [1]]) == 111.0
    assert calc.dsum(db, "V", [["K"], ["1"]]) == 111.0
    assert calc.dsum(db, "V", [["K"], [True]]) == 111.0
    assert calc.dsum(db, "V", [["K"], ["TRUE"]]) == 1110.0
    assert calc.dsum(db, "V", [["K"], [False]]) == 0.0


def test_d_matched_error_is_result():
    from plugin.scripting.venv.calc_functions_util import DIV0_NAN, nan_error_code

    db = [["K", "V"], ["a", 1], ["a", "#DIV/0!"], ["b", "#N/A"]]
    assert calc.dsum(db, "V", [["K"], ["a"]]) == "#DIV/0!"
    assert calc.dcount(db, "V", [["K"], ["a"]]) == "#DIV/0!"
    assert calc.dcounta(db, "V", [["K"], ["a"]]) == "#DIV/0!"
    assert calc.dsum(db, "V", [["K"], ["c"]]) == 0.0
    db_nan = [["K", "V"], ["a", 1], ["a", DIV0_NAN], ["b", float("nan")]]
    res = calc.dsum(db_nan, "V", [["K"], ["a"]])
    assert isinstance(res, float) and math.isnan(res) and nan_error_code(res) == 532
    assert calc.dsum(db_nan, "V", [["K"], ["b"]]) == 0.0


def test_hlookup_semantics():
    table = CalcRange([[1, 2, 3], [10, 20, 30]])
    assert calc.hlookup(2.5, table, 2) == 20
    assert calc.hlookup(CalcRange([[2]]), table, CalcRange([[2]]), False) == 20
    assert calc.hlookup(2, table, 2, False) == 20
    assert calc.hlookup("#DIV/0!", table, 3, False) == "Err:502"
    assert calc.hlookup(2, table, "#DIV/0!", False) == "#DIV/0!"
    assert calc.hlookup(2, table, "x", False) == "#VALUE!"
    assert calc.hlookup(2, table, 2, "x") == "#VALUE!"
    assert calc.hlookup(2, table, 0, False) == "Err:502"
    assert calc.hlookup("#DIV/0!", table, 2, False) == "#DIV/0!"
    assert nan_error_code(calc.hlookup(None, table, 2, False)) == 0x7FFF
    assert nan_error_code(calc.hlookup(NA_NAN, table, 2)) == 0x7FFF
    text_table = [["Alpha", "Banana"], [1, 2]]
    assert calc.hlookup("b*", text_table, 2, False) == 2


def test_filter_keeps_numbers_in_mixed_grid():
    result = calc.filter([[1, "a"], [2, "b"]], [[1], [0]])
    assert result == [[1, "a"]]
    assert type(result[0][0]) is int


def test_ddb_matches_scgetddb():
    # Pinned to Calc ScDDB/ScGetDDB probe output.
    assert math.isclose(calc.ddb(1000, 100, 5, 2.5), 185.90320061795603, rel_tol=1e-12)
    assert math.isclose(calc.ddb(1000, 100, 5, 2), 240.0, rel_tol=1e-12)
    for bad in (calc.ddb(100, 1000, 5, 2), calc.ddb(1000, 100, 5, 5.5)):
        assert math.isnan(bad) and nan_error_code(bad) == 502


@pytest.mark.timeout(5)
def test_ddb_huge_period_is_closed_form():
    assert math.isclose(calc.ddb(1000, 0, 10**9, 10**9), 2.706705664732254e-07, rel_tol=1e-4)


def test_find():
    assert calc.find("a", "aba", 2) == 3.0
    assert nan_error_code(calc.find("z", "abc")) == 519
    assert nan_error_code(calc.find("A", "abc")) == 519
    assert nan_error_code(calc.find("a", "aba", 0)) == 519
    assert nan_error_code(calc.find("a", "aba", -1)) == 519
    assert nan_error_code(calc.find("a", "aba", 4)) == 519
    assert nan_error_code(calc.find("", "abc", 2)) == 519
    with pytest.raises(TypeError):
        calc.find("a", CalcRange([["xyz"], ["qqq"], ["zzz"]]))


def test_gcd():
    assert calc.gcd(12.5, 5) == 1.0
    assert calc.gcd(12.9, 6.9) == 6.0
    assert calc.gcd([10, None, 30, "hi"]) == 10.0
    assert nan_error_code(calc.gcd(-4, 6)) == 502


def test_drop_and_expand():
    grid = [[1, 2, 3], [4, 5, 6], [7, 8, 9]]
    assert calc.drop(grid, 1, -1) == [[4, 5], [7, 8]]
    assert calc.drop(grid, -2, 1) == [[2, 3]]
    assert calc.drop(grid, 3) == grid
    assert calc.drop(grid, -5) == grid
    assert calc.drop(grid, None) == grid
    assert calc.drop(grid, 3, 1) == [[2, 3], [5, 6], [8, 9]]
    assert calc.drop(grid, "#DIV/0!") == "#DIV/0!"

    assert calc.expand([[1, 2]], 2, 3, "-") == [[1, 2, "-"], ["-", "-", "-"]]
    exp_na = calc.expand([[1, 2]], 2, 2)
    assert exp_na[0] == [1, 2] and nan_error_code(exp_na[1][0]) == 0x7FFF and nan_error_code(exp_na[1][1]) == 0x7FFF
    assert calc.expand([[1, 2]], 2, 2, CalcRange([["x"]])) == [[1, 2], ["x", "x"]]
    assert calc.expand([[1, 2]], 2, 2, None) == [[1, 2], ["", ""]]
    assert calc.expand([[1, 2]], 2, 2, "#DIV/0!") == "#DIV/0!"
    assert nan_error_code(calc.expand([[1, 2], [3, 4]], 1, 2)) == 502
    assert nan_error_code(calc.expand([[1, 2], [3, 4]], None, 3)) == 502
    assert nan_error_code(calc.expand([[1, 2]], 0, 2)) == 502
    assert nan_error_code(calc.expand([[1]], 100_000, 100_000)) == 519
    assert nan_error_code(calc.drop([], 1)) == 502
    assert nan_error_code(calc.expand([], 1, 1)) == 502
    with pytest.raises(TypeError):
        calc.expand([[1, 2, 3]], 2, 3, CalcRange([["a", "b", "c"]]))
    with pytest.raises(TypeError):
        calc.expand([[1]], 2, 2, (7, 8))


def test_hstack():
    hs = calc.hstack([[1], [2]], [[3, 4]])
    assert hs[0] == [1, 3, 4] and hs[1][0] == 2 and nan_error_code(hs[1][1]) == 0x7FFF
    assert nan_error_code(calc.hstack([])) == 502


def test_decimal_multicell_range_raises():
    with pytest.raises(TypeError):
        calc.decimal(CalcRange([["10"], ["20"]]), 10)


def test_dcounta_skips_plain_nan_blanks():
    db = [
        ["Val", "Tag"],
        [1.0, "a"],
        [float("nan"), "a"],
        [None, "a"],
        ["", "a"],
        ["text", "a"],
        [9.0, "b"],
    ]
    assert calc.dcounta(db, "Val", [["Tag"], ["a"]]) == 2.0
    err_db = [["Val", "Tag"], [1.0, "a"], [NA_NAN, "a"]]
    err = calc.dcounta(err_db, "Val", [["Tag"], ["a"]])
    assert isinstance(err, float) and math.isnan(err) and nan_error_code(err) == 0x7FFF


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param((98, 9, 2), 36040.0, id="two_digit_year_1998"),
        pytest.param((1, 2, 1), 36923.0, id="two_digit_year_2001"),
        pytest.param((1900, 1, 32), 33.0, id="day_rolls_into_february"),
        pytest.param((1900, 222, 1), 6727.0, id="month_rolls_into_later_years"),
        pytest.param((1900, 2, 29), 61.0, id="no_1900_leap_day"),
        pytest.param((1900, 1, 22222), 22223.0, id="many_days"),
        pytest.param((2000, 0, 1), 36495.0, id="month_zero_is_previous_december"),
    ],
)
def test_date_follows_calc_year_and_rollover_rules(args, expected):
    # Values are LibreOffice 26.8's (POI's and Gnumeric's DATE test sheets).
    from plugin.scripting.calc_functions import date

    assert date(*args) == expected


def test_date_negative_year_is_illegal_argument():
    from plugin.scripting.calc_functions import date
    from plugin.scripting.venv.calc_functions_util import ILLEGAL_ARGUMENT_NAN, nan_error_code

    assert nan_error_code(date(-1, 1, 1)) == nan_error_code(ILLEGAL_ARGUMENT_NAN)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(36923.75, (2001.0, 2.0, 1.0), id="serial_with_time"),
        pytest.param("1975-06-21", (1975.0, 6.0, 21.0), id="iso_text"),
        pytest.param("6/30/1999", (1999.0, 6.0, 30.0), id="us_text"),
        pytest.param(True, (1899.0, 12.0, 31.0), id="true_is_serial_1"),
        pytest.param(None, (1899.0, 12.0, 30.0), id="blank_is_serial_0"),
    ],
)
def test_year_month_day_read_serials_and_date_text(value, expected):
    from plugin.scripting.calc_functions import day, month, year

    assert (year(value), month(value), day(value)) == expected


def test_year_of_text_that_is_not_a_date_is_value_error():
    from plugin.scripting.calc_functions import year
    from plugin.scripting.venv.calc_functions_util import VALUE_NAN, nan_error_code

    assert nan_error_code(year("abc")) == nan_error_code(VALUE_NAN)


def test_date_functions_read_a_text_date_argument():
    from plugin.scripting.calc_functions import eomonth, workday

    assert workday("1999-06-30", 3) == 36346.0
    assert eomonth("Jan11, 2015", 1) == 42063.0


def test_datevalue_keeps_a_coded_error():
    assert nan_error_code(calc.datevalue(NA_NAN)) == nan_error_code(NA_NAN)
    assert calc.ifna(lambda: calc.datevalue(NA_NAN), 0) == 0


def test_year_month_day_return_the_error_inside_a_range():
    rng = CalcRange([[36000.0], [NA_NAN]])
    for fn in (calc.year, calc.month, calc.day):
        assert nan_error_code(fn(rng)) == nan_error_code(NA_NAN)


@pytest.mark.parametrize(("serial", "part", "expected"), [(36923.0 - 1e-11, "month", 2.0), (21915.999999999996, "year", 1960.0)])
def test_date_parts_floor_like_calc(serial, part, expected):
    from plugin.scripting.venv.calc_functions_util import date_part

    assert date_part(serial, part) == expected


@pytest.mark.parametrize(
    ("val", "expected"),
    [
        ("14:30:00", (14.0, 30.0, 0.0)),
        ("2026-08-05 14:30:59", (14.0, 30.0, 59.0)),
        (14 / 24 + 30 / 1440 + 59 / 86400 - 1e-10, (14.0, 30.0, 59.0)),
        (23 / 24 + 59 / 1440 + 59.99 / 86400, (23.0, 59.0, 0.0)),
        (True, (0.0, 0.0, 0.0)),
        (False, (0.0, 0.0, 0.0)),
        ("TRUE", (0.0, 0.0, 0.0)),
        (-0.25, (18.0, 0.0, 0.0)),
        (-1e-17, (0.0, 0.0, 0.0)),
        (-1e-15, (23.0, 59.0, 0.0)),
        (1.0 - 1e-15, (23.0, 59.0, 0.0)),
        (1e15 + 0.5, (12.0, 0.0, 0.0)),
    ],
)
def test_hour_minute_second_match_calc(val, expected):
    assert (calc.hour(val), calc.minute(val), calc.second(val)) == expected


def test_hour_minute_second_reject_blank_text_and_invalid_strings():
    for fn in (calc.hour, calc.minute, calc.second):
        assert math.isnan(fn(None))
        assert math.isnan(fn(""))
        assert math.isnan(fn("not-a-time"))
        assert math.isnan(fn(float("inf")))
        assert nan_error_code(fn(NA_NAN)) == nan_error_code(NA_NAN)


def test_hour_minute_second_read_lookup_blank_as_zero():
    blank_lookup = calc.index(CalcRange([[0.5], [None]]), 2)
    assert calc.hour(blank_lookup) == 0.0
    assert calc.minute(blank_lookup) == 0.0
    assert calc.second(blank_lookup) == 0.0


def test_d_functions_skip_an_empty_criteria_row():
    # Calc makes no condition for an empty criteria row, so it does not match every record
    # (lo-database-dsum.fods: DSUM(database;"Weight";criteria) is 97, not the 433 of all rows).
    db = [["Name", "Age", "Weight"], ["Andy", 9, 40], ["Irene", 13, 42], ["Ivan", 15, 55]]
    crit = [["Age", "Weight"], [">12", None], [None, None]]
    assert calc.dsum(db, "Weight", crit) == 97.0
    assert calc.dcount(db, "Weight", crit) == 2.0
    # With no condition in any row, every record matches.
    assert calc.dsum(db, "Weight", [["Age"], [None]]) == 137.0


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        # LibreOffice 26.8: a day before 1582-10-15 is #VALUE!.
        pytest.param((101, 12, 1), "#VALUE!", id="year_101"),
        pytest.param((1582, 10, 14), "#VALUE!", id="last_invalid"),
        pytest.param((1582, 10, 15), -115858.0, id="first_valid"),
        pytest.param((1582, 9, 50), -115853.0, id="rolls_over_into_validity"),
    ],
)
def test_date_before_the_gregorian_calendar(args, expected):
    result = calc.date(*args)
    if expected == "#VALUE!":
        assert nan_error_code(result) == 519
    else:
        assert result == expected


@pytest.mark.parametrize("fn", [calc.dstdev, calc.dstdevp, calc.dvar, calc.dvarp])
def test_d_variance_functions_suppress_overflow_warning(fn):
    db = [["V"], [1e308], [-1e308]]
    crit = [["V"], [None]]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = fn(db, "V", crit)
    assert math.isinf(result)
    assert caught == []
