# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.scripting.venv.calc_functions_a_c."""

from __future__ import annotations

import datetime as dt
import math
import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_util import CalcText, DIV0_NAN, NA_NAN, nan_error_code


def test_address():
    assert calc.address(1, 1) == "$A$1"
    assert calc.address(1, 1, 2) == "A$1"
    assert calc.address(1, 1, 3) == "$A1"
    assert calc.address(1, 1, 4) == "A1"
    assert calc.address(2, 3, 4) == "C2"
    assert calc.address(2, 3, 1, False) == "R2C3"
    assert calc.address(2, 3, 1, 0) == "R2C3"
    # Single quotes in sheet name are escaped as ''
    assert calc.address(1, 1, 1, True, "Sheet1") == "'Sheet1'!$A$1"
    assert calc.address(5, 6, 4, 1, "My Sheet") == "'My Sheet'!F5"
    assert calc.address(1, 1, 1, True, "Sheet's") == "'Sheet''s'!$A$1"

    # Out of bounds abs_num (must be 1..4)
    assert calc.address(1, 1, 0) == "#VALUE!"
    assert calc.address(1, 1, 5) == "#VALUE!"
    assert calc.address(0, 1, 1) == "#VALUE!"
    assert calc.address(1, 0, 1) == "#VALUE!"
    assert calc.address("invalid", 1) == "#VALUE!"


def test_aggregate_stubs_and_bools():
    # Functions 1..13 should work
    res = calc.aggregate(1, 4, [1.0, 2.0, 3.0])  # AVERAGE
    assert res == 2.0

    # Booleans in array should be ignored, not treated as 1 or 0
    res_bool = calc.aggregate(1, 4, [1.0, 2.0, True, False, 3.0])
    assert res_bool == 2.0

    # Functions 14..19 need k and are not implemented; ValueError shows #VALUE!.
    for fn in range(14, 20):
        with pytest.raises(ValueError):
            calc.aggregate(fn, 4, [1, 2, 3])

    import warnings

    assert calc.aggregate(2, 4, [True, 1.0]) == 1.0
    assert calc.aggregate(3, 4, [True]) == 1.0
    assert calc.aggregate(3, 4, [True, False, ""]) == 2.0
    assert calc.aggregate(3, 4, [True, float("nan")]) == 2.0
    assert calc.aggregate(4, 4, []) == 0.0
    assert calc.aggregate(4, 4, ["a", "b"]) == 0.0
    assert calc.aggregate(5, 6, [float("nan")]) == 0.0
    assert calc.aggregate(8, 4, [4.0]) == 0.0
    assert calc.aggregate(11, 4, [4.0]) == 0.0
    assert calc.aggregate(13, 4, [1.0, 2.0, 2.0, 3.0]) == 2.0
    assert calc.aggregate(13, 4, [2.0, 2.0, 1.0, 1.0]) == 1.0
    assert calc.aggregate(13, 4, [1.0, 2.0, 3.0]) == "#VALUE!"
    # Bools are dropped before MODE. Two TRUEs and one 2 are not a mode.
    assert calc.aggregate(13, 4, [True, True, 2.0]) == "#VALUE!"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert math.isnan(calc.aggregate(8, 4, []))
        assert math.isnan(calc.aggregate(11, 4, []))
        assert math.isnan(calc.aggregate(12, 4, []))
    assert not any(issubclass(item.category, RuntimeWarning) for item in caught)


def test_areas():
    assert calc.areas("A1:B2") == 1.0
    assert calc.areas([[1, 2], [3, 4]]) == 1.0
    assert calc.areas([[[1, 2]], [[3, 4]]]) == 2.0


def test_amordegrc_rounds_half_away_from_zero():
    # rate 0.5, life under 3 years, coefficient 1. A one-year 30/360 span
    # makes the first term exactly 0.5. Python round(0.5) is 0.
    # GetAmordegrc uses rtl::math::round, which is 1.
    purch = float(dt.date(2020, 1, 1).toordinal() - 693594)
    first = float(dt.date(2021, 1, 1).toordinal() - 693594)
    assert calc.amordegrc(1.0, purch, first, 0, 0, 0.5, 0) == 1.0


def test_accrint_and_accrintm():
    # Valid ACCRINT: issue=40000, first_interest=40180, settlement=40090, rate=0.1, par=1000, freq=2, basis=0
    val = calc.accrint(40000, 40180, 40090, 0.1, 1000, 2, 0)
    assert not math.isnan(val) and val > 0

    # ACCRINT validation
    assert math.isnan(calc.accrint(40000, 40180, 40090, -0.05, 1000, 2))  # rate <= 0
    assert math.isnan(calc.accrint(40000, 40180, 40090, 0.1, -1000, 2))  # par <= 0
    assert math.isnan(calc.accrint(40000, 40180, 40090, 0.1, 1000, 3))  # freq not 1, 2, 4
    assert math.isnan(calc.accrint(40000, 40180, 40090, 0.1, 1000, 2, 5))  # basis > 4
    assert math.isnan(calc.accrint(40100, 40180, 40090, 0.1, 1000, 2))  # issue >= settlement

    # Valid ACCRINTM
    val_m = calc.accrintm(40000, 40180, 0.1, 1000, 0)
    assert not math.isnan(val_m) and val_m > 0

    # ACCRINTM validation
    assert math.isnan(calc.accrintm(40000, 40180, -0.05, 1000))
    assert math.isnan(calc.accrintm(40000, 40180, 0.1, -1000))
    assert math.isnan(calc.accrintm(40180, 40000, 0.1, 1000))
    assert math.isnan(calc.accrintm(40000, 40180, 0.1, 1000, 5))
    with pytest.raises(ValueError):
        calc.accrint("bad", 40180, 40090, 0.1, 1000, 2)


def test_amordegrc_and_amorlinc():
    # Valid AMORLINC: cost=1000, purchased=40000, first_period=40100, salvage=100, period=1, rate=0.15, basis=0
    dep_linc = calc.amorlinc(1000, 40000, 40100, 100, 1, 0.15, 0)
    assert not math.isnan(dep_linc) and dep_linc >= 0

    # AMORLINC validation
    assert math.isnan(calc.amorlinc(-1000, 40000, 40100, 100, 1, 0.15))  # cost <= 0
    assert math.isnan(calc.amorlinc(1000, 40000, 40100, -100, 1, 0.15))  # salvage < 0
    assert math.isnan(calc.amorlinc(1000, 40000, 40100, 1200, 1, 0.15))  # salvage > cost
    assert math.isnan(calc.amorlinc(1000, 40000, 40100, 100, 1, -0.15))  # rate <= 0
    assert math.isnan(calc.amorlinc(1000, 40200, 40100, 100, 1, 0.15))  # date_purchased > first_period
    assert math.isnan(calc.amorlinc(1000, 40000, 40100, 100, -1, 0.15))  # period < 0
    assert math.isnan(calc.amorlinc(1000, 40000, 40100, 100, 1, 0.15, 5))  # basis > 4

    # Valid AMORDEGRC
    dep_degrc = calc.amordegrc(1000, 40000, 40100, 100, 1, 0.15, 0)
    assert not math.isnan(dep_degrc) and dep_degrc >= 0

    # AMORDEGRC validation
    assert math.isnan(calc.amordegrc(-1000, 40000, 40100, 100, 1, 0.15))
    assert math.isnan(calc.amordegrc(1000, 40000, 40100, -100, 1, 0.15))
    assert math.isnan(calc.amordegrc(1000, 40000, 40100, 1200, 1, 0.15))
    assert math.isnan(calc.amordegrc(1000, 40000, 40100, 100, 1, -0.15))
    assert math.isnan(calc.amordegrc(1000, 40000, 40100, 100, 1, 0.15, 5))


def test_averageifs():
    # Valid AVERAGEIFS
    res = calc.averageifs([10, 20, 30], [1, 2, 3], ">1", ["a", "b", "c"], "<>a")
    assert res == 25.0

    # Mismatched length between avg_range and criteria_range returns #VALUE!
    assert calc.averageifs([10, 20], [1, 2, 3], ">1") == "#VALUE!"
    # Mismatched length between criteria ranges returns #VALUE!
    assert calc.averageifs([10, 20, 30], [1, 2, 3], ">1", ["a", "b"], "<>a") == "#VALUE!"


def test_betadist_and_betainv():
    # BETADIST legacy signature has no cumulative parameter: (x, alpha, beta, [A], [B])
    val = calc.betadist(0.5, 2, 3)
    assert not math.isnan(val) and 0 <= val <= 1

    # Bounds [A, B]
    val_ab = calc.betadist(2.0, 2, 3, 1.0, 3.0)
    assert abs(val_ab - val) < 1e-6

    # Validation
    assert math.isnan(calc.betadist(0.5, 0, 3))  # alpha <= 0
    assert math.isnan(calc.betadist(0.5, 2, 0))  # beta <= 0
    assert math.isnan(calc.betadist(0.5, 2, 3, 5, 2))  # A >= B
    assert math.isnan(calc.betadist(0.5, 2, 3, 1, 2))  # x < A
    assert math.isnan(calc.betadist(2.5, 2, 3, 1, 2))  # x > B

    # BETAINV validation
    inv = calc.betainv(0.5, 2, 3)
    assert not math.isnan(inv)
    assert math.isnan(calc.betainv(-0.1, 2, 3))  # p < 0
    assert math.isnan(calc.betainv(1.1, 2, 3))  # p > 1
    assert math.isnan(calc.betainv(0.5, -2, 3))  # alpha <= 0
    assert math.isnan(calc.betainv(0.5, 2, -3))  # beta <= 0
    assert math.isnan(calc.betainv(0.5, 2, 3, 5, 2))  # A >= B


def test_binomdist():
    # BINOMDIST(number_s, trials, probability_s, cumulative)
    p_exact = calc.binomdist(6, 10, 0.5, False)
    assert 0 < p_exact < 1
    p_cum = calc.binomdist(6, 10, 0.5, True)
    assert p_exact < p_cum <= 1

    # Validation
    assert math.isnan(calc.binomdist(11, 10, 0.5, False))  # k > n
    assert math.isnan(calc.binomdist(-1, 10, 0.5, False))  # k < 0
    assert math.isnan(calc.binomdist(5, -1, 0.5, False))  # n < 0
    assert math.isnan(calc.binomdist(5, 10, -0.1, False))  # p < 0
    assert math.isnan(calc.binomdist(5, 10, 1.1, False))  # p > 1


def test_choose_bounds():
    assert calc.choose(1, "first", "second", "third") == "first"
    assert calc.choose(3, "first", "second", "third") == "third"

    # Out of bounds returns NaN
    assert math.isnan(calc.choose(0, "a", "b"))
    assert math.isnan(calc.choose(3, "a", "b"))
    assert math.isnan(calc.choose(-1, "a", "b"))
    with pytest.raises(OverflowError):
        calc.choose(float("inf"), "a", "b")


def test_complex():
    assert calc.complex(2, 3) == "2+3i"
    assert calc.complex(2, -3) == "2-3i"
    assert calc.complex(2, 3, "j") == "2+3j"
    assert calc.complex(2, -3, "j") == "2-3j"
    assert calc.complex(0, 1) == "i"
    assert calc.complex(0, -1) == "-i"
    assert calc.complex(5, 0) == "5"

    # Suffix not "i" or "j" returns #VALUE!
    assert calc.complex(1, 2, "k") == "#VALUE!"
    assert calc.complex(1, 2, "") == "#VALUE!"


def test_confidence():
    # CONFIDENCE(alpha, standard_dev, size)
    val = calc.confidence(0.05, 2.5, 50)
    assert not math.isnan(val) and val > 0

    # Validation
    assert math.isnan(calc.confidence(0.0, 2.5, 50))  # alpha <= 0
    assert math.isnan(calc.confidence(1.0, 2.5, 50))  # alpha >= 1
    assert math.isnan(calc.confidence(0.05, 0.0, 50))  # stddev <= 0
    assert math.isnan(calc.confidence(0.05, -2.5, 50))  # stddev < 0
    assert math.isnan(calc.confidence(0.05, 2.5, 0))  # size < 1


def test_countifs():
    assert calc.countifs([1, 2, 3, 4], ">1", ["a", "b", "c", "d"], "<>a") == 3.0

    # Mismatched lengths return #VALUE!
    assert calc.countifs([1, 2, 3], ">0", [1, 2], ">0") == "#VALUE!"
    # Calc COUNTIFS needs at least one range/criterion pair.
    assert calc.countifs() == "#VALUE!"
    assert calc.countifs([1, 2, 3]) == "#VALUE!"  # Odd args


def test_coupon_functions():
    # Settlement=43831 (2020-01-01), Maturity=43983 (2020-06-01), freq=2, basis=0
    # Next coupon date
    ncd = calc.coupncd(43831, 43983, 2, 0)
    assert ncd == 43983.0

    # Prev coupon date
    pcd = calc.couppcd(43831, 43983, 2, 0)
    assert pcd == 43800.0

    # Number of coupons
    assert calc.coupnum(43831, 43983, 2, 0) == 1.0

    # Days in period
    assert calc.coupdays(43831, 43983, 2, 0) == 180.0

    # Days from beginning to settlement (30/360 NASD basis=0 gives 30.0 days for 1 month)
    assert calc.coupdaybs(43831, 43983, 2, 0) == 30.0

    # Days from settlement to next coupon (180 - 30 = 150.0)
    assert calc.coupdaysnc(43831, 43983, 2, 0) == 150.0

    # Frequency validation: freq not in (1, 2, 4) returns NaN
    assert math.isnan(calc.coupnum(43831, 43983, 3, 0))
    assert math.isnan(calc.coupnum(43831, 43983, 1e9, 0))
    assert math.isnan(calc.coupdays(43831, 43983, 5, 0))

    # Settlement >= maturity returns NaN
    assert math.isnan(calc.coupnum(43983, 43831, 2, 0))
    assert math.isnan(calc.couppcd(43983, 43983, 2, 0))

    # Basis validation
    assert math.isnan(calc.coupdays(43831, 43983, 2, 5))
    assert math.isnan(calc.coupdays(43831, 43983, 2, -1))


def test_csch():
    with pytest.raises(ZeroDivisionError):
        calc.csch(0)
    # csch of large number overflows sinh, catches OverflowError and returns 0.0
    assert calc.csch(1000) == 0.0
    assert calc.csch(-1000) == 0.0
    assert math.isnan(calc.csch(float("inf")))
    assert math.isnan(calc.csch(float("-inf")))


def test_cumipmt_and_cumprinc():
    # CUMIPMT(rate, nper, pv, start_period, end_period, type)
    ipmt = calc.cumipmt(0.05 / 12, 60, 10000, 1, 12, 0)
    assert not math.isnan(ipmt) and ipmt < 0

    princ = calc.cumprinc(0.05 / 12, 60, 10000, 1, 12, 0)
    assert not math.isnan(princ) and princ < 0

    # Rate <= 0 must return NaN
    assert math.isnan(calc.cumipmt(0.0, 60, 10000, 1, 12, 0))
    assert math.isnan(calc.cumipmt(-0.05, 60, 10000, 1, 12, 0))
    assert math.isnan(calc.cumprinc(0.0, 60, 10000, 1, 12, 0))
    assert math.isnan(calc.cumprinc(-0.05, 60, 10000, 1, 12, 0))

    # Bounds validation
    assert math.isnan(calc.cumipmt(0.05, 0, 10000, 1, 1, 0))  # nper <= 0
    assert math.isnan(calc.cumipmt(0.05, 60, -10000, 1, 1, 0))  # pv <= 0
    assert math.isnan(calc.cumipmt(0.05, 60, 10000, 0, 1, 0))  # start < 1
    assert math.isnan(calc.cumipmt(0.05, 60, 10000, 5, 2, 0))  # end < start
    assert math.isnan(calc.cumipmt(0.05, 60, 10000, 1, 61, 0))  # end > nper
    assert math.isnan(calc.cumipmt(0.05, 60, 10000, 1, 12, 2))  # type not in (0, 1)

    # Type 1 (beginning-of-period) and huge nper (must not OOM via unbounded np.arange)
    ipmt_t1 = calc.cumipmt(0.05 / 12, 60, 10000, 1, 12, 1)
    princ_t1 = calc.cumprinc(0.05 / 12, 60, 10000, 1, 12, 1)
    assert math.isclose(ipmt_t1, -415.59718585758776, rel_tol=1e-9)
    assert math.isclose(princ_t1, -1839.5543865387463, rel_tol=1e-9)
    huge_princ = calc.cumprinc(1e-12, 1e12, 1000.0, 1, 1e12, 0)
    assert math.isclose(huge_princ, -1000.0, rel_tol=1e-4)

    # Small per-period rates (1e-6 and 1e-9), starting at 1 and >1, for both types
    assert math.isclose(calc.cumipmt(1e-6, 360, 250000, 1, 12, 0), -2.954174740504027, abs_tol=1e-11)
    assert math.isclose(calc.cumipmt(1e-6, 360, 250000, 1, 12, 1), -2.7041720363319914, abs_tol=1e-11)
    assert math.isclose(calc.cumipmt(1e-6, 360, 250000, 13, 24, 0), -2.8541915896151426, abs_tol=1e-11)
    assert math.isclose(calc.cumipmt(1e-6, 360, 250000, 13, 24, 1), -2.854188735426408, abs_tol=1e-11)
    assert math.isclose(calc.cumipmt(1e-9, 60, 10000, 1, 12, 0), -0.00010900000032566539, abs_tol=1e-11)
    assert math.isclose(calc.cumipmt(1e-9, 60, 10000, 1, 12, 1), -9.900000022666539e-05, abs_tol=1e-11)
    assert math.isclose(calc.cumipmt(1e-9, 60, 10000, 13, 24, 0), -8.500000074014862e-05, abs_tol=1e-11)
    assert math.isclose(calc.cumipmt(1e-9, 60, 10000, 13, 24, 1), -8.50000006551486e-05, abs_tol=1e-11)


def test_besselk_bessely_reject_negative_order():
    import scipy.special

    assert math.isnan(calc.besselk(1.0, -1))
    assert math.isnan(calc.bessely(1.0, -1))
    # int(float(-1.9)) is -1. Truncation stays toward zero, then the sign check runs.
    assert math.isnan(calc.besselk(1.0, -1.9))
    assert math.isnan(calc.besselk(0.0, 0))
    assert math.isnan(calc.bessely(-1.0, 0))
    assert math.isclose(calc.besselk(1.0, 1), float(scipy.special.kn(1, 1.0)))
    assert math.isclose(calc.bessely(1.0, 1), float(scipy.special.yn(1, 1.0)))


def test_bessel_returns_nan_when_scipy_missing(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "scipy.special", None)
    assert math.isnan(calc.besseli(1.5, 1))
    assert math.isnan(calc.besselj(1.5, 1))
    assert math.isnan(calc.besselk(1.5, 1))


def test_code_empty_string_is_zero():
    # ScCode pushes 0 for empty text and blank cells. Do not follow Excel's #VALUE!.
    assert calc.code("") == 0.0
    assert calc.code("A") == 65.0
    assert calc.code(None) == 0.0


def test_trig_errors_propagate():
    with pytest.raises(ValueError):
        calc.acot("x")
    with pytest.raises(ValueError):
        calc.acoth("x")
    with pytest.raises(ValueError):
        calc.sec("x")
    with pytest.raises(ValueError):
        calc.sech("x")
    with pytest.raises(ValueError):
        calc.cot("x")
    with pytest.raises(TypeError):
        calc.sec(None)
    with pytest.raises(TypeError):
        calc.sech(None)
    with pytest.raises(TypeError):
        calc.cot(None)
    for fn in (calc.sec, calc.sech, calc.cot, calc.csc, calc.coth, calc.csch):
        assert math.isnan(fn(float("inf")))
        assert math.isnan(fn(float("-inf")))
    assert math.isnan(calc.acoth(1))
    assert math.isnan(calc.acoth(0.5))
    with pytest.raises(ZeroDivisionError):
        calc.cot(0)
    with pytest.raises(ZeroDivisionError):
        calc.coth(0)
    with pytest.raises(ZeroDivisionError):
        calc.csc(0)


def test_oracle_averageif_averageifs_table():
    """Oracle tests for AVERAGEIF and AVERAGEIFS from documentation."""
    # AVERAGEIF single condition
    props = [100000, 200000, 300000, 400000]
    assert calc.averageif(props, ">250000") == 350000.0

    vals = [1000, 2000, 3000, 4000]
    commissions = [70, 140, 210, 280]
    assert calc.averageif(vals, "<2500", commissions) == 105.0

    # AVERAGEIFS multiple conditions
    avg_range = [10, 20, 30, 40]
    cr1 = [1, 2, 3, 4]
    cr2 = ["a", "b", "b", "b"]
    assert calc.averageifs(avg_range, cr1, ">1", cr2, "b") == 30.0


def test_oracle_binomdist_table():
    """Oracle tests for BINOMDIST against Excel reference documentation."""
    cases = [
        # (number_s, trials, probability_s, cumulative, expected)
        (6, 10, 0.5, False, 0.205078125),
        (6, 10, 0.5, True, 0.828125),
        (0, 1, 0.5, False, 0.5),
        (1, 1, 0.5, True, 1.0),
        (0, 10, 0.5, False, 0.0009765625),
    ]
    for k, n, p, cum, expected in cases:
        assert math.isclose(calc.binomdist(k, n, p, cum), expected, rel_tol=1e-7)


def test_oracle_coup_functions_table():
    """Oracle tests for COUP* functions using standard bond schedule parameters."""
    s = 39077  # 2007-01-25
    m = 41228  # 2012-11-15
    freq = 2
    basis = 1  # Actual/actual

    assert calc.coupdaybs(s, m, freq, basis) == 41.0
    assert calc.coupdays(s, m, freq, basis) == 181.0
    assert calc.coupdaysnc(s, m, freq, basis) == 140.0
    assert calc.coupncd(s, m, freq, basis) == 39217.0
    assert calc.coupnum(s, m, freq, basis) == 12.0
    assert calc.couppcd(s, m, freq, basis) == 39036.0

    # Basis 0 (US 30/360)
    assert calc.coupdays(s, m, freq, 0) == 180.0
    assert calc.coupnum(s, m, freq, 0) == 12.0


@pytest.mark.parametrize(
    ("fn_name", "args", "exc_type"),
    [
        ("betadist", ("x", 2, 3), ValueError),
        ("betainv", (0.5, "a", 3), ValueError),
        ("binomdist", (3, 10, 0.5, "abc"), ValueError),
        ("binomdist", ("x", 10, 0.5, 1), ValueError),
        ("chidist", ("abc", 3), ValueError),
        ("chidist", (1, ""), ValueError),
        ("chidist", (None, 3), TypeError),
        ("chidist", (1, float("inf")), OverflowError),
        ("chiinv", ("x", 3), ValueError),
        ("confidence", (0.05, "s", 50), ValueError),
        ("confidence", (0.05, 1, float("inf")), OverflowError),
        ("critbinom", ("t", 0.5, 0.5), ValueError),
    ],
)
def test_a_c_distribution_bad_argument_raises(fn_name: str, args: tuple[object, ...], exc_type: type[BaseException]) -> None:
    with pytest.raises(exc_type):
        getattr(calc, fn_name)(*args)


def test_binomdist_and_critbinom_counts_above_int64():
    # scipy.stats rejects a Python int above int64; the count is passed as a float.
    assert calc.binomdist(0, 1e20, 0.5, False) == 0.0
    assert calc.binomdist(1e20, 1e20, 0.5, True) == 1.0
    # Calc returns about 5e19 here. scipy gives NaN for a count this size.
    got = calc.critbinom(1e20, 0.5, 0.5)
    assert math.isnan(got) and nan_error_code(got) == 0


def test_binomdist_blank_flag_is_mass_function():
    # ScBinomDist reads the flag with GetBool; a blank is 0, the mass function.
    assert calc.binomdist(3, 10, 0.5, "") == calc.binomdist(3, 10, 0.5, False)


def test_a_c_approx_floor_counts_and_df():
    assert math.isnan(calc.binomdist(-0.5, 2, 0.5, 0))
    assert math.isnan(calc.binomdist(1, -0.5, 0.5, 0))
    assert math.isnan(calc.combin(5, -0.5))
    assert math.isnan(calc.combin(-0.5, 0))
    assert math.isnan(calc.combina(5, -0.5))
    assert math.isnan(calc.critbinom(-0.5, 0.5, 0.5))

    assert math.isclose(calc.binomdist(2.9999999999999996, 3, 0.5, 0), 0.125)
    assert calc.combin(0.29 * 100, 1) == 29
    assert calc.combina(0.29 * 100, 1) == 29
    assert calc.critbinom(0.29 * 100, 0.5, 1) == 29
    assert calc.critbinom("10.9", 0.5, 0.5) == calc.critbinom(10, 0.5, 0.5)

    assert calc.chidist(5.0, 0.29 * 100) == calc.chidist(5.0, 29)
    assert calc.chiinv(0.5, 0.29 * 100) == calc.chiinv(0.5, 29)
    assert calc.confidence(0.05, 2.0, 0.29 * 100) == calc.confidence(0.05, 2.0, 29)
    assert calc.cumipmt(0.01, 30, 1000, 1, 0.29 * 100, 0) == calc.cumipmt(0.01, 30, 1000, 1, 29, 0)
    assert calc.cumipmt(0.01, 30, 1000, 0.9999999999999999, 5, 0) == calc.cumipmt(0.01, 30, 1000, 1, 5, 0)


def test_aggregate_error_codes_and_count_modes():
    assert calc.aggregate(9, 4, [1, "#DIV/0!", 3, "#N/A"]) == "#DIV/0!"
    assert calc.aggregate(4, 4, [1, "#DIV/0!", 3, "#N/A"]) == "#DIV/0!"
    res = calc.aggregate(9, 4, [1, DIV0_NAN, 3])
    assert isinstance(res, float) and math.isnan(res) and nan_error_code(res) == 532
    assert calc.aggregate(4, 4, [1, "#DIV/0!"], ["#N/A"]) == "#N/A"
    erred = [1, "#DIV/0!", 3, "#N/A", 5, 6]
    assert calc.aggregate(2, 0, erred) == 4.0
    assert calc.aggregate(2, 4, erred) == 4.0
    assert calc.aggregate(2, 6, erred) == 4.0
    assert calc.aggregate(3, 0, erred) == 6.0
    assert calc.aggregate(3, 4, erred) == 6.0
    assert calc.aggregate(3, 6, erred) == 4.0


def test_criteria_errors_averageif_no_match_and_choose_index_error():
    assert nan_error_code(calc.countif([1, 2, 3], NA_NAN)) == 0x7FFF
    assert calc.countif([1, 2, 3], CalcRange([["#DIV/0!"]])) == "#DIV/0!"
    assert calc.sumif([1, 2, 3], CalcRange([["#DIV/0!"]])) == "#DIV/0!"
    assert calc.averageif([1, 2, 3], CalcRange([["#DIV/0!"]])) == "#DIV/0!"
    assert calc.countifs([1, 2], CalcRange([["#DIV/0!"]]), [1, 2], CalcRange([["#N/A"]])) == "#N/A"
    assert calc.sumifs(["#DIV/0!", 2], [1, 2], CalcRange([["#N/A"]])) == "#N/A"
    assert calc.averageifs(["#DIV/0!", 2], [1, 2], CalcRange([["#N/A"]])) == "#N/A"

    assert calc.countif(["#N/A"], "#N/A") == 1.0
    assert calc.countif([1, 2, 3, 4], CalcRange([[">2"]])) == 2.0
    assert calc.countif(CalcRange([["a\nc"]]), "a*c") == 1

    avg_miss = calc.averageif(["a", "b"], "a", ["a", "b"])
    assert math.isnan(avg_miss) and nan_error_code(avg_miss) == 532
    avg_ifs_miss = calc.averageifs([1, 2], [1, 2], ">99")
    assert math.isnan(avg_ifs_miss) and nan_error_code(avg_ifs_miss) == 532

    assert calc.choose("#DIV/0!", 10, 20) == "#DIV/0!"
    assert calc.choose(1, 5, "#DIV/0!") == 5
    assert nan_error_code(calc.choose(NA_NAN, 10, 20)) == 0x7FFF


@pytest.mark.timeout(5)
def test_amordegrc_huge_period_stops_at_zero_write_off():
    assert calc.amordegrc(2400, 39679, 39813, 0, 10**9, 0.15, 1) == 0.0


def test_amor_non_finite_inputs_are_nan():
    assert math.isnan(calc.amordegrc(float("inf"), 39679, 39813, 0, 1, 0.15, 1))
    assert math.isnan(calc.amorlinc(2400, 39679, 39813, 300, float("inf"), 0.15, 1))


def test_accrint_blank_frequency_is_rejected():
    assert math.isnan(calc.accrint(40000, 40100, 40200, 0.1, 1000, None, 0))
    assert math.isnan(calc.accrint(40000, 40100, 40200, 0.1, 1000, CalcRange([[None]]), 0))
    assert math.isclose(calc.accrintm(40000, 40200, 0.1, 1000, 0), 54.44444444444444, rel_tol=1e-9)


def test_averageifs_plain_nan_blank():
    # Plain NaN (100+ cell blank) is skipped, while coded Err NaN propagates.
    assert calc.averageifs([float("nan"), 4.0], ["x", "x"], "x") == 4.0
    err_nan = calc.averageifs([1.0, DIV0_NAN], ["x", "x"], "x")
    assert isinstance(err_nan, float) and nan_error_code(err_nan) == 532
def test_choosecols_chooserows():
    grid = [[1, 2, 3], [4, 5, 6], [7, 8, 9]]
    cr = CalcRange([[1, 2], [3, 4]])
    assert calc.choosecols(grid, 3, -3) == [[3, 1], [6, 4], [9, 7]]
    assert calc.choosecols(cr, CalcRange([[2], [1]])) == [[2, 1], [4, 3]]
    assert calc.chooserows(grid, -1, 1) == [[7, 8, 9], [1, 2, 3]]
    assert nan_error_code(calc.choosecols(grid, 0)) == 504
    assert nan_error_code(calc.chooserows(grid, 4)) == 504
    assert nan_error_code(calc.choosecols(grid, NA_NAN)) == 0x7FFF
    assert nan_error_code(calc.choosecols(grid, NA_NAN, "#DIV/0!")) == 0x7FFF
    assert nan_error_code(calc.choosecols(grid, 0, NA_NAN)) == 504
    assert nan_error_code(calc.choosecols(grid, "x")) == 504
    assert nan_error_code(calc.choosecols(grid, [1] * 2_000_000)) == 519
    assert nan_error_code(calc.choosecols(grid, np.array([[1.0, np.nan]]))) == 504
    assert calc.choosecols(grid, [[1, 3], [2, 1]]) == [[1, 2, 3, 1], [4, 5, 6, 4], [7, 8, 9, 7]]
    assert nan_error_code(calc.choosecols([], 1)) == 502
    assert nan_error_code(calc.chooserows([], 1)) == 502


def test_and_skips_text_and_blanks_in_ranges():
    assert calc.and_(True, 1, -2.5) is True
    assert calc.and_(True, 0) is False
    assert calc.and_(CalcRange([[1.0], [None], ["text"]])) is True
    assert calc.and_([1, "x", 0]) is False
    assert calc.and_("x") == "#VALUE!"
    assert calc.and_([None, "x"]) == "#VALUE!"
    assert calc.and_([1, "#N/A"]) == "#N/A"
    assert calc.and_(np.array([[True, True], [True, False]])) is False


def test_and_skips_plain_nan_blanks_and_rejects_infinity():
    # Numeric ranges of 100+ cells send blanks as plain NaN; a coded NaN is still an error.
    assert calc.and_(CalcRange([[1.0], [float("nan")], [1.0]])) is True
    assert nan_error_code(calc.and_([1.0, DIV0_NAN])) == nan_error_code(DIV0_NAN)
    assert math.isnan(calc.and_(float("nan")))
    assert math.isnan(calc.and_(float("inf")))
    # A computed NaN, a one-cell range NaN, and quoted error text are not blanks.
    assert math.isnan(calc.and_(np.array([math.nan, 2.0])))
    assert math.isnan(calc.and_(CalcRange([[math.nan]]), True))
    assert calc.and_(CalcText("#N/A")) == "#VALUE!"


def test_compare_follows_calc_for_blanks_text_and_errors():
    assert calc.compare(None, "=", 0) is True
    assert calc.compare(None, "=", "") is True
    assert calc.compare(None, "<", "a") is True
    assert calc.compare("ABC", "=", "abc") is True
    assert calc.compare("a", ">", 1e300) is True
    assert calc.compare(True, "=", 1) is True
    assert calc.compare(0.1 + 0.2, "=", 0.3) is True
    assert calc.compare("#DIV/0!", "=", 1) == "#DIV/0!"
    grid = CalcRange([[None, 2.0], ["x", float("nan")]])
    out = calc.compare(grid, "<=", 0)
    assert out.dtype == bool
    # A plain NaN in a range is a blank.
    assert out.tolist() == [[True, False], [False, True]]
    mixed = calc.compare(np.array([1.0, "#N/A"], dtype=object), ">", 0)
    assert mixed.tolist() == [True, "#N/A"]


def test_arith_cells_counts_blanks_as_zero():
    out = calc.arith_cells(CalcRange([[1.0, None], [True, float("nan")]]))
    assert out.dtype == float
    assert out.tolist() == [[1.0, 0.0], [1.0, 0.0]]
    assert calc.arith_cells(CalcRange([[None]])) == 0.0
    # Text is #VALUE! in Calc array arithmetic; an object array would make 2 * "x" into "xx".
    text = calc.arith_cells(CalcRange([["x", None]]))
    assert nan_error_code(text[0][0]) == 519 and text[0][1] == 0.0
    assert nan_error_code((2 * text)[0][0]) == 519
    # An error token keeps its code; an object array (a trimmed reference) is converted too.
    tokens = calc.arith_cells(CalcRange([["#DIV/0!"], ["#N/A"], ["Err:504"]]))
    assert [nan_error_code(v) for v in tokens.ravel()] == [532, 0x7FFF, 504]
    assert calc.arith_cells(np.array([1.0, None, "x"], dtype=object))[:2].tolist() == [1.0, 0.0]
    assert calc.arith_cells(5.0) == 5.0


def test_cellwise_applies_one_cell_tests_per_cell():
    grid = CalcRange([[None, ""], [3.0, "t"]])
    assert calc.cellwise(calc.isblank, grid).tolist() == [[True, False], [False, False]]
    assert calc.cellwise(calc.isnumber, grid).tolist() == [[False, False], [True, False]]
    assert calc.cellwise(calc.istext, grid).tolist() == [[False, True], [False, True]]
    assert calc.cellwise(calc.isnumber, 4.0) is True


def test_compare_list_tuple_and_single_element_arrays():
    seq_cmp = calc.compare(calc.sequence(3), ">", 1)
    assert seq_cmp.dtype == bool
    assert seq_cmp.tolist() == [[False], [True], [True]]

    two_lists = calc.compare([1, 2, 3], "<=", [1, 1, 4])
    assert two_lists.dtype == bool
    assert two_lists.tolist() == [True, False, True]

    stacked = calc.vstack([[1, 2]], [[3, 4]])
    assert calc.compare(stacked, ">=", 3).tolist() == [[False, False], [True, True]]

    filtered = calc.filter([[1], [5], [2]], [True, True, False])
    assert calc.compare(filtered, ">", 2).tolist() == [[False], [True]]

    tup = calc.compare((1, 2, 3), ">", 1)
    assert tup.dtype == bool
    assert tup.tolist() == [False, True, True]

    assert calc.compare([5], "=", 5) is True
    assert calc.compare([[5]], ">", 3) is True
    assert calc.compare(np.array([5]), "=", 5) is True
    assert calc.compare([1], "<", [1, 2, 3]).tolist() == [False, True, True]
    assert calc.compare([], ">", 1).tolist() == []


@pytest.mark.parametrize(
    ("values", "criterion", "expected"),
    [
        # Calc reads a criterion with its number formatter: a date, a grouped number, a percent.
        pytest.param([40664.0, 40665.0, 40666.0, 40667.0], "<5/3/2011", 2.0, id="date"),
        pytest.param([0.01, 0.02, 6.0], "<=0,005", 2.0, id="grouped_number"),
        pytest.param([0.4, 0.5, 0.6], ">=50%", 2.0, id="percent"),
        pytest.param([1.0, 2.0], ">0 ", 2.0, id="trailing_space"),
    ],
)
def test_countif_reads_criterion_numbers_like_calc(values, criterion, expected):
    assert calc.countif(values, criterion) == expected
    assert calc.countifs(values, criterion) == expected


def test_choose_reads_a_text_index_like_calc():
    # A cell holding the text TRUE stays text at the bridge; CHOOSE reads it as 1, as Calc does.
    assert calc.choose("TRUE", 10, 20) == 10
    assert calc.choose("2", 10, 20) == 20


def test_covar_and_pearson_skipped_pairs():
    # Population covariance and correlation skip blanks, text, numeric text, and quoted error text.
    x = CalcRange([[1], [None], [3], [4]])
    y = CalcRange([[2], [4], [5], [9]])
    assert calc.covar(x, y) == pytest.approx(31.0 / 9.0)
    assert calc.pearson(x, y) == pytest.approx(0.96312313730186)

    assert calc.covar([1, "2", 3, 4], [2, 4, 5, 9]) == pytest.approx(31.0 / 9.0)
    assert calc.pearson([1, "2", 3, 4], [2, 4, 5, 9]) == pytest.approx(0.96312313730186)

    assert calc.covar([1, CalcText("#N/A"), 3, 4], [2, 4, 5, 9]) == pytest.approx(31.0 / 9.0)
    assert calc.pearson([1, CalcText("#N/A"), 3, 4], [2, 4, 5, 9]) == pytest.approx(0.96312313730186)

    # Logical values count as 1/0.
    assert calc.covar([1, True, 3, 4], [2, 4, 5, 9]) == pytest.approx(3.0)
    assert calc.pearson([1, True, 3, 4], [2, 4, 5, 9]) == pytest.approx(0.9058216273156766)


def test_covar_and_pearson_shapes():
    # 2-D matching shapes work; mismatched shapes with the same element count are Err:502.
    grid = CalcRange([[1, 2], [3, 4]])
    assert calc.covar(grid, grid) == pytest.approx(1.25)
    assert calc.pearson(grid, grid) == pytest.approx(1.0)
    mismatch = calc.covar(grid, CalcRange([[1], [2], [3], [4]]))
    assert math.isnan(mismatch) and nan_error_code(mismatch) == 502


def test_covar_and_pearson_error_propagation():
    # Range errors: skipped beside blank/text; earlier pair wins; arg2 wins on same cell.
    assert calc.covar([1, DIV0_NAN, 3, 4], [2, None, 5, 9]) == pytest.approx(31.0 / 9.0)
    assert calc.pearson([1, "#DIV/0!", 3, 4], [2, "hi", 5, 9]) == pytest.approx(0.96312313730186)
    earlier = calc.covar([1, DIV0_NAN, 3, 4], [2, 4, NA_NAN, 9])
    assert math.isnan(earlier) and nan_error_code(earlier) == 532
    same_cell = calc.covar([1, DIV0_NAN, 3, 4], [2, NA_NAN, 5, 9])
    assert math.isnan(same_cell) and nan_error_code(same_cell) == 0x7FFF

    # Single-cell / scalar error propagates even beside text, blank, or a shape mismatch.
    one_cell_text = calc.pearson(CalcRange([[DIV0_NAN]]), CalcRange([["text"]]))
    assert math.isnan(one_cell_text) and nan_error_code(one_cell_text) == 532
    assert calc.pearson("#DIV/0!", "text") == "#DIV/0!"
    one_cell_blank = calc.covar(CalcRange([[DIV0_NAN]]), CalcRange([[None]]))
    assert math.isnan(one_cell_blank) and nan_error_code(one_cell_blank) == 532
    scalar_both = calc.pearson(DIV0_NAN, NA_NAN)
    assert math.isnan(scalar_both) and nan_error_code(scalar_both) == 0x7FFF
    scalar_err = calc.covar(DIV0_NAN, [1, 2, 3])
    assert math.isnan(scalar_err) and nan_error_code(scalar_err) == 532
    # RSQ forwards string error tokens without attempting to square them.
    assert calc.rsq([1.0, "#N/A"], [1.0, 2.0]) == "#N/A"


def test_covar_and_pearson_zero_variance():
    # Constant columns and single pair: COVAR is 0.0, PEARSON and RSQ are #DIV/0! (532).
    assert calc.covar([5, 5, 5], [1, 2, 3]) == 0.0
    const_r = calc.pearson([5, 5, 5], [1, 2, 3])
    assert math.isnan(const_r) and nan_error_code(const_r) == 532
    # Non-dyadic constant column: compensated summation keeps exact mean and zero variance.
    const_p = calc.pearson([0.01] * 10, list(range(1, 11)))
    assert math.isnan(const_p) and nan_error_code(const_p) == 532
    const_rsq = calc.rsq([0.01] * 10, list(range(1, 11)))
    assert math.isnan(const_rsq) and nan_error_code(const_rsq) == 532
    assert calc.covar(1, 2) == 0.0
    one_r = calc.pearson(1, 2)
    assert math.isnan(one_r) and nan_error_code(one_r) == 532


def test_covar_and_pearson_no_pairs():
    # Zero valid pairs (including 1x1 blank or quoted error-text CalcRange): #VALUE! (519).
    blank_res = calc.covar(CalcRange([[None]]), CalcRange([[2]]))
    assert math.isnan(blank_res) and nan_error_code(blank_res) == 519
    quoted_res = calc.pearson(CalcText("#N/A"), 2)
    assert math.isnan(quoted_res) and nan_error_code(quoted_res) == 519


@pytest.mark.parametrize(
    ("name", "op", "left", "right"),
    [
        pytest.param(name, op, left, right, id=f"{name}_{case}")
        for name, op in (("eq", "="), ("ne", "<>"), ("lt", "<"), ("le", "<="), ("gt", ">"), ("ge", ">="))
        for case, left, right in (
            ("numbers", 2, 3),
            ("equal_text_case", "Yes", "yes"),
            ("blank_zero", CalcRange([[None]]), 0),
            ("blank_empty", CalcRange([[None]]), ""),
            ("number_vs_text", 999, "a"),
            ("range_col", CalcRange([[1], [2], [None]]), 2),
            ("error_token", "#N/A", 1),
        )
    ]
    + [
        pytest.param("eq", "=", CalcText("#N/A"), "#N/A", id="eq_literal_error_text"),
        pytest.param("ne", "<>", CalcText("#N/A"), "other", id="ne_literal_error_text"),
    ],
)
def test_comparison_helpers_are_compare_by_name(name, op, left, right):
    got = getattr(calc, name)(left, right)
    expected = calc.compare(left, op, right)
    if isinstance(expected, np.ndarray):
        assert isinstance(got, np.ndarray)
        assert got.tolist() == expected.tolist()
    else:
        assert got == expected
