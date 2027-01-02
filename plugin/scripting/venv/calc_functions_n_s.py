# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Calc formula parity helpers for =PY() and spreadsheet import (auto-imported as ``calc``).

Spreadsheet import translates sheet functions to these helpers; where Calc and Excel differ they follow Calc (see calc_functions_util).
"""

from __future__ import annotations

import datetime as dt
from itertools import islice
import math
import sys
import re
import statistics
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP
from typing import Any, Callable

import numpy as np

from plugin.contrib.compiled_python_executor import CodeError
from plugin.scripting.calc_range import CalcRange

from .calc_functions_util import (
    aggregate_value,
    _LOGICAL_TEXT,
    CalcErrorValue,
    CalcErrorToken,
    CalcText,
    argument_error,
    calc_round,
    DIV0_NAN,
    ILLEGAL_ARGUMENT_NAN,
    MAX_GENERATED_CELLS,
    NA_NAN,
    OMITTED,
    VALUE_NAN,
    approx_floor,
    arg_cells,
    as_nonzero,
    base_to_dec,
    build_holiday_set,
    calc_bool_flag,
    calc_function,
    cell_float,
    cell_text,
    clean_paired_arrays,
    a_function,
    collect_a_values,
    convert_base,
    criteria_pairs,
    criteria_reduce,
    criterion_error,
    error_nan,
    is_error_token,
    nan_error_code,
    extract_numeric_array,
    finite_or_nan,
    is_range_like,
    flatten_range,
    cell_value,
    first_error,
    is_calc_error,
    is_case,
    is_coded_error,
    is_number,
    is_range_blank,
    lazy_value,
    logical_bits,
    map_number_args,
    map_scalar_args,
    multi_criteria_mask,
    npf_annuity,
    npf_period_payment,
    npf_result,
    parse_number_text,
    pearson_covar,
    text_to_serial,
    time_part,
    parse_weekend,
    propagate_errors,
    py_str,
    scipy_stats,
    serial_to_date,
    string_position,
    variance,
    whole_number,
    first_search_match,
    search_mode,
    search_regex,
    with_search_mode,
    yearfrac,
)
from .coerce import EmptyCell


__all__ = [
    "sumx2my2",
    "sumx2py2",
    "sumxmy2",
    "ref_cells",
    "n",
    "na",
    "negbinomdist",
    "networkdays",
    "networkdays_intl",
    "nominal",
    "norm_inv",
    "norm_s_inv",
    "normdist",
    "norminv",
    "normsdist",
    "normsinv",
    "nper",
    "npv",
    "num",
    "number",
    "numbers",
    "numbervalue",
    "oct2bin",
    "oct2dec",
    "oct2hex",
    "odd",
    "or_",
    "oddfprice",
    "oddfyield",
    "oddlprice",
    "pduration",
    "pearson",
    "percentrank",
    "percentrank_inc",
    "permut",
    "pmt",
    "poisson",
    "power_cells",
    "ppmt",
    "prob",
    "pv",
    "py_str",
    "quartile",
    "quartile_inc",
    "quotient",
    "randarray",
    "rank",
    "rank_eq",
    "rate",
    "regex",
    "replace",
    "rept",
    "right",
    "round_",
    "row_numbers",
    "rounddown",
    "roundsig",
    "roundup",
    "rri",
    "rsq",
    "search",
    "searching",
    "sec",
    "sech",
    "second",
    "sequence",
    "seriessum",
    "skew",
    "sln",
    "slope",
    "small",
    "sort",
    "sortby",
    "sqrtpi",
    "standardize",
    "stdeva",
    "stdevpa",
    "steyx",
    "substitute",
    "subtotal",
    "sumif",
    "sumifs",
    "product",
    "sum_",
    "sum_scalar",
    "sumproduct",
    "sumsq",
    "switch",
    "syd",
]


def na() -> float:
    # Quiet NaN carrying FormulaError::NotAvailable (0x7FFF) so Calc shows #N/A.
    return NA_NAN


@propagate_errors
def n(val: Any) -> float:
    # N() of any text is 0, including a numeric-looking string such as "5".
    if is_number(val):
        # OverflowError (huge int) is left to the worker exception path, which returns #NUM!
        return float(val)
    if isinstance(val, (bool, np.bool_)):
        return 1.0 if val else 0.0
    return 0.0


def num(val: Any, ref: int = 0) -> Any:
    """A one-value argument of a numeric function, converted the way Calc's GetDouble does.

    TRUE and FALSE are 1 and 0, a blank is 0, text that is a number or a date ("1", " -2.5", "50%",
    "2001-01-02") is that number, the text TRUE or FALSE (any case) is 1 or 0, and other text is
    #VALUE! (ScInterpreter::ConvertStringToValue with the default
    "Generate #VALUE! error" setting). An error value is passed on. A range or an array (the
    function then works cell by cell, as inside SUMPRODUCT) is converted cell by cell and keeps
    its shape; a range of numbers is returned unchanged.

    ``ref`` is 1 when the argument is a cell reference, a name, or the one cell that implicit
    intersection picked out of a range (passed to ``=PY()`` as a reference of its own). Its one cell is used as a
    value. The add-in sends a blank cell as 0 and ``=""`` as None, so None there is empty text,
    which Calc rejects with #VALUE!.
    """
    if isinstance(val, CalcRange):
        if ref and val.shape == (1, 1):
            return num(val.values[0][0], ref)
        grid = np.asarray(val.values, dtype=object)
        if all(is_number(x) and not isinstance(x, (bool, np.bool_)) for x in grid.ravel()):
            return val
        return num(grid)
    if isinstance(val, np.ndarray):
        if val.dtype == object or val.dtype.kind in "SU":
            return np.array([num(x) for x in val.ravel()], dtype=np.float64).reshape(val.shape)
        return val.astype(np.float64) if val.dtype == np.bool_ else val
    if isinstance(val, (bytes, np.bytes_)):
        val = val.decode("utf-8", errors="replace")
    if val is None:
        return VALUE_NAN if ref else 0.0
    if isinstance(val, (bool, np.bool_)):
        return 1.0 if val else 0.0
    if is_number(val):
        return val
    if isinstance(val, str):
        if is_calc_error(val):
            return error_nan(val)
        logical = _LOGICAL_TEXT.get(val.strip().upper())
        if logical is not None:
            # Calc's number scanner reads the text TRUE and FALSE: ROUND("TRUE";0) is 1.
            return logical
        # The date patterns are slow, and a column of names or "n/a" would try them all in every cell.
        parsed = text_to_serial(val) if any(ch.isdigit() for ch in val) else None
        return VALUE_NAN if parsed is None else parsed
    return val


def number(val: Any) -> Any:
    """The number that arithmetic reads from a cell or text holding "5", "50%", "2001-01-02" or "TRUE".

    Python's own operators would join or repeat the text: "5" * 2 is "55". Text that is no number
    raises #VALUE!, so a comparison around the arithmetic cannot treat the error as an ordinary
    value: IFERROR(IF("foo"+1<=1;0;1);"bad") is "bad".
    """
    n = num(val, 1)
    if isinstance(n, float) and math.isnan(n):
        raise CalcErrorValue(n)
    return n


@propagate_errors
def negbinomdist(x: Any, r: Any, p: Any) -> float:
    st = scipy_stats()
    if st is None:
        return float("nan")
    # approx_floor(float(+inf)) raises OverflowError, which the worker returns
    # as #NUM! (Excel NEGBINOMDIST is #NUM!).
    k = approx_floor(float(x))
    s = approx_floor(float(r))
    prob = float(p)
    # ScNegBinomDist (interpr3.cxx) only rejects f + s <= 1 and p outside [0, 1].
    if k + s <= 1 or prob < 0 or prob > 1:
        return ILLEGAL_ARGUMENT_NAN
    if k <= 0:
        return prob**s  # its product loop does not run; s >= 1 here
    if s < 1 or prob == 0:  # a factor (i + s) is 0 at i = -s, or p**s is 0; pow(0, s < 0) is infinite
        return float("nan") if prob == 0 and s < 0 else 0.0
    return float(st.nbinom.pmf(float(k), float(s), prob))  # scipy refuses ints above int64


@propagate_errors
def networkdays(start_date: Any, end_date: Any, holidays: Any | None = None) -> float:
    return networkdays_intl(start_date, end_date, weekend=1, holidays=holidays)


@propagate_errors
def networkdays_intl(start_date: Any, end_date: Any, weekend: Any = 1, holidays: Any | None = None) -> float:
    sd = serial_to_date(start_date)
    ed = serial_to_date(end_date)
    if sd is None or ed is None:
        return float("nan")

    if sd > ed:
        sign = -1
        sd, ed = ed, sd
    else:
        sign = 1

    wk_days = parse_weekend(weekend)
    if not isinstance(wk_days, set):
        return float("nan")

    h_dates = build_holiday_set(holidays)
    total_days = (ed - sd).days + 1
    weeks = total_days // 7
    workdays_per_week = 7 - len(wk_days)
    days = weeks * workdays_per_week

    curr = sd + dt.timedelta(days=weeks * 7)
    while curr <= ed:
        if curr.weekday() not in wk_days:
            days += 1
        curr += dt.timedelta(days=1)

    for h in h_dates:
        if sd <= h <= ed and h.weekday() not in wk_days:
            days -= 1

    return float(sign * max(0, days))


@propagate_errors
def nominal(effect_rate: Any, npery: Any) -> float:
    er = float(effect_rate)
    # int(float(+inf)) and float() of an oversized period count raise OverflowError, which the worker returns as #NUM!.
    np_y = int(float(npery))
    # Excel NOMINAL(0, npery) is 0. Only a negative effective rate is #NUM!.
    if er < 0 or np_y < 1:
        return float("nan")
    # NOMINAL(inf, n) returns NaN (getNominal returns finiteOrThrow).
    res = np_y * ((er + 1) ** (1.0 / np_y) - 1)
    return finite_or_nan(res)


@propagate_errors
def normdist(x: Any, mean: Any, stdev: Any, c: Any = 1) -> float:
    x_val = float(x)
    m = float(mean)
    s = float(stdev)
    # ScNormDist reads the flag with GetBool (GetDouble() != 0), so a blank cell or an empty fourth argument is the density.
    cum = as_nonzero(c)
    if s <= 0:
        return float("nan")
    # integralPhi / phi from ScNormDist. scipy.stats was imported inside
    # the call, so a missing scipy made every value NaN.
    z = (x_val - m) / s
    if cum:
        res = 0.5 * math.erfc(-z / math.sqrt(2.0))
    else:
        res = math.exp(-0.5 * z * z) / (s * math.sqrt(2.0 * math.pi))
    return finite_or_nan(res)


@propagate_errors
def norminv(prob: Any, mean: Any, stdev: Any) -> float:
    p = float(prob)
    m = float(mean)
    s = float(stdev)
    if p <= 0 or p >= 1 or s <= 0:
        return float("nan")
    # gaussinv(p) is the standard-normal inverse CDF.
    res = m + s * statistics.NormalDist().inv_cdf(p)
    return finite_or_nan(res)


@propagate_errors
def normsdist(z: Any) -> float:
    return normdist(z, 0, 1, True)


@propagate_errors
def normsinv(prob: Any) -> float:
    return norminv(prob, 0, 1)


@propagate_errors
def nper(rate: Any, pmt_val: Any, pv_val: Any, fv_val: Any = 0, type_val: Any = 0) -> float:
    # numpy-financial returns ±inf when the payment does not amortize
    # (pmt == 0, or the log argument is non-positive). log(1+rate) at
    # rate == -1 must not raise ValueError. Both are Excel #NUM!.
    return npf_annuity("nper", rate, pmt_val, pv_val, fv_val, type_val)


def npv(rate: Any, *args: Any) -> float | str:
    # ScNPV (interpr2.cxx): the first error in argument order (rate first) is the result;
    # booleans are numbers; blank and text cells are skipped without a period.
    # A blank in a large numeric range arrives as a plain NaN; it is skipped like None. A single
    # cell arrives as a one-cell range, so an empty one is skipped too (NPV(0.5;F1;F2) with F1 empty
    # has one period, not two).
    err = first_error([cell_value(rate)])
    if err is None:
        err = next((e for e in (argument_error(arg) for arg in args) if e is not None), None)
    if err is not None:
        return err
    cells = [
        v
        for arg in args
        for v in np.asarray(arg.values if isinstance(arg, CalcRange) else aggregate_value(arg), dtype=object).ravel()
        if not is_range_blank(v)
    ]
    r = cell_float(rate)
    res = 0.0
    period = 0
    try:
        for v in cells:
            num = _cell_number(v)
            if num is None:
                continue
            period += 1
            res += num / ((1 + r) ** period)
    except (ZeroDivisionError, OverflowError, ValueError):
        return float("nan")
    return res


@propagate_errors
def numbers(*args: Any) -> np.ndarray:
    """Flat 1-D float array of numeric and boolean cells in ``args``, dropping blanks, text, and plain NaNs.

    A blank in a numeric range of 100 or more cells arrives as NaN (see ``first_coded_error`` and
    ``py-data-shapes.md`` Ingress), so plain NaNs are dropped too.
    Matches Calc ``ScInterpreter::IterateParameters`` (interpr6.cxx): booleans count as 1/0.
    Known gap: empty results passed to ``np.mean`` / ``np.std`` / ``np.var`` (or ``np.std`` on
    one number) produce NaN (``#NUM!``) instead of Calc's ``#DIV/0!``, and an error token inside
    a range raises ``TypeError`` (``#VALUE!``) in ``np.*``.
    """
    if len(args) == 1 and not isinstance(args[0], EmptyCell):
        # Speed on large numeric ranges: skip per-cell Python loop when CalcRange/ndarray is already float-dtype.
        arr = np.asarray(args[0])
        if np.issubdtype(arr.dtype, np.floating):
            return arr[~np.isnan(arr)]
    # A logical cell arrives as its number, so a bool inside a reference is not a cell's logical
    # and is skipped like text. A direct or computed TRUE still counts as 1.
    cleaned = [
        [v for v in np.asarray(a.values, dtype=object).ravel() if not isinstance(v, (bool, np.bool_))]
        if isinstance(a, CalcRange) else aggregate_value(a)
        for a in args
    ]
    return extract_numeric_array(*cleaned, ignore_bool=False, propagate_nan=False)


@propagate_errors
@calc_function
def numbervalue(text: Any, dec_sep: Any = ".", grp_sep: Any = ",") -> float:
    s = py_str(text)
    dec = py_str(dec_sep)
    grp = py_str(grp_sep)
    # ScNumberValue requires a one-character decimal separator.
    if len(dec) != 1:
        return float("nan")
    if not s:
        return VALUE_NAN
    parsed = parse_number_text(s, dec, grp)
    return float("nan") if parsed is None else parsed


@propagate_errors
def oct2bin(number: Any, places: Any = OMITTED) -> str | float:
    return convert_base(number, 8, 2, places)


@propagate_errors
def oct2dec(number: Any) -> float:
    return base_to_dec(number, 8)


@propagate_errors
def oct2hex(number: Any, places: Any = OMITTED) -> str | float:
    return convert_base(number, 8, 16, places)


@propagate_errors
def odd(n: Any) -> float:
    # ScOdd (interpr2.cxx) ceils away from zero, then steps off an even
    # integer. int(trunc(1.5)) is already odd, so odd(1.5) must not return 1.
    v = float(n)
    if not math.isfinite(v):
        return float("nan")
    # -0.0 == 0. copysign(1, -0.0) is -1, and ScOdd takes the >= 0 branch.
    if v == 0.0:
        return 1.0
    n_abs = math.ceil(abs(v))
    if n_abs % 2 == 0:
        n_abs += 1
    return math.copysign(float(n_abs), v)


def or_(*args: Any) -> bool | float | str:
    """Calc OR: TRUE when any number or logical in the arguments is non-zero; ranges skip text and blanks."""
    bits = logical_bits(args)
    if not isinstance(bits, list):
        return bits
    return any(bits)


def _parse_odd_args(
    settlement: Any,
    maturity: Any,
    before: tuple[Any, ...],
    frequency: Any,
    basis: Any,
) -> tuple[float, float, float, int, tuple[float, ...]] | None:
    """Shared ODDFPRICE / ODDFYIELD / ODDLPRICE header, or None for NaN.

    Float settlement, maturity, each extra, frequency, then int(float(basis)),
    in that order. Frequency stays a float and must be exactly 1, 2, or 4
    (1.5 and 4.9 are NaN; 1.0 and 4.0 are legal). Basis is truncated and
    must be 0..4, so 4.9 is basis 4.
    """
    try:
        s = float(settlement)
        m = float(maturity)
        extra = tuple(float(x) for x in before)
        f = float(frequency)
        b = int(float(basis))
    except (ValueError, TypeError, OverflowError):
        return None
    if f not in (1, 2, 4) or b < 0 or b > 4:
        return None
    return s, m, f, b, extra


@propagate_errors
def oddfprice(settlement: Any, maturity: Any, issue: Any, first_coupon: Any, rate: Any, yld: Any, redemption: Any, frequency: Any, basis: Any = 0) -> float:
    # Regular-period approximation. GetOddfprice (analysishelper.cxx) throws
    # unconditionally after AnalysisAddIn::getOddfprice checks its arguments.
    # issue and first_coupon are float()-converted and then unused. A
    # non-numeric date is NaN from that conversion. They are not range-checked,
    # and they do not change this price.
    # isFreqInvalid (analysisdefs.hxx): frequency must be 1, 2, or 4; basis in 0..4.
    parsed = _parse_odd_args(
        settlement, maturity,
        (issue, first_coupon, rate, yld, redemption),
        frequency, basis,
    )
    if parsed is None:
        return float("nan")
    s, m, f, b, extra = parsed
    r, y, red = extra[-3:]
    # basic PV approximation
    years = yearfrac(s, m, b)
    n = years * f
    if n <= 0 or not math.isfinite(n):
        return float("nan")

    # yld == -frequency makes (1 + y/f) zero. The coupon loop then divides by
    # zero. Excel ODDFPRICE is #NUM!.
    discount_base = 1.0 + y / f
    if abs(discount_base) < 1e-12:
        return float("nan")

    c = 100 * r / f
    price = sum(c / (discount_base ** i) for i in range(1, int(n) + 1))
    # A negative base raised to a float is a Python complex and does not raise.
    tail = discount_base ** n
    if isinstance(tail, complex) or tail == 0:
        return float("nan")
    price += red / tail
    return finite_or_nan(float(price))


@propagate_errors
def oddfyield(settlement: Any, maturity: Any, issue: Any, first_coupon: Any, rate: Any, pr: Any, redemption: Any, frequency: Any, basis: Any = 0) -> float:
    # Y = (C + (F-P)/n) / ((F+P)/2). GetOddfyield throws unconditionally.
    # A legal frequency does not enter this approximation.
    # isFreqInvalid (analysisdefs.hxx): frequency must be 1, 2, or 4; basis in 0..4.
    parsed = _parse_odd_args(
        settlement, maturity,
        (issue, first_coupon, rate, pr, redemption),
        frequency, basis,
    )
    if parsed is None:
        return float("nan")
    s, m, b, extra = parsed[0], parsed[1], parsed[3], parsed[4]
    r, price, red = extra[-3:]

    years = yearfrac(s, m, b)
    if years <= 0 or not math.isfinite(years):
        return float("nan")
    c = 100 * r
    # (red + price) / 2 is the denominator. Opposite signs of equal magnitude
    # must not raise ZeroDivisionError. Excel ODDFYIELD is #NUM!.
    if red + price == 0:
        return float("nan")
    return (c + (red - price) / years) / ((red + price) / 2)


@propagate_errors
def oddlprice(settlement: Any, maturity: Any, last_interest: Any, rate: Any, yld: Any, redemption: Any, frequency: Any, basis: Any = 0) -> float:
    # isFreqInvalid (analysisdefs.hxx): frequency must be 1, 2, or 4; basis in 0..4.
    parsed = _parse_odd_args(
        settlement, maturity,
        (last_interest, rate, yld, redemption),
        frequency, basis,
    )
    if parsed is None:
        return float("nan")
    s, m, b, extra = parsed[0], parsed[1], parsed[3], parsed[4]
    li, r, y, red = extra
    # GetOddlprice (analysishelper.cxx). The power of (1 + y/f) uses the basis's
    # own year length; 365.25 or 360 for every other basis would make basis 3
    # Actual/360. A negative base raised to that fraction would be a Python complex.
    span_last_mat = yearfrac(li, m, b)
    span_set_mat = yearfrac(s, m, b)
    span_last_set = yearfrac(li, s, b)
    if (
        not math.isfinite(span_last_mat)
        or not math.isfinite(span_set_mat)
        or not math.isfinite(span_last_set)
        or span_last_mat <= 0
        or span_set_mat <= 0
    ):
        return float("nan")
    denom = 1.0 + span_set_mat * y
    if denom == 0.0:
        return float("nan")
    price = (red + span_last_mat * 100.0 * r) / denom - span_last_set * 100.0 * r
    return finite_or_nan(float(price))


@propagate_errors
def pduration(rate: Any, pv_val: Any, fv_val: Any) -> float:
    # ScInterpreter::ScPDuration (interpr2.cxx): all three inputs must be > 0 (Err:502 otherwise).
    r = float(rate)
    p = float(pv_val)
    f = float(fv_val)
    if r <= 0.0 or p <= 0.0 or f <= 0.0:
        return ILLEGAL_ARGUMENT_NAN
    ratio = f / p
    # With fv, pv > 0, ratio == 0.0 can only come from underflow; math.log(0.0) raises
    # ValueError where C std::log (ScPDuration) returns -inf, which becomes #NUM!.
    if ratio == 0.0:
        return float("nan")
    return finite_or_nan(math.log(ratio) / math.log1p(r))


def pearson(data1: Any, data2: Any) -> float | str:
    return pearson_covar(data1, data2, correlation=True)


@propagate_errors
def percentrank(data: Any, x: Any, significance: Any = 3) -> float:
    # Truncate at 10^sig (Excel/Calc), and sig must be 1..15. round() is not truncate.
    try:
        d = np.asarray(data, dtype=float).ravel()
        d = d[np.isfinite(d)]
        if len(d) == 0:
            return float("nan")
        val = float(x)
        sig = approx_floor(float(significance))
        if sig < 1:
            return ILLEGAL_ARGUMENT_NAN
        if sig > 15:
            return float("nan")
        d_sorted = np.sort(d)
        if val < d_sorted[0] or val > d_sorted[-1]:
            return float("nan")

        n = len(d)
        if n == 1:
            return 1.0
        idx = np.searchsorted(d_sorted, val)
        if d_sorted[idx] == val:
            res = idx / (n - 1)
        else:
            idx -= 1
            x0, x1 = d_sorted[idx], d_sorted[idx + 1]
            r0, r1 = np.sum(d < x0) / (n - 1), np.sum(d < x1) / (n - 1)
            res = r0 + (r1 - r0) * (val - x0) / (x1 - x0)

        factor = 10**sig
        truncated = math.floor(round(res, sig + 4) * factor) / factor
        return float(truncated)
    except (ValueError, TypeError, IndexError, OverflowError):
        return float("nan")


@propagate_errors
def permut(n: Any, k: Any) -> float:
    n_val = approx_floor(float(n))
    k_val = approx_floor(float(k))
    if n_val < 0 or k_val < 0 or n_val < k_val:
        return float("nan")
    # ScPermut: reject via lgamma before math.perm to prevent large factorial stalls.
    log_p = math.lgamma(n_val + 1) - math.lgamma(n_val - k_val + 1)
    if not math.isfinite(log_p) or log_p > math.log(sys.float_info.max):
        return float("nan")
    # approx_floor(float(+inf)) and float() of a huge permutation raise
    # OverflowError. lgamma of approx_floor(float(1e308)) raises OverflowError
    # too. Excel PERMUT is #NUM!.
    return float(math.perm(n_val, k_val))


@propagate_errors
def pmt(rate: Any, nper: Any, pv: Any, fv_val: Any = 0, type_val: Any = 0) -> float:
    # nper == 0 must not raise ZeroDivisionError. numpy-financial returns
    # ±inf; Calc/Excel are #DIV/0!, returned here as NaN.
    return npf_annuity("pmt", rate, nper, pv, fv_val, type_val)


@propagate_errors
def poisson(x: Any, mean: Any, cumulative: Any = True) -> float:
    # ScPoissonDist (interpr3.cxx) floors x with approxFloor; inf raises
    # OverflowError, which the worker shows as #NUM!.
    k = approx_floor(float(x))
    m = float(mean)
    # ScPoissonDist (interpr3.cxx) rejects mean <= 0 (tdf#105019).
    if k < 0 or m <= 0:
        return float("nan")
    st = scipy_stats()
    if st is None:
        return float("nan")

    # ScPoissonDist: the two-argument form is cumulative (nParamCount != 3 || GetBool()); a blank third argument is the mass function.
    # scipy refuses ints above int64 (same as negbinomdist).
    if as_nonzero(cumulative):
        return float(st.poisson.cdf(float(k), m))
    return float(st.poisson.pmf(float(k), m))


def power_cells(base: Any, exponent: Any) -> Any:
    """base ^ exponent for range arithmetic, keeping an error in either operand.

    IEEE pow gives 1 for NaN ** 0 and for 1 ** NaN, so a #VALUE! cell (VALUE_NAN from
    calc.arith_cells) would turn into 1. Calc keeps the error, and so does this.
    """
    b = np.asarray(base, dtype=float)
    e = np.asarray(exponent, dtype=float)
    with np.errstate(all="ignore"):
        out = np.power(b, e)
        # NaN + x keeps the NaN's error code.
        out = np.where(np.isnan(b) | np.isnan(e), b + e, out)
    return float(out) if out.ndim == 0 else out


@propagate_errors
def ppmt(rate: Any, per: Any, nper: Any, pv_val: Any, fv_val: Any = 0, type_val: Any = 0) -> float:
    return npf_period_payment("ppmt", rate, per, nper, pv_val, fv_val, type_val)


@propagate_errors
@calc_function
def prob(data: Any, probs: Any, x_start: Any, x_end: Any = OMITTED) -> float:
    # ScProbability (interpr3.cxx) compares both dimensions and returns #N/A on
    # empty or mismatched ranges.
    d = np.asarray(data, dtype=float)
    p = np.asarray(probs, dtype=float)
    if d.ndim != p.ndim:  # a flat list is a row or a column; a scalar is one cell
        d, p = (a.ravel() if a.size == max(a.shape, default=1) else a for a in (d, p))
    if d.shape != p.shape or d.size == 0:
        return NA_NAN
    d, p = d.ravel(), p.ravel()
    if not np.isclose(np.sum(p), 1.0) or np.any(p < 0) or np.any(p > 1):
        return float("nan")
    start = float(x_start)
    end = start if x_end is OMITTED else (0.0 if x_end is None else float(x_end))
    mask = (d >= start) & (d <= end)
    return float(np.sum(p[mask]))


@propagate_errors
def pv(rate: Any, nper: Any, pmt_val: Any, fv_val: Any = 0, type_val: Any = 0) -> float:
    return npf_annuity("pv", rate, nper, pmt_val, fv_val, type_val)


@propagate_errors
def quartile(r: Any, q: Any) -> float | str:
    # A non-numeric quart is NaN, not a ValueError from float(). A quart outside
    # 0..4 is NaN too; qi * 25 would put np.percentile outside 0..100.
    # Excel QUARTILE returns #NUM! for both.
    try:
        qi = int(float(q))
    except (ValueError, TypeError, OverflowError):
        return float("nan")
    if qi < 0 or qi > 4:
        return float("nan")
    # ScQuartile: non-numeric cell raises #VALUE! rather than returning NaN.
    try:
        arr = np.asarray(r, dtype=float).ravel()
    except (ValueError, TypeError):
        return "#VALUE!"
    arr = arr[~np.isnan(arr)]
    pct = qi * 25.0
    return float(np.percentile(arr, pct)) if len(arr) else float("nan")


def _quotient_scalar(numerator: Any, denominator: Any) -> float:
    num = 0.0 if numerator is None else float(numerator)
    den = 0.0 if denominator is None else float(denominator)
    if den == 0.0 or not math.isfinite(num) or not math.isfinite(den):
        return ILLEGAL_ARGUMENT_NAN
    q = num / den
    if not math.isfinite(q):
        return ILLEGAL_ARGUMENT_NAN
    if (num < 0) != (den < 0):
        return float(-approx_floor(-q))
    return float(approx_floor(q))


@propagate_errors
def quotient(numerator: Any, denominator: Any) -> float | np.ndarray:
    # AnalysisAddIn::getQuotient (scaddins/source/analysis/analysis.cxx):
    # truncates num / denom toward zero with approxFloor/approxCeil; zero denominator is Err:502.
    return map_scalar_args(_quotient_scalar, numerator, denominator)


@propagate_errors
def rank(val: Any, r: Any, order: int | float = 0) -> float | str:
    # Numbers only. Text, bools, and a plain NaN are ignored; one text cell must not abort the call.
    # Narrow try on purpose: a blanket error decorator would also turn late errors from the
    # array/compare work below into NaN instead of letting them surface.
    try:
        target = float(val)
        descending = int(float(order)) == 0
    except OverflowError:
        return float("nan")
    arr = extract_numeric_array(r, propagate_nan=False)
    if arr.size == 0:
        return float("nan")
    # ScRank: missing value returns #N/A (PushError(NotAvailable)).
    if not (arr == target).any():
        return "#N/A"
    if descending:
        return float(1 + np.count_nonzero(arr > target))
    return float(1 + np.count_nonzero(arr < target))


@propagate_errors
def rate(nper: Any, pmt_val: Any, pv_val: Any, fv_val: Any = 0, type_val: Any = 0, guess: Any = OMITTED) -> float:
    # ScRate (interpr2.cxx): nper <= 0 is Err:502.
    n = float(nper)
    p = float(pmt_val)
    pv_f = float(pv_val)
    fv_f = float(fv_val)
    default_guess = guess is OMITTED
    g = 0.1 if default_guess else float(guess)
    t = calc_bool_flag(type_val)
    if t is None:
        return float("nan")
    if n <= 0.0:
        return ILLEGAL_ARGUMENT_NAN

    # Deliberate divergence from Calc: RateIteration (interpr2.cxx) accepts any root with
    # fX > -1.0 after Newton converges, so Calc shows -100% for RATE(12;-3359.22;10000;0;1)
    # (-0.9999999999999969) and RATE(24;-2311.95;10000;0;1) (-0.9999999999999954). When guess is
    # omitted, a root within 1e-6 of -1 is rejected and the default-guess retries look for the
    # true rate (0.4999990545 for 12, 0.299999725 for 24); with an explicit guess, or when no
    # retry reaches it, the result is #NUM!. Non-convergence returns #NUM! rather than Err:523.
    def _solve(start: float) -> float | None:
        # numpy-financial divides by rate inside _g_div_gp, so guess == 0 gives NaN where
        # RateIteration (interpr2.cxx) special-cases fX == 0.0; nudge 0 to 1e-10.
        s = 1e-10 if start == 0.0 else start
        res = npf_result("rate", n, p, pv_f, fv_f, t, s)
        return res if not math.isnan(res) and res > -1.0 + 1e-6 else None

    # ScRate (interpr2.cxx): when guess is omitted (bDefaultGuess), retry g*k and g/k for k=2..10.
    guesses = [g]
    if default_guess:
        for step in range(2, 11):
            guesses.extend((g * step, g / step))
    for start in guesses:
        ans = _solve(start)
        if ans is not None:
            return ans
    return float("nan")


def _translate_calc_replacement(rep: str) -> str:
    def _sub(m: re.Match[str]) -> str:
        s = m.group(0)
        if s == "$$":
            return "$"
        if s == "$&":
            return r"\g<0>"
        return rf"\g<{s[1:]}>"

    return re.sub(r"\$\$|\$&|\$[0-9]+", _sub, rep)


@propagate_errors
def regex(text: Any, expr: Any, replacement: Any = OMITTED, flags: Any = "") -> str | float:
    # Calc replacements are $1, $&, and $$. re.sub wants \g<n>, \g<0>, and a literal $.
    # ScRegex (interpr1.cxx): the 4th argument is an occurrence or a flag
    # string. Search returns the whole match. m.group(1) is None when an
    # optional group does not participate, so REGEX("b", "(a)?b") returned None.
    try:
        text_str = py_str(text)
        expr_str = py_str(expr)
        occurrence = 1
        re_flags = 0
        global_replace = False
        if isinstance(flags, (bool, np.bool_)):
            return float("nan")
        if isinstance(flags, (int, float, np.integer, np.floating)):
            if not math.isfinite(float(flags)):
                return float("nan")
            occurrence = int(flags)
            if occurrence < 0:
                return float("nan")
        else:
            flag_text = py_str(flags).lower()
            if any(ch not in "gi" for ch in flag_text):
                return float("nan")
            if "i" in flag_text:
                re_flags |= re.IGNORECASE
            global_replace = "g" in flag_text
        # Occurrence 0 is the original text, even when the pattern is invalid.
        if occurrence == 0:
            return text_str
        if replacement is OMITTED:
            # "g" with no replacement does not comma-join every match.
            match = next(
                islice(re.finditer(expr_str, text_str, flags=re_flags), occurrence - 1, None),
                None,
            )
            if match is None:
                return "#N/A"
            return match.group(0)
        rep_str = _translate_calc_replacement(py_str(replacement))
        seen = 0

        def _replace_nth(match: re.Match[str]) -> str:
            nonlocal seen
            seen += 1
            if global_replace or seen == occurrence:
                return match.expand(rep_str)
            return match.group(0)

        return re.sub(expr_str, _replace_nth, text_str, flags=re_flags)
    except re.error:
        return float("nan")


@propagate_errors
def rept(text: Any, n: Any) -> str | float:
    # A text count must not return "". GetStringPositionArgument does not.
    count = int(float(n))
    # `"text" * -1` is "" in Python and does not raise. Excel REPT truncates
    # first, then returns #VALUE! when the count is still negative.
    if count < 0:
        return float("nan")
    body = py_str(text)
    # Cap at Excel's 32767 string length to avoid memory blowups.
    if count and body and count > 32767 // len(body):
        return float("nan")
    return body * count


@propagate_errors
def right(text: Any, n: Any = 1) -> str | float:
    # ScInterpreter::ScRight (interpr1.cxx): GetStringPositionArgument uses approxFloor;
    # negative count is Err:502, zero returns "".
    count = string_position(n)
    if count < 0:
        return ILLEGAL_ARGUMENT_NAN
    s = cell_text(text)
    if count == 0:
        return ""
    return s[-count:]


@propagate_errors
def rri(nper: Any, pv_val: Any, fv_val: Any) -> float:
    # ScInterpreter::ScRRI (interpr2.cxx): nper <= 0 or pv == 0 is Err:502.
    n = float(nper)
    p = float(pv_val)
    f = float(fv_val)
    if n <= 0.0 or p == 0.0:
        return ILLEGAL_ARGUMENT_NAN
    # math.pow raises ValueError where C pow (ScRRI) returns NaN for negative base with
    # fractional exponent (** would return a complex number instead), and OverflowError
    # where C pow returns inf, which ScRRI pushes as #NUM!.
    try:
        return finite_or_nan(math.pow(f / p, 1.0 / n) - 1.0)
    except (ValueError, OverflowError):
        return float("nan")


def rsq(data_y: Any, data_x: Any) -> float | str:
    # Pearson's r, squared (ScRSQ -> ScPearson, interpr3.cxx).
    r = pearson(data_y, data_x)
    return r if isinstance(r, str) else r * r


@propagate_errors
def second(serial: Any) -> float:
    """SECOND of a time serial, or of text Calc reads as a time or number."""
    return time_part(serial, "second")


@propagate_errors
def search(find_text: Any, within_text: Any, start_num: Any = 1) -> float:
    # ScInterpreter::ScSearch (interpr1.cxx): case-insensitive search; start_num < 1 is Err:502,
    # empty pattern or start_num > len(within) or miss is #VALUE!. Calc picks wildcard, regex, or
    # plain from the document setting (DetectSearchType), which the import passes in with
    # calc.searching; SEARCH ignores case whatever that setting says.
    start = string_position(start_num)
    if start < 1:
        return ILLEGAL_ARGUMENT_NAN
    s = cell_text(within_text)
    pattern = cell_text(find_text)
    if not pattern or start > len(s):
        return VALUE_NAN
    m = first_search_match(search_regex(pattern, search_mode(), True), s[start - 1 :])
    return VALUE_NAN if m is None else float(start + m.start())


def searching(mode: str, f: Callable[[], Any]) -> Any:
    """``f()``, a cell's whole formula, with its document's search settings in force.

    ``mode`` is "w", "r" or "p" (wildcards, regular expressions or plain text), then "x" when a
    criterion may match part of a cell. The import adds this only for a document whose settings
    differ from Calc's default ("w").
    """
    return with_search_mode(mode, f)


@propagate_errors
def sec(x: Any) -> float:
    xv = float(x)
    if not math.isfinite(xv):
        return float("nan")
    return float(1.0 / math.cos(xv))


@propagate_errors
def sech(x: Any) -> float:
    # 1/cosh(x) goes to 0 as |x| grows. OverflowError is that limit, not an error.
    xv = float(x)
    if not math.isfinite(xv):
        return float("nan")
    try:
        return float(1.0 / math.cosh(xv))
    except OverflowError:
        return 0.0


@propagate_errors
def seriessum(x: Any, n: Any, m: Any, coefficients: Any) -> float | str:
    # A complex or non-finite term is #NUM!. Python's (-x)**float is complex.
    try:
        x_val = float(x)
        n_val = float(n)
        m_val = float(m)
        coeffs = np.asarray(coefficients).ravel()
        res = 0.0
        for i, c in enumerate(coeffs):
            term = float(c) * (x_val ** (n_val + i * m_val))
            if isinstance(term, complex):
                return float("nan")
            res += term
        return finite_or_nan(float(res))
    except (ValueError, TypeError, OverflowError, ZeroDivisionError):
        return float("nan")


@propagate_errors
def skew(*args: Any) -> float:
    # ScSkew (interpr3.cxx CalculateSkewOrSkewp, bSkewp false):
    # n * sum(((x - mean) / s)^3) / ((n - 1) * (n - 2)), s = sample stdev.
    # scipy.stats.skew(bias=False) is that formula. Text and bools stay out,
    # same as RANK.
    arr = extract_numeric_array(*args)
    n = len(arr)
    if n < 3:
        return float("nan")
    s = float(np.std(arr, ddof=1))
    if s == 0.0 or not math.isfinite(s):
        return float("nan")
    mean = float(np.mean(arr))
    acc = float(np.sum(((arr - mean) / s) ** 3))
    res = n * acc / ((n - 1) * (n - 2))
    return finite_or_nan(float(res))


@propagate_errors
def sln(cost: Any, salvage: Any, life: Any) -> float:
    # ScInterpreter::ScSLN (interpr2.cxx): uses sc::div, so life == 0 is #DIV/0! (unlike ScSYD).
    c = float(cost)
    s = float(salvage)
    l_val = float(life)
    if l_val == 0.0:
        return DIV0_NAN
    return finite_or_nan((c - s) / l_val)


@propagate_errors
def slope(data_y: Any, data_x: Any) -> float:
    cleaned = clean_paired_arrays(data_y, data_x)
    if cleaned is None:
        return float("nan")
    y, x = cleaned
    if len(y) < 2:
        return float("nan")
    mx, my = np.mean(x), np.mean(y)
    ss_xy = np.sum((x - mx) * (y - my))
    ss_xx = np.sum((x - mx) ** 2)
    return float(ss_xy / ss_xx) if ss_xx != 0 else float("nan")


@propagate_errors
def small(r: Any, k: Any) -> float:
    # Numbers only. Text, bools, and a plain NaN are not part of the ranking.
    ki = int(float(k))
    arr = extract_numeric_array(r, propagate_nan=False)
    if ki <= 0 or ki > len(arr):
        return float("nan")
    arr_sorted = np.sort(arr)
    return float(arr_sorted[ki - 1])


def _calc_sort_key(val: Any) -> tuple[int, Any]:
    """Sort key matching Calc/Excel ordering: numbers < text (case-insensitive) < bools < blanks/errors."""
    if val is None or val == "" or is_calc_error(val):
        return (3, "")
    if isinstance(val, (bool, np.bool_)):
        return (2, int(val))
    if is_number(val):
        try:
            return (0, float(val))
        except OverflowError:
            return (3, "")
    return (1, str(val).casefold())


def sort(range_arr: Any, sort_index: int | float = 1, sort_order: int | float = 1, by_col: bool = False) -> list[Any] | float:
    # dtype=object so a mixed range stays mixed. Stable sort with reverse=
    # keeps tie order; reversing the index afterwards flips ties. A blank of a
    # multi-cell CalcRange is None so the result still carries a blank.
    arr = arg_cells(range_arr)
    if arr.size == 0:
        return []
    # Text, blank, and a bare number are 0-d. arr.shape[1] then raised
    # IndexError. Excel SORT of a non-range is #VALUE!, returned here as NaN.
    if arr.ndim == 0:
        return float("nan")
    # int(float()) on text or a blank sort_index/order must not raise ValueError. max(1, ...) must not clamp a non-positive index onto the first row/column.
    # ScSort (interpr1.cxx) accepts only sort_order 1 and -1. >= 0 treated 0
    # and 2 as ascending (PushIllegalParameter).
    try:
        si = int(float(sort_index))
        order = float(sort_order)
    except (ValueError, TypeError, OverflowError):
        return float("nan")
    if order != 1.0 and order != -1.0:
        return float("nan")
    asc = order > 0.0
    # Reshape 1D vector to 2D column to share dimension bounds checks (ScSort).
    flat_input = arr.ndim == 1
    if flat_input:
        arr = arr.reshape(-1, 1)
    work = np.swapaxes(arr, 0, 1) if bool(by_col) else arr
    if si < 1 or si > work.shape[1]:
        return float("nan")
    indices = list(range(work.shape[0]))
    indices.sort(key=lambda i: _calc_sort_key(work[i, si - 1]), reverse=not asc)
    result = work[indices]
    if bool(by_col):
        result = np.swapaxes(result, 0, 1)
    if flat_input:
        return result.ravel().tolist()
    return result.tolist()


def _sort_order_sign(val: Any) -> int | None:
    """Scalar Calc sort direction, or None when ``val`` is a by_array.

    ScSortBy accepts only 1 and -1. ``0`` is an illegal order, not another key:
    returning None made ``sortby(data, keys, 0, other)`` parse ``0`` as a key.
    Lists, tuples, ndarrays, and bools stay keys, so an omitted sort_order can
    be told apart from the next by_array.
    """
    if isinstance(val, (bool, np.bool_, np.ndarray, list, tuple)):
        return None
    try:
        num = float(val)
    except (ValueError, TypeError, OverflowError):
        return None
    if num == 1.0:
        return 1
    if num == -1.0:
        return -1
    if math.isfinite(num):
        return 0
    return None


def sortby(range_arr: Any, by_array: Any, sort_order: int | float = 1, *extra: Any) -> list[Any] | float:
    # dtype=object so a mixed range stays mixed. Sort keys from the last
    # backward so an earlier key wins ties.
    arr = np.asarray(range_arr, dtype=object)
    if arr.size == 0:
        return []
    # A scalar range is 0-d. arr[order] raised IndexError ("too many indices").
    # Excel SORTBY of a non-range is #VALUE!, returned here as NaN.
    if arr.ndim == 0:
        return float("nan")
    # *extra holds by_array2, sort_order2, ...; every pair takes part in the order.
    specs: list[tuple[Any, int]] = []
    tokens = [by_array, sort_order, *extra]
    idx = 0
    while idx < len(tokens):
        key = tokens[idx]
        idx += 1
        sign = 1
        if idx < len(tokens):
            s = _sort_order_sign(tokens[idx])
            if s == 0:
                return float("nan")
            if s is not None:
                sign = s
                idx += 1
        specs.append((key, sign))

    # ScSortBy: a 1-D key sorts rows (length must match). A 2-D key of shape
    # (1, ncols) sorts columns; shape (nrows, 1) sorts rows. Mixed axes are
    # illegal. A 1-D range has no column axis, so a 2-D key is raveled.
    nrows = int(arr.shape[0] if arr.ndim > 1 else arr.size)
    ncols = int(arr.shape[1]) if arr.ndim > 1 else None
    axis: str | None = None
    keys: list[tuple[Any, bool]] = []
    for key, sign in specs:
        key_arr = np.asarray(key, dtype=object)
        flat = key_arr.ravel()
        if arr.ndim == 1 or key_arr.ndim <= 1:
            if int(flat.size) != nrows:
                return float("nan")
            this_axis = "row"
        elif tuple(key_arr.shape) == (1, ncols):
            this_axis = "col"
        elif tuple(key_arr.shape) == (nrows, 1):
            this_axis = "row"
        else:
            return float("nan")
        if axis is None:
            axis = this_axis
        elif axis != this_axis:
            return float("nan")
        keys.append((flat, sign > 0))

    try:
        width = ncols if axis == "col" and ncols is not None else nrows
        order_list = list(range(width))
        for flat, asc in reversed(keys):
            order_list.sort(key=lambda pos: _calc_sort_key(flat[pos]), reverse=not asc)
        if axis == "col":
            return arr[:, order_list].tolist()
        return arr[order_list].tolist()
    except (TypeError, ValueError, IndexError):
        return float("nan")


@propagate_errors
def sqrtpi(number: Any) -> float:
    n = float(number)
    if n < 0:
        return float("nan")
    # AnalysisAddIn::getSqrtpi returns finiteOrThrow; non-finite root is NaN.
    res = math.sqrt(n * math.pi)
    return finite_or_nan(res)


@propagate_errors
def standardize(x: Any, mean: Any, stdev: Any) -> float:
    val = float(x)
    m = float(mean)
    s = float(stdev)
    if s <= 0:
        return float("nan")
    return float((val - m) / s)


@a_function
def stdeva(*args: Any) -> float:
    return variance(collect_a_values(*args), 1, root=True)


@a_function
def stdevpa(*args: Any) -> float:
    return variance(collect_a_values(*args), 0, root=True)


@propagate_errors
def steyx(data_y: Any, data_x: Any) -> float:
    # ScSTEYX is CalculatePearsonCovar. sqrt((Syy - Sxy^2/Sxx) / (n-2))
    # is that residual. It is computed here directly: going through intercept
    # would import slope from this module and walk the pairs three times.
    cleaned = clean_paired_arrays(data_y, data_x)
    if cleaned is None:
        return float("nan")
    y, x = cleaned
    n = len(y)
    if n < 3:
        return float("nan")
    dx = x - np.mean(x)
    dy = y - np.mean(y)
    sxx = float(np.sum(dx * dx))
    if sxx == 0.0 or not math.isfinite(sxx):
        return float("nan")
    sxy = float(np.sum(dx * dy))
    syy = float(np.sum(dy * dy))
    resid = syy - (sxy * sxy) / sxx
    # A perfect line leaves a tiny negative from float noise.
    if resid < 0.0:
        resid = 0.0
    if not math.isfinite(resid):
        return float("nan")
    return float(math.sqrt(resid / (n - 2)))



@propagate_errors
def replace(text: Any, start: Any, count: Any, new_text: Any) -> str | float:
    # ScInterpreter::ScReplace (interpr1.cxx): GetStringPositionArgument; start < 1 or count < 0 is Err:502.
    pos = string_position(start)
    n = string_position(count)
    if pos < 1 or n < 0:
        return ILLEGAL_ARGUMENT_NAN
    s = cell_text(text)
    return s[: pos - 1] + cell_text(new_text) + s[pos - 1 + n :]

@propagate_errors
def substitute(text: Any, old_text: Any, new_text: Any, instance: Any = OMITTED) -> str | float:
    # ScInterpreter::ScSubstitute (interpr1.cxx): empty old_text is a no-op; instance < 1 is Err:502.
    s = cell_text(text)
    old_s = cell_text(old_text)
    new_s = cell_text(new_text)
    occ: int | None = None
    if instance is not OMITTED:
        occ = string_position(instance)
        if occ < 1:
            return ILLEGAL_ARGUMENT_NAN
    if not old_s:
        return s
    if occ is None:
        return s.replace(old_s, new_s)
    pos = -1
    start = 0
    for _idx in range(occ):
        pos = s.find(old_s, start)
        if pos < 0:
            return s
        start = pos + len(old_s)
    return s[:pos] + new_s + s[pos + len(old_s) :]


def _cell_number(val: Any) -> float | None:
    """Calc number in a range cell, or None when the cell is blank or text.

    TRUE is 1 and FALSE is 0. Text, including ``"5"``, is not a number
    (GetDoubleArray / ScSumProduct skip ElementNaN and strings). ValueError
    and TypeError are None, while OverflowError from a huge integer propagates
    so the caller can return NaN for the call.
    """
    if val is None or isinstance(val, str):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def subtotal(fn_num: Any, r: Any) -> float | str:
    # A text fn_num raises ValueError here, which the worker returns as #VALUE!.
    fn = int(float(fn_num))
    # dtype=object keeps True and "5" distinct. Default asarray turned
    # [1, True, "5"] into strings, then float("True") dropped the bool
    # and float("5") added the text.
    flat = np.asarray(r, dtype=object).ravel()
    # ScSubTotal (interpr1.cxx) subtracts 100 once for the hidden-row codes
    # 101–111. This helper cannot see hidden rows, so 109 is still SUM.
    # fn % 100 mapped 201 onto AVERAGE and 211 onto VARP.
    if fn > 100:
        fn -= 100
    if fn < 1 or fn > 11:
        return float("nan")
    # ScSubTotal returns the first error except for COUNT (2) and COUNTA (3), so only COUNT and COUNTA reach the loop with a NaN.
    if fn not in (2, 3):
        err = first_error(flat)
        if err is not None:
            return err
    nums: list[float] = []
    for x in flat:
        try:
            v = _cell_number(x)
        except OverflowError:
            return float("nan")
        if v is not None and not math.isnan(v):
            nums.append(v)
    arr = np.asarray(nums, dtype=float)
    if fn == 1:
        # Empty AVERAGE is #DIV/0!.
        return float(np.mean(arr)) if len(arr) else float("nan")
    if fn == 2:
        return float(len(arr))
    if fn == 3:
        return float(sum(1 for x in flat if not is_range_blank(x) and x != ""))
    if fn == 4:
        return float(np.max(arr)) if len(arr) else 0.0
    if fn == 5:
        return float(np.min(arr)) if len(arr) else 0.0
    if fn == 6:
        # np.prod([]) is 1.0; the length guard keeps an empty PRODUCT at 0.
        return float(np.prod(arr)) if len(arr) else 0.0
    if fn == 7:
        # STDEV.S/VAR.S need 2 samples, STDEV.P/VAR.P need 1; variance() returns NaN without warning.
        return variance(arr, 1, root=True)
    if fn == 8:
        return variance(arr, 0, root=True)
    if fn == 9:
        return float(np.sum(arr))
    if fn == 10:
        return variance(arr, 1)
    return variance(arr, 0)


def sumif(r: Any, crit: Any, sr: Any | None = None) -> float | str:
    res = criteria_reduce(r if sr is None else sr, [(r, crit)], sum)
    return float("nan") if res is None else res


def sumifs(sr: Any, *args: Any) -> float | str:
    # Criteria ranges must match the sum range in shape. A shorter range, or a
    # 2x3 next to a 3x2, must not truncate or line up after ravel; that is NaN
    # here, same as an odd argument count (ScSumIfs rejects odd arity before
    # inspecting the sum range, so a text sum range with odd args still returns
    # NaN). No pairs still sums nothing.
    if not args:
        return 0.0
    pairs = criteria_pairs(args)
    if pairs is None:
        return float("nan")
    if is_coded_error(sr):
        # An error cell sum range follows criterion-error, match, then error order.
        err = criterion_error(c for _r, c in pairs)
        if err is not None:
            return err
        mask = multi_criteria_mask(pairs)
        if mask is None or mask.size != 1:
            return float("nan")
        return (sr.strip() if isinstance(sr, str) else float(sr)) if mask.any() else 0.0
    if isinstance(sr, str):
        return 0.0
    res = criteria_reduce(sr, pairs, sum)
    return float("nan") if res is None else res

_SUM_NUMBER_KINDS = frozenset("biuf")
_SUM_CELL_TYPES = frozenset({int, float})


def _sum_numbers(arg: Any) -> list[Any]:
    """The numbers of one SUM argument that SUM adds (IterateParameters, interpr6.cxx).

    Cells arrive as int or float for a number (a TRUE() cell is 1), str for text, bool for the
    text TRUE or FALSE, and None for a blank or "". A blank in a large numeric range arrives as a
    plain NaN. Only the numbers count. A computed array of numbers or comparison results counts
    every element, TRUE as 1. A computed error token, such as "#REF!" from calc.index, is an
    error; text in a cell is text, because an error cell stops =PY() before SUM runs.
    """
    if isinstance(arg, np.ndarray) and arg.dtype.kind in _SUM_NUMBER_KINDS:
        return arg.astype(float, copy=False).ravel().tolist()
    if isinstance(arg, CalcRange):
        try:
            return [v for row in arg.values for v in row if type(v) in _SUM_CELL_TYPES and (v == v or nan_error_code(v))]
        except TypeError:
            pass
    values = flatten_range(arg) if is_range_like(arg) else [arg]
    return [
        error_nan(v) if isinstance(v, str) and is_error_token(v) else v
        for v in values
        if type(v) in _SUM_CELL_TYPES or isinstance(v, (np.integer, np.floating)) or (isinstance(v, str) and is_error_token(v))
    ]


def sum_(*args: Any) -> float | str:
    """SUM (ScSum, interpr6.cxx) over cells and computed values.

    Numbers add up. Text, the logical text that Python receives as True or False, and blanks
    are skipped, as Calc skips them in a reference. The leftmost argument's error is the result
    (SUM(NA();1/0) is #N/A). The sum is compensated (math.fsum), close to Calc's
    Kahan-Babuska summation, and needs one pass over each range.
    """
    # A reference keeps its CalcRange, so text in a one-cell reference is skipped like any cell text.
    parts = [_sum_numbers(aggregate_value(arg)) for arg in args]
    for numbers in parts:
        if any(v != v for v in numbers):
            return first_error([v for v in numbers if v != v]) or float("nan")
    try:
        total = math.fsum(v for numbers in parts for v in numbers)
    except OverflowError:
        return float("nan")  # Calc shows #NUM! for an overflow
    return finite_or_nan(total)


def product(*args: Any) -> float | str:
    """PRODUCT (ScProduct, interpr6.cxx), with SUM's rules for its arguments.

    Numbers multiply. Text, the logical text that Python receives as True or False, and blanks in
    a reference are skipped; a computed argument goes through calc.sum_scalar. The leftmost
    argument's error is the result. With no number at all the result is 0, as in Calc:
    PRODUCT(A1:A2) is 0 when both cells hold text.
    """
    parts = [_sum_numbers(aggregate_value(arg)) for arg in args]
    for numbers in parts:
        if any(v != v for v in numbers):
            return first_error([v for v in numbers if v != v]) or float("nan")
    values = [float(v) for numbers in parts for v in numbers]
    if not values:
        return 0.0
    total = math.prod(values)
    return total if math.isfinite(total) else error_nan("#NUM!")


def sum_scalar(value: Any, reference: bool = False) -> Any:
    """A SUM argument that is a computed value, not a reference (IterateParameters, interpr6.cxx).

    TRUE and FALSE count as 1 and 0, text is #VALUE! (Calc's default conversion setting) and an
    error token is that error. A computed array counts its numbers and logicals and skips its
    text. ``value`` may be a function: a raised error (1/0) is then that argument's error, so
    SUM can return the leftmost error as Calc does: IFNA(SUM(NA();1/0);0) is 0. With
    ``reference`` the value is a reference (INDEX(...)): only a raised error is changed.
    """
    if callable(value):
        try:
            value = value()
        except CodeError:
            raise
        except CalcErrorValue as exc:
            return error_nan(str(exc))
        except ZeroDivisionError:
            return DIV0_NAN
        except OverflowError:
            return error_nan("#NUM!")
        except (ValueError, TypeError, ArithmeticError):
            return VALUE_NAN
    if reference or isinstance(value, CalcRange):
        return value
    if isinstance(value, (bool, np.bool_)):
        return float(value)
    if isinstance(value, np.ndarray):
        if value.dtype.kind == "b":
            return value.astype(float)
        if value.dtype == object:
            return np.array(
                [float(v) if isinstance(v, (bool, np.bool_)) else v for v in value.ravel()], dtype=object
            )
        return value
    if isinstance(value, str):
        # A quoted text from the formula is text even when it spells an error.
        return error_nan(value) if is_error_token(value) and not isinstance(value, CalcText) else VALUE_NAN
    if value is None:
        return 0.0
    return value


@calc_function
def sumproduct(*args: Any) -> float | str:
    if not args:
        return 0.0
    # One value, whether a scalar such as K1>1 or a one-cell range K1:K1, is a 1x1 array, so
    # SUMPRODUCT(K1:K1;J1:J1>1) multiplies the two cells instead of failing on a shape mismatch.
    arrays = [np.asarray(a, dtype=object) for a in args]
    arrays = [a.reshape(1, 1) if a.size == 1 else a for a in arrays]
    # Excel SUMPRODUCT returns #VALUE! when the arrays are not the same shape.
    # Ravelling and stopping at min_len must not drop the tail and return a partial sum.
    shape = arrays[0].shape
    if any(a.shape != shape for a in arrays):
        return float("nan")
    total = 0.0
    for cells in zip(*(a.ravel() for a in arrays)):
        # MergeDoubleArrayMultiply (scmatrix.cxx): text makes the row count as 0, even beside an error.
        if any(isinstance(v, str) and v != "" and not is_calc_error(v) for v in cells):
            continue
        # The arrays are multiplied from the last one, so its error wins. A blank is 0 and keeps an error.
        err = first_error(reversed(cells))
        if err is not None:
            return err
        total += math.prod(_cell_number(v) or 0.0 for v in reversed(cells))
    # ScSumProduct (TreatDoubleError): overflow produces NaN.
    return finite_or_nan(float(total))


def ref_cells(value: Any) -> Any:
    """A SUMX operand that is a reference in Calc, as a CalcRange so its cells keep their types.

    INDEX returns a plain list, and a single cell of it as a scalar, so without this a cell holding
    the text TRUE would count as 1 and a cell holding the text "#REF!" would be that error.
    INDEX's own error ("#REF!" when it is out of bounds) is a CalcErrorToken and stays the error.
    A cell holding the text "#REF!" is a plain str and becomes a one-cell range, so it stays text.
    """
    if isinstance(value, CalcRange) or isinstance(value, CalcErrorToken):
        return value
    if isinstance(value, np.ndarray):
        value = value.tolist()
    if isinstance(value, (list, tuple)):
        return CalcRange([list(row) if isinstance(row, (list, tuple)) else [row] for row in value])
    return CalcRange([[value]])


def _sumx_grid(arg: Any) -> np.ndarray:
    """The cells of a SUMX2MY2/SUMX2PY2/SUMXMY2 argument as a 2-D grid; a blank is None."""
    if isinstance(arg, CalcRange):
        rows = [[None if is_range_blank(v) else v for v in row] for row in arg.values]
        return np.array(rows, dtype=object).reshape(len(rows), len(rows[0]) if rows else 0)
    # A computed TRUE or FALSE (TRUE(), A1:A3>0) is the number 1 or 0; in a cell it is text.
    grid = np.vectorize(lambda v: float(v) if isinstance(v, (bool, np.bool_)) else v, otypes=[object])(np.asarray(arg, dtype=object))
    if grid.ndim == 0:
        return grid.reshape(1, 1)
    return grid.reshape(1, -1) if grid.ndim == 1 else grid


def _sumx_number(val: Any) -> float | None:
    """A SUMXMY2 operand as matrix subtraction reads it: a blank is 0, TRUE/FALSE are 1/0,
    numeric text is its number and other text is None (#VALUE!)."""
    if val is None:
        return 0.0
    if isinstance(val, (bool, np.bool_)):
        return float(val)
    if isinstance(val, str):
        logical = _LOGICAL_TEXT.get(val.strip().upper())
        if logical is not None:
            # Calc's number scanner reads the text TRUE and FALSE: SUMXMY2("TRUE";2) is 1.
            return logical
        return parse_number_text(val.strip(), for_value=True) if val.strip() else None
    return float(val)


def _sumx(x: Any, y: Any, term: Callable[[float, float], float], numbers_only: bool) -> float | str:
    """SUMX2MY2, SUMX2PY2 and SUMXMY2 (ScSumX2MY2, ScSumX2DY2, ScSumXMY2; interpr5.cxx).

    The two arguments must have the same rows and columns, or the result is #VALUE!. An error
    in either is the result. SUMX2MY2 and SUMX2PY2 use only the pairs where both cells are
    numbers. SUMXMY2 subtracts the arrays first: a blank is 0, numeric text and TRUE count, and
    other text is #VALUE!.
    """
    gx, gy = _sumx_grid(x), _sumx_grid(y)
    if gx.shape != gy.shape:
        return VALUE_NAN
    # An error cell stops =PY() before it runs, so the text "#REF!" in a reference is text;
    # a computed error token (calc.index's "#REF!") or a coded NaN is an error.
    cells = [(v, isinstance(arg, CalcRange)) for arg, grid in ((x, gx), (y, gy)) for v in grid.ravel()]
    err = first_error(v for v, ref in cells if v is not None and not (ref and isinstance(v, str)))
    if err is not None:
        return err
    terms = []
    for a, b in zip(gx.ravel(), gy.ravel()):
        if numbers_only:
            if not (is_number(a) and is_number(b)):
                continue
            fa, fb = float(a), float(b)
        else:
            na, nb = _sumx_number(a), _sumx_number(b)
            if na is None or nb is None:
                return VALUE_NAN
            fa, fb = na, nb
        terms.append(term(fa, fb))
    try:
        total = math.fsum(terms)
    except (OverflowError, ValueError):
        total = math.inf  # the terms overflow, or hold both +inf and -inf
    # #NUM! as a coded error, so IFNA(SUMX2PY2(...);0) keeps it as Calc does.
    return total if math.isfinite(total) else error_nan("#NUM!")


def sumx2my2(x: Any, y: Any) -> float | str:
    """Sum of x^2 - y^2 over the pairs of numbers."""
    return _sumx(x, y, lambda a, b: a * a - b * b, True)


def sumx2py2(x: Any, y: Any) -> float | str:
    """Sum of x^2 + y^2 over the pairs of numbers."""
    return _sumx(x, y, lambda a, b: a * a + b * b, True)


def sumxmy2(x: Any, y: Any) -> float | str:
    """Sum of (x - y)^2 over every pair, after Calc's array subtraction."""
    return _sumx(x, y, lambda a, b: (a - b) * (a - b), False)


@calc_function
def sumsq(*args: Any) -> float | str:
    flat = [np.asarray(arg, dtype=object).ravel() for arg in args]
    # ScSumSQ -> IterateParameters (interpr6.cxx) pops arguments from the last,
    # so the first error of the last argument containing one is the result; text and blanks are skipped.
    err = first_error(v for cells in reversed(flat) for v in cells)
    if err is not None:
        return err
    total = 0.0
    for cells in flat:
        for val in cells:
            num = _cell_number(val)
            if num is None:
                continue
            total += num * num
    # TreatDoubleError: overflow produces NaN.
    return finite_or_nan(float(total))


@propagate_errors
def syd(cost: Any, salvage: Any, life: Any, per: Any) -> float:
    # ScInterpreter::ScSYD (interpr2.cxx): uses o3tl::div_allow_zero, so a zero denominator
    # gives +/-inf or NaN; either is #NUM! (IllegalFPOperation), not #DIV/0! like ScSLN.
    # ScSYD does not range-check per (unlike Excel, which returns #NUM! for per > life).
    c = float(cost)
    s = float(salvage)
    l_val = float(life)
    p = float(per)
    denom = l_val * (l_val + 1.0) / 2.0
    if denom == 0.0:
        return float("nan")
    return finite_or_nan((c - s) * (l_val - p + 1.0) / denom)


# Excel 2010 names: interpr4.cxx dispatches each _MS/_INC/_EQ opcode and its
# legacy opcode to the same handler (ScNormInv, ScSNormInv, ScPercentrank, ScQuartile, ScRank).
norm_inv = norminv
norm_s_inv = normsinv
percentrank_inc = percentrank
quartile_inc = quartile
rank_eq = rank


@propagate_errors
def randarray(rows: Any = 1, cols: Any = 1, lo: Any = 0.0, hi: Any = 1.0, whole: Any = False) -> list[list[float]] | float:
    # ScRandArray (interpr1.cxx): whole=True rounds bounds away from zero; lo > hi or rows/cols <= 0 is Err:502.
    r = whole_number(rows)
    c = whole_number(cols)
    mn = 0.0 if lo is None else float(lo)
    mx = 0.0 if hi is None else float(hi)
    if r <= 0 or c <= 0 or not math.isfinite(mn) or not math.isfinite(mx):
        return ILLEGAL_ARGUMENT_NAN
    is_int = as_nonzero(whole)
    if is_int:
        mn = math.copysign(math.ceil(abs(mn)), mn)
        mx = math.copysign(math.ceil(abs(mx)), mx)
    if mn > mx:
        return ILLEGAL_ARGUMENT_NAN
    if r * c > MAX_GENERATED_CELLS:
        return VALUE_NAN
    rng = np.random.default_rng()
    if is_int:
        if not math.isfinite((mx + 1.0) - mn):
            # Halve wide intervals so Generator.uniform does not overflow hi - lo.
            samples = 2.0 * rng.uniform(0.5 * mn, 0.5 * mx, size=(r, c))
            return np.clip(np.floor(samples), mn, mx).tolist()
        return np.minimum(np.floor(rng.uniform(mn, mx + 1, size=(r, c))), mx).tolist()
    if not math.isfinite(mx - mn):
        return np.clip(2.0 * rng.uniform(0.5 * mn, 0.5 * mx, size=(r, c)), mn, mx).tolist()
    return rng.uniform(mn, mx, size=(r, c)).tolist()


@propagate_errors
def sequence(rows: Any, cols: Any = 1, start: Any = 1.0, step: Any = 1.0) -> list[list[float]] | float:
    # ScMatSequence (interpr5.cxx): rows/cols <= 0 is Err:502; cumsum matches Calc's repeated addition.
    r = whole_number(rows)
    c = whole_number(cols)
    s = 0.0 if start is None else float(start)
    st = 0.0 if step is None else float(step)
    if r <= 0 or c <= 0 or not math.isfinite(s) or not math.isfinite(st):
        return ILLEGAL_ARGUMENT_NAN
    if r * c > MAX_GENERATED_CELLS:
        return VALUE_NAN
    vals = np.cumsum(np.r_[s, np.full(r * c - 1, st, dtype=float)])
    return vals.reshape(r, c).tolist()


@propagate_errors
def roundsig(value: Any, digits: Any) -> float:
    """Round to ``digits`` significant digits, matching LibreOffice ``ROUNDSIG``."""
    # ScInterpreter::ScRoundSignificant (interpr2.cxx): converts both arguments (GetDouble)
    # before checking approxFloor(digits) < 1 (Err:502), so text value raises #VALUE! first.
    d = 0.0 if digits is None else float(digits)
    x = 0.0 if value is None else float(value)
    if d == math.inf:
        return 0.0 if x == 0.0 else float("nan")
    # approx_floor raises OverflowError on +-inf; Calc's approxFloor(-inf) < 1 is Err:502.
    sig = -1 if d == -math.inf else approx_floor(d)
    if sig < 1:
        return ILLEGAL_ARGUMENT_NAN
    if x == 0.0:
        return 0.0
    if not math.isfinite(x):
        return float("nan")
    # Port ScInterpreter::RoundSignificant (interpr2.cxx:1057-1074) and rtl_math_round.
    temp = math.floor(math.log10(abs(x))) + 1 - sig
    try:
        if temp < 0:
            scale = 10.0 ** (-temp)
            f_in = x * scale
            res = math.copysign(approx_floor(abs(f_in) + 0.5), f_in) / scale
        else:
            scale = 10.0**temp
            f_in = x / scale
            res = math.copysign(approx_floor(abs(f_in) + 0.5), f_in) * scale
    except OverflowError:
        return float("nan")
    return finite_or_nan(res)


def round_(number: Any, digits: Any = OMITTED) -> float | str | np.ndarray:
    """ROUND half away from zero, on the 15-digit value Calc shows (ScRound, rtl::math::round)."""
    if digits is OMITTED:
        return map_number_args(lambda x: calc_round(x, OMITTED, ROUND_HALF_UP), number)
    return map_number_args(lambda x, d: calc_round(x, d, ROUND_HALF_UP), number, digits)


def roundup(number: Any, digits: Any = OMITTED) -> float | str | np.ndarray:
    """ROUNDUP away from zero, on the 15-digit value Calc shows."""
    if digits is OMITTED:
        return map_number_args(lambda x: calc_round(x, OMITTED, ROUND_UP), number)
    return map_number_args(lambda x, d: calc_round(x, d, ROUND_UP), number, digits)


def rounddown(number: Any, digits: Any = OMITTED) -> float | str | np.ndarray:
    """ROUNDDOWN toward zero, on the 15-digit value Calc shows."""
    if digits is OMITTED:
        return map_number_args(lambda x: calc_round(x, OMITTED, ROUND_DOWN), number)
    return map_number_args(lambda x, d: calc_round(x, d, ROUND_DOWN), number, digits)


def row_numbers(first: int, last: int) -> np.ndarray:
    """ROW of a range: the row numbers first..last as one column, like the range itself."""
    return np.arange(first, last + 1, dtype=float).reshape(-1, 1)


def switch(value: Any, *args: Any) -> Any:
    """Calc SWITCH (ScSwitch_MS, sc/source/core/tool/interpr8.cxx): the result of the first case that
    matches ``value``, else the default, else #N/A. Computed cases and results arrive as functions, so
    only the ones Calc needs run. A case that fails is skipped, except when ``value`` is 0 or empty:
    there Calc's fallback 0.0 or "" matches and the error is the result. The importer enforces Calc's
    minimum of three arguments."""
    for i in range(0, len(args) - 1, 2):
        try:
            case = lazy_value(args[i])
        except CodeError:
            raise  # a sandbox refusal is not a formula error
        except Exception:
            # An empty case matches exactly the values 0 and "".
            if is_case(value, None):
                raise
            continue
        if is_case(value, case):
            return lazy_value(args[i + 1])
    return lazy_value(args[-1]) if len(args) % 2 else NA_NAN
