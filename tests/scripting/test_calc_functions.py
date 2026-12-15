# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for Calc formula parity helpers (plugin.scripting.calc_functions / calc)."""

from __future__ import annotations

import datetime as dt
import itertools
import math
import random
import time

import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.sandbox import build_sandbox_policy
from plugin.scripting.venv.calc_functions_util import DIV0_NAN, NA_NAN, nan_error_code


def test_conditional_aggregates():
    assert calc.sumif([5.0, 12.0, 3.0, 15.0, 8.0], ">10", [1.0, 2.0, 3.0, 4.0, 5.0]) == 6.0

    assert (
        calc.sumifs(
            [1.0, 2.0, 3.0, 4.0, 5.0],
            [5.0, 12.0, 3.0, 15.0, 8.0],
            ">5",
            [5.0, 12.0, 3.0, 15.0, 8.0],
            "<=12",
        )
        == 7.0
    )

    assert calc.countif([5.0, 12.0, 3.0, 15.0, 8.0], "<=5") == 2.0

    assert (
        calc.countifs(
            [5.0, 12.0, 3.0, 15.0, 8.0],
            ">5",
            [1.0, 2.0, 3.0, 4.0, 5.0],
            "<10",
        )
        == 3.0
    )

    assert abs(calc.averageif([5.0, 12.0, 3.0, 15.0, 8.0], ">5", [1.0, 2.0, 3.0, 4.0, 5.0]) - 11.0 / 3.0) < 1e-9

    assert abs(calc.averageifs([1.0, 2.0, 3.0, 4.0, 5.0], [5.0, 12.0, 3.0, 15.0, 8.0], ">5") - 11.0 / 3.0) < 1e-9
    # Text in the value range is ignored; booleans count as 1 or 0.
    assert calc.averageif([1.0, 2.0], ">0", ["5", 4.0]) == 4.0
    assert calc.averageif([1.0, 2.0], ">0", [True, 4.0]) == 2.5
    assert calc.sumif([1.0, 2.0], ">0", ["5", 4.0]) == 4.0
    assert calc.sumif([1.0, 2.0], ">0", [True, 4.0]) == 5.0
    assert calc.averageifs(["5", 4.0], [1.0, 2.0], ">0") == 4.0
    assert calc.averageifs([True, 4.0], [1.0, 2.0], ">0") == 2.5
    assert calc.sumifs(["5", 4.0], [1.0, 2.0], ">0") == 4.0
    assert calc.sumifs([True, 4.0], [1.0, 2.0], ">0") == 5.0
    # Omitted average range falls back to the criteria range. Text is ignored;
    # booleans count as 1 or 0 (True matches "<>0" and averages with 4.0 to 2.5).
    assert calc.averageif([1.0, "x", True, 4.0], ">0") == 2.0
    assert calc.averageif([True, 4.0], "<>0") == 2.5


def test_lookup_text_date():
    assert calc.xlookup("apple", ["pear", "apple", "banana"], [10.0, 20.0, 30.0], "Not Found") == 20.0
    assert calc.xlookup("orange", ["pear", "apple", "banana"], [10.0, 20.0, 30.0], "Not Found") == "Not Found"

    assert calc.textjoin(", ", True, ["apple", "", "banana"]) == "apple, banana"

    assert calc.regex("123-456", "[0-9]+", "XXX", "g") == "XXX-XXX"

    assert calc.eomonth(46182, 1) == 46234.0
    assert calc.networkdays(46181, 46185) == 5.0


def test_tier_abc_helpers():
    assert calc.subtotal(9, [1.0, 2.0, 3.0, 4.0, 5.0]) == 15.0

    assert calc.isblank("") is True
    assert calc.isblank(5.0) is False

    assert calc.isnumber(5.0) is True
    assert calc.isnumber("x") is False

    assert calc.sumproduct([1.0, 2.0, 3.0], [4.0, 5.0, 6.0]) == 32.0
    assert calc.datedif(46181, 46185, "D") == 4.0

    assert calc.istext("hello") is True
    assert calc.large([1.0, 5.0, 3.0, 4.0, 2.0], 2) == 4.0
    assert calc.small([1.0, 5.0, 3.0, 4.0, 2.0], 2) == 2.0
    assert calc.averagea([10.0, "", 20.0]) == 10.0
    assert calc.even(3.0) == 4.0
    assert calc.xmatch("b", ["a", "b", "c"]) == 2.0
    # TEXT() import calls calc.fmt. 46181 is 2026-06-08.
    assert calc.fmt(46181, "MMMM") == "June"

    assert calc.filter([1.0, 2.0, 3.0, 4.0, 5.0], [True, False, True, False, True]) == [1.0, 3.0, 5.0]
    assert calc.sort([3.0, 1.0, 2.0], 1, -1) == [3.0, 2.0, 1.0]
    assert calc.unique([1.0, 2.0, 1.0, 3.0, 2.0]) == [1.0, 2.0, 3.0]


def test_error_handlers():
    assert calc.iferror(lambda: 1 / 0, 0) == 0
    assert calc.iferror(lambda: 5.0, 0) == 5.0
    # None is blank, not #N/A. IFNA only substitutes NA.
    assert calc.ifna(lambda: None, 1) is None
    assert calc.ifna(lambda: 2.0, 1) == 2.0


def test_always_injected_calc_does_not_resolve_bare_x():
    """Auto-imported ``calc`` must not make undefined bare ``x`` silently succeed.

    The injected alias is ``calc``, not ``xl``, so bare ``x`` must not fuzzy-resolve from auto-imports.
    """
    from plugin.contrib.smolagents.local_python_executor import InterpreterError
    from plugin.scripting.venv.venv_sandbox import _new_executor, inject_auto_imports

    executor = _new_executor(build_sandbox_policy())
    inject_auto_imports(executor, "result = x")
    assert "calc" in executor.state
    assert "xl" not in executor.state
    try:
        executor("result = x")
    except InterpreterError:
        pass
    else:
        raise AssertionError("bare x must raise InterpreterError when undefined")


def test_auto_imports_inject_st_dt_plt_aliases():
    """Sandbox gets st/dt/plt aliases without explicit imports when packages exist."""
    from plugin.scripting.venv import optional_import as oi
    from plugin.scripting.venv.venv_sandbox import _new_executor, apply_auto_imports, inject_auto_imports

    code, _lines = apply_auto_imports("result = 1")
    assert "import datetime as dt" in code
    if oi.optional_module("scipy.stats") is not None:
        assert "import scipy.stats as st" in code
    if oi.optional_module("matplotlib.pyplot") is not None:
        assert "import matplotlib.pyplot as plt" in code

    executor = _new_executor(build_sandbox_policy())
    inject_auto_imports(executor, "result = 1")
    assert "dt" in executor.state
    assert "datetime" not in executor.state
    assert executor("result = dt.date(2020, 1, 1).isoformat()").output == "2020-01-01"
    if oi.optional_module("scipy.stats") is not None:
        assert "st" in executor.state
        assert executor("result = float(st.norm.cdf(0))").output == 0.5
    if oi.optional_module("matplotlib.pyplot") is not None:
        assert "plt" in executor.state
        assert callable(executor.state["plt"].plot)


def test_inject_auto_imports_skips_bound_names():
    from plugin.scripting.venv.venv_sandbox import _new_executor, inject_auto_imports

    executor = _new_executor(build_sandbox_policy())
    inject_auto_imports(executor, "dt = 123\nresult = dt")
    assert "dt" not in executor.state

    executor2 = _new_executor(build_sandbox_policy())
    inject_auto_imports(executor2, "def dt(): pass\nresult = 1")
    assert "dt" not in executor2.state

    executor3 = _new_executor(build_sandbox_policy())
    inject_auto_imports(executor3, "import datetime as dt\nresult = 1")
    assert "dt" not in executor3.state


def test_helper_names_complete():
    from plugin.scripting.venv.calc_functions import HELPER_NAMES

    exported = {name for name in dir(calc) if not name.startswith("_") and callable(getattr(calc, name))}
    assert "py_str" in HELPER_NAMES
    assert HELPER_NAMES == exported


def test_bucket_all_tuples_disjoint_and_match_helper_names():
    from plugin.scripting.venv import (
        calc_functions_a_c,
        calc_functions_d_h,
        calc_functions_i_m,
        calc_functions_n_s,
        calc_functions_t_z,
    )
    from plugin.scripting.venv.calc_functions import HELPER_NAMES

    buckets = [
        calc_functions_a_c.__all__,
        calc_functions_d_h.__all__,
        calc_functions_i_m.__all__,
        calc_functions_n_s.__all__,
        calc_functions_t_z.__all__,
    ]
    total_len = sum(len(b) for b in buckets)
    union = set().union(*buckets)
    assert len(union) == total_len
    assert union == HELPER_NAMES


def test_tier_d_helpers():
    # Financial
    # PMT(0.05/12, 60, 10000) approx -188.71
    assert abs(calc.pmt(0.05 / 12, 60, 10000) - (-188.712336)) < 1e-2
    # FV(0.05/12, 60, -200, -10000) approx 26434.80
    assert abs(calc.fv(0.05 / 12, 60, -200, -10000) - 26434.80) < 1.0
    # PV(0.05/12, 60, -200, 26434.80) should be approx -10000
    assert abs(calc.pv(0.05 / 12, 60, -200, 26434.80) - (-10000.0)) < 1.0

    # Math
    assert calc.mround(1.23, 0.5) == 1.0
    assert calc.sumsq([3.0, 4.0]) == 25.0

    # Information
    assert calc.iseven(4) is True
    assert calc.iseven(3) is False
    assert calc.isodd(3) is True
    assert calc.isodd(4) is False

    # Date/Time
    assert calc.days(46185, 46181) == 4.0
    assert calc.time(12, 0, 0) == 0.5
    assert calc.trimmean([1.0, 2.0, 3.0, 4.0, 5.0], 0.2) == 3.0
    assert calc.forecast(6, [1.0, 2.0, 3.0, 4.0, 5.0], [1.0, 2.0, 3.0, 4.0, 5.0]) == 6.0


def test_15_more_helpers():
    # Lookup
    assert calc.choose(2, "a", "b", "c") == "b"
    assert calc.areas("any") == 1.0

    # Date & Time
    assert abs(calc.yearfrac(44927, 45292, 1) - 1.0) < 0.1
    assert calc.days360(44927, 45292) == 360.0
    assert calc.networkdays_intl(46181, 46185, 1) == 5.0
    assert calc.workday_intl(46181, 4, 1) == 46185.0

    # Logical/Text
    assert calc.xor(True, False, True) is False
    assert calc.xor(True, False, False) is True
    assert calc.char(65) == "A"
    assert calc.code("A") == 65.0

    # Database
    db = [
        ["Tree", "Height", "Age", "Yield", "Profit"],
        ["Apple", 18.0, 20.0, 14.0, 105.0],
        ["Pear", 12.0, 12.0, 10.0, 96.0],
        ["Cherry", 13.0, 7.0, 8.0, 105.0],
        ["Apple", 14.0, 15.0, 10.0, 75.0],
        ["Pear", 9.0, 8.0, 8.0, 77.0],
        ["Apple", 8.0, 9.0, 6.0, 45.0],
    ]
    crit = [["Tree", "Height"], ["Apple", ">10"]]
    assert calc.dcount(db, "Yield", crit) == 2.0
    assert calc.dsum(db, "Profit", crit) == 180.0
    assert calc.daverage(db, "Yield", crit) == 12.0
    assert calc.dmax(db, "Height", crit) == 18.0
    assert calc.dmin(db, "Height", crit) == 14.0


def test_dsum_numeric_looking_header_is_a_name():
    """A header 2024 (Calc float) and field \"2024\" name the column.

    A numeric header must still match a string field name \"2024\"; DSUM must not
    treat the header as a zero-based column index or compare via \"2024.0\".
    """
    db = [[2024.0, "Name"], [5.0, "A"], [15.0, "B"]]
    crit = [["2024"], [">10"]]
    assert calc.dsum(db, "2024", crit) == 15.0
    assert calc.dsum(db, 1, crit) == 15.0
    named = [["2024", "Name"], [5.0, "A"], [15.0, "B"]]
    assert calc.dsum(named, "2024", crit) == 15.0

def test_financial_group_a():
    # Basic math validation - dates represented as strings/floats are accepted
    assert not math.isnan(calc.accrint(43831, 43862, 43891, 0.05, 1000, 2))
    assert not math.isnan(calc.accrintm(43831, 43891, 0.05, 1000))
    assert not math.isnan(calc.amordegrc(1000, 43831, 43983, 100, 1, 0.1))
    assert calc.amorlinc(1000, 43831, 43983, 100, 1, 0.1) == 100.0

    assert not math.isnan(calc.coupdaybs(43831, 43983, 2))
    assert not math.isnan(calc.coupdays(43831, 43983, 2))
    assert not math.isnan(calc.coupdaysnc(43831, 43983, 2))

    # coupncd returns a date ordinal
    assert calc.coupncd(43831, 43983, 2) == 43983.0
    assert not math.isnan(calc.coupnum(43831, 43983, 2))

    # couppcd returns previous coupon date (stepping back 6 months from 2020-06-01 is 2019-12-01 = 43800)
    assert calc.couppcd(43831, 43983, 2) == 43800.0

    assert abs(calc.cumipmt(0.09 / 12, 360, 125000, 1, 12, 0) - (-11215.34288)) < 1e-2
    assert abs(calc.cumprinc(0.09 / 12, 360, 125000, 1, 12, 0) - (-853.99637)) < 1e-2
    # ScCumIpmt/ScCumPrinc use nper unrounded and require type to be 0 or 1.
    assert math.isclose(calc.cumipmt(0.01, 12.2, 1000, 1, 12, 0), -67.12136844503922)
    assert math.isclose(calc.cumprinc(0.01, 12.2, 1000, 1, 12, 0), -982.6087080380048)
    bad_end = calc.cumipmt(0.09 / 12, 12.2, 125000, 1, 13, 0)
    assert math.isnan(bad_end) and nan_error_code(bad_end) == 502
    for bad_type in (0.5, 1.5):
        res_t = calc.cumipmt(0.09 / 12, 12, 125000, 1, 12, bad_type)
        assert math.isnan(res_t) and nan_error_code(res_t) == 502
    # XNPV: cash flows at dates
    assert abs(calc.xnpv(0.1, [-10000, 2750, 4250, 3250, 2750], [43831, 43900, 44000, 44100, 44200]) - 2294.3573) < 1e-2

    assert not math.isnan(calc.db(10000, 1000, 5, 1))
    assert not math.isnan(calc.ddb(10000, 1000, 5, 1))

    assert not math.isnan(calc.disc(43831, 43983, 95, 100))

def test_pearson():
    from plugin.scripting.calc_functions import pearson
    res = pearson([1, 2, 3], [1, 2, 3])
    assert math.isclose(res, 1.0, abs_tol=1e-5)
    assert math.isnan(pearson([1], [1]))

def test_percentrank():
    from plugin.scripting.calc_functions import percentrank
    res = percentrank([1, 2, 3, 4], 3)
    assert math.isclose(res, 0.666, abs_tol=1e-2)
    assert math.isnan(percentrank([1, 2, 3, 4], 5))

def test_permut():
    from plugin.scripting.calc_functions import permut
    res = permut(5, 2)
    assert res == 20.0
    assert math.isnan(permut(2, 5))
    # 170! fits in float64. 171! does not. 1e7! is the hang: without the
    # lgamma pre-check math.perm builds that integer and this exceeds the
    # pytest timeout. Same pattern as combin(1e9, 5e8).
    assert permut(170, 170) == float(math.perm(170, 170))
    assert math.isnan(permut(171, 171))
    assert math.isnan(permut(10**7, 10**7))
    assert permut(1000, 10) == float(math.perm(1000, 10))
    assert permut(10, 0) == 1.0

def test_poisson():
    from plugin.scripting.calc_functions import poisson
    res_pmf = poisson(2, 2, False)
    assert math.isclose(res_pmf, 0.27067, abs_tol=1e-4)
    res_cdf = poisson(2, 2, True)
    assert math.isclose(res_cdf, 0.67667, abs_tol=1e-4)

def test_prob():
    from plugin.scripting.calc_functions import prob
    res = prob([1, 2, 3], [0.2, 0.3, 0.5], 2)
    assert math.isclose(res, 0.3, abs_tol=1e-5)
    res2 = prob([1, 2, 3], [0.2, 0.3, 0.5], 1, 2)
    assert math.isclose(res2, 0.5, abs_tol=1e-5)

def test_standardize():
    from plugin.scripting.calc_functions import standardize
    res = standardize(42, 40, 1.5)
    assert math.isclose(res, 1.33333, abs_tol=1e-4)

def test_tdist():
    from plugin.scripting.calc_functions import tdist
    res = tdist(1.96, 60, 2)
    assert math.isclose(res, 0.0546, abs_tol=1e-4)

def test_tinv():
    from plugin.scripting.calc_functions import tinv
    res = tinv(0.0546, 60)
    assert math.isclose(res, 1.96, abs_tol=1e-2)

def test_ttest():
    from plugin.scripting.calc_functions import ttest
    res = ttest([1, 2, 3], [1.1, 2.1, 3.1], 2, 1)
    assert not math.isnan(res)

def test_weibull():
    from plugin.scripting.calc_functions import weibull
    res = weibull(105, 20, 100, True)
    assert math.isclose(res, 0.9295, abs_tol=1e-4)

def test_ztest():
    from plugin.scripting.calc_functions import ztest
    res = ztest([3, 6, 7, 8, 6, 5, 4, 2, 1, 9], 4)
    assert math.isclose(res, 0.0905, abs_tol=1e-4)

def test_asc():
    from plugin.scripting.calc_functions import asc
    res = asc("Ｅｘｃｅｌ　Ｐｙｔｈｏｎ")
    assert res == "Excel Python"


def test_clean():
    assert calc.clean("A" + chr(7) + "B" + chr(10)) == "AB"
    # DEL (U+007F) is a CLEAN character. Space (32) stays.
    assert calc.clean("A" + chr(127) + "B" + chr(31)) == "AB"
    assert calc.clean("A B") == "A B"
    assert isinstance(calc.clean(float("nan")), float) and math.isnan(calc.clean(float("nan")))

def test_dollar():
    assert calc.dollar(1234.567) == "$1,234.57"
    assert calc.dollar(1234.567, 1) == "$1,234.6"

def test_encodeurl():
    assert calc.encodeurl("http://example.com") == "http%3A%2F%2Fexample.com"

def test_fixed():
    assert calc.fixed(1234.567) == "1,234.57"
    assert calc.fixed(1234.567, 1, True) == "1234.6"

def test_jis():
    assert calc.jis("test") == "ｔｅｓｔ"

def test_numbervalue():
    assert calc.numbervalue("1,234.56") == 1234.56
    assert calc.numbervalue("1.234,56", ",", ".") == 1234.56
    assert calc.numbervalue("5%", ".", "%") == 5.0

def test_t():
    assert calc.t("test") == "test"
    assert calc.t(123) == ""

def test_textafter():
    assert calc.textafter("a-b-c", "-") == "b-c"
    assert calc.textafter("a-b-c", "-", 2) == "c"
    assert calc.textafter("a-b-c", "-", -1) == "c"
    assert calc.textafter("a-b-c", "-", -2) == "b-c"
    assert calc.textafter("Foo-Bar-Baz", "bar", 1, match_mode=1) == "-Baz"
    # match_end: a positive instance past the last delimiter is the end
    # (nothing after it). A negative instance is a virtual delimiter at
    # the start, so the text after that is the whole string.
    assert calc.textafter("a-b-c", "-", 3, match_end=1) == ""
    assert calc.textafter("a-b-c", "-", -3, match_end=1) == "a-b-c"
    # GetBool of "0" is false, so there is no virtual delimiter.
    assert math.isnan(calc.textafter("a-b-c", "-", -3, match_end="0"))
    assert math.isnan(calc.textafter("a-b-c", "-", -3, match_end="FALSE"))
    # Miss returns if_not_found
    assert calc.textafter("a-b-c", "-", 3, match_end=0, if_not_found="NF") == "NF"
    assert calc.textafter("a-b-c", "-", 4, match_end=1, if_not_found="NF") == "NF"
    # Instance 0 or invalid returns NaN
    assert math.isnan(calc.textafter("a-b-c", "-", 0))
    assert math.isnan(calc.textafter("a-b-c", "-", "invalid"))

def test_textbefore():
    assert calc.textbefore("a-b-c", "-") == "a"
    assert calc.textbefore("a-b-c", "-", 2) == "a-b"
    assert calc.textbefore("a-b-c", "-", -1) == "a-b"
    assert calc.textbefore("a-b-c", "-", -2) == "a"
    assert calc.textbefore("Foo-Bar-Baz", "bar", 1, match_mode=1) == "Foo-"
    # match_end: a positive instance past the last delimiter is the end,
    # so the text before it is the whole string. A negative instance is
    # a virtual delimiter at the start, so the text before that is empty.
    assert calc.textbefore("a-b-c", "-", 3, match_end=1) == "a-b-c"
    assert calc.textbefore("a-b-c", "-", -3, match_end=1) == ""
    # GetBool of "0" is false, so there is no virtual delimiter.
    assert math.isnan(calc.textbefore("a-b-c", "-", 3, match_end="0"))
    assert math.isnan(calc.textbefore("a-b-c", "-", 3, match_end="FALSE"))
    # Miss returns if_not_found
    assert calc.textbefore("a-b-c", "-", 3, match_end=0, if_not_found="NF") == "NF"
    assert calc.textbefore("a-b-c", "-", 4, match_end=1, if_not_found="NF") == "NF"
    # Instance 0 or invalid returns NaN
    assert math.isnan(calc.textbefore("a-b-c", "-", 0))
    assert math.isnan(calc.textbefore("a-b-c", "-", "invalid"))

def test_textsplit():
    assert calc.textsplit("a-b-c", "-") == [["a", "b", "c"]]
    assert calc.textsplit("a-b;c-d", "-", ";") == [["a", "b"], ["c", "d"]]

def test_unichar():
    assert calc.unichar(65) == "A"
    assert math.isnan(calc.unichar(-1))

def test_unicode():
    assert calc.unicode("A") == 65
    assert math.isnan(calc.unicode(""))

def test_besseli():
    import scipy.special
    assert math.isclose(calc.besseli(1.5, 1), scipy.special.iv(1, 1.5))
    assert math.isclose(calc.besseli(0.0, 1), scipy.special.iv(1, 0.0))
    assert math.isnan(calc.besseli(1.5, -1))
    with pytest.raises(ValueError):
        calc.besseli("invalid", 1)

def test_besselj():
    import scipy.special
    assert math.isclose(calc.besselj(1.5, 1), scipy.special.jv(1, 1.5))
    assert math.isclose(calc.besselj(0.0, 1), scipy.special.jv(1, 0.0))
    assert math.isnan(calc.besselj(1.5, -1))


def test_group_i_functions():
    # Bessel K and Y
    assert not math.isnan(calc.besselk(1.5, 1))
    assert not math.isnan(calc.bessely(1.5, 1))
    assert math.isnan(calc.besselk(-1.0, 1))
    assert math.isnan(calc.bessely(-1.0, 1))

    # Euroconvert
    assert calc.euroconvert(100.0, "ATS", "ATS") == 100.0
    assert calc.euroconvert(100.0, "ATS", "EUR") == 7.27
    assert calc.euroconvert(100.0, "EUR", "DEM") == 195.58
    assert calc.euroconvert(100.0, "DEM", "ATS") == 703.55
    assert calc.euroconvert(100.0, "DEM", "ATS", False, 3) == 703.15
    assert abs(calc.euroconvert(100.0, "DEM", "ATS", True) - 703.55296) < 1e-3
    assert math.isnan(calc.euroconvert(100.0, "INVALID", "ATS"))

    # Complex functions
    assert calc.imcosh("1+2i") != "#VALUE!"
    assert calc.imsinh("1+2i") != "#VALUE!"
    assert calc.imtanh("1+2i") != "#VALUE!"
    assert calc.imtan("1+2i") != "#VALUE!"
    assert calc.imcot("1+2i") != "#VALUE!"
    assert calc.imcsc("1+2i") != "#VALUE!"
    assert calc.imcsch("1+2i") != "#VALUE!"
    assert calc.imsec("1+2i") != "#VALUE!"
    assert calc.imsech("1+2i") != "#VALUE!"
    assert calc.imsqrt("1+2i") != "#VALUE!"
    assert calc.imsub("1+2i", "3+4i") == "-2-2i"
    assert calc.imsum("1+2i", "3+4i") == "4+6i"


def test_isblank_isna_ifna_are_not_the_same_check():
    assert calc.isblank(None) is True
    assert calc.isblank("") is True
    assert calc.isblank("  ") is True
    assert calc.isblank("#VALUE!") is False
    assert calc.isblank("#N/A") is False
    assert calc.isblank(float("nan")) is False
    assert calc.isna("#N/A") is True
    assert calc.isna("#N/A N/A") is True
    assert calc.isna("#n/a") is False
    assert calc.isna(float("nan")) is False
    assert calc.isna(calc.na()) is True
    assert calc.isna("") is False
    assert calc.isna(None) is False
    assert calc.isna("#VALUE!") is False
    assert calc.ifna(lambda: "#VALUE!", "alt") == "#VALUE!"
    assert calc.ifna(lambda: "", "alt") == ""
    assert calc.ifna(lambda: None, "alt") is None
    assert calc.ifna(lambda: "#N/A", "alt") == "alt"
    nan_res = calc.ifna(lambda: float("nan"), "alt")
    assert isinstance(nan_res, float) and math.isnan(nan_res)
    assert calc.ifna(lambda: calc.na(), "alt") == "alt"


def test_yearfrac_basis_matches_days360_and_swaps_dates():
    start, end = 44927, 45292
    assert calc.yearfrac(start, end, 0) == calc.days360(start, end, False) / 360.0
    assert calc.yearfrac(start, end, 4) == calc.days360(start, end, True) / 360.0
    sd = dt.date.fromordinal(int(start) + 693594)
    ed = dt.date.fromordinal(int(end) + 693594)
    actual = (ed - sd).days
    assert calc.yearfrac(start, end, 2) == actual / 360.0
    assert calc.yearfrac(start, end, 3) == actual / 365.0
    assert calc.yearfrac(end, start, 0) == calc.yearfrac(start, end, 0)


def test_avedev_ignores_text_and_logicals():
    # Mean of 1,2,3 is 2; mean absolute deviation is 2/3. Text and TRUE are ignored.
    assert calc.avedev([1.0, 2.0, 3.0]) == 2.0 / 3.0
    assert calc.avedev([1.0, "x", "", 2.0, True, 3.0]) == 2.0 / 3.0
    assert math.isnan(calc.avedev(["x", True, ""]))


def test_address_bad_input_returns_value_error():
    assert calc.address(1, 1) == "$A$1"
    assert calc.address("x", 1) == "#VALUE!"
    assert calc.address(1, float("inf")) == "#VALUE!"
    assert math.isnan(calc.address(float("nan"), 1))
    assert calc.address(1, 1, float("inf")) == "#VALUE!"
    # Row/col below 1 after int() truncation. 0.9 becomes 0.
    assert calc.address(0, 1) == "#VALUE!"
    assert calc.address(1, 0) == "#VALUE!"
    assert calc.address(-1, 1) == "#VALUE!"
    assert calc.address(1, -5) == "#VALUE!"
    assert calc.address(0.9, 1) == "#VALUE!"
    assert calc.address(1.9, 2.8) == "$B$1"


def test_averageifs_and_countifs_reject_odd_predicates():
    assert calc.averageifs([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == "#VALUE!"
    assert calc.countifs([1.0, 2.0], ">0", [1.0, 2.0]) == "#VALUE!"
    assert calc.countifs([1.0, 2.0, 3.0], ">1") == 2.0
    assert calc.averageifs([1.0, 2.0, 3.0], [1.0, 2.0, 3.0], ">1") == 2.5
    # No range/criterion pair is #VALUE!, not 0 and not the mean of the range.
    assert calc.countifs() == "#VALUE!"
    assert calc.averageifs([1.0, 2.0]) == "#VALUE!"


def test_bit_char_choose_combin_inf_does_not_raise():
    assert math.isnan(calc.bitand(float("inf"), 1))
    assert math.isnan(calc.bitlshift(1, float("inf")))
    assert calc.bitlshift(8, -1) == 4.0
    assert math.isnan(calc.bitor(1, float("inf")))
    assert math.isnan(calc.bitrshift(float("inf"), 1))
    assert calc.bitrshift(8, -1) == 16.0
    assert math.isnan(calc.bitxor(float("inf"), 1))
    assert calc.bitand(5, 3) == 1.0
    assert calc.bitand(2.9999999999999996, 3) == 3.0
    # Calc shifts the other way. BITLSHIFT(8, -1) is 4, BITRSHIFT(8, -1) is 16.
    assert calc.bitlshift(1, 2) == 4.0
    assert calc.bitlshift(1, 54) == 2.0**54
    assert math.isnan(calc.bitlshift(2, 1023))
    assert math.isnan(calc.bitlshift(0, 1024))
    assert math.isnan(calc.bitlshift(1, 1024))
    assert calc.bitlshift(8, -0.5) == 4.0
    assert calc.bitrshift(8, 1) == 4.0
    assert calc.bitrshift(8, 2000) == 0.0
    assert calc.char(float("inf")) == "#VALUE!"
    assert calc.char(256) == "#VALUE!"
    assert calc.char("nope") == "#VALUE!"
    with pytest.raises(OverflowError):
        calc.choose(float("inf"), "a", "b")
    assert calc.choose(2, "a", "b") == "b"
    with pytest.raises(OverflowError):
        calc.combin(float("inf"), 2)
    with pytest.raises(OverflowError):
        calc.combina(5, float("inf"))
    assert calc.combin(5, 2) == 10.0
    # math.comb(3, 5) is 0. ScCombin rejects k > n.
    assert math.isnan(calc.combin(3, 5))
    assert math.isnan(calc.combin(5, -1))
    # combina(-2, 6) is math.comb(3, 6) == 0. Negatives are Err:502.
    assert math.isnan(calc.combina(-2, 6))
    assert math.isnan(calc.combina(-1, 2))
    # ScCombinA rejects k > n (Err:502); COMBINA(0, 0) is 0 in Calc.
    c_oor = calc.combina(3, 5)
    assert math.isnan(c_oor) and nan_error_code(c_oor) == 502
    assert calc.combina(0, 0) == 0.0
    c_zero_one = calc.combina(0, 1)
    assert math.isnan(c_zero_one) and nan_error_code(c_zero_one) == 502
    # Reduced k ~ 5e8 does not fit in float64. Without the lgamma guard
    # math.comb builds that integer and this hits the 60s pytest timeout.
    assert math.isnan(calc.combin(10**9, 5 * 10**8))


@pytest.mark.parametrize(
    ("fn", "args"),
    [
        (calc.bitand, (-1, 1)),
        (calc.bitlshift, (-1, 1)),
        (calc.tdist, (1, 10, 3)),
        (calc.tinv, (1.5, 10)),
        (calc.tinv, (0.05, 0.5)),
        (calc.trimmean, ([1, 2, 3, 4], 1)),
        (calc.trimmean, ([1, 2, 3, 4], -0.1)),
        (calc.ttest, ([1, 2, 3], [2, 3, 4], 3, 1)),
        (calc.ttest, ([1, 2, 3], [2, 3, 4], 2, 4)),
        (calc.hypgeomdist, (1, 2, 11, 10)),
        (calc.combina, (-1, 2)),
    ],
)
def test_domain_errors_return_illegal_argument_502(fn, args):
    res = fn(*args)
    assert math.isnan(res) and nan_error_code(res) == 502


def test_chidist_chiinv_and_critbinom_reject_bad_arguments():
    # scipy chi2.sf(-1, 5) is 1. ScChiDist's Excel path is #NUM!. x == 0 stays 1.
    assert math.isnan(calc.chidist(-1, 5))
    assert calc.chidist(0, 5) == 1.0
    assert math.isnan(calc.chidist(1, 0.5))
    assert calc.chidist(1, "3.5") == calc.chidist(1, 3)
    assert math.isnan(calc.chidist(1, 10**10 + 1))
    # scipy chi2.isf(0, df) is inf. ScChiInv rejects p <= 0.
    assert math.isnan(calc.chiinv(0, 5))
    assert math.isnan(calc.chiinv(-0.1, 5))
    assert math.isnan(calc.chiinv(1.1, 5))
    assert math.isfinite(calc.chiinv("0.5", "3.5"))
    assert calc.chiinv(1, 5) == 0.0
    # scipy binom.ppf(0, n, p) is -1. ScCritBinom returns 0.
    assert calc.critbinom(10, 0.5, 0) == 0.0
    assert calc.critbinom(10, 0.5, 1) == 10.0
    assert calc.critbinom(10, 0, 1) == 0.0
    assert math.isnan(calc.critbinom(-1, 0.5, 0.5))
    assert math.isnan(calc.critbinom(10, 2, 0.5))
    assert math.isnan(calc.critbinom(10, 0.5, -0.1))
    assert math.isnan(calc.critbinom(10, 0.5, 1.1))
    assert calc.critbinom(8, 0.6, 0.9) == 7.0


def test_aggregate_error_options_and_text():
    data = [1.0, 2.0, float("nan"), 3.0]
    # Ignore-error options are 2, 3, 6, 7 (Microsoft AGGREGATE). Sum is 6.
    for opt in (2, 3, 6, 7):
        assert calc.aggregate(9, opt, data) == 6.0
    # Hidden-row-only options 1 and 5 do not ignore errors.
    for opt in (1, 4, 5):
        assert math.isnan(calc.aggregate(9, opt, data))
    # Text must not fail the whole call. SUM ignores it; COUNTA counts it.
    assert calc.aggregate(9, 4, [1.0, "x", "", 3.0]) == 4.0
    assert calc.aggregate(3, 4, [1.0, "x", "", 3.0]) == 3.0
    assert calc.aggregate(3, 6, [1.0, "x", float("nan")]) == 2.0
    # Option 4 does not ignore errors; COUNTA still counts errors as non-blank cells.
    assert calc.aggregate(3, 4, [1.0, "x", float("nan")]) == 3.0
    erred = [1.0, float("nan"), 3.0]
    assert calc.aggregate(2, 4, erred) == 2.0
    for fn in (4, 5):
        assert math.isnan(calc.aggregate(fn, 4, erred))
    assert calc.aggregate(4, 6, erred) == 3.0
    assert calc.aggregate(2, 6, erred) == 2.0
    assert calc.aggregate(9, 4, [1.0, 2.0, 3.0]) == 6.0
    # Ignore-errors that strips every value. Calc PRODUCT and SUM are 0.
    # np.prod([]) is 1, so the empty product has to be replaced.
    assert calc.aggregate(6, 6, [float("nan"), float("nan")]) == 0.0
    assert calc.aggregate(9, 2, [float("nan")]) == 0.0
    assert calc.aggregate(6, 6, [2.0, float("nan"), 3.0]) == 6.0
    assert calc.aggregate(9, 2, [1.0, float("nan")]) == 1.0
    # Sample stdev/var of one value is #DIV/0!, and must not warn.
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert math.isnan(calc.aggregate(7, 6, [1.0]))
        assert math.isnan(calc.aggregate(10, 6, [1.0]))
    assert not any(issubclass(item.category, RuntimeWarning) for item in caught)


def test_base_returns_num_error_token():
    assert calc.base(255, 16) == "FF"
    assert calc.base(-1, 10) == "Err:502"
    assert calc.base(10, 1) == "Err:502"
    assert calc.base("x", 10) == "#VALUE!"
    assert calc.base(float("inf"), 10) == "#NUM!"
    assert calc.base(15, 16, 4) == "000F"
    assert calc.base(0.29 * 100, 10) == "29"
    assert calc.base(10, 1.9999999999999998) == "1010"
    assert len(calc.base(5, 2, 65534)) == 65534
    # zfill(1e9) would allocate a gigabyte string.
    assert calc.base(1, 2, 10**9) == "Err:502"


def _excel_serial(year: int, month: int, day: int) -> float:
    return float(dt.date(year, month, day).toordinal() - 693594)


def test_datedif_units_match_libreoffice_and_do_not_raise():
    # YD must handle Feb 29 into a non-leap end year without raising; invalid anniversary dates stay in range.
    start = _excel_serial(2020, 2, 29)
    end = _excel_serial(2021, 3, 1)
    assert calc.datedif(start, end, "YD") == 0.0
    # Anniversary after the end date in that year counts across the boundary.
    assert calc.datedif(_excel_serial(2020, 12, 31), _excel_serial(2021, 1, 15), "YD") == 15.0

    # M drops the incomplete month (day-of-month not yet reached).
    assert calc.datedif(_excel_serial(2020, 1, 31), _excel_serial(2020, 2, 28), "M") == 0.0
    assert calc.datedif(_excel_serial(2020, 1, 15), _excel_serial(2020, 2, 15), "M") == 1.0

    # YM wraps across the year instead of going negative.
    assert calc.datedif(_excel_serial(2020, 3, 15), _excel_serial(2021, 2, 10), "YM") == 10.0
    assert calc.datedif(_excel_serial(2020, 12, 31), _excel_serial(2021, 1, 15), "YM") == 0.0

    # MD borrows the previous month per ScGetDateDif; naive day subtraction must not go negative when end day < start day.
    assert calc.datedif(_excel_serial(2012, 1, 28), _excel_serial(2012, 3, 1), "MD") == 2.0
    assert calc.datedif(_excel_serial(2011, 1, 29), _excel_serial(2011, 3, 1), "MD") == 0.0
    assert calc.datedif(_excel_serial(2023, 1, 15), _excel_serial(2023, 3, 10), "MD") == 23.0
    assert calc.datedif(_excel_serial(2021, 1, 31), _excel_serial(2021, 2, 28), "MD") == 28.0
    # Day 31 rolled through a short February still matches LO (can be negative).
    assert calc.datedif(_excel_serial(2021, 1, 31), _excel_serial(2021, 3, 1), "MD") == -2.0

    assert calc.datedif(start, end, "D") == _excel_serial(2021, 3, 1) - start
    assert math.isnan(calc.datedif("bad", end, "D"))
    assert math.isnan(calc.datedif(end, start, "D"))


def test_even_rounds_away_from_zero_and_rejects_text():
    assert calc.even(2.5) == 4.0
    assert calc.even(-2.5) == -4.0
    assert calc.even(2) == 2.0
    assert calc.even(-2) == -2.0
    assert calc.even(3.0) == 4.0
    assert calc.even(-3) == -4.0
    assert calc.even(0.1) == 2.0
    assert calc.even(-0.1) == -2.0
    with pytest.raises(ValueError):
        calc.even("x")
    assert math.isnan(calc.even(float("nan")))


def test_filter_shape_mismatch_is_err_504():
    assert calc.filter([1.0, 2.0, 3.0, 4.0, 5.0], [True, False, True, False, True]) == [1.0, 3.0, 5.0]
    # FILTER returns Err:504 when include length mismatches, not raise IndexError.
    assert calc.filter([1.0, 2.0, 3.0], [True, False]) == "Err:504"
    # Column vector include filters rows.
    assert calc.filter([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]], [[True], [False], [True]]) == [[1.0, 2.0], [5.0, 6.0]]
    # Mismatched column vector length returns Err:504.
    assert calc.filter([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]], [[True], [False]]) == "Err:504"


def test_numeric_coercions_return_nan_not_raise():
    with pytest.raises(ValueError):
        calc.forecast("x", [1.0, 2.0], [1.0, 2.0])
    with pytest.raises(ValueError):
        calc.forecast(6, ["a", "b"], [1.0, 2.0])
    assert calc.forecast(6, [1.0, 2.0, 3.0, 4.0, 5.0], [1.0, 2.0, 3.0, 4.0, 5.0]) == 6.0

    with pytest.raises(ValueError):
        calc.fv("bad", 12, -100)
    assert abs(calc.fv(0.05 / 12, 60, -200, -10000) - 26434.80) < 1.0

    assert math.isnan(calc.geomean(["a", "b"]))
    assert abs(calc.geomean([4.0, 9.0]) - 6.0) < 1e-9
    assert math.isnan(calc.harmean(["a", "b"]))
    assert abs(calc.harmean([1.0, 4.0]) - 1.6) < 1e-9


def test_large_text_cells_and_bad_k_return_nan():
    # LARGE must return NaN for non-numeric cells, not raise ValueError from float().
    assert math.isnan(calc.large(["a", "b"], 1))
    assert calc.large(["a", 5.0, "b", 1.0], 1) == 5.0
    assert calc.large([1.0, 5.0, 3.0, 4.0, 2.0], 2) == 4.0
    with pytest.raises(ValueError):
        calc.large([1.0, 2.0], "k")


def test_complex_overflow_returns_value_error():
    # cmath / complex ** raise OverflowError, which the helpers did not catch.
    assert calc.imexp("1000") == "#VALUE!"
    assert calc.imsinh("1000") == "#VALUE!"
    assert calc.imcosh("1000") == "#VALUE!"
    assert calc.imsin("1000i") == "#VALUE!"
    assert calc.imcos("1000i") == "#VALUE!"
    # Secant/cosecant call the same cmath functions, then take a reciprocal.
    # Secant/cosecant helpers must map OverflowError to #VALUE! before taking reciprocals.
    assert calc.imcsc("1000i") == "#VALUE!"
    assert calc.imcsch("1000") == "#VALUE!"
    assert calc.imsec("1000i") == "#VALUE!"
    assert calc.imsech("1000") == "#VALUE!"
    assert calc.impower("2", 10000) == "#VALUE!"
    assert calc.imexp("0") == "1"
    assert calc.imsin("0") == "0"
    assert calc.imcsc("1") != "#VALUE!"
    assert calc.imsec("1") != "#VALUE!"


def test_lookup_short_result_vector_is_na():
    # LOOKUP must return #N/A when the result vector is shorter than the lookup range.
    assert calc.lookup(3, [1, 2, 3], [10, 20]) == "#N/A"
    assert calc.lookup(2, [1, 2, 3], [10, 20]) == 20
    assert calc.lookup(0, [1, 2, 3], [10, 20]) == "#N/A"


def test_ipmt_beginning_of_period_matches_calc():
    # IPMT pay-in-advance: period 1 is 0; later periods use FV(per-2, advance) through all periods.
    assert calc.ipmt(0.1, 1, 3, 8000, 0, 1) == 0.0
    assert math.isclose(calc.ipmt(0.1, 2, 3, 8000, 0, 1), -507.5528700906347)
    assert math.isclose(calc.ipmt(0.1, 3, 3, 8000, 0, 1), -265.86102719033266)
    # End-of-period first interest is still -pv*rate.
    assert math.isclose(calc.ipmt(0.1, 1, 3, 8000, 0, 0), -800.0)


def test_numpy_financial_annuity_keeps_excel_errors():
    # numpy-financial ipmt returns 0 when per > nper; Calc and this helper are Err:502.
    assert nan_error_code(calc.ipmt(0.1, 4, 3, 8000)) == 502
    # Fractional per is truncated, not interpolated.
    assert math.isclose(calc.ipmt(0.1, 1.9, 3, 8000), calc.ipmt(0.1, 1, 3, 8000))
    # No payment, or a payment that never amortizes, is #NUM! rather than ±inf.
    assert math.isnan(calc.nper(0, 0, 1000))
    assert math.isnan(calc.nper(0.01, 0, 1000))
    # pmt with nper == 0 must return #NUM!, not ZeroDivisionError or ±inf from numpy-financial.
    assert math.isnan(calc.pmt(0.1, 0, 1000))
    with pytest.raises(ValueError):
        calc.pmt("x", 12, 1000)


def test_irr_honors_guess_when_two_real_roots():
    # numpy-financial 1.1 ignores guess and returns ~0.089 for both starts.
    values = [-5, 10.5, 1, -8, 1]
    low = calc.irr(values, 0.1)
    high = calc.irr(values, 0.5)
    assert math.isclose(low, 0.08859833852, rel_tol=1e-6)
    assert math.isclose(high, 0.70955952768, rel_tol=1e-6)


def test_countif_numeric_operator_does_not_count_text():
    # "abc" > "5" is lexicographic True; numeric ">" must not count text.
    assert calc.countif(["abc"], ">5") == 0.0
    assert calc.countif(["abc", 6, 4], ">5") == 1.0
    assert calc.countif(["abc"], "<>5") == 1.0
    assert calc.countif(["zzz"], ">aaa") == 1.0


def test_mround_halves_away_from_zero():
    assert calc.mround(2.5, 1) == 3.0
    assert calc.mround(-2.5, -1) == -3.0
    assert calc.mround(1.5, 1) == 2.0
    assert calc.mround(1.23, 0.5) == 1.0


def test_mround_zero_multiple_returns_zero():
    # LO ScInterpreter::ScMRound (analysis.cxx) returns 0.0 when multiple is 0.
    assert calc.mround(10, 0) == 0.0
    assert calc.mround(0, 0) == 0.0
    assert calc.mround(-4, 0.0) == 0.0
    assert calc.mround(10, 2) == 10.0


def test_logest_nonpositive_y_is_illegal_argument():
    # LOGEST returns Err:502 when any y <= 0 (CheckMatrix, interpr5.cxx).
    assert calc.logest([1, 0, 4]) == "Err:502"
    assert calc.logest([1, -2, 4]) == "Err:502"
    assert calc.logest([0]) == "Err:502"
    assert calc.logest([[1.0], [0.0], [4.0]]) == "Err:502"
    assert calc.logest([0, 2, 3], [1, 2]) == "Err:502"
    assert calc.logest(["1", "2", "4"]) == "Err:502"
    coeffs = calc.logest([1, 2, 4, 8, 16])
    assert math.isclose(coeffs[0], 2.0)
    assert math.isclose(coeffs[1], 0.5)


def test_mode_error_without_duplicates_and_lowest_tie():
    assert calc.mode([1, 2, 3]) == "#VALUE!"
    assert calc.isna(calc.mode([1, 2, 3])) is False
    assert calc.mode([2.0, 2.0, 1.0, 1.0]) == 1.0
    assert calc.mode_sngl([2.0, 2.0, 1.0, 1.0]) == 2.0
    assert calc.mode([1, 1, 2]) == 1


def test_imlog2_zero_is_value_error():
    # IMLOG2/IMLN/IMLOG10 of zero must be #VALUE!, not a mangled cmath '-infnani' string.
    assert calc.imlog2("0") == "#VALUE!"
    assert calc.imln("0") == "#VALUE!"
    assert calc.imlog10("0") == "#VALUE!"
    assert calc.imlog2("8") == "3"


def _calc_serial(year: int, month: int, day: int) -> int:
    return dt.date(year, month, day).toordinal() - 693594


def test_text_numeric_formats_round_half_away_and_keep_separators():
    assert calc.text(1234.5, "0.00") == "1234.50"
    assert calc.text(1234.5, "0") == "1235"
    assert calc.text(1234.5, "#,##0") == "1,235"
    from plugin.scripting.venv.calc_functions_t_z import fmt

    assert fmt(1234.5, "0.00") == "1234.50"
    assert calc.text(1.5, "0") == "2"
    assert calc.text(2.5, "0") == "3"
    assert calc.text(-1.5, "0") == "-2"
    assert calc.text(-1234.5, "0.00") == "-1234.50"
    assert calc.text(-1234.5, "#,##0") == "-1,235"
    assert calc.text(0.4, "0") == "0"
    assert calc.text(-0.4, "0") == "0"
    assert calc.text(1234.567, "0.00") == "1234.57"
    assert calc.text(999.5, "#,##0") == "1,000"
    assert calc.text("abc", "0") == "abc"
    # Non-numeric specs are unchanged. 45292 is 2024-01-01 on the Calc epoch.
    assert calc.text(45292, "MMMM") == "January"


def test_type_errors_are_16_and_hash_text_is_text():
    assert calc.type(1) == 1.0
    assert calc.type(True) == 4.0
    assert calc.type("hello") == 2.0
    assert calc.type("") == 2.0
    assert calc.type("#hashtag") == 2.0
    assert calc.type(None) == 1.0
    for token in ("#N/A", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#NULL!"):
        assert calc.type(token) == 16.0
    assert calc.type(float("nan")) == 16.0
    assert calc.type([1.0, 2.0]) == 64.0


def test_time_wraps_modulo_one_day_and_rejects_negative_remainder():
    assert calc.time(24, 0, 0) == 0.0
    assert calc.time(48, 0, 0) == 0.0
    assert calc.time(0, 0, 0) == 0.0
    assert math.isclose(calc.time(25, 0, 0), 1.0 / 24.0)
    assert math.isclose(calc.time(12, 0, 0), 0.5)
    assert math.isclose(calc.time(1, -30, 0), 0.5 / 24.0)
    assert math.isclose(calc.time(0, 90, 0), 1.5 / 24.0)
    assert calc.time(23, 59, 60) == 0.0
    assert math.isclose(calc.time(-1, 120, 0), 1.0 / 24.0)
    assert calc.time(-0.5, 30, 0) == 0.0
    assert math.isclose(calc.time(1.9, 0, 0), 1.9 / 24.0)
    assert math.isnan(calc.time(-1, 0, 0))
    assert math.isnan(calc.time(0, -1, 0))
    assert math.isnan(calc.time(0, 0, -0.5))
    with pytest.raises(ValueError):
        calc.time("x", 0, 0)


def test_trimmean_skips_blanks_and_text():
    # Excel/Calc TRIMMEAN skips blanks, text, and booleans in ranges; propagates errors and checks percent.
    assert calc.trimmean(["a", 1.0, 2.0], 0.2) == 1.5
    assert calc.trimmean([1.0, "#VALUE!", 3.0], 0.2) == "#VALUE!"
    with pytest.raises(ValueError):
        calc.trimmean([1.0, 2.0, 3.0], "bad")
    assert calc.trimmean([1.0, 2.0, 3.0, 4.0, 5.0], 0.4) == 3.0
    assert calc.trimmean([1.0, "2", 3.0, 4.0, 5.0], 0.2) == 3.25
    assert calc.trimmean([1.0, True, 3.0, 4.0, 5.0], 0.2) == 3.25
    assert calc.trimmean([1.0, None, 3.0, 4.0, 5.0], 0.2) == 3.25
    assert math.isnan(calc.trimmean([1.0, float("nan"), 3.0, 4.0, 5.0], 0.2))
    assert calc.trimmean([1.0, 2.0, 3.0, 4.0, 5.0], 0.2) == 3.0


def test_weekday_return_types_and_weeknum_modes():
    sunday = _calc_serial(2023, 1, 1)
    monday = _calc_serial(2023, 1, 2)
    assert calc.weekday(sunday, 1) == 1.0
    assert calc.weekday(sunday, 2) == 7.0
    assert calc.weekday(sunday, 3) == 6.0
    assert calc.weekday(monday, 3) == 0.0
    assert calc.weekday(sunday, 11) == 7.0
    assert calc.weekday(sunday, 12) == 6.0
    assert calc.weekday(sunday, 13) == 5.0
    assert calc.weekday(sunday, 17) == 1.0
    assert calc.weekday(_calc_serial(2023, 1, 7), 16) == 1.0
    assert math.isnan(calc.weekday(sunday, 4))

    jan1_1995 = _calc_serial(1995, 1, 1)
    assert calc.weeknum(jan1_1995, 1) == 1.0
    assert calc.weeknum(jan1_1995, 2) == 1.0
    assert calc.weeknum(jan1_1995, 21) == 52.0
    assert calc.weeknum(jan1_1995, 150) == calc.isoweeknum(jan1_1995)
    assert calc.weeknum(_calc_serial(1999, 1, 1), 21) == 53.0
    dec_2023 = _calc_serial(2023, 12, 31)
    assert calc.weeknum(dec_2023, 1) == 1.0
    assert calc.weeknum(dec_2023, 2) == 53.0
    assert calc.weeknum(dec_2023, 21) == 52.0
    dec_2016 = _calc_serial(2016, 12, 31)
    assert calc.weeknum(dec_2016, 1) == 53.0
    assert calc.weeknum(dec_2016, 2) == 1.0
    # 2024-01-07 is a Sunday. Sunday-start (1) is week 2; Monday-start (2) is week 1.
    # Tuesday-start (12) is also week 2: Jan 1 (Monday) still falls in that week.
    jan7_2024 = _calc_serial(2024, 1, 7)
    assert calc.weeknum(jan7_2024, 1) == 2.0
    assert calc.weeknum(jan7_2024, 2) == 1.0
    assert calc.weeknum(jan7_2024, 12) == 2.0
    assert math.isnan(calc.weeknum(jan1_1995, 3))


def test_unique_by_col_and_exactly_once():
    assert calc.unique([1.0, 2.0, 1.0, 3.0, 2.0]) == [1.0, 2.0, 3.0]
    assert calc.unique([1.0, 2.0, 1.0, 3.0, 2.0], unique_only=True) == [3.0]
    # by_col=False must treat a single row as one row, not flatten its cells.
    assert calc.unique([[1, 2, 1, 3]], by_col=False) == [[1, 2, 1, 3]]
    assert calc.unique([[1, 2], [3, 4], [1, 2], [5, 6]]) == [[1, 2], [3, 4], [5, 6]]
    assert calc.unique([[1, 2], [3, 4], [1, 2], [5, 6]], unique_only=True) == [[3, 4], [5, 6]]
    assert calc.unique([[1], [1], [2]]) == [[1], [2]]
    columns = [[1, 3, 1, 5], [2, 4, 2, 6]]
    assert calc.unique(columns, by_col=True) == [[1, 3, 5], [2, 4, 6]]
    assert calc.unique(columns, by_col=True, unique_only=True) == [[3, 5], [4, 6]]
    assert calc.unique(columns, 1, 1) == [[3, 5], [4, 6]]


def test_xmatch_wildcards_and_xlookup_horizontal_scalar():
    names = ["apple", "pear", "apricot", "banana"]
    assert calc.xmatch("ap*", names, 2) == 1.0
    assert calc.xmatch("a?ple", names, 2) == 1.0
    assert calc.xmatch("a*", names, 2, -1) == 3.0
    assert math.isnan(calc.xmatch("z*", names, 2))
    # Same wildcard helper as xlookup (wildcard matching is case-insensitive in Excel/Calc).
    assert calc.xlookup("ap*", names, [10, 20, 30, 40], "missing", 2) == 10
    assert calc.xmatch("Ap*", names, 2) == 1.0
    assert calc.xlookup("Ap*", names, [10, 20, 30, 40], "missing", 2) == 10
    assert calc.xlookup("b", [["a", "b", "c"]], [[10, 20, 30]]) == 20
    assert calc.xlookup("b", [["a", "b", "c"]], [[10, 20, 30], [40, 50, 60]]) == [20, 50]
    assert calc.xlookup("b", [["a"], ["b"], ["c"]], [[10], [20], [30]]) == 20
    assert calc.xmatch("b", ["a", "b", "c"]) == 2.0


def test_xlookup_flat_lookup_returns_matching_row():
    # (N,) into (N, M) used r_flat[:, best_idx], so "b" returned column 1.
    assert calc.xlookup("b", ["a", "b", "c"], [["x", "y"], ["z", "w"], ["p", "q"]]) == ["z", "w"]
    import numpy as np

    got = calc.xlookup("b", np.array(["a", "b", "c"]), np.array([["x", "y"], ["z", "w"], ["p", "q"]]))
    assert list(got) == ["z", "w"]
    # Columns match the lookup length: still the column, not row 1.
    assert calc.xlookup("b", ["a", "b", "c"], [[10, 20, 30], [40, 50, 60]]) == [20, 50]
    # (N, 1) column vector and (1, N) horizontal lookup keep their axes.
    assert calc.xlookup("b", [["a"], ["b"], ["c"]], [["x", "y"], ["z", "w"], ["p", "q"]]) == ["z", "w"]
    assert calc.xlookup("b", [["a", "b", "c"]], [[10, 20, 30], [40, 50, 60]]) == [20, 50]


def test_xnpv_rate_at_or_below_minus_one_is_nan():
    # XNPV at rate <= -1 must be #NUM!, including equal dates (0**0) and rates below -1 that yield complexes.
    assert math.isnan(calc.xnpv(-1, [100, 200], [0, 0]))
    assert math.isnan(calc.xnpv(-1, [-100], [44927]))
    assert math.isnan(calc.xnpv(-1, [100, 200], [0, 365]))
    result = calc.xnpv(-1.5, [-100, 200, 300], [44927, 45000, 45292])
    assert isinstance(result, float)
    assert math.isnan(result)
    result = calc.xnpv(-2, [-100, 200], [0, 100])
    assert isinstance(result, float)
    assert math.isnan(result)
    assert math.isclose(calc.xnpv(0.1, [-100, 110], [0, 365]), 0.0, abs_tol=1e-9)
    assert math.isclose(calc.xnpv(-0.5, [-100, 60], [44927, 45292]), 20.0)


def test_trend_empty_known_y_is_illegal_parameter():
    assert calc.trend([]) == "Err:504"
    assert calc.trend([[]]) == "Err:504"
    fitted = calc.trend([1.0, 2.0, 3.0])
    assert [round(v, 6) for v in fitted] == [1.0, 2.0, 3.0]


def test_xirr_tiny_derivative_is_nan_and_classic_root_holds():
    rate = calc.xirr([-10000, 2750, 4250, 3250, 2750], [44197, 44562, 44927, 45292, 45658])
    assert math.isclose(rate, 0.1153874812592906, rel_tol=1e-6)
    # XIRR must return NaN when |df| is tiny but non-zero, not chase a bogus root via df == 0.
    assert math.isnan(calc.xirr([-1, 1e-20], [0, 365], 0.1))


def test_xmatch_and_xlookup_approximate_modes():
    nums = [10, 20, 30, 40]
    vals = [100, 200, 300, 400]
    # Exact match
    assert calc.xmatch(20, nums) == 2.0
    assert calc.xlookup(20, nums, vals) == 200

    # match_mode -1: exact or next smaller
    assert calc.xmatch(25, nums, -1) == 2.0
    assert calc.xlookup(25, nums, vals, match_mode=-1) == 200
    assert math.isnan(calc.xmatch(5, nums, -1))
    assert calc.xlookup(5, nums, vals, if_not_found="none", match_mode=-1) == "none"

    # match_mode 1: exact or next larger
    assert calc.xmatch(25, nums, 1) == 3.0
    assert calc.xlookup(25, nums, vals, match_mode=1) == 300
    assert math.isnan(calc.xmatch(45, nums, 1))
    assert calc.xlookup(45, nums, vals, if_not_found="none", match_mode=1) == "none"

    # search_mode -1 (reverse search)
    dup_nums = [10, 20, 20, 30]
    dup_vals = [1, 2, 3, 4]
    assert calc.xmatch(20, dup_nums, 0, 1) == 2.0
    assert calc.xmatch(20, dup_nums, 0, -1) == 3.0
    assert calc.xlookup(20, dup_nums, dup_vals, search_mode=1) == 2
    assert calc.xlookup(20, dup_nums, dup_vals, search_mode=-1) == 3

def test_xor_flattens_ranges_and_does_not_crash_on_arrays():
    import numpy as np

    assert calc.xor(True, False) is True
    assert calc.xor(True, True) is False
    assert calc.xor(1, 0, 1) is False
    assert calc.xor(-1, 0) is True
    assert calc.xor([True, False, True]) is False
    assert calc.xor([1, "x", 0]) is True
    assert calc.xor([1, "", 0]) is True
    assert calc.xor(1, "a", 0) == "#VALUE!"
    assert calc.xor("") == "#VALUE!"
    assert calc.xor([1, "#DIV/0!", 0]) == "#DIV/0!"
    assert math.isnan(calc.xor([1, float("nan"), 0]))
    assert calc.xor(np.array([1, 0, 1])) is False
    assert calc.xor(np.array([[True, False], [True, False]])) is False
    assert calc.xor(np.int64(1), np.int64(0)) is True
    assert calc.xor([np.float64(1.5), np.float64(0.0)]) is True
    assert calc.xor(np.bool_(True), np.bool_(True)) is False
    assert calc.xor(np.longdouble(1.0), np.longdouble(0.0)) is True
    assert calc.xor(np.array(1.0)) == "#VALUE!"
    assert calc.xor() == "#VALUE!"


def test_sort_by_col_uses_row_key_and_keeps_shape():
    data = [[3, 1, 2], [6, 5, 4]]
    # sort_index 1 is the first row [3, 1, 2]: columns reorder to 1, 2, 0.
    assert calc.sort(data, 1, 1, True) == [[1, 2, 3], [5, 4, 6]]
    # sort_index 2 is the second row [6, 5, 4].
    assert calc.sort(data, 2, 1, True) == [[2, 1, 3], [4, 5, 6]]
    assert calc.sort(data, 1, -1, True) == [[3, 2, 1], [6, 4, 5]]
    # Row sort (by_col false) still reorders rows and keeps the 2-d shape.
    rows = [[3, 9], [1, 8], [2, 7]]
    assert calc.sort(rows, 1, 1, False) == [[1, 8], [2, 7], [3, 9]]


def test_sumproduct_unequal_shape_is_nan():
    assert math.isnan(calc.sumproduct([1.0, 2.0], [3.0, 4.0, 5.0]))
    assert math.isnan(calc.sumproduct([[1.0, 2.0, 3.0]], [[1.0], [2.0], [3.0]]))
    assert calc.sumproduct([[1.0, 2.0], [3.0, 4.0]], [[1.0, 1.0], [1.0, 1.0]]) == 10.0


def test_sortby_secondary_keys_and_short_key():
    rows = [[1], [2], [3], [4]]
    by1 = [2, 1, 2, 1]
    by2 = [20, 20, 10, 10]
    # Ascending by1, then by2 breaks the ties the other way from a single-key sort.
    assert calc.sortby(rows, by1, 1, by2, 1) == [[4], [2], [3], [1]]
    # Omitted sort_order: the next array is by_array2, not a direction.
    assert calc.sortby(rows, by1, by2) == [[4], [2], [3], [1]]
    assert calc.sortby([3, 1, 2], [2, 1, 3]) == [1, 3, 2]
    assert calc.sortby([1, 2, 3], [1, 2, 3], -1) == [3, 2, 1]
    assert math.isnan(calc.sortby([[1], [2], [3]], [10, 20]))
    assert math.isnan(calc.sortby([3, 1, 2], [2, 1]))
    assert math.isnan(calc.sortby([3, 1], [1, 2, 3]))
    assert math.isnan(calc.sortby([[1], [2], [3]], [3, 1, 2], 1, [1, 0]))


def test_quartile_rejects_bad_quart():
    data = [1.0, 2.0, 3.0, 4.0]
    assert math.isnan(calc.quartile(data, 5))
    assert math.isnan(calc.quartile(data, -1))
    assert math.isnan(calc.quartile(data, "x"))
    assert calc.quartile(data, 0) == 1.0
    assert calc.quartile(data, 4) == 4.0
    assert calc.quartile(data, 2) == 2.5
    # Excel truncates a non-integer quart before the 0..4 check.
    assert calc.quartile(data, 1.9) == calc.quartile(data, 1)


def test_regex_invalid_pattern_is_nan():
    assert math.isnan(calc.regex("abc", "["))
    assert math.isnan(calc.regex("ab", "(a)", r"\2"))
    assert calc.regex("abc", "b") == "b"


def test_n_s_text_cells_return_nan():
    with pytest.raises(ValueError):
        calc.npv("bad", [100.0, 200.0])
    assert math.isnan(calc.npv(-1, [100.0, 200.0]))
    assert abs(calc.npv(0.1, 100.0, 200.0) - (100.0 / 1.1 + 200.0 / 1.21)) < 1e-9
    with pytest.raises(ValueError):
        calc.pmt("x", 12, 1000)
    with pytest.raises(ValueError):
        calc.pv("x", 12, -100)
    with pytest.raises(ValueError):
        calc.odd("x")
    assert calc.odd(2) == 3.0
    assert calc.odd(-2) == -3.0
    assert calc.rank(1, [1, "a", 3]) == 2.0
    assert calc.rank(2, [1, 2, 3]) == 2.0
    assert calc.rank(1, [1, "", 2]) == 2.0
    assert calc.small([1, "a", 3], 1) == 1.0
    with pytest.raises(ValueError):
        calc.small([1.0, 5.0, 3.0], "k")
    assert calc.small([1.0, 5.0, 3.0], 1) == 1.0
    assert math.isnan(calc.rsq([1.0, "a"], [1.0, 2.0]))
    assert abs(calc.rsq([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) - 1.0) < 1e-9
    assert math.isnan(calc.slope([1.0, "a"], [1.0, 2.0]))
    assert abs(calc.slope([2.0, 4.0, 6.0], [1.0, 2.0, 3.0]) - 2.0) < 1e-9
    assert math.isnan(calc.steyx([1.0, "a", 3.0], [1.0, 2.0, 3.0]))
    assert abs(calc.steyx([1.0, 2.0, 3.0], [1.0, 2.0, 3.0])) < 1e-9


def test_sumifs_unpaired_criteria_is_nan():
    assert math.isnan(calc.sumifs([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]))
    assert math.isnan(calc.sumifs([1.0, 2.0], [1.0, 2.0], ">0", [1.0, 2.0]))
    assert math.isnan(calc.sumifs("abc", [1.0, 2.0]))
    assert calc.sumifs([1.0, 2.0], [1.0, 2.0], ">1") == 2.0
    assert calc.sumifs([1.0, 2.0]) == 0.0
    # SUMIFS must require paired criteria ranges; a shorter range must be #NUM!, not a partial sum.
    assert math.isnan(calc.sumifs([1.0, 2.0, 3.0], [1.0, 2.0], ">0"))


def test_maxifs_minifs():
    vals = [10.0, 25.0, 5.0, 40.0, "text"]
    cats = ["A", "B", "A", "B", "A"]
    flags = [1, 1, 2, 2, 1]

    assert calc.maxifs(vals, cats, "A") == 10.0
    assert calc.maxifs(vals, cats, "B", flags, ">1") == 40.0
    assert calc.minifs(vals, cats, "B") == 25.0
    assert calc.minifs(vals, cats, "A", flags, "<2") == 10.0
    # CalcRange is what =PY() passes in real use
    assert calc.maxifs(CalcRange([[10.0, None], [-3.0, 25.0]]), CalcRange([["A", "A"], ["B", "B"]]), "B") == 25.0
    # All-negative matches must not fall back to 0.0; blanks are skipped (aCell.hasNumeric() at interpr1.cxx:6703)
    assert calc.maxifs([-5, -3, -9], ["x"] * 3, "x") == -3.0
    assert calc.minifs([-5, -3, -9], ["x"] * 3, "x") == -9.0
    assert calc.maxifs([None, -3.0], ["x", "x"], "x") == -3.0
    # TRUE is a numeric cell in Calc (hasNumeric), so it counts as 1
    assert calc.maxifs([True, 0.5], ["x", "x"], "x") == 1.0
    # No matching numeric cells returns 0.0 (ScMaxIfs_MS / ScMinIfs_MS)
    assert calc.maxifs(vals, cats, "Z") == 0.0
    assert calc.minifs(vals, cats, "Z") == 0.0
    assert calc.maxifs(["only_text"], ["A"], "A") == 0.0
    # Shape mismatch, odd args, or no criteria pairs returns #VALUE!
    assert calc.maxifs([1, 2], [1, 2, 3], ">0") == "#VALUE!"
    assert calc.minifs([1, 2], [1, 2]) == "#VALUE!"
    assert calc.maxifs([1, 2]) == "#VALUE!"
    # Errors propagate
    assert calc.maxifs([10.0, "#DIV/0!"], ["A", "A"], "A") == "#DIV/0!"
    assert calc.maxifs([1.0], [1.0], CalcRange([["#N/A"]])) == "#N/A"


def test_arabic_follows_sc_arabic():
    # Help examples, including the empty string.
    assert calc.arabic("") == 0.0
    assert calc.arabic("MXIV") == 1014.0
    assert calc.arabic("MMII") == 2002.0
    assert calc.arabic("  IV") == 4.0
    # Simplified ROMAN forms stay valid. IIII is 4, IC is 99, XMIX is 999.
    assert calc.arabic("IIII") == 4.0
    assert calc.arabic("IC") == 99.0
    assert calc.arabic("XMIX") == 999.0
    # VX became 5, VV became 10, MMMM became 4000. ScArabic rejects them.
    # "-" is not a roman digit, so "-IV" is NaN.
    assert math.isnan(calc.arabic("VX"))
    assert math.isnan(calc.arabic("VV"))
    assert math.isnan(calc.arabic("MMMM"))
    assert math.isnan(calc.arabic("-IV"))


def test_criteria_ranges_must_match_shape():
    wide = [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]]
    tall = [[1.0, 4.0], [2.0, 5.0], [3.0, 6.0]]
    assert calc.countifs(wide, ">0", tall, ">0") == "#VALUE!"
    assert calc.averageifs(wide, tall, ">0") == "#VALUE!"
    assert math.isnan(calc.sumifs(wide, tall, ">0"))
    # Same 2x3 twice: values 4, 5, 6 are > 3.
    assert calc.countifs(wide, ">0", wide, ">3") == 3.0


def test_irr_subtotal_workday_iseven_bad_input_does_not_raise():
    with pytest.raises(ValueError):
        calc.irr(["a", "b"])
    with pytest.raises(ValueError):
        calc.irr([-100.0, 110.0], guess="nope")
    with pytest.raises(ValueError):
        calc.subtotal("nope", [1.0, 2.0, 3.0])
    assert calc.subtotal(9, [1.0, 2.0, 3.0]) == 6.0
    assert math.isnan(calc.workday(46181, "nope"))
    assert calc.workday(46181, 1) == 46182.0
    assert math.isnan(calc.workday_intl(46181, "nope", 1))
    assert math.isnan(calc.workday_intl(46181, 1, None))
    assert calc.iseven(float("inf")) is False
    assert calc.isodd(1e309) is False
    assert calc.iseven(4) is True
    assert calc.isodd(3) is True


def test_networkdays_intl_invalid_weekend_is_nan():
    assert math.isnan(calc.networkdays_intl(46181, 46185, 8))
    assert math.isnan(calc.networkdays_intl(46181, 46185, 0))
    assert math.isnan(calc.networkdays_intl(46181, 46185, 18))
    assert calc.networkdays_intl(46181, 46185, 1) == 5.0
    assert calc.networkdays_intl(46181, 46185, 17) == 5.0
    assert calc.networkdays_intl(46181, 46185, "0000011") == 5.0


def test_workday_intl_invalid_weekend_is_nan():
    assert math.isnan(calc.workday_intl(46181, 1, 8))
    assert math.isnan(calc.workday_intl(46181, 1, 0))
    assert math.isnan(calc.workday_intl(46181, 1, 18))
    assert calc.workday_intl(46181, 1, 1) == calc.workday(46181, 1)
    assert calc.workday_intl(46181, 1, "0000011") == calc.workday(46181, 1)


def test_averagea_counts_blank_as_zero():
    # Skipping "" made (10 + 20) / 2 == 15. Calc AVERAGEA(10,"",20) is 10.
    assert calc.averagea([10.0, "", 20.0]) == 10.0
    # Empty cells (None) are skipped in *A functions per Z3/A2.
    assert calc.averagea([10.0, None, 20.0]) == 15.0
    assert calc.averagea([10.0, "  ", 20.0]) == 10.0
    # A real zero and text still count. TRUE is 1. All blanks average to 0.
    assert calc.averagea([10.0, 0.0, 20.0]) == 10.0
    assert calc.averagea([10.0, "x", 20.0]) == 10.0
    assert calc.averagea([10.0, False, 20.0]) == 10.0
    assert calc.averagea([10.0, True, 20.0]) == 31.0 / 3.0
    assert calc.averagea(["", None]) == 0.0


def test_complex_integer_coefficients_have_no_trailing_decimal():
    assert calc.complex(5, 0, "i") == "5"
    assert calc.complex(5, 2) == "5+2i"
    assert calc.complex(5, -2, "j") == "5-2j"
    assert calc.complex(0, 1) == "i"
    assert calc.complex(5.5, 1.25) == "5.5+1.25i"
    assert calc.complex(-5, 0) == "-5"


def _serial(day: dt.date) -> float:
    return float(day.toordinal() - 693594)


def _slow_workday(start: dt.date, days: int, weekend: set[int], holidays: set[dt.date]) -> dt.date:
    """Previous one-day loop, kept as the oracle for in-range counts."""
    curr = start
    remaining = days
    step = 1 if remaining >= 0 else -1
    while remaining != 0:
        curr += dt.timedelta(days=step)
        if curr.weekday() not in weekend and curr not in holidays:
            remaining -= step
    return curr


def test_workday_matches_day_loop_with_holidays():
    # 46181 is 2026-06-08, a Monday. +1 is Tuesday, +4 is Friday.
    start = dt.date(2026, 6, 8)
    assert _serial(start) == 46181.0
    assert calc.workday(46181, 0) == 46181.0
    assert calc.workday(46181, 5) == _serial(dt.date(2026, 6, 15))
    assert calc.workday(46181, -1) == _serial(dt.date(2026, 6, 5))

    holidays = {
        dt.date(2026, 6, 9),
        dt.date(2026, 6, 12),
        dt.date(2026, 6, 13),  # Saturday: not a workday, must not extend the span
        dt.date(2026, 6, 8),  # start itself is not counted
    }
    holiday_serials = [_serial(day) for day in holidays]
    weekends = ({5, 6}, {6}, {0, 4}, set())
    for weekend in weekends:
        for days in (0, 1, -1, 4, 5, 6, 10, -10, 22, -17, 40):
            expected = _slow_workday(start, days, weekend, holidays)
            mask = "".join("1" if i in weekend else "0" for i in range(7))
            assert calc.workday_intl(_serial(start), days, mask, holiday_serials) == _serial(expected)
        if weekend == {5, 6}:
            for days in (0, 1, -1, 10, 22, -17):
                expected = _slow_workday(start, days, weekend, holidays)
                assert calc.workday(_serial(start), days, holiday_serials) == _serial(expected)


def test_workday_large_days_does_not_hang():
    # A day-by-day loop of 10**7+ iterations froze the UI thread. The result
    # is past year 9999, which is #NUM! / NaN, and it has to come back at once.
    started = time.perf_counter()
    assert math.isnan(calc.workday(46181, 10**7))
    assert math.isnan(calc.workday(46181, -(10**7)))
    assert math.isnan(calc.workday_intl(46181, 10**12, 1))
    assert math.isnan(calc.workday_intl(46181, float("inf"), "0000011"))
    # When every day is a weekend, WORKDAY.INTL must return #NUM!, not spin without decrementing remaining.
    assert math.isnan(calc.workday_intl(46181, 1, "1111111"))
    assert calc.workday_intl(46181, 0, "1111111") == 46181.0
    assert time.perf_counter() - started < 1.0

    # Large day counts inside the datetime range must match the reference day-by-day loop.
    start = dt.date(2026, 6, 8)
    holidays = {dt.date(2026, 12, 25), dt.date(2027, 1, 1)}
    for days in (250, 1000, -250):
        expected = _slow_workday(start, days, {5, 6}, holidays)
        assert calc.workday(_serial(start), days, [_serial(day) for day in holidays]) == _serial(expected)


def test_coupon_nonpositive_frequency_is_nan():
    assert math.isnan(calc.coupdays(43831, 43983, 0))
    assert math.isnan(calc.coupdays(43831, 43983, -1))
    assert math.isnan(calc.coupdaybs(43831, 43983, -2))
    assert math.isnan(calc.coupdaysnc(43831, 43983, -1))
    assert math.isnan(calc.coupncd(43831, 43983, 0))
    assert math.isnan(calc.couppcd(43831, 43983, -4))
    assert not math.isnan(calc.coupdaybs(43831, 43983, 2))


def test_edate_eomonth_text_months_are_nan():
    with pytest.raises(ValueError):
        calc.edate(46182, "x")
    with pytest.raises(ValueError):
        calc.edate(46182, "")
    with pytest.raises(TypeError):
        calc.edate(46182, None)
    with pytest.raises(ValueError):
        calc.eomonth(46182, "x")
    with pytest.raises(ValueError):
        calc.eomonth(46182, "")
    with pytest.raises(TypeError):
        calc.eomonth(46182, None)
    assert calc.eomonth(46182, 1) == 46234.0
    assert not math.isnan(calc.edate(46182, 1))


def test_ispmt_zero_nper_and_mround_sort_text_are_nan():
    assert math.isnan(calc.ispmt(0.1, 1, 0, 1000))
    assert not math.isnan(calc.ispmt(0.1, 1, 12, 1000))
    with pytest.raises(ValueError):
        calc.mround("x", 1)
    with pytest.raises(ValueError):
        calc.mround(2.5, "")
    with pytest.raises(TypeError):
        calc.mround(None, 1)
    assert calc.mround(2.5, 1) == 3.0
    assert math.isnan(calc.sort([[3, 1], [2, 4]], "a", 1))
    assert math.isnan(calc.sort([[3, 1], [2, 4]], 1, ""))
    assert math.isnan(calc.sort([[3, 1], [2, 4]], None, 1))
    assert calc.sort([3.0, 1.0, 2.0], 1, -1) == [3.0, 2.0, 1.0]


def test_rept_negative_count_is_nan():
    assert math.isnan(calc.rept("ab", -1))
    assert math.isnan(calc.rept("ab", -1.2))
    assert calc.rept("ab", -0.1) == ""
    assert calc.rept("ab", 0) == ""
    assert calc.rept("ab", 3) == "ababab"


def test_odd_price_zero_frequency_is_nan():
    assert math.isnan(calc.oddfprice(40000, 41000, 39900, 40100, 0.05, 0.06, 100, 0))
    assert math.isnan(calc.oddlprice(40000, 41000, 39000, 0.05, 0.06, 100, 0))
    assert not math.isnan(calc.oddfprice(40000, 41000, 39900, 40100, 0.05, 0.06, 100, 2))
    assert not math.isnan(calc.oddlprice(40000, 41000, 39000, 0.05, 0.06, 100, 2))


def test_nominal_zero_effective_rate_is_zero():
    # Excel NOMINAL(0, npery) is 0. A negative rate is still #NUM!.
    assert calc.nominal(0, 4) == 0.0
    assert calc.nominal(0, 1) == 0.0
    assert math.isnan(calc.nominal(-0.01, 4))
    assert math.isnan(calc.nominal(0.1, 0))
    assert math.isclose(calc.nominal(0.1, 4), 4 * ((1.1) ** 0.25 - 1))


def test_norm_stdlib_ignores_missing_scipy():
    import sys
    from unittest.mock import patch

    # NORMINV / NORMSDIST / NORMSINV are stdlib. POISSON still needs scipy.stats.
    with patch.dict(sys.modules, {"scipy.stats": None}):
        assert math.isclose(calc.norminv(0.5, 0, 1), 0.0, abs_tol=1e-5)
        assert math.isclose(calc.normsdist(0), 0.5, abs_tol=1e-5)
        assert math.isclose(calc.normsinv(0.5), 0.0, abs_tol=1e-5)
        assert math.isnan(calc.poisson(1, 1))
    assert math.isclose(calc.norminv(0.5, 0, 1), 0.0, abs_tol=1e-5)
    assert math.isnan(calc.norminv(-0.1, 0, 1))
    assert math.isclose(calc.normsdist(0), 0.5, abs_tol=1e-5)
    assert math.isclose(calc.normsinv(0.5), 0.0, abs_tol=1e-5)


def test_nper_overflow_is_nan():
    huge = 10**10000
    with pytest.raises(OverflowError):
        calc.nper(huge, -100, 1000)
    with pytest.raises(OverflowError):
        calc.nper(0.01, huge, 1000)
    with pytest.raises(OverflowError):
        calc.nper(0.01, -100, huge)
    with pytest.raises(OverflowError):
        calc.nper(0.01, -100, 1000, 0, huge)
    assert not math.isnan(calc.nper(0.01, -100, 1000))


def test_odd_price_yield_negates_frequency_is_nan():
    # ODDFPRICE: yld == -frequency makes the discount base 0.
    assert math.isnan(calc.oddfprice(40000, 41000, 39900, 40100, 0.05, -2, 100, 2))
    assert math.isnan(calc.oddfprice(40000, 41000, 39900, 40100, 0.05, -2 + 1e-15, 100, 2))
    # ODDLPRICE follows GetOddlprice. 1 + yearfrac*yield is not zero here.
    for yld in (-2, -2 + 1e-15):
        got = calc.oddlprice(40000, 41000, 39000, 0.05, yld, 100, 2)
        span_last_mat = calc.yearfrac(39000, 41000, 0)
        span_set_mat = calc.yearfrac(40000, 41000, 0)
        span_last_set = calc.yearfrac(39000, 40000, 0)
        expected = (100 + span_last_mat * 100 * 0.05) / (1 + span_set_mat * yld) - span_last_set * 100 * 0.05
        assert isinstance(got, float)
        assert math.isclose(got, expected, rel_tol=1e-12)
    # A yield that is merely negative still prices.
    assert not math.isnan(calc.oddfprice(40000, 41000, 39900, 40100, 0.05, -0.5, 100, 2))
    assert not math.isnan(calc.oddlprice(40000, 41000, 39000, 0.05, -0.5, 100, 2))


def test_quartile_text_cell_is_value_error():
    data = [1.0, 2.0, 3.0, 4.0]
    # Any text fails dtype=float. The code is #VALUE!, not #NUM!.
    assert calc.quartile([1.0, "text", 3.0], 1) == "#VALUE!"
    assert calc.quartile(["a", "b"], 2) == "#VALUE!"
    assert calc.quartile("text", 1) == "#VALUE!"
    assert calc.quartile(data, 1) == calc.quartile(data, 1.0)
    # Numeric NaNs are stripped. An all-NaN range is empty, which stays #NUM!.
    assert math.isnan(calc.quartile([float("nan"), float("nan")], 1))
    assert calc.quartile([1.0, None, 3.0], 0) == 1.0


def test_sort_out_of_bounds_index_is_nan():
    data = [[3, 1, 2], [6, 5, 4]]
    # Three columns: index 3 is the last column and still sorts.
    assert calc.sort(data, 3, 1, False) == [[3, 1, 2], [6, 5, 4]]
    assert math.isnan(calc.sort(data, 4, 1, False))
    assert math.isnan(calc.sort(data, 0, 1, False))
    assert math.isnan(calc.sort(data, -1, 1, False))
    # Two rows when sorting by column.
    assert math.isnan(calc.sort(data, 3, 1, True))
    assert math.isnan(calc.sort(data, 0, 1, True))
    assert math.isnan(calc.sort(data, -2, 1, True))
    assert calc.sort(data, 1, 1, True) == [[1, 2, 3], [5, 4, 6]]


def test_subtotal_rejects_unknown_fn_and_empty_samples():
    assert math.isnan(calc.subtotal(0, [1.0, 2.0, 3.0]))
    assert math.isnan(calc.subtotal(12, [1.0, 2.0, 3.0]))
    assert math.isnan(calc.subtotal(100, [1.0, 2.0, 3.0]))
    # 109 subtracts 100 once and is still SUM. 201 does not collapse.
    assert calc.subtotal(109, [1.0, 2.0, 3.0]) == 6.0
    assert calc.subtotal(9, []) == 0.0
    assert calc.subtotal(6, []) == 0.0
    assert calc.subtotal(6, [2.0, 3.0]) == 6.0
    # Empty AVERAGE and one-point STDEV.S / VAR.S are #DIV/0!.
    assert math.isnan(calc.subtotal(1, []))
    assert math.isnan(calc.subtotal(1, ["", None]))
    assert calc.subtotal(1, [1.0, 2.0, 3.0]) == 2.0
    assert math.isnan(calc.subtotal(7, [4.0]))
    assert math.isnan(calc.subtotal(7, []))
    assert math.isnan(calc.subtotal(107, [4.0]))
    assert math.isclose(calc.subtotal(7, [1.0, 3.0]), math.sqrt(2))
    assert math.isnan(calc.subtotal(10, [4.0]))
    assert calc.subtotal(10, [1.0, 3.0]) == 2.0
    assert math.isnan(calc.subtotal(8, []))
    assert math.isnan(calc.subtotal(11, []))
    assert calc.subtotal(8, [4.0]) == 0.0
    assert calc.subtotal(11, [4.0]) == 0.0
    assert calc.subtotal(4, []) == 0.0
    assert calc.subtotal(5, []) == 0.0

def test_kurt_and_skew():
    data = [1.0, 2.0, 4.0, 7.0, 11.0, 16.0]
    k = calc.kurt(data)
    s = calc.skew(data)
    assert not math.isnan(k)
    assert not math.isnan(s)
    # Check text and booleans are ignored
    data_with_noise = [1.0, "ignore", True, 2.0, 4.0, 7.0, 11.0, 16.0]
    assert abs(calc.kurt(data_with_noise) - k) < 1e-12
    assert abs(calc.skew(data_with_noise) - s) < 1e-12

    # Insufficient elements or zero variance
    assert math.isnan(calc.kurt([1.0, 2.0, 3.0]))
    assert math.isnan(calc.kurt([5.0, 5.0, 5.0, 5.0]))
    assert math.isnan(calc.skew([1.0, 2.0]))
    assert math.isnan(calc.skew([5.0, 5.0, 5.0]))


def test_devsq_geomean_harmean():
    data = [2.0, 4.0, 8.0]
    # mean=4.6666667, devsq = (2-14/3)^2 + (4-14/3)^2 + (8-14/3)^2 = 64/9 + 4/9 + 100/9 = 168/9 = 18.6666667
    assert abs(calc.devsq(data) - 18.666666666666668) < 1e-12
    assert abs(calc.devsq(2.0, 4.0, "text", 8.0) - 18.666666666666668) < 1e-12
    assert math.isnan(calc.devsq([]))

    # geomean: (2*4*8)^(1/3) = 64^(1/3) = 4.0
    assert abs(calc.geomean(data) - 4.0) < 1e-12
    assert abs(calc.geomean(2.0, 4.0, 8.0) - 4.0) < 1e-12
    # Non-positive or empty returns nan
    assert math.isnan(calc.geomean([2.0, 0.0, 8.0]))
    assert math.isnan(calc.geomean([2.0, -4.0, 8.0]))
    assert math.isnan(calc.geomean([]))

    # harmean: 3 / (1/2 + 1/4 + 1/8) = 3 / (7/8) = 24/7 = 3.4285714...
    assert abs(calc.harmean(data) - (24.0 / 7.0)) < 1e-12
    assert abs(calc.harmean(2.0, 4.0, 8.0) - (24.0 / 7.0)) < 1e-12
    assert math.isnan(calc.harmean([2.0, 0.0, 8.0]))
    assert math.isnan(calc.harmean([2.0, -4.0, 8.0]))
    assert math.isnan(calc.harmean([]))


@pytest.mark.parametrize("err_kind", ["nan", "token"])
def test_input_error_code_is_kept(err_kind: str):
    err: float | str = DIV0_NAN if err_kind == "nan" else "#DIV/0!"

    def _check(res: object) -> None:
        if err_kind == "nan":
            assert isinstance(res, float) and math.isnan(res) and nan_error_code(res) == 532
        else:
            assert res == "#DIV/0!"

    _check(calc.edate(err, 1))
    _check(calc.days(err, 1))
    _check(calc.networkdays(1, 5, [err]))
    _check(calc.pmt(err, 12, 1000))
    _check(calc.db(err, 100, 5, 1))
    _check(calc.mround(err, 5))
    _check(calc.even(err))
    _check(calc.fixed(err, 2))
    _check(calc.yearfrac(err, 45000))
    _check(calc.averagea([1.0, err]))
    _check(calc.maxa([1.0, err]))
    _check(calc.stdeva([1.0, err]))
    _check(calc.large([1.0, err, 3.0], 1))
    _check(calc.kurt([1.0, err, 3.0, 4.0]))
    _check(calc.rank(1.0, [1.0, err, 3.0]))
    _check(calc.pearson([1.0, err], [1.0, 2.0]))
    _check(calc.trimmean([1.0, err, 3.0], 0.2))
    assert calc.large([1, float("nan"), 3], 1) == 3.0


@pytest.mark.parametrize(
    ("name", "tail"),
    [
        ("acot", ()),
        ("acoth", ()),
        ("address", (1,)),
        ("arabic", ()),
        ("asc", ()),
        ("base", (2,)),
        ("besseli", (1,)),
        ("besselj", (1,)),
        ("besselk", (1,)),
        ("bessely", (1,)),
        ("betadist", (1, 2)),
        ("betainv", (1, 2)),
        ("binomdist", (1, 0.5, 1)),
        ("bitand", (1,)),
        ("bitlshift", (1,)),
        ("bitor", (1,)),
        ("bitrshift", (1,)),
        ("bitxor", (1,)),
        ("char", ()),
        ("chidist", (1,)),
        ("chiinv", (1,)),
        ("clean", ()),
        ("code", ()),
        ("combin", (1,)),
        ("combina", (1,)),
        ("complex", (1,)),
        ("confidence", (1, 10)),
        ("cot", ()),
        ("coth", ()),
        ("critbinom", (0.5, 0.5)),
        ("csc", ()),
        ("csch", ()),
        ("decimal", (2,)),
        ("delta", (0,)),
        ("encodeurl", ()),
        ("erf", ()),
        ("erfc", ()),
        ("expondist", (1,)),
        ("fact", ()),
        ("factdouble", ()),
        ("fdist", (1, 1)),
        ("finv", (1, 1)),
        ("fisher", ()),
        ("fisherinv", ()),
        ("gamma", ()),
        ("gammadist", (1, 1)),
        ("gammainv", (1, 1)),
        ("gammaln", ()),
        ("gauss", ()),
        ("gestep", ()),
        ("hypgeomdist", (1, 1, 2)),
        ("imabs", ()),
        ("imaginary", ()),
        ("imargument", ()),
        ("imconjugate", ()),
        ("imcos", ()),
        ("imcosh", ()),
        ("imcot", ()),
        ("imcsc", ()),
        ("imcsch", ()),
        ("imdiv", ("1+i",)),
        ("imexp", ()),
        ("imln", ()),
        ("imlog10", ()),
        ("imlog2", ()),
        ("impower", (2,)),
        ("improduct", ()),
        ("imreal", ()),
        ("imsec", ()),
        ("imsech", ()),
        ("imsin", ()),
        ("imsinh", ()),
        ("imsqrt", ()),
        ("imsub", ("1+i",)),
        ("imsum", ()),
        ("imtan", ()),
        ("imtanh", ()),
        ("jis", ()),
        ("loginv", (0, 1)),
        ("lognormdist", (0, 1)),
        ("multinomial", ()),
        ("munit", ()),
        ("n", ()),
        ("normdist", (0, 1, 1)),
        ("norminv", (0, 1)),
        ("normsdist", ()),
        ("normsinv", ()),
        ("numbervalue", ()),
        ("permut", (1,)),
        ("poisson", (1,)),
        ("regex", ("a",)),
        ("rept", (1,)),
        ("sec", ()),
        ("sech", ()),
        ("sqrtpi", ()),
        ("standardize", (0, 1)),
        ("t", ()),
        ("tdist", (1, 1)),
        ("tinv", (1,)),
        ("unichar", ()),
        ("unicode", ()),
        ("weibull", (1, 1)),
    ],
)
def test_decorated_scalar_helpers_propagate_error_code(name: str, tail: tuple[object, ...]):
    fn = getattr(calc, name)
    assert fn("#DIV/0!", *tail) == "#DIV/0!"
    na_res = fn(NA_NAN, *tail)
    assert isinstance(na_res, float) and math.isnan(na_res) and nan_error_code(na_res) == 0x7FFF


def test_last_argument_error_wins_and_blank_text_range():
    assert calc.bitand("#DIV/0!", "#N/A") == "#N/A"
    res = calc.normdist(DIV0_NAN, NA_NAN, 1, 1)
    assert isinstance(res, float) and math.isnan(res) and nan_error_code(res) == 0x7FFF

    blank = CalcRange([[None]])
    assert calc.clean(blank) == ""
    assert calc.asc(blank) == ""
    assert calc.jis(blank) == ""
    assert calc.rept(blank, 3) == ""
    assert calc.py_str(blank) == ""
    assert calc.regex(blank, "x") == "#N/A"
    assert calc.text(blank, "0.00") == "0.00"
    assert calc.code(blank) == 0.0
    assert calc.textjoin(",", True, blank) == ""
    assert nan_error_code(calc.encodeurl(blank)) == 519
    assert nan_error_code(calc.encodeurl("")) == 519
    assert nan_error_code(calc.numbervalue(blank)) == 519
    assert calc.t(CalcRange([["hi"]])) == "hi"


def test_numbers(monkeypatch):
    assert list(calc.numbers([10, None, 30, "hi", True, float("nan")], [5, "x"])) == [10.0, 30.0, 1.0, 5.0]
    assert list(calc.numbers(np.array([[10.0, np.nan], [30.0, 5.0]]))) == [10.0, 30.0, 5.0]
    assert list(calc.numbers([10.0, float("nan"), 30.0, 5.0])) == [10.0, 30.0, 5.0]
    assert calc.numbers([10, "#DIV/0!"]) == "#DIV/0!"

    import plugin.scripting.venv.calc_functions_n_s as ns

    float_range = CalcRange([[10.0, float("nan")], [30.0, 5.0]])
    expected = calc.numbers(float_range)
    monkeypatch.setattr(ns, "extract_numeric_array", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("slow path")))
    assert list(calc.numbers(float_range)) == list(expected) == [10.0, 30.0, 5.0]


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
    assert calc.quotient([float("nan"), 4.0], 2)[0] == 0.0


def test_right():
    assert calc.right("abc", 0) == ""
    assert calc.right("abc") == "c"
    assert calc.right("abc", 5) == "abc"
    assert nan_error_code(calc.right("abc", -1)) == 502
    assert nan_error_code(calc.right("abc", -0.5)) == 502
    assert nan_error_code(calc.right("abc", 1e10)) == 502
    assert nan_error_code(calc.right("abc", math.inf)) == 502


def test_trim():
    assert calc.trim("  a   b   c  ") == "a b c"
    assert calc.trim("a\tb") == "a\tb"


def test_find():
    assert calc.find("a", "aba", 2) == 3.0
    assert nan_error_code(calc.find("z", "abc")) == 519
    assert nan_error_code(calc.find("A", "abc")) == 519
    assert nan_error_code(calc.find("a", "aba", 0)) == 519
    assert nan_error_code(calc.find("a", "aba", 4)) == 519
    assert nan_error_code(calc.find("", "abc", 2)) == 519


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


def test_substitute():
    assert calc.substitute("a-a-a", "-", "+", 2) == "a-a+a"
    assert calc.substitute("a-a-a", "-", "+", 5) == "a-a-a"
    assert calc.substitute("a-a-a", "-", "+") == "a+a+a"
    assert calc.substitute("a-a-a", "", "X") == "a-a-a"
    assert calc.substitute("a-a-a", "", "X", 1) == "a-a-a"
    assert nan_error_code(calc.substitute("a-a-a", "-", "+", 0)) == 502
    assert nan_error_code(calc.substitute("a-a-a", "-", "+", -1)) == 502
    assert nan_error_code(calc.substitute("a-a", "-", "+", 1e10)) == 502


def test_gcd():
    assert calc.gcd(12.5, 5) == 1.0
    assert calc.gcd(12.9, 6.9) == 6.0
    assert calc.gcd([10, None, 30, "hi"]) == 10.0
    assert nan_error_code(calc.gcd(-4, 6)) == 502


def test_lcm():
    assert calc.lcm(12.5, 5) == 60.0
    assert calc.lcm(4.9, 6.9) == 12.0
    assert calc.lcm([None, "hi"]) == 1.0
    assert calc.lcm(None, 4) == 0.0
    assert calc.lcm(CalcRange([[None]]), 4) == 0.0
    assert math.isnan(calc.lcm((2**52 + 1) * 2**971, (2**52 + 3) * 2**971))
    assert nan_error_code(calc.lcm(-4, 6)) == 502


def test_value():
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
    assert calc.value([float("nan"), "2"])[0] == 0.0


def test_excel2010_dotted_aliases():
    # One distinguishing case per alias that fails if wired to the wrong helper.
    assert calc.erf_precise(1.0) == pytest.approx(math.erf(1.0))
    with pytest.raises(TypeError):
        calc.erf_precise(0.0, 1.0)  # type: ignore[call-arg]
    assert calc.erfc_precise(1.0) == pytest.approx(math.erfc(1.0))
    assert calc.forecast_linear(3.0, [2.0, 4.0], [1.0, 2.0]) == pytest.approx(6.0)
    assert calc.gammaln_precise(5.0) == pytest.approx(math.lgamma(5.0))
    assert calc.mode_sngl([1.0, 2.0, 2.0, 3.0]) == 2.0
    assert calc.norm_inv(0.5, 10.0, 2.0) == pytest.approx(10.0)
    assert calc.norm_s_inv(0.5) == pytest.approx(0.0)
    assert calc.percentrank_inc([1.0, 2.0, 3.0, 4.0], 2.0) == pytest.approx(0.333)
    assert calc.quartile_inc([1.0, 2.0, 3.0, 4.0], 2) == pytest.approx(2.5)
    assert calc.rank_eq(20.0, [10.0, 20.0, 30.0]) == 2.0
    # Scipy-backed aliases: exact match against their legacy targets.
    pytest.importorskip("scipy.stats")
    for alias, target, args in [
        ("binom_inv", "critbinom", (10, 0.5, 0.5)),
        ("chisq_dist_rt", "chidist", (5.0, 3)),
        ("chisq_inv_rt", "chiinv", (0.05, 3)),
        ("confidence_norm", "confidence", (0.05, 2.0, 25)),
        ("f_dist_rt", "fdist", (3.0, 4, 6)),
        ("f_inv_rt", "finv", (0.05, 4, 6)),
        ("t_inv_2t", "tinv", (0.05, 10)),
        ("z_test", "ztest", ([1.0, 2.0, 3.0, 4.0], 2.0, 1.0)),
    ]:
        got = getattr(calc, alias)(*args)
        want = getattr(calc, target)(*args)
        assert (math.isnan(got) and math.isnan(want)) or got == pytest.approx(want), alias


def test_array_shaping_helpers():
    grid = [[1, 2, 3], [4, 5, 6], [7, 8, 9]]

    # VSTACK / HSTACK with #N/A padding for mismatched shapes and CalcRange input
    cr = CalcRange([[1, 2], [3, 4]])
    assert calc.vstack(cr, [[5, 6]]) == [[1, 2], [3, 4], [5, 6]]
    vs = calc.vstack([[1, 2]], [[3, 4, 5]])
    assert len(vs) == 2 and vs[0][:2] == [1, 2] and nan_error_code(vs[0][2]) == 0x7FFF and vs[1] == [3, 4, 5]
    hs = calc.hstack([[1], [2]], [[3, 4]])
    assert hs[0] == [1, 3, 4] and hs[1][0] == 2 and nan_error_code(hs[1][1]) == 0x7FFF

    # TAKE / DROP (positive, negative, whole-array/empty/blank/error cases)
    assert calc.take(grid, 2, -2) == [[2, 3], [5, 6]]
    assert calc.take(grid, -1) == [[7, 8, 9]]
    assert nan_error_code(calc.take(grid, 0)) == 0x7FFF
    assert nan_error_code(calc.take(grid, None)) == 0x7FFF
    assert calc.take(grid, "#DIV/0!") == "#DIV/0!"
    assert calc.take(grid, 1, "#DIV/0!") == "#DIV/0!"
    assert calc.drop(grid, 1, -1) == [[4, 5], [7, 8]]
    assert calc.drop(grid, -2, 1) == [[2, 3]]
    assert calc.drop(grid, 3) == grid
    assert calc.drop(grid, -5) == grid
    assert calc.drop(grid, None) == grid
    assert calc.drop(grid, 3, 1) == [[2, 3], [5, 6], [8, 9]]
    assert calc.drop(grid, "#DIV/0!") == "#DIV/0!"

    # CHOOSECOLS / CHOOSEROWS (scalar and array/CalcRange indices, error params)
    assert calc.choosecols(grid, 3, -3) == [[3, 1], [6, 4], [9, 7]]
    assert calc.choosecols(cr, CalcRange([[2], [1]])) == [[2, 1], [4, 3]]
    assert calc.chooserows(grid, -1, 1) == [[7, 8, 9], [1, 2, 3]]
    assert nan_error_code(calc.choosecols(grid, 0)) == 504
    assert nan_error_code(calc.chooserows(grid, 4)) == 504
    assert nan_error_code(calc.choosecols(grid, NA_NAN)) == 0x7FFF

    # TOCOL / TOROW with ignore blanks/errors, plain-NaN gaps, and by_col
    dirty = [[1, None], ["#DIV/0!", 2]]
    assert calc.tocol(dirty) == [[1], [None], ["#DIV/0!"], [2]]
    assert calc.tocol(dirty, 1) == [[1], ["#DIV/0!"], [2]]
    assert calc.tocol(dirty, 2) == [[1], [None], [2]]
    assert calc.tocol(dirty, 3, True) == [[1], [2]]
    assert calc.torow(dirty, 3) == [[1, 2]]
    assert calc.tocol([[None, ""]], 1) == [[""]]
    assert nan_error_code(calc.tocol([[None, None]], 1)) == 0x7FFF
    assert nan_error_code(calc.tocol(dirty, 4)) == 504
    assert calc.tocol(dirty, "#DIV/0!") == "#DIV/0!"
    nan_grid = np.array([[np.nan, np.nan, np.nan], [np.nan, 1.0, np.nan], [np.nan, np.nan, np.nan]], dtype=float)
    assert calc.tocol(nan_grid, 1) == [[1.0]]
    tocol_keep_blanks = calc.tocol(np.array([[1.0, np.nan, NA_NAN]], dtype=float), 2)
    assert len(tocol_keep_blanks) == 2 and tocol_keep_blanks[0] == [1.0] and math.isnan(tocol_keep_blanks[1][0])

    # WRAPROWS / WRAPCOLS / EXPAND (including caps, blanks, errors, pad_with error)
    wr = calc.wraprows([1, 2, 3, 4, 5], 2, 0)
    assert wr == [[1, 2], [3, 4], [5, 0]]
    wc = calc.wrapcols([1, 2, 3, 4, 5], 2, 0)
    assert wc == [[1, 3, 5], [2, 4, 0]]
    wr_na = calc.wraprows([1, 2, 3], 2)
    assert nan_error_code(wr_na[1][1]) == 0x7FFF
    assert nan_error_code(calc.wraprows([[1, 2], [3, 4]], 2)) == 502
    assert nan_error_code(calc.wraprows([[1, 2], [3, 4]], 0)) == 504
    assert nan_error_code(calc.wrapcols([1, 2], 0)) == 504
    assert calc.wraprows([1, 2], "#DIV/0!") == "#DIV/0!"
    assert calc.wraprows([1, 2, 3], 2, "#DIV/0!") == "#DIV/0!"
    assert nan_error_code(calc.wraprows([1, 2, 3], 1e9)) == 519

    assert calc.expand([[1, 2]], 2, 3, "-") == [[1, 2, "-"], ["-", "-", "-"]]
    exp_na = calc.expand([[1, 2]], 2, 2)
    assert exp_na[0] == [1, 2] and nan_error_code(exp_na[1][0]) == 0x7FFF and nan_error_code(exp_na[1][1]) == 0x7FFF
    assert calc.expand([[1, 2]], 2, 2, "#DIV/0!") == "#DIV/0!"
    assert nan_error_code(calc.expand([[1, 2], [3, 4]], 1, 2)) == 502
    assert nan_error_code(calc.expand([[1, 2], [3, 4]], None, 3)) == 502
    assert nan_error_code(calc.expand([[1, 2]], 0, 2)) == 502
    assert nan_error_code(calc.expand([[1]], 100_000, 100_000)) == 519

    # SEQUENCE / RANDARRAY (cumulative sum, blank args, size cap, bound rounding)
    assert calc.sequence(2, 3, 10, 2) == [[10.0, 12.0, 14.0], [16.0, 18.0, 20.0]]
    assert calc.sequence(10, 1, 0, 0.1) == [[v] for v in itertools.accumulate([0.0] + [0.1] * 9)]
    assert calc.sequence(5, 1, None) == [[0.0], [1.0], [2.0], [3.0], [4.0]]
    assert nan_error_code(calc.sequence(0, 2)) == 502
    assert nan_error_code(calc.sequence(100_000, 100_000)) == 519
    ra = calc.randarray(2, 3, 5, 10, True)
    assert len(ra) == 2 and all(len(row) == 3 and all(5.0 <= v <= 10.0 and v.is_integer() for v in row) for row in ra)
    ra_round = calc.randarray(1, 50, 0.2, 0.4, True)
    assert ra_round == [[1.0] * 50]
    assert calc.randarray(1, 1, None, None, True) == [[0.0]]
    ra_f = calc.randarray(2, 2, 0.0, 1.0, False)
    assert len(ra_f) == 2 and all(0.0 <= v <= 1.0 for row in ra_f for v in row)
    assert nan_error_code(calc.randarray(1, 1, 10, 5)) == 502
    assert nan_error_code(calc.randarray(100_000, 100_000)) == 519

    # TRIMRANGE (None and plain-NaN blanks)
    sparse = [
        [None, None, None, None],
        [None, 1, 2, None],
        [None, 3, 4, None],
        [None, None, None, None],
    ]
    assert calc.trimrange(sparse) == [[1, 2], [3, 4]]
    assert calc.trimrange(nan_grid) == [[1.0]]
    assert calc.trimrange(sparse, 1, 0) == [[None, 1, 2, None], [None, 3, 4, None], [None, None, None, None]]
    assert calc.trimrange([[None, ""]]) == [[""]]
    assert calc.trimrange([[None, None]]) == [[None]]


def test_script_conveniences_and_roundsig():
    import pandas as pd

    # todate / toserial roundtrip for date, datetime, ISO/non-ISO strings, blanks, and errors
    d_val = dt.date(2024, 1, 15)
    dt_val = dt.datetime(2024, 1, 15, 12, 0, 0)
    assert calc.todate(45306) == d_val
    assert calc.todate(45306.5) == dt_val
    assert calc.todate(d_val) == d_val
    assert calc.todate(dt_val) == dt_val
    assert calc.todate(45306.1 + 0.2 - 0.3) == d_val
    assert calc.todate(45306.00000000001) == d_val
    assert calc.todate(-0.5) == dt.datetime(1899, 12, 29, 12, 0, 0)
    assert calc.todate(np.True_) == dt.date(1899, 12, 31)
    assert calc.todate(np.datetime64("2024-01-15")) == d_val
    assert calc.todate("2024-01-15") == d_val
    assert calc.todate("2024-01-15T12:00:00") == dt_val
    assert calc.todate("12:00") == dt.datetime(1899, 12, 30, 12, 0)
    assert calc.todate(None) is None
    assert calc.todate("") is None
    assert calc.todate(pd.NaT) is None
    assert nan_error_code(calc.todate("not-a-date")) == 502

    aware = dt.datetime(2024, 1, 15, 12, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=5)))
    assert calc.toserial(d_val) == 45306.0
    assert calc.toserial(dt_val) == 45306.5
    assert calc.toserial(dt.datetime(2024, 1, 15, 0, 0, 0, 500000)) == 45306 + 0.5 / 86400
    assert calc.toserial(aware) == 45306.5
    assert calc.toserial(45306.5) == 45306.5
    assert calc.toserial(True) == 1.0
    assert calc.toserial(False) == 0.0
    assert calc.toserial(np.True_) == 1.0
    assert calc.toserial(np.datetime64("2024-01-15")) == 45306.0
    assert calc.toserial("2024-01-15 12:00:00") == 45306.5
    assert calc.toserial("2024-01-15T12:00:00") == 45306.5
    assert calc.toserial("01/15/2024") == 45306.0
    assert calc.toserial(None) is None
    assert calc.toserial("") is None
    assert calc.toserial(pd.NaT) is None
    assert nan_error_code(calc.toserial("not-a-date")) == 502
    assert nan_error_code(calc.toserial(float("inf"))) == 502

    # Mixed whole + fractional column yields date and datetime
    mixed = [calc.todate(x) for x in [45306.0, 45305.5]]
    assert mixed == [dt.date(2024, 1, 15), dt.datetime(2024, 1, 14, 12, 0, 0)]

    # matches / mask reuse Calc criteria semantics (no @propagate_errors)
    assert calc.matches(15, ">10") is True
    assert calc.matches(5, ">10") is False
    assert calc.matches("apple", "ap*") is True
    assert calc.matches(None, "") is True
    assert calc.matches(5, "#DIV/0!") is False  # string error token is text criterion
    assert calc.matches("#N/A", "#N/A") is True
    assert calc.matches(CalcRange([[15]]), ">10") is True
    assert math.isnan(calc.matches(1, float("nan")))
    assert calc.matches(1, CalcRange([["#N/A"]])) == "#N/A"
    assert nan_error_code(calc.matches([1, 2], ">0")) == 519
    assert nan_error_code(calc.matches(CalcRange([[1], [2]]), ">0")) == 519

    m = calc.mask([[1, 12], [20, "x"]], ">10")
    assert isinstance(m, np.ndarray) and m.shape == (2, 2)
    assert m.tolist() == [[False, True], [True, False]]
    assert calc.mask([["#DIV/0!", 12]], ">10").tolist() == [[False, True]]
    sales = pd.Series([5, 15, 20], name="Sales")
    assert sales[calc.mask(sales, ">10")].tolist() == [15, 20]

    # roundsig
    assert calc.roundsig(123.456, 3) == 123.0
    assert calc.roundsig(123.456, 2.9999999999999996) == 123.0
    assert calc.roundsig(1.5, 0.9999999999999999) == 2.0
    assert calc.roundsig(0.0012345, 2) == 0.0012
    assert calc.roundsig(-125.0, 2) == -130.0
    assert calc.roundsig(0.0, 3) == 0.0
    assert calc.roundsig(None, 3) == 0.0
    for val, digits in ((1.5, 1e9), (1.5, 400), (1e-300, 20), (1.5, float("inf"))):
        res = calc.roundsig(val, digits)
        assert math.isnan(res) and nan_error_code(res) == 0
    assert nan_error_code(calc.roundsig(1.5, float("-inf"))) == 502
    assert nan_error_code(calc.roundsig(12.3, 0)) == 502
    assert nan_error_code(calc.roundsig(1.0, None)) == 502


@pytest.mark.parametrize(
    ("fn", "args", "expected"),
    [
        (calc.bin2dec, ("1100100",), 100.0),
        (calc.bin2dec, (1010,), 10.0),
        (calc.bin2dec, ("0111111111",), 511.0),
        (calc.bin2dec, ("",), 0.0),
        (calc.dec2bin, (511,), "111111111"),
        (calc.dec2bin, (None,), "0"),
        (calc.dec2hex, (None,), "0"),
        (calc.hex2dec, ("A5",), 165.0),
        (calc.hex2dec, ("ff",), 255.0),
        (calc.oct2dec, ("54",), 44.0),
        (calc.oct2dec, ("3777777777",), 536870911.0),
    ],
)
def test_base_conversions_positive(fn, args, expected):
    assert fn(*args) == expected


@pytest.mark.parametrize(
    ("fn", "args", "expected"),
    [
        (calc.bin2dec, ("1111111111",), -1.0),
        (calc.bin2dec, ("1000000000",), -512.0),
        (calc.dec2bin, (-1,), "1111111111"),
        (calc.dec2bin, (-100,), "1110011100"),
        (calc.dec2bin, (-512,), "1000000000"),
        (calc.dec2hex, (-54,), "FFFFFFFFCA"),
        (calc.dec2oct, (-100,), "7777777634"),
        (calc.hex2dec, ("FFFFFFFF5B",), -165.0),
        (calc.oct2dec, ("7777777533",), -165.0),
        (calc.oct2dec, ("4000000000",), -536870912.0),
        (calc.bin2hex, ("1111111111",), "FFFFFFFFFF"),
        (calc.hex2bin, ("FFFFFFFFFE",), "1111111110"),
        (calc.oct2hex, ("7777777777",), "FFFFFFFFFF"),
        # Negative fractional truncation (dec2bin/dec2oct use GetInt32, dec2hex floors)
        (calc.dec2bin, (-1.5,), "1111111111"),
        (calc.dec2oct, (-0.5,), "0"),
        (calc.dec2hex, (-1.5,), "FFFFFFFFFE"),
    ],
)
def test_base_conversions_negative(fn, args, expected):
    assert fn(*args) == expected


@pytest.mark.parametrize(
    ("fn", "args", "expected"),
    [
        (calc.bin2hex, ("11111011", 4), "00FB"),
        (calc.bin2oct, ("1001", 3), "011"),
        (calc.dec2bin, (9, 4), "1001"),
        (calc.dec2hex, (100, 4), "0064"),
        (calc.dec2oct, (58, 3), "072"),
        (calc.hex2bin, ("F", 8), "00001111"),
        (calc.hex2oct, ("F", 3), "017"),
        (calc.oct2bin, ("3", 3), "011"),
        (calc.oct2hex, ("100", 4), "0040"),
        (calc.dec2bin, (-1, 4), "1111111111"),
        (calc.bin2hex, ("1111111111", 2), "FFFFFFFFFF"),
        (calc.dec2bin, (5, ""), "101"),
        (calc.dec2bin, (5, "4"), "0101"),
    ],
)
def test_base_conversions_places(fn, args, expected):
    assert fn(*args) == expected


@pytest.mark.parametrize(
    ("fn", "args", "expected_code"),
    [
        (calc.dec2bin, (512,), 502),
        (calc.dec2bin, (-513,), 502),
        (calc.dec2bin, (math.inf,), 0),
        (calc.dec2oct, (-math.inf,), 0),
        (calc.dec2hex, (math.inf,), 502),
        (calc.dec2bin, (5, math.inf), 502),
        (calc.dec2bin, ("abc",), 519),
        (calc.dec2hex, ("abc",), 519),
        (calc.dec2bin, (10, 3), 502),  # needs 4 bits
        (calc.dec2bin, (1, 0), 502),
        (calc.dec2bin, (1, 11), 502),
        (calc.dec2bin, (-1, 11), 502),
        (calc.dec2bin, (5, None), 502),
        (calc.dec2bin, (5, "abc"), 502),
        (calc.dec2bin, (5, 2.9999999999999996), 502),
        (calc.bin2dec, ("102",), 502),
        (calc.bin2dec, ("1_0",), 502),
        (calc.hex2dec, (" F",), 502),
        (calc.hex2dec, ("\ufb00",), 502),
        (calc.bin2dec, ("10101010101",), 502),
        (calc.hex2bin, ("200",), 502),  # 512 out of 10-bit signed bin range
    ],
)
def test_base_conversions_errors(fn, args, expected_code):
    assert nan_error_code(fn(*args)) == expected_code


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


def test_rate():
    r = calc.rate(48, -200, 8000)
    assert calc.pmt(r, 48, 8000) == pytest.approx(-200.0, rel=1e-5)
    assert calc.rate(48, -200, 8000, 0, 2) == pytest.approx(calc.rate(48, -200, 8000, 0, 1))
    assert calc.rate(48, -200, 8000, 0, 0, 0) == pytest.approx(0.0077014725, rel=1e-5)
    assert math.isnan(calc.rate(2, 0, 1, -0.25, 0, -2))  # root <= -1.0 rejected (RateIteration)
    # With an explicit guess, ScRate does not retry and Newton from -1 leaves the valid range (Calc: Err:523).
    assert math.isnan(calc.rate(48, -200, 8000, 0, 0, -1))
    # Type-1 spurious root near -1.0: omitted guess retries (ScRate), explicit guess stays NaN.
    assert calc.rate(36, -1261.35, 10000, 0, 1) == pytest.approx(0.14299943, rel=1e-6)
    assert calc.rate(120, -1007.2, 10000, 0, 1) == pytest.approx(0.112, abs=1e-3)
    assert math.isnan(calc.rate(36, -1261.35, 10000, 0, 1, 0.1))
    rng = random.Random(4662)
    pv = 10000.0
    for _idx in range(200):
        n_p = rng.randint(3, 600)
        r0 = rng.uniform(0.0005, 1.0)
        pmt_val = -pv * (1.0 + r0) ** n_p * r0 / ((1.0 + r0) * ((1.0 + r0) ** n_p - 1.0))
        got = calc.rate(n_p, pmt_val, pv, 0, 1)
        assert not math.isnan(got) and got == pytest.approx(r0, rel=1e-6)
    assert nan_error_code(calc.rate(0, -200, 8000)) == 502
