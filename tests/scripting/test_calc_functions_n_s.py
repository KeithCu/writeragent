# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Bad inputs for public Calc helpers whose names start with N–S.

Each row is text, a blank, zero, out of range, a `"TRUE"` type flag, or an overflow, and is not already asserted
in ``test_calc_functions.py``. ``subtotal`` already has that table, so it is
not repeated. ``na`` takes no arguments.

``nan`` is this module's token for ``#NUM!`` / ``#VALUE!`` / ``#DIV/0!``.
A number or string is the value the helper already returns when that input
is not an error (text ignored, or a defined zero).
"""

from __future__ import annotations

import itertools
import math
import random
import warnings

import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.contrib.compiled_python_executor._gates import InterpreterError
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_util import CalcText, DIV0_NAN, NA_NAN, VALUE_NAN, nan_error_code

_INF = float("inf")

# name, args, expected, id
# expected is "nan", "inf", or the exact current result.
_CASES: list[tuple[str, tuple[object, ...], object, str]] = [
    # N() maps text and blank to 0. +inf stays +inf; it does not raise.
    ("n", ("text",), 0.0, "n-text"),
    ("n", ("",), 0.0, "n-blank"),
    ("n", (0,), 0.0, "n-zero"),
    ("n", (_INF,), "inf", "n-out-of-range"),
    ("negbinomdist", ("text", 5, 0.5), ValueError, "negbinomdist-text"),
    ("negbinomdist", ("", 5, 0.5), ValueError, "negbinomdist-blank"),
    ("negbinomdist", (2, 5, 0), 0.0, "negbinomdist-zero-prob"),
    ("negbinomdist", (_INF, 5, 0.5), OverflowError, "negbinomdist-out-of-range"),
    ("networkdays", ("text", 46185), "nan", "networkdays-text"),
    ("networkdays", ("", 46185), "nan", "networkdays-blank"),
    ("networkdays", (0, 0), 0.0, "networkdays-zero"),
    ("networkdays", (1e20, 1e20), "nan", "networkdays-out-of-range"),
    ("networkdays_intl", ("text", 46185), "nan", "networkdays-intl-text"),
    ("networkdays_intl", ("", 46185), "nan", "networkdays-intl-blank"),
    ("networkdays_intl", (0, 0), 0.0, "networkdays-intl-zero"),
    ("networkdays_intl", (1e20, 1e20), "nan", "networkdays-intl-out-of-range"),
    ("nominal", ("text", 4), ValueError, "nominal-text"),
    ("nominal", ("", 4), ValueError, "nominal-blank"),
    ("nominal", (0.1, _INF), OverflowError, "nominal-out-of-range"),
    ("nominal", (_INF, 4), "nan", "nominal-inf-rate"),
    ("normdist", ("text", 0, 1), ValueError, "normdist-text"),
    ("normdist", ("", 0, 1), ValueError, "normdist-blank"),
    ("normdist", (1, 0, 1, None), 0.24197072451914337, "normdist-blank-flag"),
    ("normdist", (1, 0, 1, ""), 0.24197072451914337, "normdist-empty-flag"),
    ("normdist", (1, 0, 1, "abc"), ValueError, "normdist-text-flag"),
    ("normdist", (0, 0, 0), "nan", "normdist-zero-stdev"),
    ("normdist", (0, 0, -1), "nan", "normdist-out-of-range"),
    ("norminv", ("text", 0, 1), ValueError, "norminv-text"),
    ("norminv", ("", 0, 1), ValueError, "norminv-blank"),
    ("norminv", (0, 0, 1), "nan", "norminv-zero"),
    ("norminv", (1, 0, 1), "nan", "norminv-out-of-range"),
    ("normsdist", ("text",), ValueError, "normsdist-text"),
    ("normsdist", ("",), ValueError, "normsdist-blank"),
    ("normsdist", (0,), 0.5, "normsdist-zero"),
    ("normsdist", (_INF,), 1.0, "normsdist-out-of-range"),
    ("normsinv", ("text",), ValueError, "normsinv-text"),
    ("normsinv", ("",), ValueError, "normsinv-blank"),
    ("normsinv", (0,), "nan", "normsinv-zero"),
    ("normsinv", (1,), "nan", "normsinv-out-of-range"),
    ("nper", ("text", -100, 1000), ValueError, "nper-text"),
    ("nper", ("", -100, 1000), ValueError, "nper-blank"),
    ("npv", ("", 100, 200), ValueError, "npv-blank"),
    ("npv", (None, 100, 200), TypeError, "npv-blank-none"),
    ("numbervalue", ("text",), "nan", "numbervalue-text"),
    ("numbervalue", ("",), "nan", "numbervalue-blank"),
    ("numbervalue", (0,), 0.0, "numbervalue-zero"),
    ("numbervalue", ("1.2.3",), "nan", "numbervalue-out-of-range"),
    ("odd", ("",), ValueError, "odd-blank"),
    ("odd", (0,), 1.0, "odd-zero"),
    ("odd", (_INF,), "nan", "odd-out-of-range"),
    ("oddfprice", ("text", 41000, 39900, 40100, 0.05, 0.06, 100, 2), "nan", "oddfprice-text"),
    ("oddfprice", ("", 41000, 39900, 40100, 0.05, 0.06, 100, 2), "nan", "oddfprice-blank"),
    ("oddfyield", ("text", 41000, 39900, 40100, 0.05, 95, 100, 2), "nan", "oddfyield-text"),
    ("oddfyield", ("", 41000, 39900, 40100, 0.05, 95, 100, 2), "nan", "oddfyield-blank"),
    # price + redemption == 0 returns NaN instead of raising ZeroDivisionError.
    ("oddfyield", (40000, 41000, 39900, 40100, 0.05, -100, 100, 2), "nan", "oddfyield-zero-denom"),
    ("oddfyield", (40000, 40000, 39900, 40100, 0.05, 95, 100, 2), "nan", "oddfyield-out-of-range"),
    ("oddlprice", ("text", 41000, 39000, 0.05, 0.06, 100, 2), "nan", "oddlprice-text"),
    ("oddlprice", ("", 41000, 39000, 0.05, 0.06, 100, 2), "nan", "oddlprice-blank"),
    ("pearson", ("text", [1, 2, 3]), "nan", "pearson-text"),
    ("pearson", ("", [1, 2, 3]), "nan", "pearson-blank"),
    ("pearson", ([0, 0, 0], [1, 2, 3]), "nan", "pearson-zero"),
    ("pearson", ([1, 2], [1, 2, 3]), "nan", "pearson-out-of-range"),
    ("pduration", ("text", 2000, 2200), ValueError, "pduration-text"),
    ("pduration", ("", 2000, 2200), ValueError, "pduration-blank"),
    ("pduration", (None, 2000, 2200), TypeError, "pduration-none"),
    ("percentrank", ("text", 1), "nan", "percentrank-text"),
    ("percentrank", ("", 1), "nan", "percentrank-blank"),
    # Significance < 1 returns NaN (#NUM! in Excel/Calc).
    ("percentrank", ([1, 2, 3, 4], 3, 0), "nan", "percentrank-zero-significance"),
    ("percentrank", ([1, 2, 3, 4], 3, _INF), "nan", "percentrank-out-of-range"),
    ("permut", ("text", 2), ValueError, "permut-text"),
    ("permut", ("", 2), ValueError, "permut-blank"),
    ("permut", (0, 1), "nan", "permut-zero"),
    ("permut", (_INF, 2), OverflowError, "permut-out-of-range"),
    ("pmt", ("", 12, 1000), ValueError, "pmt-blank"),
    # Zero rate is the closed form -pv/nper, not #DIV/0!.
    ("pmt", (0, 12, 1000), -1000 / 12, "pmt-zero-rate"),
    ("pmt", (-1, 12, 1000), 0.0, "pmt-out-of-range"),
    ("poisson", ("text", 1), ValueError, "poisson-text"),
    ("poisson", ("", 1), ValueError, "poisson-blank"),
    ("poisson", (0, 0), "nan", "poisson-zero"),
    ("poisson", (0, 0, 0), "nan", "poisson-zero-pmf"),
    ("poisson", (_INF, 1), OverflowError, "poisson-out-of-range"),
    ("ppmt", ("text", 1, 12, 1000), ValueError, "ppmt-text"),
    ("ppmt", ("", 1, 12, 1000), ValueError, "ppmt-blank"),
    ("ppmt", (0, 1, 12, 1000), -1000 / 12, "ppmt-zero-rate"),
    ("ppmt", (0.01, 1, 12, 1000, 0, None), -78.84878867834168, "ppmt-type-blank"),
    ("ppmt", (0.01, 1, 12, 1000, 0, "TRUE"), -87.9690977013284, "ppmt-type-true"),
    ("prob", ("text", [0.2, 0.3, 0.5], 1), "nan", "prob-text"),
    ("prob", ("", [0.2, 0.3, 0.5], 1), "nan", "prob-blank"),
    ("prob", ([1, 2], [0, 0], 1), "nan", "prob-zero"),
    ("prob", ([1, 2], [0.2, 0.2], 1), "nan", "prob-out-of-range"),
    ("pv", ("", 12, -100), ValueError, "pv-blank"),
    ("pv", (0.01, 0, -100), 0.0, "pv-zero-nper"),
    ("pv", (-1, 12, -100), "nan", "pv-out-of-range"),
    ("quartile", ([1.0, 2.0, 3.0, 4.0], ""), "nan", "quartile-blank"),
    ("quartile", ([1.0, 2.0, 3.0, 4.0], None), "nan", "quartile-blank-none"),
    ("rank", ("text", [1, 2, 3]), ValueError, "rank-text"),
    ("rank", ("", [1, 2, 3]), ValueError, "rank-blank"),
    ("rank", (0, [0, 1, 2]), 3.0, "rank-zero"),
    ("rank", (9, [1, 2, 3]), "#N/A", "rank-out-of-range"),
    ("rate", ("text", -200, 8000), ValueError, "rate-text"),
    ("rate", ("", -200, 8000), ValueError, "rate-blank"),
    ("rate", (48, -200, 8000, 0, None), pytest.approx(0.0077014725, rel=1e-5), "rate-type-blank"),
    ("rate", (48, -200, 8000, 0, "TRUE"), pytest.approx(0.0080529819, rel=1e-5), "rate-type-true"),
    ("regex", ("abc", ""), "", "regex-blank-pattern"),
    ("rept", ("ab", "text"), ValueError, "rept-text-count"),
    ("rept", ("ab", ""), ValueError, "rept-blank-count"),
    ("rri", ("text", 10000, 11000), ValueError, "rri-text"),
    ("rri", ("", 10000, 11000), ValueError, "rri-blank"),
    ("rri", (0.001, 1, 10), "nan", "rri-overflow"),
    ("rsq", ("", [1.0, 2.0, 3.0]), "nan", "rsq-blank"),
    ("rsq", (None, [1.0, 2.0, 3.0]), "nan", "rsq-blank-none"),
    ("rsq", ([0.0, 0.0, 0.0], [0.0, 0.0, 0.0]), "nan", "rsq-zero"),
    ("rsq", ([1.0, 2.0, 3.0], [1.0, 2.0]), "nan", "rsq-out-of-range"),
    ("sec", ("text",), ValueError, "sec-text"),
    ("sec", ("",), ValueError, "sec-blank"),
    ("sec", (0,), 1.0, "sec-zero"),
    ("sec", (_INF,), "nan", "sec-out-of-range"),
    ("sech", ("text",), ValueError, "sech-text"),
    ("sech", ("",), ValueError, "sech-blank"),
    ("sech", (0,), 1.0, "sech-zero"),
    ("sech", (_INF,), "nan", "sech-out-of-range"),
    ("seriessum", ("text", 1, 1, [1]), "nan", "seriessum-text"),
    ("seriessum", ("", 1, 1, [1]), "nan", "seriessum-blank"),
    ("seriessum", (0, 1, 1, [1, 2]), 0.0, "seriessum-zero"),
    ("seriessum", (2, 1, 1, ["a"]), "nan", "seriessum-out-of-range"),
    ("skew", ("text",), "nan", "skew-text"),
    ("skew", ("",), "nan", "skew-blank"),
    ("sln", ("text", 7500, 10), ValueError, "sln-text"),
    ("sln", ("", 7500, 10), ValueError, "sln-blank"),
    ("sln", (_INF, 7500, 10), "nan", "sln-out-of-range"),
    ("slope", ("", [1.0, 2.0, 3.0]), "nan", "slope-blank"),
    ("slope", (None, [1.0, 2.0, 3.0]), "nan", "slope-blank-none"),
    ("slope", ([0.0, 0.0, 0.0], [0.0, 0.0, 0.0]), "nan", "slope-zero"),
    ("slope", ([1.0, 2.0, 3.0], [1.0, 2.0]), "nan", "slope-out-of-range"),
    ("small", ("", 1), "nan", "small-blank"),
    ("small", ([1.0, 2.0, 3.0], 0), "nan", "small-zero-k"),
    ("small", ([1.0, 2.0, 3.0], 9), "nan", "small-out-of-range"),
    ("sort", ("text",), "nan", "sort-text"),
    ("sort", ("",), "nan", "sort-blank"),
    ("sort", (None,), "nan", "sort-blank-none"),
    ("sort", (0,), "nan", "sort-zero"),
    ("sortby", ("text", [1]), "nan", "sortby-text"),
    ("sortby", ("", [1]), "nan", "sortby-blank"),
    ("sortby", (0, [0]), "nan", "sortby-zero"),
    ("sqrtpi", ("text",), ValueError, "sqrtpi-text"),
    ("sqrtpi", ("",), ValueError, "sqrtpi-blank"),
    ("sqrtpi", (0,), 0.0, "sqrtpi-zero"),
    ("sqrtpi", (-1,), "nan", "sqrtpi-out-of-range"),
    ("standardize", ("text", 0, 1), ValueError, "standardize-text"),
    ("standardize", ("", 0, 1), ValueError, "standardize-blank"),
    ("standardize", (1, 0, 0), "nan", "standardize-zero-stdev"),
    ("standardize", (1, 0, -1), "nan", "standardize-out-of-range"),
    ("stdeva", ("text",), "nan", "stdeva-text"),
    ("stdeva", ("",), "nan", "stdeva-blank"),
    ("stdeva", (0,), "nan", "stdeva-zero"),
    ("stdeva", (), "nan", "stdeva-out-of-range"),
    ("stdevpa", ("text",), 0.0, "stdevpa-text"),
    ("stdevpa", ("",), 0.0, "stdevpa-blank"),
    ("stdevpa", (0,), 0.0, "stdevpa-zero"),
    ("stdevpa", (), "nan", "stdevpa-out-of-range"),
    ("steyx", ("", [1.0, 2.0, 3.0]), "nan", "steyx-blank"),
    ("steyx", (None, [1.0, 2.0, 3.0]), "nan", "steyx-blank-none"),
    ("steyx", ([0.0, 0.0, 0.0], [0.0, 0.0, 0.0]), "nan", "steyx-zero"),
    ("steyx", ([1.0, 2.0, 3.0], [1.0, 2.0]), "nan", "steyx-out-of-range"),
    # Text and blanks are ignored, so these sums stay 0 rather than #VALUE!.
    ("sumif", ("text", ">0"), 0.0, "sumif-text"),
    ("sumif", ("", ">0"), 0.0, "sumif-blank"),
    ("sumif", ([0, 0], ">0"), 0.0, "sumif-zero"),
    ("sumif", ([1, 2, 3], "no-such"), 0.0, "sumif-out-of-range"),
    ("sumifs", ("text", [1, 2], ">0"), 0.0, "sumifs-text"),
    ("sumifs", ("", [1, 2], ">0"), 0.0, "sumifs-blank"),
    ("sumifs", ([0, 1, 2], [0, 1, 2], 0), 0.0, "sumifs-zero"),
    ("sumproduct", ("text",), 0.0, "sumproduct-text"),
    ("sumproduct", ("",), 0.0, "sumproduct-blank"),
    ("sumproduct", ([0, 0], [0, 0]), 0.0, "sumproduct-zero"),
    ("sumsq", ("text",), 0.0, "sumsq-text"),
    ("sumsq", ("",), 0.0, "sumsq-blank"),
    ("sumsq", (0,), 0.0, "sumsq-zero"),
    ("sumsq", (), 0.0, "sumsq-empty"),
    ("syd", ("text", 7500, 10, 1), ValueError, "syd-text"),
    ("syd", ("", 7500, 10, 1), ValueError, "syd-blank"),
    ("syd", (_INF, 7500, 10, 1), "nan", "syd-out-of-range"),
]


def _assert_calc_result(result: object, expected: object) -> None:
    if expected == "nan":
        assert isinstance(result, float) and math.isnan(result)
        return
    if expected == "inf":
        assert isinstance(result, float) and math.isinf(result) and result > 0
        return
    assert result == expected


@pytest.mark.parametrize(
    ("name", "args", "expected"),
    [case[:3] for case in _CASES],
    ids=[case[3] for case in _CASES],
)
def test_n_s_bad_inputs(name: str, args: tuple[object, ...], expected: object) -> None:
    if isinstance(expected, type) and issubclass(expected, BaseException):
        with pytest.raises(expected):
            getattr(calc, name)(*args)
        return
    result = getattr(calc, name)(*args)
    _assert_calc_result(result, expected)


def test_networkdays_large_span():
    # Weekday counting via week arithmetic; should not hang on large spans
    res = calc.networkdays(1, 70000)
    assert not math.isnan(res)
    assert res > 0.0


def test_npv_skips_non_numeric():
    # Bug Z6: npv skips blank and text cells without consuming a period
    base = calc.npv(0.1, 100, 100)
    with_blank = calc.npv(0.1, 100, None, 100)
    with_text = calc.npv(0.1, 100, "text", 100)
    assert abs(with_blank - base) < 1e-9
    assert abs(with_text - base) < 1e-9


def test_nan_cells_propagate_in_npv_sumsq_subtotal():
    # na() and error tokens propagate through NPV, SUMSQ, and SUBTOTAL's
    # numeric functions. COUNT skips errors and COUNTA counts coded errors
    # while skipping plain-NaN blanks.
    # NPV counts booleans as 1 and 0.
    nan = float("nan")
    assert math.isnan(calc.npv(0.1, 100, nan, 100))
    assert math.isnan(calc.npv(0.1, nan))
    assert calc.npv(0.1, 100, "#N/A", 100) == "#N/A"
    assert math.isclose(calc.npv(0.1, 100, True, 100), 100 / 1.1 + 1 / 1.21 + 100 / 1.331)

    assert math.isnan(calc.sumsq(nan))
    assert math.isnan(calc.sumsq([1.0, nan, 3.0]))
    assert calc.sumsq(["#N/A", 3]) == "#N/A"
    assert calc.sumsq(["5", 3]) == 9.0

    assert math.isnan(calc.subtotal(9, [1.0, nan, 2.0]))
    assert math.isnan(calc.subtotal(1, [1.0, nan, 3.0]))
    assert math.isnan(calc.subtotal(4, [1.0, nan]))
    assert math.isnan(calc.subtotal(6, [2.0, nan]))
    assert math.isnan(calc.subtotal(7, [1.0, 3.0, nan]))
    assert calc.subtotal(2, [1.0, nan, 2.0]) == 2.0
    assert calc.subtotal(2, [nan]) == 0.0
    assert calc.subtotal(3, [1.0, nan]) == 1.0
    assert calc.subtotal(3, [nan]) == 0.0
    assert calc.subtotal(3, [1.0, NA_NAN]) == 2.0
    assert calc.subtotal(3, [NA_NAN]) == 1.0
    assert calc.subtotal(9, []) == 0.0
    # 109 subtracts 100 once and is still SUM, so the NaN still propagates.
    assert math.isnan(calc.subtotal(109, [1.0, nan, 2.0]))


def test_numbervalue_grp_equals_dec():
    # Bug Z4: numbervalue("1,5", ",") should not drop grp when grp==dec
    assert calc.numbervalue("1,5", ",") == 1.5


def test_percentrank_truncation_and_validation():
    # Bug Z9: sig < 1 returns NaN, and values are truncated rather than rounded
    assert math.isnan(calc.percentrank([1, 2, 3, 4], 3, 0))
    assert math.isnan(calc.percentrank([1, 2, 3, 4], 3, -1))
    # 2.5 in [1, 2, 3, 4] is at percentile 0.5; truncated to 1 digit is 0.5
    assert calc.percentrank([1, 2, 3, 4], 2.5, 1) == 0.5


def test_rank_small_extract_numeric():
    # Bug Z15: rank and small ignore NaN, text, and bools
    assert calc.rank(3, [1, float("nan"), 3]) == 1.0
    assert calc.rank(3, [1, "a", 3]) == 1.0
    assert calc.rank(3, [1, True, 3]) == 1.0

    assert calc.small([1, float("nan"), 3], 1) == 1.0
    assert calc.small([1, "a", 3], 1) == 1.0
    assert calc.small([1, True, 3], 1) == 1.0

    # Missing number is #N/A. A NaN lookup keeps its payload, and an empty numeric list stays #NUM!.
    assert calc.rank(4, [1, 2, 3]) == "#N/A"
    assert calc.rank(0, [1, 2, 3], 1) == "#N/A"
    assert calc.rank(2, [1, 3]) == "#N/A"
    assert math.isnan(calc.rank(float("nan"), [1, 2, 3]))
    na_rank = calc.rank(calc.na(), [1])
    assert isinstance(na_rank, float) and math.isnan(na_rank)
    assert nan_error_code(na_rank) == 0x7FFF
    assert math.isnan(calc.rank(1, []))
    assert math.isnan(calc.rank(1, ["a", "b"]))
    assert math.isnan(calc.rank(1, [float("nan")]))
    assert calc.rank(20, [10, 20, 20, 30]) == 2.0
    assert calc.rank(20, [10, 20, 20, 30], 1) == 2.0
    assert calc.rank(5, [5, 5, 5, 1]) == 1.0
    assert calc.rank(5, [5, 5, 5, 1], 1) == 2.0


def test_regex_calc_replacement_syntax():
    # Bug Z13: regex replacement supports Calc $1, $&, $$ syntax
    assert calc.regex("abc-123", "([a-z]+)-([0-9]+)", "$2-$1") == "123-abc"
    assert calc.regex("abc", "b", "[$&]") == "a[b]c"
    assert calc.regex("abc", "b", "$$") == "a$c"


def test_sech_overflow():
    # Bug Z8: sech(1000) returns 0.0 on overflow instead of crashing
    assert calc.sech(1000) == 0.0
    assert calc.sech(-1000) == 0.0
    assert math.isnan(calc.sech(float("inf")))
    assert math.isnan(calc.sech(float("-inf")))
    with pytest.raises(ValueError):
        calc.sech("x")


def test_seriessum_complex_returns_nan():
    # Bug Z14: negative base with fractional power returns NaN, not complex
    res = calc.seriessum(-2, 0.5, 1, [1, 1])
    assert isinstance(res, float)
    assert math.isnan(res)


def test_sort_sortby_dtype_object_and_ties():
    # Bug Z2 & Z11: mixed-type ranges stay uncorrupted and descending sort preserves ties
    sorted_mixed = calc.sort([["a", 10], ["b", 9]], 2)
    assert sorted_mixed == [["b", 9], ["a", 10]]
    # Ties preserved in descending sort
    ties = [[1, "first"], [1, "second"]]
    assert calc.sort(ties, 1, -1) == [[1, "first"], [1, "second"]]
    assert calc.sort([[1, 1], [10, 20]], 1, -1, True) == [[1, 1], [10, 20]]

    # sortby preserves mixed types
    res_sortby = calc.sortby([["a", 10], ["b", 9]], [10, 9])
    assert res_sortby == [["b", 9], ["a", 10]]


def test_rsq_slope_steyx_paired_clean():
    # rsq follows pearson_covar (a NaN in a list is an error, a blank of a multi-cell range is skipped); slope and steyx use clean_paired_arrays.
    assert calc.rsq(
        CalcRange([[2.0], [4.0], [float("nan")], [8.0]]),
        CalcRange([[1.0], [2.0], [5.0], [4.0]]),
    ) == 1.0
    assert math.isnan(calc.rsq([2, 4, float("nan"), 8], [1, 2, 5, 4]))
    assert calc.rsq([1, 2, 3], [3, 2, 1]) == 1.0
    assert calc.slope([2, 4, float("nan"), 8], [1, 2, 5, 4]) == 2.0
    assert calc.steyx([2, 4, float("nan"), 8], [1, 2, 5, 4]) == 0.0


def test_odd_rounds_away_from_zero():
    # ScOdd ceils away from zero, then steps off an even integer.
    assert calc.odd(1.5) == 3.0
    assert calc.odd(-1.5) == -3.0
    assert calc.odd(0) == 1.0
    assert calc.odd(2) == 3.0
    assert calc.odd(-2) == -3.0
    assert calc.odd(-3.2) == -5.0
    assert calc.odd(1.1) == 3.0
    assert calc.odd(-0.5) == -1.0


def test_regex_occurrence_and_whole_match():
    # Search returns the whole match even when an optional group did not participate.
    assert calc.regex("b", "(a)?b") == "b"
    assert calc.regex("abc-123", "([a-z]+)-([0-9]+)") == "abc-123"
    assert calc.regex("ababa", "a", flags=2) == "a"
    assert calc.regex("a1b2", r"[a-z]\d", flags=2) == "b2"
    assert calc.regex("ababa", "a", "X", 2) == "abXba"
    assert calc.regex("abc", "z") == "#N/A"
    # Occurrence 0 is the original text, before the pattern is compiled.
    assert calc.regex("abc", "[", flags=0) == "abc"
    assert calc.regex("aba", "a", flags="g") == "a"
    assert math.isnan(calc.regex("abc", "b", flags="x"))
    assert math.isnan(calc.regex("abc", "b", flags=-1))


def test_rept_length_cap_and_bad_count():
    # Excel REPT allows 32767 characters; one more is an error.
    assert len(calc.rept("a", 32767)) == 32767
    assert math.isnan(calc.rept("a", 32768))
    assert len(calc.rept("ab", 16383)) == 32766
    assert math.isnan(calc.rept("ab", 16384))
    assert calc.rept("", 10**9) == ""
    with pytest.raises(ValueError):
        calc.rept("a", "x")
    with pytest.raises(ValueError):
        calc.rept("ab", "text")


def test_subtotal_sumproduct_sumsq_ignore_text_keep_bools():
    # TRUE is 1. The text "5" is not a number. 201 is not a function code.
    assert calc.subtotal(9, [1, True, "5"]) == 2.0
    assert math.isnan(calc.subtotal(201, [1, 2]))
    assert math.isnan(calc.subtotal(211, [1, 2]))
    assert calc.subtotal(3, ["5"]) == 1.0
    assert calc.subtotal(2, [1, True, "5"]) == 2.0
    assert calc.sumproduct([1, "5"], [2, 2]) == 2.0
    assert calc.sumsq(["5", 3]) == 9.0
    huge = 10**10000
    assert math.isnan(calc.sumproduct([huge], [1]))
    assert math.isnan(calc.sumsq(huge))
    assert math.isnan(calc.subtotal(9, [huge]))


def test_numbervalue_percent_spaces_and_exponent():
    assert calc.numbervalue("5%") == 0.05
    assert calc.numbervalue("5%%") == 0.0005
    assert calc.numbervalue(" 5 % ") == 0.05
    assert calc.numbervalue("1 000") == 1000.0
    assert calc.numbervalue("1e5") == 100000.0
    assert math.isnan(calc.numbervalue("1_000"))
    assert math.isnan(calc.numbervalue("inf"))
    assert math.isnan(calc.numbervalue("INF"))
    assert math.isnan(calc.numbervalue("%%"))
    assert math.isnan(calc.numbervalue("   "))
    assert calc.numbervalue("1,234.56") == 1234.56
    assert calc.numbervalue("1.234,56", ",", ".") == 1234.56


def test_oddfprice_negative_base_is_nan():
    # (-2) ** fractional is a Python complex and must not leak out.
    res = calc.oddfprice(40000, 41000, 39900, 40100, 0.05, -3, 100, 1)
    assert isinstance(res, float)
    assert math.isnan(res)


def test_oddlprice_uses_yearfrac():
    # GetOddlprice. Basis 3 is Actual/365; basis 0 is 30/360.
    def expected(basis: int) -> float:
        rate = 0.05
        yld = 0.06
        red = 100.0
        last, settle, mat = 39000, 40000, 41000
        span_last_mat = calc.yearfrac(last, mat, basis)
        span_set_mat = calc.yearfrac(settle, mat, basis)
        span_last_set = calc.yearfrac(last, settle, basis)
        return (red + span_last_mat * 100.0 * rate) / (1.0 + span_set_mat * yld) - span_last_set * 100.0 * rate

    basis0 = calc.oddlprice(40000, 41000, 39000, 0.05, 0.06, 100, 2, 0)
    basis3 = calc.oddlprice(40000, 41000, 39000, 0.05, 0.06, 100, 2, 3)
    assert math.isclose(basis0, expected(0), rel_tol=1e-12)
    assert math.isclose(basis3, expected(3), rel_tol=1e-12)
    assert basis0 != basis3


def test_sort_order_is_only_one_or_minus_one():
    assert math.isnan(calc.sort([3, 1, 2], 1, 0))
    assert math.isnan(calc.sort([3, 1, 2], 1, 2))
    assert calc.sort([3, 1, 2], 1, 1) == [1, 2, 3]
    assert calc.sort([3, 1, 2], 1, -1) == [3, 2, 1]
    data = [[3, 1, 2], [6, 4, 5]]
    # Key shape (1, 3) sorts columns: 1, then 2, then 3.
    assert calc.sortby(data, [[2, 3, 1]]) == [[2, 3, 1], [5, 6, 4]]
    assert math.isnan(calc.sortby([1, 2, 3], [1, 2, 3], 0))
    assert math.isnan(calc.sortby(data, [[2, 3, 1]], 2))
    # A row key and a column key in one call do not share an axis.
    assert math.isnan(calc.sortby(data, [[3], [1]], 1, [[2, 3, 1]], 1))


def test_oddf_frequency_and_basis():
    # isFreqInvalid is {1, 2, 4}; non-member frequencies including 1e7 return NaN immediately.
    args = (40000, 41000, 39900, 40100, 0.05, 0.06, 100)
    for freq in (3, 1.5, 4.9, 1.9, 0, -1, 10_000_000):
        assert math.isnan(calc.oddfprice(*args, freq))
        assert math.isnan(calc.oddfyield(*args[:4], 0.05, 95, 100, freq))
        assert math.isnan(calc.oddlprice(40000, 41000, 39000, 0.05, 0.06, 100, freq))
    assert math.isnan(calc.oddfprice(*args, 2, 9))
    assert math.isnan(calc.oddfprice(*args, 2, -1))
    assert math.isnan(calc.oddfprice(*args, 2, 5))
    assert math.isnan(calc.oddfyield(40000, 41000, 39900, 40100, 0.05, 95, 100, 2, 9))
    assert math.isnan(calc.oddlprice(40000, 41000, 39000, 0.05, 0.06, 100, 2, 9))
    # 4.0 == 4. int(float(4.9)) is basis 4, which stays legal.
    priced = calc.oddfprice(*args, 2)
    assert math.isfinite(priced)
    assert calc.oddfprice(*args, 4.0, 4) == calc.oddfprice(*args, 4, 4.9)
    assert math.isfinite(calc.oddfprice(*args, 4.0, 4))
    # Frequency does not enter the odd-last formula or the odd-first yield.
    last = [
        calc.oddlprice(40000, 41000, 39000, 0.05, 0.06, 100, freq)
        for freq in (1, 2, 4)
    ]
    assert last[0] == last[1] == last[2]
    assert math.isfinite(last[0])
    yld = [
        calc.oddfyield(40000, 41000, 39900, 40100, 0.05, 95, 100, freq)
        for freq in (1, 2, 4)
    ]
    assert yld[0] == yld[1] == yld[2]
    assert math.isfinite(yld[0])


def test_sqrtpi_overflow_is_nan():
    assert math.isnan(calc.sqrtpi(1e308))
    assert math.isnan(calc.sqrtpi(float("inf")))
    assert calc.sqrtpi(0) == 0.0
    assert math.isfinite(calc.sqrtpi(1))


def test_sumproduct_sumsq_float_overflow_is_nan():
    assert math.isnan(calc.sumproduct([1e200], [1e200]))
    assert math.isnan(calc.sumsq(1e200))
    assert math.isnan(calc.sumsq(1e200, -1e200))
    assert calc.sumproduct([1.0, 2.0], [3.0, 4.0]) == 11.0
    assert calc.sumsq(3, 4) == 25.0
    assert math.isnan(calc.sumproduct([float("nan")], [1.0]))


def test_poisson_text_cumulative_flag():
    pmf = calc.poisson(2, 2, False)
    cdf = calc.poisson(2, 2, True)
    assert math.isclose(calc.poisson(2, 2, "0"), pmf)
    assert math.isclose(calc.poisson(2, 2, 0), pmf)
    assert math.isclose(calc.poisson(2, 2, ""), pmf)
    assert math.isclose(calc.poisson(2, 2, None), pmf)
    assert math.isclose(calc.poisson(2, 2, "1"), cdf)
    assert math.isclose(calc.poisson(2, 2, "TRUE"), cdf)
    assert math.isclose(calc.poisson(2, 3), 0.4231900811268435)
    assert math.isclose(calc.poisson(2, 3, None), 0.22404180765538775)
    with pytest.raises(ValueError):
        calc.poisson(2, 2, "abc")


def test_npv_error_propagation_and_text_skip():
    assert calc.npv(0.1, "#N/A", "#DIV/0!") == "#N/A"
    assert calc.npv("#N/A", 100) == "#N/A"
    assert calc.npv("#DIV/0!", "#N/A") == "#DIV/0!"
    assert calc.npv("abc", "#N/A") == "#N/A"
    assert calc.npv(0.1, " Err:502 ", 100) == "Err:502"
    assert math.isnan(calc.npv(-1, 5))
    assert calc.npv(-1, "#N/A") == "#N/A"
    assert math.isclose(calc.npv(0.1, "12", 5), 5 / 1.1)
    for na_res in (calc.npv(0.1, 100, calc.na(), 100), calc.npv(calc.na(), 100)):
        assert isinstance(na_res, float) and math.isnan(na_res)
        assert nan_error_code(na_res) == 0x7FFF


def test_poisson_count_above_int64():
    # scipy.stats rejects a Python int above int64; the count is passed as a float.
    assert calc.poisson(1e20, 1, False) == 0.0
    assert calc.poisson(1e20, 1, True) == 1.0


def test_poisson_approx_floor():
    assert math.isnan(calc.poisson(-0.5, 1))
    assert math.isnan(calc.poisson(-1e-17, 1))
    assert math.isclose(calc.poisson(2.9999999999999996, 1, 0), calc.poisson(3, 1, 0))
    assert math.isclose(calc.poisson(2.9999999999, 1, 0), calc.poisson(2, 1, 0))


def test_sort_flat_vector_index():
    assert math.isnan(calc.sort([3, 1, 2], 99))
    assert math.isnan(calc.sort([3, 1, 2], 2))
    assert calc.sort([3, 1, 2], 1.9) == [1, 2, 3]
    # by_col keys a row of a one-column vector: original order.
    assert calc.sort([3, 1, 2], 1, 1, True) == [3, 1, 2]
    assert calc.sort([3, 1, 2], 2, 1, True) == [3, 1, 2]
    assert math.isnan(calc.sort([3, 1, 2], 4, 1, True))
    assert calc.sort([], 99) == []


def test_n_text_returns_zero():
    # Bug Z5: n(str) should return 0.0, not convert numeric text
    assert calc.n("5") == 0.0
    assert calc.n("hello") == 0.0
    assert calc.n("") == 0.0
    assert calc.n(5) == 5.0
    assert calc.n(True) == 1.0
    assert calc.n(False) == 0.0
    assert calc.n(np.int64(42)) == 42.0
    assert calc.n(np.float64(3.5)) == 3.5
    with pytest.raises(OverflowError):
        calc.n(10**400)


def test_sumif_error_propagation_and_shapes():
    assert calc.sumif(["a", "a"], "a", [1, "#VALUE!"]) == "#VALUE!"
    assert math.isnan(calc.sumif(["a", "b"], "a", [1, 2, 3]))  # mismatched shapes
    assert calc.sumif(["a", "b"], "a", [1, "#VALUE!"]) == 1.0


def test_oddfprice_basis_and_percentrank_huge_significance():
    # ODDFPRICE with basis 3 vs basis 0 must differ
    p0 = calc.oddfprice(40000, 44000, 39000, 40500, 0.05, 0.06, 100, 2, 0)
    p3 = calc.oddfprice(40000, 44000, 39000, 40500, 0.05, 0.06, 100, 2, 3)
    assert not math.isnan(p0)
    assert not math.isnan(p3)
    assert p0 != p3

    # PERCENTRANK with huge significance returns quickly with NaN
    assert math.isnan(calc.percentrank([1, 2, 3], 2, 10**9))
    assert calc.percentrank([1, 2, 3], 2, 0.9999999999999999) == calc.percentrank([1, 2, 3], 2, 1)
    bad_sig = calc.percentrank([1, 2, 3], 2, 0.9)
    assert math.isnan(bad_sig) and nan_error_code(bad_sig) == 502


def test_na_returns_err_na_payload():
    val = calc.na()
    assert math.isnan(val)
    assert nan_error_code(val) == 0x7FFF
    assert calc.isna(val) is True


def test_negbinomdist_and_permut_approx_floor():
    for bad in (
        calc.negbinomdist(-0.5, 2, 0.5),
        calc.negbinomdist(0, 1, 0.5),
        calc.negbinomdist(-1, 2, 0.5),
    ):
        assert math.isnan(bad) and nan_error_code(bad) == 502
    assert math.isclose(calc.negbinomdist(-0.5, 3, 0.5), 0.125)
    assert calc.negbinomdist(2, 1, 0) == 0.0
    assert calc.negbinomdist(0, 2, 0) == 0.0
    assert calc.negbinomdist(2, 0, 0.5) == 0.0
    assert calc.negbinomdist(5, -1, 0.5) == 0.0
    assert calc.negbinomdist(1e20, 3, 0.5) == 0.0
    zero_neg = calc.negbinomdist(5, -1, 0)
    assert math.isnan(zero_neg) and nan_error_code(zero_neg) == 0
    na_prob = calc.negbinomdist(2, 0, calc.na())
    assert math.isnan(na_prob) and nan_error_code(na_prob) == 0x7FFF
    assert math.isnan(calc.permut(5, -0.5))
    assert calc.permut(0.29 * 100, 1) == 29


def test_prob_compares_dimensions():
    for bad in (
        calc.prob([[1, 2, 3]], [[0.2], [0.3], [0.5]], 1),
        calc.prob([[1, 2], [3, 4]], [[0.25, 0.25, 0.25, 0.25]], 1),
    ):
        assert math.isnan(bad) and nan_error_code(bad) == 0x7FFF
    assert math.isclose(calc.prob([1, 2, 3], [[0.2], [0.3], [0.5]], 2), 0.3)
    assert calc.prob(1, 1, 1) == 1.0


def test_sumsq_error_propagation():
    assert calc.sumsq("#N/A", "#DIV/0!") == "#DIV/0!"
    assert calc.sumsq(["#N/A", "#DIV/0!"]) == "#N/A"
    assert calc.sumsq("#N/A", 1e200) == "#N/A"
    assert calc.sumsq([1, True]) == 2
    na_sq = calc.sumsq([calc.na()])
    assert isinstance(na_sq, float) and math.isnan(na_sq)
    assert nan_error_code(na_sq) == 0x7FFF


def test_sumproduct_error_and_text_rules():
    assert calc.sumproduct([1], ["#N/A"]) == "#N/A"
    assert calc.sumproduct(["text"], ["#N/A"]) == 0
    assert calc.sumproduct(["text"], [calc.na()]) == 0
    assert calc.sumproduct(["#N/A"], ["text"]) == 0
    assert calc.sumproduct([None], ["#N/A"]) == "#N/A"
    assert calc.sumproduct(["#N/A"], ["#DIV/0!"]) == "#DIV/0!"
    assert calc.sumproduct(["#N/A"], [1], ["#DIV/0!"]) == "#DIV/0!"
    assert calc.sumproduct(["#N/A", "#DIV/0!"], [1, 1]) == "#N/A"
    assert calc.sumproduct([1], [True]) == 1
    assert calc.sumproduct([1e200], [1e200], [None]) == 0.0


def test_subtotal_error_propagation():
    assert calc.subtotal(9, ["#N/A", 3]) == "#N/A"
    mixed = ["text", "#N/A", 0.3, "#DIV/0!"]
    assert calc.subtotal(2, mixed) == 1
    assert calc.subtotal(3, mixed) == 4


def test_npv_booleans_and_text():
    assert math.isclose(calc.npv(0.1, True), 1.0 / 1.1)
    assert math.isclose(calc.npv(0.1, [1, True]), 1.0 / 1.1 + 1.0 / 1.21)
    assert math.isclose(calc.npv(0.1, [True, False], 10), 1.0 / 1.1 + 10.0 / 1.331)
    assert math.isclose(calc.npv(0.1, ["1"], 10), 10.0 / 1.1)


def test_numbervalue_empty_text_is_value_error():
    res = calc.numbervalue("")
    assert math.isnan(res) and nan_error_code(res) == 519


def test_blank_one_cell_args_in_prob_regex_and_numbervalue():
    blank = CalcRange([[None]])
    assert calc.prob([-1, 0, 1], [0.2, 0.5, 0.3], -1, blank) == pytest.approx(0.7)
    assert calc.regex("abc", "b", blank) == "ac"
    assert calc.regex("None here", blank) == ""
    assert calc.numbervalue("1e3", ".", blank) == 1000.0


def test_spread_helpers_do_not_warn():
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        assert math.isnan(calc.pearson([1, 1, 1], [1, 2, 3]))
        assert math.isnan(calc.rsq([1, 1, 1], [1, 2, 3]))
        assert math.isnan(calc.stdeva(1))
        assert math.isnan(calc.stdevpa())
        assert math.isinf(calc.stdeva(1e308, -1e308))


def test_numbers(monkeypatch):
    assert list(calc.numbers([10, None, 30, "hi", True, float("nan")], [5, "x"])) == [10.0, 30.0, 1.0, 5.0]
    assert list(calc.numbers(np.array([[10.0, np.nan], [30.0, 5.0]]))) == [10.0, 30.0, 5.0]
    assert list(calc.numbers([10.0, float("nan"), 30.0, 5.0])) == [10.0, 30.0, 5.0]
    assert list(calc.numbers(CalcRange([[10.0, float("nan")], [30.0, 5.0]]))) == [10.0, 30.0, 5.0]
    assert calc.numbers([10, "#DIV/0!"]) == "#DIV/0!"

    import plugin.scripting.venv.calc_functions_n_s as ns

    float_range = CalcRange([[10.0, float("nan")], [30.0, 5.0]])
    expected = calc.numbers(float_range)
    monkeypatch.setattr(ns, "extract_numeric_array", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("slow path")))
    assert list(calc.numbers(float_range)) == list(expected) == [10.0, 30.0, 5.0]


def test_numbervalue():
    assert calc.numbervalue("1,234.56") == 1234.56
    assert calc.numbervalue("1.234,56", ",", ".") == 1234.56
    # Guards ScNumberValue order kept by parse_number_text: group separators are stripped before '%'.
    assert calc.numbervalue("5%", ".", "%") == 5.0


def test_quotient():
    assert calc.quotient(-7, 2) == -3.0
    assert calc.quotient(7, -2) == -3.0
    assert calc.quotient(-7, -2) == 3.0
    assert calc.quotient(7.9, 2) == 3.0
    assert calc.quotient(None, 2) == 0.0
    assert nan_error_code(calc.quotient(7, 0)) == 502
    assert np.array_equal(calc.quotient(CalcRange([[5], [7]]), 2), np.array([[2.0], [3.0]]))
    mixed = calc.quotient(["x", 4.0], 2)
    assert nan_error_code(mixed[0]) == 519
    assert mixed[1] == 2.0
    assert nan_error_code(calc.quotient([float("nan"), 4.0], 2)[0]) == 502
    blanks = calc.quotient(CalcRange([[float("nan")], [4.0]]), 2)
    assert blanks[0][0] == 0.0 and blanks[1][0] == 2.0


def test_right():
    assert calc.right("abc", 0) == ""
    assert calc.right("abc") == "c"
    assert calc.right("abc", 5) == "abc"
    assert calc.right("abc", 2147483647.5) == "abc"
    assert nan_error_code(calc.right("abc", -1)) == 502
    assert nan_error_code(calc.right("abc", -0.5)) == 502
    assert nan_error_code(calc.right("abc", 1e10)) == 502
    assert nan_error_code(calc.right("abc", math.inf)) == 502
    with pytest.raises(TypeError):
        calc.right(CalcRange([["xyz"], ["qqq"], ["zzz"]]), 1)


def test_search():
    assert calc.search("A", "abc") == 1.0
    assert calc.search("a*c", "abbc") == 1.0
    assert calc.search("a?c", "abc") == 1.0
    assert calc.search("a", "aba", 2) == 3.0
    assert calc.search("a*c", "a\nc") == 1.0
    assert calc.countif(CalcRange([["a\nc"]]), "a*c") == 1
    assert nan_error_code(calc.search("a.c", "abc")) == 519
    assert nan_error_code(calc.search("z", "abc")) == 519
    assert nan_error_code(calc.search("", "abc")) == 519
    assert nan_error_code(calc.search("a", "abc", 0)) == 502
    assert nan_error_code(calc.search("a", "abc", -1)) == 502
    with pytest.raises(TypeError):
        calc.search("a", CalcRange([["xyz"], ["qqq"], ["zzz"]]))


def test_substitute():
    assert calc.substitute("a-a-a", "-", "+", 2) == "a-a+a"
    assert calc.substitute("a-a-a", "-", "+", 5) == "a-a-a"
    assert calc.substitute("a-a-a", "-", "+") == "a+a+a"
    assert calc.substitute("a-a-a", "", "X") == "a-a-a"
    assert calc.substitute("a-a-a", "", "X", 1) == "a-a-a"
    assert nan_error_code(calc.substitute("a-a-a", "-", "+", 0)) == 502
    assert nan_error_code(calc.substitute("a-a-a", "-", "+", -1)) == 502
    assert nan_error_code(calc.substitute("a-a", "-", "+", 1e10)) == 502
    with pytest.raises(TypeError):
        calc.substitute(CalcRange([["xyz"], ["qqq"], ["zzz"]]), "x", "y")


def test_sumifs_plain_nan_blank():
    # Plain NaN (100+ cell blank) is skipped, while calc.na() and coded Err NaN propagate.
    assert calc.sumifs([float("nan"), 3.0], ["x", "x"], "x") == 3.0
    assert nan_error_code(calc.sumifs([1.0, calc.na(), 3.0], [1.0, 1.0, 1.0], ">0")) == 0x7FFF
    assert calc.sumifs([1.0, calc.na(), 3.0], [1.0, 0.0, 1.0], ">0") == 4.0
    assert calc.sumifs([1.0, "#N/A", 3.0], [1.0, 1.0, 1.0], ">0") == "#N/A"
    assert calc.sumifs([1.0, "#N/A", 3.0], [1.0, 0.0, 1.0], ">0") == 4.0
    err_nan = calc.sumifs([1.0, DIV0_NAN], ["x", "x"], "x")
    assert isinstance(err_nan, float) and nan_error_code(err_nan) == 532
def test_sequence_and_randarray():
    assert calc.sequence(2, 3, 10, 2) == [[10.0, 12.0, 14.0], [16.0, 18.0, 20.0]]
    assert calc.sequence(10, 1, 0, 0.1) == [[v] for v in itertools.accumulate([0.0] + [0.1] * 9)]
    assert calc.sequence(5, 1, None) == [[0.0], [1.0], [2.0], [3.0], [4.0]]
    assert nan_error_code(calc.sequence(0, 2)) == 502
    assert nan_error_code(calc.sequence(2, 2, float("inf"))) == 502
    assert nan_error_code(calc.sequence(2, 2, 1, float("inf"))) == 502
    assert nan_error_code(calc.sequence(100_000, 100_000)) == 519

    ra = calc.randarray(2, 3, 5, 10, True)
    assert len(ra) == 2 and all(len(row) == 3 and all(5.0 <= v <= 10.0 and v.is_integer() for v in row) for row in ra)
    assert calc.randarray(1, 50, 0.2, 0.4, True) == [[1.0] * 50]
    assert calc.randarray(1, 1, -0.2, -0.2, True) == [[-1.0]]
    assert calc.randarray(1, 1, None, None, True) == [[0.0]]
    ra_f = calc.randarray(2, 2, 0.0, 1.0, False)
    assert len(ra_f) == 2 and all(0.0 <= v <= 1.0 for row in ra_f for v in row)
    assert nan_error_code(calc.randarray(1, 1, 10, 5)) == 502
    assert nan_error_code(calc.randarray(100_000, 100_000)) == 519
    assert calc.randarray(1, 1, 1e300, 1e300, True) == [[1e300]]
    assert nan_error_code(calc.randarray(1, 1, 0, float("inf"), True)) == 502
    assert nan_error_code(calc.randarray(1, 1, float("-inf"), 1, True)) == 502
    assert math.isnan(calc.randarray(1, 1, 0, float("nan"), True))
    ra_wide = calc.randarray(2, 2, -1e308, 1e308)
    assert len(ra_wide) == 2 and all(math.isfinite(v) and -1e308 <= v <= 1e308 for row in ra_wide for v in row)
    ra_wide_int = calc.randarray(2, 2, -1e308, 1e308, True)
    assert len(ra_wide_int) == 2 and all(
        math.isfinite(v) and -1e308 <= v <= 1e308 and v.is_integer() for row in ra_wide_int for v in row
    )


def test_roundsig():
    assert calc.roundsig(123.456, 3) == 123.0
    assert calc.roundsig(0.03 * 5.5, 2) == 0.17
    assert calc.roundsig(0.03 * 7.5, 2) == 0.23
    assert calc.roundsig(123.456, 2.9999999999999996) == 123.0
    assert calc.roundsig(1.5, 0.9999999999999999) == 2.0
    assert calc.roundsig(0.0012345, 2) == 0.0012
    assert calc.roundsig(-125.0, 2) == -130.0
    assert calc.roundsig(0.0, 3) == 0.0
    assert calc.roundsig(0, float("inf")) == 0.0
    assert calc.roundsig(None, 3) == 0.0
    for val, digits in (
        (1.5, 1e9),
        (1.5, 400),
        (1e-300, 20),
        (1.5, float("inf")),
        (1.7976931348623157e308, 3),
        (1e300, 320),
        (5.0, 309),
    ):
        res = calc.roundsig(val, digits)
        assert math.isnan(res) and nan_error_code(res) == 0
    assert nan_error_code(calc.roundsig(1.5, float("-inf"))) == 502
    assert nan_error_code(calc.roundsig(12.3, 0)) == 502
    assert nan_error_code(calc.roundsig(1.0, None)) == 502
    with pytest.raises(ValueError):
        calc.roundsig("abc", 0)


def test_pduration():
    assert calc.pduration(0.025, 2000, 2200) == pytest.approx(math.log(2200 / 2000) / math.log1p(0.025))
    assert nan_error_code(calc.pduration(0, 2000, 2200)) == 502
    assert nan_error_code(calc.pduration(0.05, -100, 200)) == 502
    assert math.isnan(calc.pduration(0.1, 1e300, 1e-300))  # fv/pv underflow -> #NUM!


def test_rri():
    assert calc.rri(8, 10000, 11000) == pytest.approx((11000 / 10000) ** (1.0 / 8.0) - 1.0)
    assert calc.rri(1, 100, -50) == pytest.approx(-1.5)
    assert calc.rri(0.5, 100, -50) == pytest.approx(-0.75)
    assert nan_error_code(calc.rri(0, 10000, 11000)) == 502
    assert nan_error_code(calc.rri(5, 0, 11000)) == 502
    assert math.isnan(calc.rri(2, 100, -100))


def test_sln():
    assert calc.sln(30000, 7500, 10) == pytest.approx(2250.0)
    assert nan_error_code(calc.sln(30000, 7500, 0)) == 532


def test_syd():
    assert calc.syd(30000, 7500, 10, 1) == pytest.approx(4090.909090909091)
    assert calc.syd(30000, 7500, 10, 10) == pytest.approx(409.09090909090907)
    syd_zero = calc.syd(30000, 7500, 0, 1)
    assert math.isnan(syd_zero) and nan_error_code(syd_zero) == 0


def test_ppmt():
    p1 = calc.ppmt(0.1 / 12, 1, 24, 2000)
    i1 = calc.ipmt(0.1 / 12, 1, 24, 2000)
    tot = calc.pmt(0.1 / 12, 24, 2000)
    assert p1 == pytest.approx(-75.62, abs=1e-2)
    assert p1 + i1 == pytest.approx(tot)
    assert calc.ppmt(0.1 / 12, 1, 24, 2000, 0, 2) == pytest.approx(calc.ppmt(0.1 / 12, 1, 24, 2000, 0, 1))
    assert nan_error_code(calc.ppmt(0.1, 0, 12, 1000)) == 502
    assert nan_error_code(calc.ppmt(0.1, 13, 12, 1000)) == 502
    assert nan_error_code(calc.ppmt(0.1, 3.5, 3, 8000)) == 502
    assert calc.ppmt(0.1, 1.5, 3, 8000) == pytest.approx(calc.ppmt(0.1, 1, 3, 8000))


def test_rate():
    r = calc.rate(48, -200, 8000)
    assert calc.pmt(r, 48, 8000) == pytest.approx(-200.0, rel=1e-5)
    assert calc.rate(48, -200, 8000, 0, 2) == pytest.approx(calc.rate(48, -200, 8000, 0, 1))
    assert calc.rate(48, -200, 8000, 0, 0, 0) == pytest.approx(0.0077014725, rel=1e-5)
    assert math.isnan(calc.rate(2, 0, 1, -0.25, 0, -2))  # root <= -1.0 rejected (RateIteration)
    # With an explicit guess, ScRate does not retry and Newton from -1 leaves the valid range (Calc: Err:523).
    assert math.isnan(calc.rate(48, -200, 8000, 0, 0, -1))
    # Deliberate divergence from Calc (matching Excel): RateIteration accepts roots at -1+eps (-100%),
    # whereas calc.rate rejects roots near -1 and retries to find the true rate.
    assert calc.rate(12, -3359.22, 10000, 0, 1) == pytest.approx(0.4999990545, rel=1e-6)
    assert calc.rate(24, -2311.95, 10000, 0, 1) == pytest.approx(0.299999725, rel=1e-6)
    assert calc.rate(36, -1261.35, 10000, 0, 1) == pytest.approx(0.14299943, rel=1e-6)
    assert calc.rate(120, -1007.2, 10000, 0, 1) == pytest.approx(0.112, abs=1e-3)
    assert math.isnan(calc.rate(36, -1261.35, 10000, 0, 1, 0.1))
    # Excel-behaviour regression loop (type-1 loans with high rates where Calc returns -100%).
    rng = random.Random(4662)
    pv = 10000.0
    for _idx in range(200):
        n_p = rng.randint(3, 600)
        r0 = rng.uniform(0.0005, 1.0)
        pmt_val = -pv * (1.0 + r0) ** n_p * r0 / ((1.0 + r0) * ((1.0 + r0) ** n_p - 1.0))
        got = calc.rate(n_p, pmt_val, pv, 0, 1)
        assert not math.isnan(got) and got == pytest.approx(r0, rel=1e-6)
    assert nan_error_code(calc.rate(0, -200, 8000)) == 502
    with pytest.raises(ValueError):
        calc.rate(0, -200, 8000, 0, "abc")


def test_or_skips_text_and_blanks_in_ranges():
    from plugin.scripting.calc_range import CalcRange

    assert calc.or_(0, 0.0, True) is True
    assert calc.or_(0, False) is False
    assert calc.or_(CalcRange([[0.0], [None], ["text"]])) is False
    assert calc.or_(CalcRange([[None], [2.0]])) is True
    assert calc.or_("x") == "#VALUE!"
    assert calc.or_([0, "#VALUE!"]) == "#VALUE!"
    assert calc.or_(np.array([0.0, 0.0])) is False


def test_power_cells_keeps_errors_through_pow():
    from plugin.scripting.venv.calc_functions_util import VALUE_NAN, nan_error_code

    out = calc.power_cells(np.array([3.0, VALUE_NAN, 1.0]), 0)
    assert out[0] == 1.0 and nan_error_code(out[1]) == 519
    assert nan_error_code(calc.power_cells(1.0, VALUE_NAN)) == 519
    assert calc.power_cells(2.0, 3) == 8.0


# The LibreOffice VLOOKUP sample (sc/qa/unit/data/functions/spreadsheet/fods/vlookup.fods) turns on
# regular expressions (and case-sensitive comparison, which lookups ignore); these keys and
# results are LibreOffice 26.8's.
_REGEX_SAMPLE_TABLE = np.array([["C", 1], ["DD", 2], ["E\nF", 3], ["E.F", 4], ["E\\.F", 5], ["F", 6], ["G", 7]], dtype=object)


@pytest.mark.parametrize(
    ("key", "expected"),
    [("DD", 2), ("D.", 2), ("E\nF", 3), ("E.F", 4), ("E\\nF", 3), ("E\\.F", 4)],
)
def test_searching_exact_vlookup_follows_regular_expressions(key, expected):
    from plugin.scripting.calc_functions import searching, vlookup

    assert searching("r", lambda: vlookup(key, _REGEX_SAMPLE_TABLE, 2, 0)) == expected


def test_searching_follows_whole_cell_and_ignores_case():
    from plugin.scripting.calc_functions import countif, searching

    cells = np.array([["a"], ["A"], ["banana"]], dtype=object)
    assert countif(cells, "a") == 2.0
    # Calc's criteria ignore case even in a case-sensitive document.
    assert searching("r", lambda: countif(cells, "a")) == 2.0
    assert searching("wx", lambda: countif(cells, "an")) == 1.0
    assert searching("p", lambda: countif(np.array([["x*"], ["xy"]], dtype=object), "x*")) == 1.0


def test_searching_search_uses_the_pattern_kind_but_ignores_case():
    from plugin.scripting.calc_functions import search, searching
    from plugin.scripting.venv.calc_functions_util import VALUE_NAN, nan_error_code

    assert nan_error_code(search("b.", "abc")) == nan_error_code(VALUE_NAN)
    assert searching("r", lambda: search("B.", "abc")) == 2.0


def test_searching_an_unreadable_regular_expression_is_an_error_not_a_miss():
    import re

    from plugin.scripting.calc_functions import countif, searching

    with pytest.raises(re.error):
        searching("r", lambda: countif(np.array([["(a"]], dtype=object), "(a"))


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [(r"\p{L}+", 1.0), (r"\Qx*\E", 1.0), ("[[:digit:]]+", 1.0)],
)
def test_searching_reads_common_icu_syntax(pattern, expected):
    from plugin.scripting.calc_functions import countif, searching

    cells = np.array([["abc"], ["12"], ["x*"]], dtype=object)
    assert searching("r", lambda: countif(cells, pattern)) == expected


def test_searching_regex_whole_cell_uses_the_leftmost_match():
    from plugin.scripting.calc_functions import countif, searching

    # Calc takes "a" as the leftmost match of "a|ab" in "ab", which does not cover the cell.
    assert searching("r", lambda: countif(np.array([["ab"]], dtype=object), "a|ab")) == 0.0


def test_searching_search_skips_empty_regex_matches():
    from plugin.scripting.calc_functions import search, searching
    from plugin.scripting.venv.calc_functions_util import VALUE_NAN, nan_error_code

    assert nan_error_code(searching("r", lambda: search("a*", "bc"))) == nan_error_code(VALUE_NAN)
    assert searching("r", lambda: search("c$", "bc")) == 2.0


def test_searching_restores_the_default_afterwards():
    from plugin.scripting.calc_functions import countif, searching

    cells = np.array([["x*"], ["xy"]], dtype=object)
    with pytest.raises(ZeroDivisionError):
        searching("p", lambda: 1 / 0)
    assert countif(cells, "x*") == 2.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("1", 1.0, id="numeric_text"),
        pytest.param(" -2.5 ", -2.5, id="padded_text"),
        pytest.param("50%", 0.5, id="percent_text"),
        pytest.param("1e3", 1000.0, id="exponent_text"),
        pytest.param(True, 1.0, id="true"),
        pytest.param(False, 0.0, id="false"),
        pytest.param(None, 0.0, id="blank"),
        pytest.param(7, 7, id="number"),
    ],
)
def test_num_converts_like_calc_get_double(value, expected):
    from plugin.scripting.calc_functions import num

    assert num(value) == expected


@pytest.mark.parametrize("value", ["abc", "", "   "])
def test_num_non_numeric_text_is_value_error(value):
    from plugin.scripting.calc_functions import num
    from plugin.scripting.venv.calc_functions_util import VALUE_NAN, nan_error_code

    assert nan_error_code(num(value)) == nan_error_code(VALUE_NAN)


def test_num_keeps_an_error_token_code():
    from plugin.scripting.calc_functions import num
    from plugin.scripting.venv.calc_functions_util import nan_error_code

    assert nan_error_code(num("#DIV/0!")) == 532


def test_num_converts_an_object_column_element_by_element():
    from plugin.scripting.calc_functions import num

    out = num(np.array(["1", True, None, 4.0], dtype=object))
    assert out.dtype == np.float64
    assert out.tolist() == [1.0, 1.0, 0.0, 4.0]


def test_num_of_a_one_cell_reference_holding_empty_text_is_value_error():
    # The add-in sends a blank one-cell reference as 0, so None there is ="" (#VALUE! in Calc).
    from plugin.scripting.calc_functions import num
    from plugin.scripting.calc_range import CalcRange
    from plugin.scripting.venv.calc_functions_util import VALUE_NAN, nan_error_code

    assert nan_error_code(num(None, 1)) == nan_error_code(VALUE_NAN)
    assert nan_error_code(num(CalcRange([[None]]), 1)) == nan_error_code(VALUE_NAN)


@pytest.mark.parametrize(("cell", "expected"), [(0, 0.0), ("1.1", 1.1), (True, 1.0)])
def test_num_of_a_one_cell_reference_is_its_value(cell, expected):
    # A one-cell reference arrives as a 1x1 CalcRange; a blank one arrives as 0.
    from plugin.scripting.calc_functions import num
    from plugin.scripting.calc_range import CalcRange

    assert num(CalcRange([[cell]]), 1) == expected


def test_num_keeps_the_shape_of_a_one_cell_range():
    from plugin.scripting.calc_functions import num
    from plugin.scripting.calc_range import CalcRange

    numeric = CalcRange([[0.0]])
    assert num(numeric) is numeric
    out = num(CalcRange([["2"]]))
    assert isinstance(out, np.ndarray)
    assert out.shape == (1, 1)
    assert out.tolist() == [[2.0]]


def test_num_converts_a_string_array_element_by_element():
    from plugin.scripting.calc_functions import num

    assert num(np.array(["1", "-2"])).tolist() == [1.0, -2.0]
    out = num(np.array([b"3", b"bad"], dtype="S"))
    assert out[0] == 3.0
    assert math.isnan(out[1])


def test_sumifs_error_sum_range():
    assert calc.sumifs("#DIV/0!", [1], 1) == "#DIV/0!"
    assert calc.sumifs(" #N/A ", [1], 1) == "#N/A"
    val_err = calc.sumifs(VALUE_NAN, [1], 1)
    assert isinstance(val_err, float) and math.isnan(val_err) and nan_error_code(val_err) == 519
    assert calc.sumifs("#DIV/0!", [2], 1) == 0.0
    assert calc.sumifs(VALUE_NAN, [2], 1) == 0.0
    crit_err = calc.sumifs("#DIV/0!", [1], NA_NAN)
    assert isinstance(crit_err, float) and math.isnan(crit_err) and nan_error_code(crit_err) == 0x7FFF
    assert math.isnan(calc.sumifs("#DIV/0!", [1, 2], 1))
    assert math.isnan(calc.sumifs("#DIV/0!", [1, 2], 1, [1], 1))
    assert calc.sumifs("not-a-number", [1], 1) == 0.0
    assert calc.sumifs(CalcText("#N/A"), ["a"], "a") == 0.0
    assert math.isnan(calc.sumifs("#DIV/0!", [1]))


def test_subtotal_counta_skips_plain_nan_blanks():
    assert calc.subtotal(3, [1.0, float("nan"), "a", None, ""]) == 2.0
    assert calc.subtotal(3, [1.0, NA_NAN, "#DIV/0!", float("nan")]) == 3.0


def test_seriessum_propagates_errors():
    x_err = calc.seriessum(VALUE_NAN, 1, 1, [1, 2])
    assert isinstance(x_err, float) and math.isnan(x_err) and nan_error_code(x_err) == 519
    c_err = calc.seriessum(2, 1, 1, [1, NA_NAN])
    assert isinstance(c_err, float) and math.isnan(c_err) and nan_error_code(c_err) == 0x7FFF
    assert calc.seriessum("#DIV/0!", 1, 1, [1, 2]) == "#DIV/0!"


@pytest.mark.parametrize(
    ("pattern", "text", "expected"),
    [
        (r"\p{N}", "²", 1.0),  # a Unicode number that is not a decimal digit
        (r"\p{L}", "²", 0.0),  # not a letter
        (r"\p{Lu}", "É", 1.0),
        (r"\P{L}", "5", 1.0),
        (r"[\p{L}0-9]+", "é9", 1.0),
        (r"[[:upper:]]", "É", 1.0),
        (r"[[:alpha:]]", "²", 0.0),  # ICU Alphabetic: no superscript digits
        (r"[[:alpha:]]+", "Ⅻé", 1.0),  # a letter number and a letter
        (r"[[:alnum:]]+", "a1", 1.0),
    ],
)
def test_searching_unicode_properties_match_icu(pattern, text, expected):
    from plugin.scripting.calc_functions import countif, searching

    cells = np.array([[text]], dtype=object)
    assert searching("r", lambda: countif(cells, pattern)) == expected


@pytest.mark.parametrize("pattern", [r"\p{Greek}", r"[\P{L}]"])
def test_searching_unsupported_unicode_property_raises(pattern):
    import re

    from plugin.scripting.calc_functions import countif, searching

    with pytest.raises(re.error):
        searching("r", lambda: countif(np.array([["a"]], dtype=object), pattern))


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        # Values from LibreOffice 26.8. Any nonzero type pays in advance (GetBool).
        (lambda: calc.pmt(0.0199 / 12, 36, 25000, 0, 0), -715.9553344373916),
        (lambda: calc.pmt(0.0199 / 12, 36, 25000, 0, 1), -714.7700075082737),
        (lambda: calc.pmt(0.0199 / 12, 36, 25000, 0, 2), -714.7700075082737),
        (lambda: calc.pmt(0.0199 / 12, 36, 25000, 0, -20), -714.7700075082737),
        (lambda: calc.pmt(0.01, 12, 100, 0, 0.5), -8.796909770132842),
        (lambda: calc.fv(0.01, 12, -100, 0, 2), 1280.9328043328946),
        (lambda: calc.pv(0.01, 12, -100, 0, 2), 1136.7628248219485),
        (lambda: calc.nper(0.01, -100, 1000, 0, 2), 10.478145085116825),
        # Number text and the text TRUE are read as numbers.
        (lambda: calc.pmt("0.01", "12", "200", "-300", "TRUE"), 5.82661274042987),
        (lambda: calc.fv("0.01", "12", "-100"), 1268.2503013196979),
        # A tiny rate stays accurate.
        (lambda: calc.pmt(1e-16, 10, 1000, 0, 0), -100.00000000000004),
        (lambda: calc.pmt(4.567e-15, 10, 1000, 0, 0), -100.0000000000025),
        (lambda: calc.pmt(0.01, "5/3/2011", 1000), -10.0),
    ],
)
def test_annuity_functions_match_calc(call, expected):
    assert call() == pytest.approx(expected, rel=1e-12)


def test_pmt_rate_below_minus_one_is_num():
    assert math.isnan(calc.pmt(-2, 12, 100))


def test_annuity_type_text_that_is_not_a_number_is_value_error():
    with pytest.raises(ValueError):
        calc.pmt(0.01, 12, 100, 0, "x")


def test_sumproduct_of_one_cell_ranges_and_single_values():
    # SUMPRODUCT(K1:K1;J1:J1>1) multiplies the two cells: a one-cell range and the scalar the
    # comparison gives are both 1x1 (LibreOffice 26.8).
    one = CalcRange([[5]])
    assert calc.sumproduct(one, True) == 5.0
    assert calc.sumproduct(one, 3, CalcRange([[2]])) == 30.0
    # A wider range beside a single value is still a size mismatch.
    assert math.isnan(calc.sumproduct(CalcRange([[1], [2], [3]]), 2))


def test_switch_propagates_interpreter_error():
    def _refused() -> object:
        raise InterpreterError("sandbox blocked")

    with pytest.raises(InterpreterError, match="sandbox blocked"):
        calc.switch(2, _refused, "a", "default")
