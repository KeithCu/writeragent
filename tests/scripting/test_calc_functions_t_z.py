# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Bad-input tables for public calc helpers whose names start with T–Z.

Each row is an input that was not already locked by an existing test. The
expected value is whatever that helper returns today: NaN, or a spreadsheet
error token. Text, blank, zero, or out-of-range inputs that return a normal
value are omitted — those are not errors.

Skipped because the four kinds are already tested, or they do not produce an
error: ``t``, ``text``, ``textjoin``, ``type``, ``unicode``, ``unique``, ``xor``.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from fractions import Fraction
import math
import struct
import warnings
from typing import Any

import numpy as np
import pandas as pd
import pytest

import plugin.scripting.calc_functions as calc
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_util import CalcText, DIV0_NAN, NA_NAN, VALUE_NAN, nan_error_code

_INF = float("inf")

# (function, kind, args, "nan" or an error token)
_BAD_INPUTS: list[tuple[str, str, tuple[Any, ...], Any]] = [
    # tdist: zero x is a real probability. Zero df, zero tails, and a tail
    # count outside 1 or 2 are #NUM! (NaN here).
    ("tdist", "text", ("text", 10, 2), ValueError),
    ("tdist", "blank", (None, 10, 2), TypeError),
    ("tdist", "blank-empty", ("", 10, 2), ValueError),
    ("tdist", "zero-df", (1.96, 0, 2), "nan"),
    ("tdist", "zero-tails", (1.96, 10, 0), "nan"),
    ("tdist", "out-of-range-x", (-1, 10, 2), "nan"),
    ("tdist", "out-of-range-tails", (1, 10, 3), "nan"),
    ("tdist", "out-of-range-inf-tails", (1, 10, _INF), OverflowError),
    # textafter / textbefore: instance 0 and a text instance are already tested.
    ("textafter", "blank", ("", "-", 1), "nan"),
    ("textafter", "blank-delimiter", ("a-b", "", 1), "nan"),
    ("textafter", "blank-instance", ("a-b", "-", None), "nan"),
    ("textafter", "out-of-range-instance", ("a-b", "-", 99), "nan"),
    ("textafter", "out-of-range-inf-instance", ("a-b", "-", _INF), "nan"),
    ("textbefore", "blank", ("", "-", 1), "nan"),
    ("textbefore", "blank-delimiter", ("a-b", "", 1), "nan"),
    ("textbefore", "blank-instance", ("a-b", "-", None), "nan"),
    ("textbefore", "out-of-range-instance", ("a-b", "-", 99), "nan"),
    # textsplit: empty text is NaN; an empty delimiter does not split (lcl_SplitText),
    # and non-empty text with a wild match_mode still splits.
    ("textsplit", "blank-delimiter", ("a-b", ""), [["a-b"]]),
    ("textsplit", "blank-text", ("", ","), "nan"),
    # time: text hour and a negative remainder are already tested. Zero is a
    # real time (0).
    ("time", "blank", (None, 0, 0), TypeError),
    ("time", "blank-empty", ("", 0, 0), ValueError),
    ("time", "out-of-range-inf", (_INF, 0, 0), "nan"),
    ("timevalue", "text", ("abc",), "nan"),
    ("timevalue", "blank", ("",), "nan"),
    ("timevalue", "blank-none", (None,), "nan"),
    ("timevalue", "zero", (0,), "nan"),
    ("timevalue", "out-of-range", ("25:00:00",), "nan"),
    ("tinv", "text", ("nope", 10), ValueError),
    ("tinv", "blank", (None, 10), TypeError),
    ("tinv", "blank-empty", ("", 10), ValueError),
    ("tinv", "zero-prob", (0, 10), "nan"),
    ("tinv", "zero-df", (0.05, 0), "nan"),
    ("tinv", "out-of-range-prob", (1.5, 10), "nan"),
    ("tinv", "out-of-range-df", (0.05, 0.5), "nan"),
    # trend: an empty known_y is Err:504. A flat zero series fits.
    ("trend", "text", (["a", "b"],), "Err:502"),
    ("trend", "blank", ([None, None],), "Err:502"),
    ("trend", "blank-none", (None,), "Err:502"),
    ("trend", "out-of-range-shape", ([1.0, 2.0, 3.0], [1.0, 2.0]), "Err:502"),
    # trimmean: text cells, a blank cell, and a text percent are already NaN.
    # Percent 0 is the untrimmed mean.
    ("trimmean", "blank-empty", ([], 0.2), "nan"),
    ("trimmean", "out-of-range-percent", ([1.0, 2.0, 3.0, 4.0], 1), "nan"),
    ("trimmean", "out-of-range-negative", ([1.0, 2.0, 3.0, 4.0], -0.1), "nan"),
    ("ttest", "text", (["a", "b"], [1, 2, 3], 2, 2), "nan"),
    ("ttest", "blank", ([None, None], [1, 2, 3], 2, 2), "nan"),
    ("ttest", "zero-tails", ([1, 2, 3], [2, 3, 4], 0, 1), "nan"),
    ("ttest", "zero-type", ([1, 2, 3], [2, 3, 4], 2, 0), "nan"),
    ("ttest", "out-of-range-tails", ([1, 2, 3], [2, 3, 4], 3, 1), "nan"),
    ("ttest", "out-of-range-type", ([1, 2, 3], [2, 3, 4], 2, 4), "nan"),
    ("ttest", "out-of-range-inf-tails", ([1, 2, 3], [2, 3, 4], _INF, 1), OverflowError),
    # unichar: a negative code point is already NaN.
    ("unichar", "text", ("A",), ValueError),
    ("unichar", "blank", (None,), TypeError),
    ("unichar", "blank-empty", ("",), ValueError),
    ("unichar", "zero", (0,), "nan"),
    ("unichar", "out-of-range", (0x110000,), "nan"),
    ("unichar", "out-of-range-inf", (_INF,), OverflowError),
    # vara / varpa: text, blank, and zero are coerced to numbers (variance 0
    # when there are enough). Fewer than two samples is the error for VARA;
    # VARPA of one number is 0, and only the empty call is NaN.
    ("vara", "blank-empty", (), "nan"),
    ("vara", "out-of-range-count", (1,), "nan"),
    ("varpa", "blank-empty", (), "nan"),
    # weekday / weeknum: serial 0 is a real date. Return type 4 / 3 is already NaN.
    ("weekday", "text", ("nope",), "nan"),
    ("weekday", "blank", (None,), "nan"),
    ("weekday", "blank-empty", ("",), "nan"),
    ("weekday", "out-of-range-serial", (10**12,), "nan"),
    ("weekday", "out-of-range-negative", (-10**9,), "nan"),
    ("weekday", "out-of-range-inf", (_INF,), "nan"),
    ("weekday", "out-of-range-type", (44927, 0), "nan"),
    ("weekday", "text-type", (44927, "nope"), ValueError),
    ("weeknum", "text", ("nope",), "nan"),
    ("weeknum", "blank", (None,), "nan"),
    ("weeknum", "blank-empty", ("",), "nan"),
    ("weeknum", "out-of-range-serial", (10**12,), "nan"),
    ("weeknum", "out-of-range-negative", (-10**9,), "nan"),
    ("weeknum", "out-of-range-inf", (_INF,), "nan"),
    ("weeknum", "out-of-range-type", (44927, 0), "nan"),
    ("weeknum", "text-type", (44927, "x"), ValueError),
    # weibull: x of 0 is a real cdf. Zero or negative shape/scale is #NUM!.
    ("weibull", "text", ("x", 1, 1), ValueError),
    ("weibull", "blank", (None, 1, 1), TypeError),
    ("weibull", "blank-empty", ("", 1, 1), ValueError),
    ("weibull", "zero-alpha", (1, 0, 1), "nan"),
    ("weibull", "zero-beta", (1, 1, 0), "nan"),
    ("weibull", "out-of-range-x", (-1, 1, 1), "nan"),
    ("weibull", "out-of-range-alpha", (1, -1, 1), "nan"),
    # workday: a text day count is already NaN. Zero days and a negative
    # count are real dates. A holiday that does not parse is ignored.
    ("workday", "text-start", ("nope", 1), "nan"),
    ("workday", "blank-days", (46181, None), "nan"),
    ("workday", "blank-start", (None, 1), "nan"),
    ("workday", "blank-empty", ("", 1), "nan"),
    ("workday", "out-of-range-inf", (46181, _INF), "nan"),
    # workday_intl: text days, a blank weekend, and weekend codes 0/8/18
    # are already NaN.
    ("workday_intl", "text-start", ("nope", 1, 1), "nan"),
    ("workday_intl", "blank-days", (46181, None, 1), "nan"),
    ("workday_intl", "blank-start", (None, 1, 1), "nan"),
    ("workday_intl", "out-of-range-inf", (46181, _INF, 1), "nan"),
    # xirr: a zero guess still finds the root. The tiny-derivative case is
    # already NaN.
    ("xirr", "text", (["a", "b"], [1, 2]), "nan"),
    ("xirr", "blank", ([None, None], [1, 2]), "nan"),
    ("xirr", "blank-empty", ([], []), "nan"),
    ("xirr", "blank-none", (None, None), "nan"),
    ("xirr", "out-of-range-length", ([-100, 110], [0]), "nan"),
    ("xirr", "out-of-range-guess", ([-100, 110], [0, 365], -2), "nan"),
    ("xirr", "text-guess", ([-100, 110], [0, 365], "g"), "nan"),
    # xlookup: return shape mismatches report Err:504.
    ("xlookup", "out-of-range-return", ("b", ["a", "b"], [1]), "Err:504"),
    ("xlookup", "out-of-range-rows", ("c", ["a", "b", "c"], [["x"], ["y"]]), "Err:504"),
    ("xlookup", "out-of-range-column", ("b", [["a"], ["b"]], [[10]]), "Err:504"),
    # xmatch: a blank that occurs in the lookup vector is a hit, not an error.
    ("xmatch", "text", ("z", [1, 2, 3]), "nan"),
    ("xmatch", "zero", (0, [1, 2, 3]), "nan"),
    ("xmatch", "blank-empty", ("a", []), "nan"),
    ("xmatch", "out-of-range-mode", (1, [1, 2], 9), "nan"),
    # xnpv: rate <= -1 is already NaN. Rate 0 is a real present value.
    ("xnpv", "text", ("rate", [-100, 110], [0, 365]), "nan"),
    ("xnpv", "blank", (None, [-100, 110], [0, 365]), "nan"),
    ("xnpv", "blank-empty-rate", ("", [-100, 110], [0, 365]), "nan"),
    ("xnpv", "blank-values", (0.1, [], []), "nan"),
    ("xnpv", "text-values", (0.1, ["a", "b"], [0, 365]), "nan"),
    ("xnpv", "out-of-range-length", (0.1, [-100, 110], [0]), "nan"),
    # yearfrac: basis 0–4 on real dates is already tested. Equal serial 0 is 0.
    ("yearfrac", "text", ("nope", 45292), "nan"),
    ("yearfrac", "blank", (None, 45292), "nan"),
    ("yearfrac", "blank-empty", ("", 45292), "nan"),
    ("yearfrac", "out-of-range-basis", (44927, 45292, 5), "nan"),
    ("yearfrac", "out-of-range-negative-basis", (44927, 45292, -1), "nan"),
    ("yearfrac", "text-basis", (44927, 45292, "b"), "nan"),
    ("yearfrac", "out-of-range-inf", (_INF, 45292, 1), "nan"),
    # ztest: a negative sigma is a real scale. Zero sigma and zero variance
    # are #DIV/0! (NaN here).
    ("ztest", "text", (["a", "b"], 1), "nan"),
    ("ztest", "blank", ([None, None], 1), "nan"),
    ("ztest", "blank-empty", ([], 1), "nan"),
    ("ztest", "blank-none", (None, 1), "nan"),
    ("ztest", "zero-sigma", ([1, 2, 3], 2, 0), "nan"),
    ("ztest", "zero-variance", ([5, 5, 5], 5), "nan"),
    ("ztest", "text-x", ([1, 2, 3], "x"), ValueError),
    ("ztest", "blank-x", ([1, 2, 3], None), TypeError),
    ("ztest", "text-sigma", ([1, 2, 3], 2, "s"), ValueError),
]


def _case_id(case: tuple[str, str, tuple[Any, ...], Any]) -> str:
    name, kind, _unused_args, _unused_expected = case
    return f"{name}-{kind}"


@pytest.mark.parametrize(
    ("name", "kind", "args", "expected"),
    _BAD_INPUTS,
    ids=[_case_id(case) for case in _BAD_INPUTS],
)
def test_t_z_bad_input(name: str, kind: str, args: tuple[Any, ...], expected: Any) -> None:
    """Text, blank, zero, and out-of-range inputs return the helper's error."""
    if isinstance(expected, type) and issubclass(expected, BaseException):
        with pytest.raises(expected):
            getattr(calc, name)(*args)
        return
    result = getattr(calc, name)(*args)
    if expected == "nan":
        assert isinstance(result, float) and math.isnan(result), (name, kind, result)
    else:
        assert result == expected, (name, kind, result)


def test_xmatch_bad_mode_raises():
    # Bad match_mode now raises instead of being caught by _find_match_index;
    # worker maps ValueError -> #VALUE! and OverflowError -> #NUM!.
    with pytest.raises(ValueError):
        calc.xmatch(1, [1], "bad")
    with pytest.raises(OverflowError):
        calc.xmatch(1, [1], _INF)


def test_yearfrac_reversed_dates():
    # Regression R1: yearfrac swaps start and end dates if start > end
    fwd = calc.yearfrac(44000, 45000, 1)
    rev = calc.yearfrac(45000, 44000, 1)
    assert fwd > 0.0
    assert abs(fwd - rev) < 1e-9


def _serial(y: int, m: int, d: int) -> float:
    return float((dt.date(y, m, d) - dt.date(1899, 12, 30)).days)


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        # Values from LibreOffice 26.8 YEARFRAC(...;0). GetYearFrac moves the end date to the
        # 30th only when the start is also the last day of February, unlike DAYS360.
        ((2010, 2, 28), (2011, 2, 28), 1.0),
        ((2000, 2, 29), (2008, 2, 29), 8.0),
        ((2008, 2, 29), (2010, 2, 28), 2.0),
        ((2010, 2, 28), (2010, 3, 31), 31 / 360),
        ((2010, 1, 31), (2010, 2, 28), 28 / 360),
        ((2010, 1, 31), (2010, 3, 31), 60 / 360),
        ((2010, 3, 30), (2010, 3, 31), 0.0),
        ((2010, 3, 31), (2010, 2, 28), 31 / 360),
    ],
)
def test_yearfrac_basis0_matches_calc(start, end, expected):
    assert calc.yearfrac(_serial(*start), _serial(*end), 0) == pytest.approx(expected)


def test_yearfrac_reads_date_text():
    # YEARFRAC("2008-01-31";DATE(2008;5;1);0) is 0.252777... in LibreOffice 26.8.
    assert calc.yearfrac("2008-01-31", _serial(2008, 5, 1), 0) == pytest.approx(91 / 360)


def test_trimmean_skips_blanks_and_text():
    # Regression R2: trimmean skips blanks, text, and bools per Excel spec
    assert calc.trimmean([1, 2, None, 4, 5], 0.2) == 3.0
    assert calc.trimmean([1, 2, "text", 4, 5], 0.2) == 3.0
    assert calc.trimmean([1, 2, True, 4, 5], 0.2) == 3.0


def test_text_extended_formats():
    # Extended formats for text()
    assert calc.text(1234.5, "0.0") == "1234.5"
    assert calc.text(1234.567, "0.000") == "1234.567"
    assert calc.text(1234.5, "#,##0.00") == "1,234.50"
    assert calc.text(0.125, "0%") == "13%"
    assert calc.text(0.125, "0.0%") == "12.5%"
    assert calc.text(45000, "yyyy-mm-dd") == "2023-03-15"
    assert calc.text(45000, "MMMM") == "March"
    assert calc.text(45000, "MMM") == "Mar"


def test_textsplit_preserves_case():
    # Bug Z10: textsplit with match_mode=1 preserves casing of original text
    res = calc.textsplit("Hello World", "world", match_mode=1)
    assert res == [["Hello ", ""]]


def test_type_numpy_bool_and_calc_errors():
    # Bug Z7: calc errors are 16.0. A logical is a number in LibreOffice: TYPE(TRUE()) is 1 (26.8).
    assert calc.type(np.bool_(True)) == 1.0
    assert calc.type(True) == 1.0
    assert calc.type(10) == 1.0
    assert calc.type(np.int64(10)) == 1.0
    assert calc.type("#VALUE!") == 16.0
    assert calc.type(float("nan")) == 16.0


def test_type_unwraps_one_cell_range():
    assert calc.type(CalcRange([["a"]])) == 2.0
    assert calc.type("a") == 2.0
    assert calc.type(CalcRange([[1]])) == 1.0
    assert calc.type(CalcRange([[True]])) == 1.0
    assert calc.type(CalcRange([[None]])) == 1.0
    assert calc.type(CalcRange([[float("nan")]])) == 16.0
    assert calc.type(CalcRange([["#VALUE!"]])) == 16.0
    assert calc.type(CalcRange([[1, 2]])) == 64.0
    assert calc.type(CalcRange([["a"], ["b"]])) == 64.0


def test_yield_helpers():
    # yielddisc and yieldmat calculations; yield_calc not implemented
    yd = calc.yielddisc(45000, 45365, 95, 100, 3)
    assert not math.isnan(yd)
    assert yd > 0.0

    ym = calc.yieldmat(45000, 46000, 44000, 0.05, 98, 0)
    assert not math.isnan(ym)
    assert ym > 0.0


def test_trend_const_and_multivariate():
    # Bug Z12: trend const=False and multivariate input
    y = [2, 4, 6, 8]
    x = [1, 2, 3, 4]
    pred = calc.trend(y, x, [5, 6])
    assert np.allclose(pred, [10.0, 12.0], atol=1e-6)

    # Same-shaped 2x2 blocks are one x variable, matching Calc CheckMatrix nCase 1.
    same_shape = calc.trend([[1, 2], [4, 8]], [[1, 2], [3, 4]])
    assert np.allclose(same_shape, [[0.3, 2.6], [4.9, 7.2]], atol=1e-9)

    # Large x near 1e8 stays centred and matches the 1..5 fit.
    y5 = [3, 5, 20, 25, 90]
    assert np.allclose(
        calc.trend(y5, [100000001, 100000002, 100000003, 100000004, 100000005]),
        calc.trend(y5, [1, 2, 3, 4, 5]),
        atol=1e-9,
    )
    assert calc.trend([1, 2, 3], [7, 7, 7]) == "#VALUE!"


def _serial(year: int, month: int, day: int) -> int:
    return dt.date(year, month, day).toordinal() - 693594


def test_text_percent_scales_in_decimal():
    # 0.285 * 100 is 28.499999999999996, which rounded to 28%.
    assert calc.text(0.285, "0%") == "29%"
    assert calc.text(-0.285, "0%") == "-29%"
    assert calc.text(0.145, "0%") == "15%"
    assert math.isnan(calc.text(float("inf"), "0%"))


def test_yearfrac_basis1_is_actual_actual():
    # GetYearFrac basis 1. A flat /365.25 made a full 2023 about 0.99932.
    assert calc.yearfrac(_serial(2023, 1, 1), _serial(2024, 1, 1), 1) == 1.0
    assert calc.yearfrac(_serial(2024, 1, 1), _serial(2023, 1, 1), 1) == 1.0
    assert calc.yearfrac(_serial(2024, 1, 1), _serial(2025, 1, 1), 1) == 1.0
    # Same leap year uses 366 even when the slice misses 29 February.
    assert calc.yearfrac(_serial(2024, 3, 1), _serial(2024, 4, 1), 1) == 31 / 366
    assert calc.yearfrac(_serial(2020, 1, 1), _serial(2022, 1, 1), 1) == 731 / (1096 / 3)
    assert calc.yearfrac(_serial(2022, 1, 1), _serial(2020, 1, 1), 1) == 731 / (1096 / 3)
    assert calc.yearfrac(_serial(2023, 1, 1), _serial(2024, 6, 1), 1) == 517 / (731 / 2)


def test_yield_rejects_reversed_dates():
    assert math.isnan(calc.yielddisc(45365, 45000, 95, 100))
    assert math.isnan(calc.yieldmat(45000, 46000, 45100, 0.05, 98, 0))
    # Issue equal to settlement is allowed.
    same_issue = calc.yieldmat(45000, 46000, 45000, 0.05, 98, 0)
    assert isinstance(same_issue, float) and math.isfinite(same_issue)


def test_xlookup_default_miss_is_not_available():
    assert calc.xlookup("z", ["a"], [1]) == "#N/A"
    assert calc.xlookup("z", ["a"], [1], None) is None
    assert calc.xlookup("z", ["a"], [1], "missing") == "missing"


def test_textjoin_whole_numbers_drop_decimal():
    assert calc.textjoin(",", True, [1.0, 2.0, 3.0]) == "1,2,3"
    assert calc.textjoin(",", True, [1.5, 2.0]) == "1.5,2"
    assert calc.textjoin(",", True, [True, 1.0]) == "True,1"
    assert calc.textjoin(",", True, [np.float32(1.0), np.float32(1.5), np.bool_(True)]) == "1,1.5,True"
    assert calc.textjoin(",", True, [np.longdouble(2.0)]) == "2"
    assert calc.textjoin(",", True, [0.1 + 0.2, 1e20, 1e-5]) == "0.3,1E+020,0.00001"


def test_unique_casefold_bool_and_nan():
    assert calc.unique(["A", "a"]) == ["A"]
    assert calc.unique(["A", "a"], unique_only=True) == []
    assert calc.unique([True, 1, 1.0]) == [True, 1]
    # Bug Z2: unique does not stringify numbers (1 and '1' stay distinct)
    assert calc.unique([1, "1", 2]) == [1, "1", 2]
    assert calc.unique([["A"], ["a"]]) == [["A"]]
    got = calc.unique([float("nan"), float("nan"), 1.0])
    assert len(got) == 2
    assert isinstance(got[0], float) and math.isnan(got[0])
    assert got[1] == 1.0


def test_tinv_weibull_ztest_overflow():
    # float(10**400) raises OverflowError inside the helper. Evaluating it
    # here would raise before the call.
    huge = 10**400
    assert math.isnan(calc.tinv(huge, 10))
    assert math.isnan(calc.weibull(huge, 1, 1))
    assert math.isnan(calc.ztest([1, 2, 3], 2, float("inf")))


def test_xirr_rejects_rate_at_or_below_minus_one():
    assert math.isnan(calc.xirr([-100, 110], [0, 365], -1))
    rate = calc.xirr([-10000, 2750, 4250, 3250, 2750], [44197, 44562, 44927, 45292, 45658])
    assert isinstance(rate, float) and math.isfinite(rate)


def test_weeknum_december_54_is_week_1():
    # 2012-12-31 with a Monday week start is week 54 before the clamp.
    # Date::GetWeekOfYear sets 54 to 1. Return type 2 is that Monday start.
    assert calc.weeknum(_serial(2012, 12, 31), 2) == 1.0


def test_textsplit_non_one_match_mode_stays_sensitive():
    assert calc.textsplit("a-b", "") == [["a-b"]]
    assert calc.textsplit("Hello World", "world", match_mode=2) == [["Hello World"]]


def test_xirr_stop_is_scale_invariant():
    # abs(NPV) < 1e-7 returned the 0.1 guess: NPV at 0.1 is about 9e-8.
    # getXirr's absolute 1e-10 NPV stop cannot pin a 1e-6 cash flow to
    # 1e-6 relative. It must still land near 0.2, not on the guess.
    small = calc.xirr([-1e-6, 1.2e-6], [0, 365])
    large = calc.xirr([-1e10, 1.2e10], [0, 365])
    assert math.isclose(small, 0.2, abs_tol=1e-3)
    assert abs(small - 0.1) > 0.05
    assert math.isclose(large, 0.2, rel_tol=1e-6)
    classic = calc.xirr([-10000, 2750, 4250, 3250, 2750], [44197, 44562, 44927, 45292, 45658])
    assert math.isclose(classic, 0.1153874812592906, rel_tol=1e-6)
    assert math.isnan(calc.xirr([-1, 1e-20], [0, 365], 0.1))
    assert math.isnan(calc.xirr([-100, 110], [0, 365], -1))


def test_ztest_skips_blanks_and_propagates_errors():
    # ScZTest skips blanks and text, counts TRUE as 1, and errors the call
    # when a cell is an error or fewer than two numbers remain.
    pair = calc.ztest([1, 3], 2)
    assert math.isclose(calc.ztest([1, None, 3], 2), pair)
    assert math.isclose(calc.ztest([1, "x", 3], 2), pair)
    assert not math.isclose(calc.ztest([1, True, 3], 2), pair)
    assert math.isnan(calc.ztest([1, float("nan"), 3], 2))
    assert calc.ztest([1, "#VALUE!", 3], 2) == "#VALUE!"
    assert math.isnan(calc.ztest([1], 0, 1))
    assert math.isnan(calc.ztest([1, 2, 3], 2, float("inf")))


def test_tdist_tinv_floor_degrees_of_freedom():
    assert math.isclose(calc.tdist(1, 2.7, 1), calc.tdist(1, 2, 1))
    assert math.isclose(calc.tinv(0.05, 2.7), calc.tinv(0.05, 2))
    assert math.isfinite(calc.tdist(1, 2.7, 1))
    assert math.isfinite(calc.tinv(0.05, 2.7))


def test_trend_false_string_drops_intercept():
    y = [3, 5, 7]
    x = [1, 2, 3]
    forced = calc.trend(y, x, [4], False)
    assert np.allclose(calc.trend(y, x, [4], "FALSE"), forced)
    assert not np.allclose(calc.trend(y, x, [4]), forced)
    assert calc.trend([]) == "Err:504"


def test_xnpv_bad_value_is_nan():
    assert math.isnan(calc.xnpv(0.1, ["a", 1], [0, 365]))
    assert math.isclose(calc.xnpv(0.1, [-100, 110], [0, 365]), 0.0, abs_tol=1e-9)


def test_text_large_integer_is_not_scientific():
    assert calc.text(1e30, "0") == "1" + "0" * 30
    assert calc.text(0.285, "0%") == "29%"


def test_xlookup_one_d_returns_python_int():
    found = calc.xlookup(20, [10, 20], [100, 200])
    assert isinstance(found, int)
    assert not isinstance(found, np.generic)
    assert found == 200
    assert calc.xlookup("z", ["a"], [1]) == "#N/A"


def test_xlookup_mixed_return_keeps_numbers():
    # asarray without dtype turned 5 into the string "5".
    found = calc.xlookup(5, ["x", 5], ["x", 5])
    assert isinstance(found, int)
    assert found == 5
    row = calc.xlookup("b", ["a", "b"], [["a", 1], ["b", 2]])
    assert row == ["b", 2]
    assert isinstance(row[1], int)


def test_tinv_tiny_probability_stays_finite():
    # ppf(1 - p/2) rounds to 1 and returns inf once p is about 1e-16.
    tiny = calc.tinv(1e-16, 10)
    assert math.isfinite(tiny)
    assert math.isclose(tiny, 109.38147004761092, rel_tol=1e-6)
    assert math.isclose(calc.tinv(0.05, 10), 2.2281388519649385, rel_tol=1e-9)
    assert math.isclose(calc.tinv(1, 10), 0.0, abs_tol=1e-9)


def test_weeknum_year_9999_does_not_raise():
    # The week after 9999-12-31 would be date(10000, 1, 1), which weeknum's try must catch.
    serial = _serial(9999, 12, 31)
    assert calc.weeknum(serial, 1) == 1.0
    assert calc.weeknum(serial, 16) == 53.0


def test_textbefore_negative_match_end_is_empty():
    # The virtual delimiter for a negative instance sits at offset 0.
    assert calc.textbefore("a-b-c", "-", -3, match_end=1) == ""
    assert calc.textbefore("a-b-c", "-", 3, match_end=1) == "a-b-c"
    # lower() of İ changed the length, so the cut included the delimiter.
    assert calc.textbefore("aİb", "b", match_mode=1) == "aİ"
    # rfind counted an overlapping second "aa".
    assert calc.textbefore("aaa", "aa", -1) == ""


def test_trimmean_huge_percent_is_nan():
    assert math.isnan(calc.trimmean([1, 2, 3, 4], 10**400))


def test_flag_strings_follow_getdouble():
    # Calc GetBool reads "0" as false and TRUE/FALSE (any case) as booleans,
    # matching the TEXTJOIN and WEIBULL probe lines; other text is an error.
    assert calc.textjoin(",", "0", ["a", "", "b"]) == "a,,b"
    assert calc.textjoin(",", "FALSE", ["a", ""]) == "a,"
    assert calc.textjoin(",", "TRUE", ["a", "", "b"]) == "a,b"
    assert calc.textjoin(",", "yes", ["a", ""]) == "#VALUE!"
    assert calc.textjoin(",", False, ["a", "", "b"]) == "a,,b"
    assert calc.unique([[1, 2], [3, 4]], "0") == [[1, 2], [3, 4]]
    assert calc.unique([[1, 1], [2, 2]], "FALSE") == [[1, 1], [2, 2]]
    assert calc.unique([[1, 1], [2, 2]], "TRUE") == [[1], [2]]
    assert calc.unique([[1, 2]], "yes") == "#VALUE!"
    assert math.isclose(calc.weibull(1, 1, 1, "0"), calc.weibull(1, 1, 1, False))
    assert math.isclose(calc.weibull(1, 2, 1, "False"), 0.7357588823428847)
    assert math.isclose(calc.weibull(1, 2, 1, "TRUE"), 0.6321205588285577)
    with pytest.raises(ValueError):
        calc.weibull(1, 1, 1, "yes")
    assert calc.textsplit("a,,b", ",", ignore_empty="0") == [["a", "", "b"]]
    assert calc.textsplit("a--b", "-", ignore_empty="FALSE") == [["a", "", "b"]]
    assert calc.textsplit("a--b", "-", ignore_empty="TRUE") == [["a", "b"]]
    assert math.isnan(calc.textsplit("a-b", "-", ignore_empty="yes"))


def test_trend_scalar_is_one_by_one():
    # A scalar new_x is 0-d. shape[0] raised IndexError.
    y = [2, 4, 6, 8]
    x = [1, 2, 3, 4]
    pred = calc.trend(y, x, 11)
    assert np.allclose(pred, [22.0], atol=1e-6)
    assert np.allclose(pred, calc.trend(y, x, [11]), atol=1e-6)
    assert calc.trend(y, 11, [4, 5]) == "Err:502"
    assert np.allclose(calc.trend(6, 2, 4, False), [12.0], atol=1e-6)


def test_match_end_zero_string_is_false():
    # GetBool of "0" and of the text FALSE is false; "TRUE" is true.
    assert math.isnan(calc.textbefore("a-b-c", "-", 3, match_end="0"))
    assert calc.textbefore("a-b-c", "-", 3, match_end="1") == "a-b-c"
    assert math.isnan(calc.textbefore("a-b-c", "-", 3, match_end="FALSE"))
    assert calc.textbefore("a-b-c", "-", 3, match_end="TRUE") == "a-b-c"
    assert math.isnan(calc.textafter("a-b-c", "-", -3, match_end="0"))
    assert calc.textafter("a-b-c", "-", -3, match_end="1") == "a-b-c"
    assert math.isnan(calc.textafter("a-b-c", "-", -3, match_end="FALSE"))
    assert calc.textafter("a-b", "", if_not_found="NF") == "NF"


def test_xirr_and_xnpv_truncate_dates():
    # sal_Int32 drops the fraction. 365.9 is the same year as 365.
    whole = calc.xnpv(0.1, [-100, 110], [0, 365])
    frac = calc.xnpv(0.1, [-100, 110], [0.9, 365.9])
    assert math.isclose(frac, whole, abs_tol=1e-9)
    dates = [44197, 44562, 44927, 45292, 45658]
    flows = [-10000, 2750, 4250, 3250, 2750]
    assert math.isclose(
        calc.xirr(flows, [d + 0.9 for d in dates]),
        calc.xirr(flows, dates),
        rel_tol=1e-9,
    )
    # getXirr does not reject a date earlier than the first.
    early = calc.xnpv(0.1, [-100, 110], [10, 0])
    assert isinstance(early, float) and math.isfinite(early)


def test_text_rejected_format_is_nan():
    assert math.isnan(calc.text(1234.5, "0/"))
    assert calc.text(1234.5, "$#,##0.00") == "$1,234.50"
    assert calc.text(1234.5, "0.00E+00") == "1.23E+03"
    assert calc.text(1234.5, "yyyy-mm-dd hh:mm") == "1903-05-18 12:00"
    assert calc.text(1234.5, "") == ""  # as ScText does for a number and an empty format
    assert calc.text("abc", "0") == "abc"
    assert calc.text(1234.5, "0.00") == "1234.50"


def test_textjoin_propagates_errors_and_flattens_ranges():
    assert calc.textjoin(",", True, ["a", "#VALUE!", "b"]) == "#VALUE!"
    assert calc.textjoin(",", False, ["a", "#VALUE!"]) == "#VALUE!"
    assert calc.textjoin(",", True, ["a", "#DIV/0!", "b"]) == "#DIV/0!"
    assert calc.textjoin(",", True, ["a", "Err:502", "b"]) == "Err:502"
    assert math.isnan(calc.textjoin(",", True, ["a", float("nan"), "b"]))
    assert _nan_low32(calc.textjoin(",", True, ["a", DIV0_NAN, "b"])) == 532
    assert calc.textjoin(",", True, ["a", None, "b"]) == "a,b"
    assert calc.textjoin(",", False, ["a", None, "b"]) == "a,,b"
    assert calc.textjoin(",", True, ["a", "  ", "b"]) == "a,b"
    assert calc.textjoin(",", True, [[1, 2], [3]]) == "1,2,3"
    assert calc.textjoin(",", True, [[1.0, 2.0], [3.0, 4.0]]) == "1,2,3,4"
    assert calc.textjoin(",", True, "ab") == "ab"
    assert calc.textjoin(",", True, [True, 1.0]) == "True,1"


def _nan_low32(val: float) -> int:
    return struct.unpack("Q", struct.pack("d", val))[0] & 0xFFFFFFFF


def test_textsplit_empty_text_is_nan_and_pad_is_nan():
    assert math.isnan(calc.textsplit("", ","))
    assert math.isnan(calc.textsplit("", ",", ignore_empty=True))
    padded = calc.textsplit("a,b;c", ",", ";")
    assert padded[0] == ["a", "b"]
    assert padded[1][0] == "c"
    assert math.isnan(padded[1][1])
    assert _nan_low32(padded[1][1]) == 0x7FFF
    assert calc.textsplit("a,b;c", ",", ";", pad_with="x") == [["a", "b"], ["c", "x"]]


def test_unique_ragged_input():
    res = calc.unique([[1, 2], [1]])
    assert res == [[1, 2], [1, ""]]


def test_text_date_time_formats():
    d = _serial(2024, 1, 15)
    assert calc.text(d, "yyyy-mm-dd") == "2024-01-15"
    assert calc.text(d, "dd/mm/yyyy") == "15/01/2024"
    assert calc.text(d, "mmm d, yyyy") == "Jan 15, 2024"
    assert calc.text(0.5, "hh:mm:ss") == "12:00:00"
    assert calc.text(0.75, "hh:mm:ss") == "18:00:00"
    assert calc.text(-0.25, "hh:mm:ss") == "18:00:00"


def test_xor_propagates_err_code():
    assert calc.xor(["Err:502", True]) == "Err:502"


def test_xor_accepts_calc_range():
    assert calc.xor(CalcRange([[True], [False]])) is True
    assert calc.xor(CalcRange([[True], [True]])) is False
    assert calc.xor(CalcRange([["text"], [True]])) is True
    assert calc.xor(CalcRange([["Err:502", True]])) == "Err:502"


def test_text_and_trend_shared_helpers_unchanged():
    assert calc.text(-0.001, "0.00") == "0.00"
    assert calc.text(-2.5, "0") == "-3"
    assert calc.text(1e30, "#,##0.00") == "1," + "000," * 9 + "000.00"
    assert np.allclose(calc.trend([1, 2, 3], [[1, 2, 3]], [[4], [5]]), [[4.0], [5.0]])
    assert np.allclose(calc.trend([1, 2, 3, 4], [[1, 2, 3, 4], [2, 1, 5, 4]], [[5], [6]]), [5.0])
    assert calc.trend(5, 3) == "Err:504"
    assert calc.trend(5) == "Err:504"
    assert calc.trend([1, 2], [[1, 2], [3, 5]]) == "Err:504"
    assert math.isclose(calc.trend(5, 3, 4, False)[0], 20.0 / 3.0, rel_tol=1e-9)


def test_xmatch_miss_and_bad_mode_nan_payload():
    miss = calc.xmatch(9, [1, 2])
    assert math.isnan(miss)
    assert _nan_low32(miss) == 0x7FFF

    bad_mode = calc.xmatch(9, [1, 2], match_mode=9)
    assert math.isnan(bad_mode)
    assert _nan_low32(bad_mode) == 504

    bad_mode_na_lookup = calc.xmatch(NA_NAN, [1, 2], match_mode=9)
    assert math.isnan(bad_mode_na_lookup)
    assert _nan_low32(bad_mode_na_lookup) == 504

    plain_nan_lookup = calc.xmatch(float("nan"), [1, 2])
    assert math.isnan(plain_nan_lookup)
    assert _nan_low32(plain_nan_lookup) == 0

    for smode in (0, 3, -3):
        hit = calc.xmatch(1, [1, 2], search_mode=smode)
        miss_sm = calc.xmatch(9, [1, 2], search_mode=smode)
        assert math.isnan(hit) and _nan_low32(hit) == 504
        assert math.isnan(miss_sm) and _nan_low32(miss_sm) == 504
    assert calc.xmatch(2, [1, 2], search_mode=2) == 2.0
    assert calc.xmatch(2, [1, 2], search_mode=-2) == 2.0
    assert calc.xmatch(2, [1, 2], search_mode=2.6) == 2.0


def test_xlookup_invalid_mode_is_err_504():
    for mode in (9, -2, 3):
        assert calc.xlookup(1, [1, 2], [10, 20], match_mode=mode) == "Err:504"
        assert calc.xlookup(9, [1, 2], [10, 20], if_not_found="miss", match_mode=mode) == "Err:504"
    for smode in (0, 3, -3):
        assert calc.xlookup(1, [1, 2], [10, 20], search_mode=smode) == "Err:504"
        assert calc.xlookup(9, [1, 2], [10, 20], if_not_found="miss", search_mode=smode) == "Err:504"
    assert calc.xlookup(2, [1, 2], [10, 20], search_mode=2) == 20
    assert calc.xlookup(2, [1, 2], [10, 20], search_mode=-2) == 20
    assert calc.xlookup(2, [1, 2], [10, 20], search_mode=2.6) == 20


def test_t_z_approx_floor_df():
    assert calc.tdist(1, 0.29 * 100, 1) == calc.tdist(1, 29, 1)
    assert calc.tinv(0.5, 0.29 * 100) == calc.tinv(0.5, 29)
    assert math.isclose(calc.tdist(1, 1e20, 1), 0.15865525393145707)
    assert math.isclose(calc.tinv(0.05, 1e20), 1.95996398454005)
    assert calc.tdist(1, 10, 1.9999999999999998) == calc.tdist(1, 10, 2)
    assert calc.tdist(1, 10, 2.9) == calc.tdist(1, 10, 2)
    assert calc.ttest([1, 2, 3], [2, 3, 5], 1.9999999999999998, 2.9) == calc.ttest([1, 2, 3], [2, 3, 5], 2, 2)
    assert math.isclose(calc.trimmean([i * i for i in range(1, 101)], 0.58), 2697.1666666666665)
    bad_df = calc.tdist(1, 0.5, 1)
    assert math.isnan(bad_df) and nan_error_code(bad_df) == 502


def test_xlookup_size_is_checked_before_search():
    assert calc.xlookup("z", ["a", "b"], [1], "NF") == "Err:504"
    assert calc.xlookup("b", [["a"], ["b"]], [[1, 2]]) == "Err:504"
    assert calc.xlookup("a", [["a"]], [[1], [2]]) == "Err:504"
    assert calc.xlookup("a", [["a", "b"], ["c", "d"]], [1, 2, 3, 4]) == "Err:504"
    assert calc.xlookup("a", [["a"]], [[1, 2]]) == [1, 2]


def test_text_before_after_empty_delimiter_and_text():
    assert calc.textafter("a-b", "", 1, 0, 1) == ""
    assert calc.textafter("a-b", "", -1, 0, 1) == "a-b"
    assert calc.textbefore("a-b", "", 1, 0, 1) == "a-b"
    assert calc.textbefore("a-b", "", -1, 0, 1) == ""
    assert calc.textafter("a-b", "", 2, 0, 1, "NF") == "NF"
    empty_res = calc.textafter("", "-", 1, 0, 1, "NF")
    assert isinstance(empty_res, float) and math.isnan(empty_res) and nan_error_code(empty_res) == 0x7FFF


def test_vlookup_xmatch_xlookup_text_and_trend_errors():
    table = CalcRange([[1, 10], [2, 20], [3, 30]])
    assert calc.vlookup(2.5, table, 2) == 20
    assert calc.vlookup(CalcRange([[2]]), table, CalcRange([[2]]), False) == 20
    assert calc.vlookup("#DIV/0!", table, 3, False) == "Err:502"
    assert calc.vlookup(2, table, "#DIV/0!", False) == "#DIV/0!"
    assert calc.vlookup(2, table, "x", False) == "#VALUE!"
    assert calc.vlookup(2, table, 2, "x") == "#VALUE!"
    assert calc.vlookup(2, table, 0, False) == "Err:502"
    assert calc.vlookup("#DIV/0!", table, 2, False) == "#DIV/0!"
    assert nan_error_code(calc.vlookup(None, table, 2, False)) == 0x7FFF
    assert nan_error_code(calc.vlookup(NA_NAN, table, 2)) == 0x7FFF
    assert calc.vlookup(True, [[1, "yes"]], 2, False) == "yes"
    assert calc.vlookup("1", [[1, "yes"]], 2, False) == "yes"
    assert nan_error_code(calc.vlookup(5, [["5", "no"]], 2, False)) == 0x7FFF
    assert calc.vlookup("b*", [["Alpha", 1], ["Banana", 2]], 2, False) == 2

    assert calc.xmatch(CalcRange([[2]]), [1, 2, 3]) == 2.0
    assert calc.xmatch("#DIV/0!", [1, 2]) == "#DIV/0!"
    assert nan_error_code(calc.xmatch("#DIV/0!", [1, 2], 9)) == 504
    assert calc.xlookup(CalcRange([[2]]), [1, 2, 3], [10, 20, 30]) == 20
    assert calc.xlookup("#DIV/0!", [1, 2], [10, 20]) == "#DIV/0!"
    assert calc.xlookup("#DIV/0!", [1, 2], [10, 20], "nf") == "nf"
    assert calc.ifna(lambda: calc.xlookup("#N/A", [1, 2], [10, 20]), "nf") == "nf"
    assert calc.ifna(lambda: calc.xlookup("#DIV/0!", [1, 2], [10, 20]), "nf") == "#DIV/0!"

    assert calc.textafter("A-B", "-", 1, 2) == "B"
    assert calc.textafter("A-B", "-", 1, "1") == "B"
    assert calc.textbefore("A-B", "-", 1, 2) == "A"
    assert calc.textbefore("A-B", "-", 1, "1") == "A"
    assert nan_error_code(calc.textafter("a-b", "-", 1, "q")) == 519
    assert nan_error_code(calc.textbefore("a-b", "-", 1, "q")) == 519
    assert calc.textafter("a-b-c", "-", 1.9) == "b-c"
    assert calc.textbefore("a-b-c", "-", -1.9) == "a-b"
    assert nan_error_code(calc.textafter("a-b", "-", 0.5)) == 0x7FFF
    assert nan_error_code(calc.textafter("a-b", "-", -0.5)) == 0x7FFF
    assert nan_error_code(calc.textafter("a-b", "-", None)) == 0x7FFF
    assert nan_error_code(calc.textafter("a-b", "-", "x")) == 519
    assert nan_error_code(calc.textbefore("a-b", "-", "x")) == 519
    assert calc.textafter("a-b", "-", 1, 0, 0, "#DIV/0!") == "#DIV/0!"
    assert calc.textsplit("a-b", "-", None, False, 0, "#DIV/0!") == [["a", "b"]]

    trend_res = calc.trend([2, 4, 6], [1, 2, 3], [4, "#DIV/0!", 5])
    assert math.isclose(trend_res[0], 8.0) and trend_res[1] == "#DIV/0!" and math.isclose(trend_res[2], 10.0)
    assert calc.trend([1, 2, 3], [1, 2, 3], 4, "#DIV/0!") == "#DIV/0!"
    growth_res = calc.growth([1, 2, 4], [1, 2, 3], [4, "#N/A"])
    assert math.isclose(growth_res[0], 8.0, rel_tol=1e-9) and growth_res[1] == "#N/A"
    assert math.isnan(calc.ztest([1, 2, 3, 4], 2, CalcRange([[None]])))


def test_xor_keeps_error_code():
    res = calc.xor(True, NA_NAN)
    assert isinstance(res, float) and math.isnan(res) and nan_error_code(res) == 0x7FFF
    res_range = calc.xor([1, NA_NAN])
    assert isinstance(res_range, float) and math.isnan(res_range) and nan_error_code(res_range) == 0x7FFF


def test_textjoin_flag_and_delimiter_errors():
    res_delim = calc.textjoin(NA_NAN, True, ["a", "b"])
    assert isinstance(res_delim, float) and math.isnan(res_delim) and nan_error_code(res_delim) == 0x7FFF
    res_flag = calc.textjoin(",", NA_NAN, ["a", "b"])
    assert isinstance(res_flag, float) and math.isnan(res_flag) and nan_error_code(res_flag) == 0x7FFF
    res_both = calc.textjoin(DIV0_NAN, NA_NAN, ["a", "b"])
    assert isinstance(res_both, float) and math.isnan(res_both) and nan_error_code(res_both) == 532
    assert calc.textjoin(",", "#N/A", ["a"]) == "#N/A"


def test_textsplit_blank_delimiter_does_not_split():
    assert calc.textsplit("a,b", ",", "") == [["a", "b"]]
    assert calc.textsplit("a,b", ",", CalcRange([[None]])) == [["a", "b"]]
    assert calc.textsplit("a-b", "") == [["a-b"]]


def test_xnpv_overflow_is_nan():
    assert math.isnan(calc.xnpv(0.1, [1e308, 1e308], [0, 0]))


def test_vara_varpa_do_not_warn():
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        assert math.isnan(calc.vara(1))
        assert math.isnan(calc.varpa())


def test_trim():
    assert calc.trim("  a   b   c  ") == "a b c"
    assert calc.trim("a\tb") == "a\tb"
    with pytest.raises(TypeError):
        calc.trim(CalcRange([["xyz"], ["qqq"], ["zzz"]]))


def test_value():
    assert calc.value("TRUE") == 1.0
    assert calc.value("false ") == 0.0
    assert calc.value("1,234") == 1234.0
    assert calc.value("1,234.50") == 1234.5
    assert calc.value("$1,234.50") == 1234.5
    assert calc.value("-$1,234.50") == -1234.5
    assert calc.value("$-5") == -5.0
    assert calc.value("€5") == 5.0
    assert calc.value("50%") == 0.5
    assert calc.value("50 %") == 0.5
    assert calc.value("1,234%") == 12.34
    assert calc.value("2024-01-15") == 45306.0
    assert abs(calc.value("2024-01-15 12:30") - (45306.0 + 12.5 / 24.0)) < 1e-12
    assert abs(calc.value("12:30") - 12.5 / 24.0) < 1e-12
    assert calc.value(42) == 42.0
    assert calc.value(True) == 1.0
    assert calc.value(None) == 0.0
    for bad in ("", "abc", "1,2,3", ",5", "5,", "1 000"):
        assert nan_error_code(calc.value(bad)) == 502
    assert np.array_equal(calc.value(CalcRange([["1,000"], ["2"]])), np.array([[1000.0], [2.0]]))
    assert math.isnan(calc.value([float("nan"), "2"])[0])
    blanks = calc.value(CalcRange([[float("nan")], ["2"]]))
    assert blanks[0][0] == 0.0 and blanks[1][0] == 2.0


def test_take():
    grid = [[1, 2, 3], [4, 5, 6], [7, 8, 9]]
    assert calc.take(grid, 2, -2) == [[2, 3], [5, 6]]
    assert calc.take(grid, -1) == [[7, 8, 9]]
    assert calc.take(grid, cols=2) == [[1, 2], [4, 5], [7, 8]]
    assert nan_error_code(calc.take(grid, 0)) == 0x7FFF
    assert nan_error_code(calc.take(grid, None)) == 0x7FFF
    assert calc.take(grid, "#DIV/0!") == "#DIV/0!"
    assert calc.take(grid, 1, "#DIV/0!") == "#DIV/0!"
    assert nan_error_code(calc.take([], 1)) == 502


def test_tocol_torow():
    dirty = [[1, None], ["#DIV/0!", 2]]
    assert calc.tocol(dirty) == [[1], [None], ["#DIV/0!"], [2]]
    assert calc.tocol([[1, 2], [3, 4]], 0, True) == [[1], [3], [2], [4]]
    assert calc.tocol(dirty, 1) == [[1], ["#DIV/0!"], [2]]
    assert calc.tocol(dirty, 2) == [[1], [None], [2]]
    assert calc.tocol(dirty, 3, True) == [[1], [2]]
    assert calc.tocol([[CalcText("#N/A"), "a"]], ignore=2) == [[CalcText("#N/A")], ["a"]]
    assert calc.torow(dirty, 3) == [[1, 2]]
    assert calc.tocol([[None, ""]], 1) == [[""]]
    assert nan_error_code(calc.tocol([[None, None]], 1)) == 0x7FFF
    assert nan_error_code(calc.tocol(dirty, 4)) == 504
    assert calc.tocol(dirty, "#DIV/0!") == "#DIV/0!"
    nan_grid = np.array([[np.nan, np.nan, np.nan], [np.nan, 1.0, np.nan], [np.nan, np.nan, np.nan]], dtype=float)
    assert calc.tocol(nan_grid, 1) == [[1.0]]
    tocol_keep_blanks = calc.tocol(np.array([[1.0, np.nan, NA_NAN]], dtype=float), 2)
    assert len(tocol_keep_blanks) == 2 and tocol_keep_blanks[0] == [1.0] and math.isnan(tocol_keep_blanks[1][0])
    assert nan_error_code(calc.tocol([])) == 502
    assert nan_error_code(calc.torow([])) == 502


def test_trimrange():
    sparse = [
        [None, None, None, None],
        [None, 1, 2, None],
        [None, 3, 4, None],
        [None, None, None, None],
    ]
    nan_grid = np.array([[np.nan, np.nan, np.nan], [np.nan, 1.0, np.nan], [np.nan, np.nan, np.nan]], dtype=float)
    assert calc.trimrange(sparse) == [[1, 2], [3, 4]]
    assert calc.trimrange(nan_grid) == [[1.0]]
    assert calc.trimrange(sparse, 1, 0) == [[None, 1, 2, None], [None, 3, 4, None], [None, None, None, None]]
    assert calc.trimrange(sparse, 2, 2) == [[None, None, None], [None, 1, 2], [None, 3, 4]]
    assert nan_error_code(calc.trimrange([[1, 2]], 4)) == 519
    assert calc.trimrange([[None, ""]]) == [[""]]
    # Excel does not document an all-blank result; [[None]] keeps the spill rectangular.
    assert calc.trimrange([[None, None]]) == [[None]]
    assert calc.trimrange([[None, None]], 0, 0) == [[None, None]]
    assert calc.trimrange([[None, None], [None, None]], 0, 3) == [[None], [None]]
    assert nan_error_code(calc.trimrange([])) == 502


def test_vstack_and_wrap():
    cr = CalcRange([[1, 2], [3, 4]])
    assert calc.vstack(cr, [[5, 6]]) == [[1, 2], [3, 4], [5, 6]]
    vs = calc.vstack([[1, 2]], [[3, 4, 5]])
    assert len(vs) == 2 and vs[0][:2] == [1, 2] and nan_error_code(vs[0][2]) == 0x7FFF and vs[1] == [3, 4, 5]
    assert nan_error_code(calc.vstack(np.zeros((100_000, 1)), np.zeros((1, 1000)))) == 519

    wr = calc.wraprows([1, 2, 3, 4, 5], 2, 0)
    assert wr == [[1, 2], [3, 4], [5, 0]]
    wc = calc.wrapcols([1, 2, 3, 4, 5], 2, 0)
    assert wc == [[1, 3, 5], [2, 4, 0]]
    wr_na = calc.wraprows([1, 2, 3], 2)
    assert nan_error_code(wr_na[1][1]) == 0x7FFF
    assert calc.wraprows([1, 2, 3], 2, CalcRange([["x"]])) == [[1, 2], [3, "x"]]
    assert calc.wraprows([1, 2, 3], 2, None) == [[1, 2], [3, ""]]
    assert nan_error_code(calc.wraprows([[1, 2], [3, 4]], 2)) == 502
    assert nan_error_code(calc.wraprows([[1, 2], [3, 4]], 0)) == 504
    assert nan_error_code(calc.wrapcols([1, 2], 0)) == 504
    assert calc.wraprows([1, 2], "#DIV/0!") == "#DIV/0!"
    assert calc.wraprows([1, 2, 3], 2, "#DIV/0!") == "#DIV/0!"
    assert nan_error_code(calc.wraprows([1, 2, 3], 1e9)) == 519
    assert nan_error_code(calc.vstack([])) == 502
    assert nan_error_code(calc.wraprows([], 2)) == 502
    assert nan_error_code(calc.wrapcols([], 2)) == 502
    with pytest.raises(TypeError):
        calc.wraprows([1, 2, 3], 2, CalcRange([["a", "b", "c"]]))
    with pytest.raises(TypeError):
        calc.wraprows([1], 2, (7, 8))
    with pytest.raises(TypeError):
        calc.wrapcols([1], 2, (7, 8))


def test_todate_toserial():
    d_val = dt.date(2024, 1, 15)
    dt_val = dt.datetime(2024, 1, 15, 12, 0, 0)
    assert calc.todate(45306) == d_val
    assert calc.todate(45306.5) == dt_val
    assert calc.todate(d_val) == d_val
    assert calc.todate(dt_val) == dt_val
    us_dt = dt.datetime(2024, 1, 15, 12, 0, 0, 1)
    assert calc.todate(us_dt) == us_dt
    assert calc.todate(np.datetime64("2024-01-15T12:00:00.000001")) == us_dt
    assert calc.todate(45306.1 + 0.2 - 0.3) == d_val
    assert calc.todate(45306.00000000001) == d_val
    assert calc.todate(-0.5) == dt.datetime(1899, 12, 29, 12, 0, 0)
    assert calc.todate(0.99999999999999) == dt.date(1899, 12, 31)
    assert calc.todate(np.True_) == dt.date(1899, 12, 31)
    assert calc.todate(Decimal("45306")) == d_val
    assert calc.todate(Fraction(90613, 2)) == dt_val
    assert calc.todate(np.datetime64("2024-01-15")) == d_val
    assert calc.todate(np.datetime64("2024-01-15T12:00:00.000000000")) == dt_val
    assert calc.todate("2024-01-15") == d_val
    assert calc.todate("20240115") == d_val
    assert calc.todate("2024-01-15T12:00:00") == dt_val
    assert calc.todate("12:00") == dt.datetime(1899, 12, 30, 12, 0)
    assert calc.todate(None) is None
    assert calc.todate("") is None
    assert calc.todate(pd.NaT) is None
    assert calc.todate(np.datetime64("NaT")) is None
    assert calc.todate(float("nan")) is None
    assert calc.todate(np.float64("nan")) is None
    assert nan_error_code(calc.todate(DIV0_NAN)) == 532
    assert nan_error_code(calc.todate("not-a-date")) == 502
    assert nan_error_code(calc.todate(np.datetime64("10000-01-01"))) == 502
    assert nan_error_code(calc.todate(np.datetime64("586524-01-20", "D"))) == 502
    assert nan_error_code(calc.todate(np.datetime64("586524-01-20", "s"))) == 502
    assert nan_error_code(calc.todate(2958466)) == 502
    assert nan_error_code(calc.todate(np.timedelta64(1, "D"))) == 502
    assert nan_error_code(calc.todate([1, 2])) == 519

    aware = dt.datetime(2024, 1, 15, 12, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=5)))
    assert calc.toserial(d_val) == 45306.0
    assert calc.toserial(dt_val) == 45306.5
    assert calc.toserial(dt.datetime(2024, 1, 15, 0, 0, 0, 500000)) == 45306 + 0.5 / 86400
    assert calc.toserial(aware) == 45306.5
    assert calc.toserial(45306.5) == 45306.5
    assert calc.toserial(Decimal("45306")) == 45306.0
    assert calc.toserial(Fraction(90613, 2)) == 45306.5
    assert calc.toserial(True) == 1.0
    assert calc.toserial(False) == 0.0
    assert calc.toserial(np.True_) == 1.0
    assert calc.toserial(np.datetime64("2024-01-15")) == 45306.0
    assert calc.toserial("2024-01-15 12:00:00") == 45306.5
    assert calc.toserial("2024-01-15T12:00:00") == 45306.5
    assert calc.toserial("01/15/2024") == 45306.0
    assert calc.toserial("20240115") == 45306.0
    assert calc.toserial(None) is None
    assert calc.toserial("") is None
    assert calc.toserial(pd.NaT) is None
    assert calc.toserial(float("nan")) is None
    assert nan_error_code(calc.toserial(DIV0_NAN)) == 532
    assert nan_error_code(calc.toserial("not-a-date")) == 502
    assert nan_error_code(calc.toserial(np.datetime64("586524-01-20", "D"))) == 502
    assert nan_error_code(calc.toserial(np.datetime64("586524-01-20", "s"))) == 502
    assert nan_error_code(calc.toserial(float("inf"))) == 502
    assert nan_error_code(calc.toserial(Decimal("sNaN"))) == 502
    assert nan_error_code(calc.toserial(np.datetime64("10000-01-01"))) == 502
    assert nan_error_code(calc.toserial(np.timedelta64(1, "D"))) == 502
    assert nan_error_code(calc.toserial(10**400)) == 502
    assert nan_error_code(calc.toserial([1, 2])) == 519
    assert nan_error_code(calc.toserial(CalcRange([[1], [2]]))) == 519
    assert nan_error_code(calc.toserial(np.array([1, 2]))) == 519

    # Mixed whole + fractional column yields date and datetime
    mixed = [calc.todate(x) for x in [45306.0, 45305.5]]
    assert mixed == [d_val, dt.datetime(2024, 1, 14, 12, 0, 0)]


def test_textafter_textbefore_if_not_found_errors():
    # Calc reads if_not_found with GetString before searching (ScTextBeforeOrAfter,
    # interpr1.cxx:9325-9326), so an error if_not_found wins even on a match.
    for fn, found in ((calc.textafter, "b"), (calc.textbefore, "a")):
        assert fn("a-b", "-", if_not_found="NF") == found
        assert fn("a-b", ":", if_not_found="NF") == "NF"

        for delim in ("-", ":"):
            assert fn("a-b", delim, if_not_found="#N/A") == "#N/A"
            na_res = fn("a-b", delim, if_not_found=NA_NAN)
            assert isinstance(na_res, float) and math.isnan(na_res) and nan_error_code(na_res) == 0x7FFF
            val_res = fn("a-b", delim, if_not_found=VALUE_NAN)
            assert isinstance(val_res, float) and math.isnan(val_res) and nan_error_code(val_res) == 519
            assert fn("a-b", delim, if_not_found=CalcRange([["#N/A"]])) == "#N/A"

        err_text = fn(VALUE_NAN, "-", if_not_found="NF")
        assert isinstance(err_text, float) and math.isnan(err_text) and nan_error_code(err_text) == 519
        assert fn("a-b", "#DIV/0!", if_not_found="NF") == "#DIV/0!"
        assert fn(NA_NAN, "#DIV/0!", if_not_found="NF") == "#DIV/0!"
        empty_res = fn("", "-", if_not_found=VALUE_NAN)
        assert isinstance(empty_res, float) and math.isnan(empty_res) and nan_error_code(empty_res) == 519
        empty_na = fn("", "-", if_not_found="NF")
        assert isinstance(empty_na, float) and math.isnan(empty_na) and nan_error_code(empty_na) == 0x7FFF


def test_text_propagates_errors():
    val_err = calc.text(VALUE_NAN, "0")
    assert isinstance(val_err, float) and math.isnan(val_err) and nan_error_code(val_err) == 519
    assert calc.text(123, "#N/A") == "#N/A"
    fmt_err = calc.text(123, NA_NAN)
    assert isinstance(fmt_err, float) and math.isnan(fmt_err) and nan_error_code(fmt_err) == 0x7FFF
    cell_err = calc.text(CalcRange([[VALUE_NAN]]), "0")
    assert isinstance(cell_err, float) and math.isnan(cell_err) and nan_error_code(cell_err) == 519
    assert calc.text("#DIV/0!", "0") == "#DIV/0!"
    assert calc.text(None, "0.00") == "0.00"


def test_textsplit_propagates_errors_but_keeps_pad_with():
    text_err = calc.textsplit(VALUE_NAN, ",")
    assert isinstance(text_err, float) and math.isnan(text_err) and nan_error_code(text_err) == 519
    assert calc.textsplit("a,b", "#DIV/0!") == "#DIV/0!"
    delim_err = calc.textsplit("a,b", VALUE_NAN)
    assert isinstance(delim_err, float) and math.isnan(delim_err) and nan_error_code(delim_err) == 519
    row_err = calc.textsplit("a,b", ",", row_delimiter=NA_NAN)
    assert isinstance(row_err, float) and math.isnan(row_err) and nan_error_code(row_err) == 0x7FFF
    assert calc.textsplit("a,b", ",", ignore_empty="#N/A") == "#N/A"
    mode_err = calc.textsplit("a,b", ",", match_mode=VALUE_NAN)
    assert isinstance(mode_err, float) and math.isnan(mode_err) and nan_error_code(mode_err) == 519
    padded = calc.textsplit("a,b;c", ",", ";")
    assert padded[0] == ["a", "b"] and padded[1][0] == "c"
    assert isinstance(padded[1][1], float) and nan_error_code(padded[1][1]) == 0x7FFF


def test_xnpv_propagates_errors():
    rate_err = calc.xnpv(VALUE_NAN, [1], [1])
    assert isinstance(rate_err, float) and math.isnan(rate_err) and nan_error_code(rate_err) == 519
    assert calc.xnpv(0.1, [1, "#DIV/0!"], [1, 2]) == "#DIV/0!"
    date_err = calc.xnpv(0.1, [1, -1], [1, NA_NAN])
    assert isinstance(date_err, float) and math.isnan(date_err) and nan_error_code(date_err) == 0x7FFF
    assert calc.xnpv("#N/A", [1], [1]) == "#N/A"


def test_xirr_propagates_errors():
    val_err = calc.xirr([-100, VALUE_NAN], [40000, 40365])
    assert isinstance(val_err, float) and math.isnan(val_err) and nan_error_code(val_err) == 519
    date_err = calc.xirr([-100, 120], [40000, NA_NAN])
    assert isinstance(date_err, float) and math.isnan(date_err) and nan_error_code(date_err) == 0x7FFF
    assert calc.xirr([-100, 120], [40000, 40365], "#DIV/0!") == "#DIV/0!"
    guess_err = calc.xirr([-100, 120], [40000, 40365], VALUE_NAN)
    assert isinstance(guess_err, float) and math.isnan(guess_err) and nan_error_code(guess_err) == 519


def test_vlookup_column_given_as_the_text_true():
    # poi-lookup-test-cases VL-oddArgs B18: the column index cell holds the text TRUE, which Calc reads as 1.
    table = [[47.0, "a"], [48.0, "b"]]
    assert calc.vlookup(47.0, table, "TRUE", False) == 47.0


def test_vlookup_sorted_keeps_distinct_large_integers():
    # Distinct integers in [2**48, 2**53) stay unequal under Calc's approxEqual.
    assert calc.vlookup(10**15, [[10**15, "a"], [10**15 + 1, "b"]], 2, True) == "a"


def test_match_and_xmatch_do_not_match_number_against_text_cell():
    zero_col = CalcRange([["0"], [0.0]])
    assert calc.match(0, zero_col, 0) == 2.0
    assert calc.xmatch(0, zero_col, 0) == 2.0
    assert calc.xlookup(0, zero_col, CalcRange([["text"], ["num"]])) == "num"

    miss = calc.match(5, CalcRange([["5"]]), 0)
    assert isinstance(miss, float) and math.isnan(miss) and nan_error_code(miss) == 0x7FFF

    # Calc MATCH type 1 (exact or next smaller) is match_mode -1 in the helpers.
    assert calc.match(4, CalcRange([[1.0], ["3"], [5.0]]), -1) == 1.0
    assert calc.xmatch(2, CalcRange([["3"], [5.0]]), 1) == 2.0
    # Text "5" still matches numeric cell 5.
    assert calc.match("5", CalcRange([[5.0]]), 0) == 1.0
