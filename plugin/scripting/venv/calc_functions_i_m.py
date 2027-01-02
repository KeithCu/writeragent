# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Calc formula parity helpers for =PY() and spreadsheet import (auto-imported as ``calc``).

Spreadsheet import translates sheet functions to these helpers; where Calc and Excel differ they follow Calc (see calc_functions_util).
"""

from __future__ import annotations

import cmath
import math
import re
import statistics
import sys
import unicodedata
from collections import Counter
from typing import Any, Callable, cast

import numpy as np

from plugin.contrib.compiled_python_executor import CodeError
from plugin.scripting.calc_range import CalcRange

from .calc_functions_util import (
    OMITTED,
    calc_iso_ceiling,
    map_number_args,
    date_part,
    time_part,
    ILLEGAL_ARGUMENT_NAN,
    CalcErrorValue,
    CalcErrorToken,
    CalcText,
    MAX_GENERATED_CELLS,
    VALUE_NAN,
    aggregate_value,
    as_2d,
    as_nonzero,
    cell_float,
    cell_text,
    cell_value,
    clean_paired_arrays,
    a_function,
    collect_a_values,
    collect_nonneg_ints,
    criteria_pairs,
    criteria_reduce,
    criterion_error,
    extract_numeric_array,
    finite_or_nan,
    first_error,
    found_cell,
    from_complex,
    is_calc_error,
    is_number,
    is_empty_in,
    lazy_value,
    least_squares,
    match_criteria,
    multi_criteria_mask,
    nan_error_code,
    npf_period_payment,
    npf_result,
    propagate_errors,
    py_str,
    regression_inputs,
    regression_result,
    serial_to_date,
    sorted_match,
    string_position,
    whole_number,
    yearfrac,
)
from .calc_functions_d_h import duration
from .calc_functions_n_s import slope
from .calc_functions_t_z import xmatch
from .coerce import HiddenEmptyCell, is_blank_value


__all__ = [
    "blank_flag",
    "iso_ceiling",
    "iferror",
    "ifna",
    "imabs",
    "imaginary",
    "imargument",
    "imconjugate",
    "imcos",
    "imcosh",
    "imcot",
    "imcsc",
    "imcsch",
    "imdiv",
    "imexp",
    "imln",
    "imlog10",
    "imlog2",
    "impower",
    "improduct",
    "imreal",
    "imsec",
    "imsech",
    "imsin",
    "imsinh",
    "imsqrt",
    "imsub",
    "imsum",
    "imtan",
    "imtanh",
    "index",
    "intercept",
    "intrate",
    "ipmt",
    "irr",
    "is_empty",
    "isblank",
    "iserr",
    "iserror",
    "iserror_raised",
    "iseven",
    "islogical",
    "isna",
    "isnontext",
    "isnumber",
    "isodd",
    "isoweeknum",
    "ispmt",
    "istext",
    "jis",
    "join",
    "kurt",
    "large",
    "lcm",
    "left",
    "linest",
    "literal_text",
    "logest",
    "logical",
    "loginv",
    "lognormdist",
    "lookup",
    "mask",
    "match",
    "matches",
    "max_or_zero",
    "maxa",
    "maxifs",
    "mdeterm",
    "mduration",
    "mid",
    "min_or_zero",
    "mina",
    "minifs",
    "minute",
    "minverse",
    "mirr",
    "mmult",
    "mode",
    "mode_sngl",
    "month",
    "mround",
    "mtrans",
    "multinomial",
    "munit",
]


def iferror(f: Callable[[], Any], alt: Any) -> Any:
    # NaN and Calc error tokens (#VALUE!, #REF!, …). A float-only check misses the tokens.
    # Re-raise CodeError before the broad catch so sandbox refusals are not hidden.
    val: Any = None
    try:
        val = f()
        failed = is_calc_error(cell_value(val))
    except CodeError:
        raise
    except Exception:
        failed = True
    return lazy_value(alt) if failed else val


def ifna(f: Callable[[], Any], alt: Any) -> Any:
    # Catches #N/A values and ValueError/TypeError/OverflowError from an #N/A operand
    # (e.g. np.int64 of a NaN or token, text + number, or a date built from INT_MIN).
    # Same CodeError re-raise as iferror; IndexError is not caught because
    # translated INDEX and lookups use helpers that return error values.
    val: Any = None
    try:
        val = f()
        failed = isna(val)
    except CodeError:
        raise
    except CalcErrorValue as exc:
        if exc.token != "#N/A":
            raise
        failed = True
    except (ValueError, TypeError, OverflowError):
        failed = True
    return lazy_value(alt) if failed else val


def _parse_complex(val: Any) -> tuple[complex, str]:
    """Parse a Calc complex into ``(number, suffix)``.

    ``suffix`` is ``"i"``, ``"j"``, or ``""`` when the text has no imaginary
    unit. ``Complex::Add`` / ``Mult`` (``analysishelper.hxx``) keep the first
    non-empty unit: a real number stores ``c == '\\0'`` and does not override
    it. Callers keep that first unit, so ``IMSUM`` of ``j`` values answers in ``j``, not ``i``.

    A bool is a number. It is an ``int`` subclass, and ``str(True)`` is not
    a complex literal.
    """
    if isinstance(val, (bool, np.bool_, int, float, complex)):
        return complex(val), ""
    text = str(val).replace(" ", "")
    suffix = ""
    if text and text[-1] in "ijIJ":
        suffix = "j" if text[-1] in "jJ" else "i"
    py_text = text.replace("i", "j").replace("I", "j").replace("J", "j")
    # invalid text raises ValueError; callers map that to "#VALUE!"
    return complex(py_text), suffix


def _im_suffix(first: str, second: str = "") -> str:
    """First imaginary unit wins. A real number has an empty suffix.

    ``Complex::Add`` and ``Mult`` (``analysishelper.hxx``) do
    ``if (!c) c = other.c``. ``GetString`` writes ``j`` only when the
    stored unit is ``j``; otherwise it writes ``i``.
    """
    return first or second or "i"


_IM_ERRORS = (ValueError, TypeError, OverflowError, ZeroDivisionError)


def _im_unary(fn: Callable[[complex], complex]) -> Callable[[Any], Any]:
    @propagate_errors
    def wrapper(inumber: Any) -> str:
        try:
            number, suffix = _parse_complex(inumber)
            return from_complex(fn(number), _im_suffix(suffix))
        except _IM_ERRORS:
            return "#VALUE!"

    return wrapper


def _im_binary(fn: Callable[[complex, complex], complex]) -> Callable[[Any, Any], Any]:
    @propagate_errors
    def wrapper(inumber1: Any, inumber2: Any) -> str:
        try:
            left, left_suffix = _parse_complex(inumber1)
            right, right_suffix = _parse_complex(inumber2)
            return from_complex(fn(left, right), _im_suffix(left_suffix, right_suffix))
        except _IM_ERRORS:
            return "#VALUE!"

    return wrapper


def _im_float(fn: Callable[[complex], float]) -> Callable[[Any], Any]:
    @propagate_errors
    def wrapper(inumber: Any) -> float:
        # getImabs / getImargument return finiteOrThrow(result). A
        # non-finite magnitude is NaN here. inf would not trip IFERROR:
        # is_calc_error(inf) is false. String IM functions still catch
        # inside _im_unary and return "#VALUE!".
        result = float(fn(_parse_complex(inumber)[0]))
        return finite_or_nan(result)

    return wrapper


imabs = _im_float(abs)
imaginary = _im_float(lambda c: c.imag)


@_im_float
def imargument(c: complex) -> float:
    # Complex::Arg (analysishelper.cxx) throws when both parts are 0.
    # cmath.phase(0) is 0. A ValueError here would be #VALUE!; arg(0) is #NUM!.
    if c.real == 0.0 and c.imag == 0.0:
        return float("nan")
    return cmath.phase(c)


imconjugate = _im_unary(lambda c: c.conjugate())
imcos = _im_unary(cmath.cos)
imcosh = _im_unary(cmath.cosh)
imcot = _im_unary(lambda c: 1.0 / cmath.tan(c))
imcsc = _im_unary(lambda c: 1.0 / cmath.sin(c))
imcsch = _im_unary(lambda c: 1.0 / cmath.sinh(c))
imdiv = _im_binary(lambda left, right: left / right)
imexp = _im_unary(cmath.exp)
imln = _im_unary(cmath.log)
imlog10 = _im_unary(cmath.log10)


@_im_unary
def imlog2(c: complex) -> complex:
    # cmath.log(0) raises. from_complex rejects a non-finite log.
    return cmath.log(c, 2)


def _complex_power(c: complex, power: float) -> complex:
    """std::pow(complex, double) as Complex::Power (analysishelper.cxx) gets it from libstdc++:
    a positive real base uses the real pow, anything else polar(exp(y * log|c|), y * arg(c)).
    So IMPOWER("i";2) is -1+1.22464679914735e-16i in Calc, where Python's c ** y gives -1."""
    if c.imag == 0.0 and c.real > 0.0:
        return complex(c.real**power)
    if c == 0:
        # Complex::Power rejects a power <= 0 of zero; log(0) is -inf, so the result is 0.
        if power <= 0:
            raise ValueError("zero to a power <= 0")
        return 0j
    log_c = cmath.log(c)
    return cmath.rect(math.exp(power * log_c.real), power * log_c.imag)


@propagate_errors
def impower(inumber: Any, number: Any) -> str:
    try:
        number_c, suffix = _parse_complex(inumber)
        power = float(number)
        return from_complex(_complex_power(number_c, power), _im_suffix(suffix))
    except _IM_ERRORS:
        return "#VALUE!"


def _im_fold(args: tuple[Any, ...], op: Callable[[complex, complex], complex]) -> str:
    """IMSUM and IMPRODUCT.

    ``ComplexList::Append`` (``analysishelper.cxx``) skips a blank and an
    empty string. ``getImsum`` and ``getImproduct`` both return
    ``Complex(0)`` when nothing remains, so an empty product is 0, not 1.
    The fold starts at the first value so a single ``"j"`` keeps that unit.
    """
    try:
        acc: complex | None = None
        suffix = ""
        for arg in args:
            for value in np.asarray(arg, dtype=object).ravel():
                if value is None or value == "":
                    continue
                number, unit = _parse_complex(value)
                if acc is None:
                    acc = number
                    suffix = unit
                else:
                    acc = op(acc, number)
                    if not suffix:
                        suffix = unit
        if acc is None:
            acc = complex(0)
        return from_complex(acc, _im_suffix(suffix))
    except _IM_ERRORS:
        return "#VALUE!"


@propagate_errors
def improduct(*args: Any) -> str:
    return _im_fold(args, lambda left, right: left * right)


imreal = _im_float(lambda c: c.real)
imsec = _im_unary(lambda c: 1.0 / cmath.cos(c))
imsech = _im_unary(lambda c: 1.0 / cmath.cosh(c))
imsin = _im_unary(cmath.sin)
imsinh = _im_unary(cmath.sinh)
imsqrt = _im_unary(cmath.sqrt)
imsub = _im_binary(lambda left, right: left - right)


@propagate_errors
def imsum(*args: Any) -> str:
    return _im_fold(args, lambda left, right: left + right)


imtan = _im_unary(cmath.tan)
imtanh = _im_unary(cmath.tanh)


def _index_error(err: Any) -> Any:
    """INDEX's own error, marked so calc.ref_cells can tell it from a cell holding the same text."""
    return CalcErrorToken(err) if isinstance(err, str) else err


def index(source: Any, row: Any = 0, col: Any = None) -> Any:
    """INDEX of a range. 0 or a blank row or column picks the whole row or column."""
    # ScIndex (interpr1.cxx) pops the column first, so its error wins; 0 or a blank is the whole row or column.
    err = first_error([cell_value(col), cell_value(row)])
    if err is not None:
        return _index_error(err)
    try:
        r, c = whole_number(row), whole_number(col)
    except (ValueError, TypeError, OverflowError):
        return CalcErrorToken("#VALUE!")
    if r < 0 or c < 0:
        return CalcErrorToken("Err:502")
    arr = np.asarray(source, dtype=object)
    if arr.ndim < 2:
        arr = arr.reshape(-1, 1)
    # A one-row range with only a row argument is indexed along the row.
    if col is None and arr.shape[0] == 1:
        r, c = 0, r
    if r > arr.shape[0] or c > arr.shape[1]:
        return CalcErrorToken("#REF!")
    if r:
        arr = arr[r - 1 : r]
    if c:
        arr = arr[:, c - 1 : c]
    if arr.size == 1:
        return found_cell(arr[0, 0], source)
    return [[None if is_empty_in(cell, source) else cell for cell in line] for line in arr.tolist()]


@propagate_errors
def intercept(data_y: Any, data_x: Any) -> float:
    # slope drops text pairs. Re-parsing the original arrays with
    # dtype=float raised ValueError once slope had already accepted the
    # numeric pairs (intercept([1, "text", 3], [1, 2, 3])).
    cleaned = clean_paired_arrays(data_y, data_x)
    if cleaned is None:
        return float("nan")
    y, x = cleaned
    s = slope(y, x)
    # slope NaN already propagates through the intercept formula
    return float(np.mean(y) - s * np.mean(x))


@propagate_errors
def intrate(settlement: Any, maturity: Any, investment: Any, redemption: Any, basis: Any = 0) -> float:
    s = float(settlement)
    m = float(maturity)
    inv = float(investment)
    red = float(redemption)
    b = int(float(basis))
    if s >= m or inv <= 0 or red <= 0 or b < 0 or b > 4:
        return float("nan")
    yf = yearfrac(s, m, b)
    # a NaN yearfrac already makes the quotient NaN
    # yf == 0 would be ZeroDivisionError (#DIV/0!). Excel INTRATE is #NUM!.
    if yf == 0:
        return float("nan")
    # Non-finite quotient is NaN (Excel/Calc INTRATE returns #NUM!).
    res = (red - inv) / inv / yf
    return finite_or_nan(res)


@propagate_errors
def ipmt(rate: Any, per: Any, nper: Any, pv_val: Any, fv_val: Any = 0, type_val: Any = 0) -> float:
    return npf_period_payment("ipmt", rate, per, nper, pv_val, fv_val, type_val)


@propagate_errors
def irr(values: Any, guess: Any = 0.1) -> float:
    # numpy-financial 1.1 irr ignores guess and returns one polynomial root
    # (smallest magnitude). Excel IRR(values, guess) is Newton's method from
    # that guess: guess 0.1 and 0.5 on [-5, 10.5, 1, -8, 1] are different
    # roots (~0.089 and ~0.71). Keep this solver.
    vals = np.asarray(values, dtype=float).ravel()
    estimated = float(guess)
    # ScIRR (interpr2.cxx) starts at 0.1 when the guess is -1. (1+x)**i
    # is 0 there, so Newton never moves and a cashflow such as [-1, 1]
    # came back NaN instead of 0. A later step that lands on -1 returns NaN
    # below (#NUM!, not #DIV/0!). A huge (1+x)**i raises OverflowError,
    # which the worker returns as #NUM!.
    x = 0.1 if estimated == -1.0 else estimated
    # ScIRR stops when the rate step drops below SCdEpsilon (1e-7), and it gives
    # up after 20 steps (NoConvergence). The stop is the step, not
    # abs(NPV) < 1e-7: at a 1e9 scale the NPV residual sticks near 1.2e-7 while
    # the step is already ~1e-16, so an NPV test would return NaN for a rate
    # Calc finds. A guess of exactly 0 that lands within 1e-7 of 0 is snapped
    # to 0 before that check.
    eps = 1.0
    for _unused in range(20):
        if not math.isfinite(x) or x == -1.0:
            return float("nan")
        f = 0.0
        df = 0.0
        # Divergent guesses overflow to inf/nan (caught by isfinite above); no RuntimeWarning.
        with np.errstate(all="ignore"):
            for i, v in enumerate(vals):
                f += v / ((1 + x) ** i)
                if i > 0:
                    df -= i * v / ((1 + x) ** (i + 1))
        if df == 0.0:
            break
        x_new = x - f / df
        eps = abs(x_new - x)
        x = x_new
        if not eps > 1e-7:
            break
    if estimated == 0.0 and math.isfinite(x) and abs(x) < 1e-7:
        x = 0.0
    if eps < 1e-7 and math.isfinite(x):
        return float(x)
    return float("nan")


def blank_flag(flag: Any) -> bool:
    """The value of Calc's ISBLANK(cell), passed to =PY() as its own argument."""
    value = cell_value(flag)
    if isinstance(value, np.ndarray):
        value = value.ravel()[0] if value.size else None
    elif isinstance(value, (list, tuple)):
        while isinstance(value, (list, tuple)) and value:
            value = value[0]
    return bool(value) and not isinstance(value, str)


def is_empty(cell: Any) -> bool:
    """True for an empty cell and for the text "", which A1="" in Calc takes alike (see compare_cells; pass the cell as A2:A2)."""
    value = cell_value(cell)
    return value is None or value == ""


def join(*parts: Any) -> CalcText:
    """Calc's & over all the parts: each is written as py_str writes it, so an empty cell adds nothing.

    A computed part may arrive as a function, so the leftmost error is the result.
    py_str raises for an error part, so the result is always text (CalcText).
    """
    return CalcText("".join(py_str(lazy_value(part)) for part in parts))


def isblank(val: Any) -> bool:
    # ScIsEmpty (interpr1.cxx) is true only for CELLTYPE_NONE, not ="", so a one-cell range holding ""
    # is not blank here. Desktop ingress (calc_addin_data._unwrap_cell) already turns "" into None,
    # so only a CalcRange constructed with "" directly is told apart. A bare scalar goes through
    # is_blank_value, which also counts "" as blank.
    if isinstance(val, CalcRange):
        return val.shape == (1, 1) and val.values[0][0] is None
    return is_blank_value(val)


def iserr(val: Any) -> bool:
    # Real Calc error tokens and NaN, excluding #N/A. '#hashtag' is text.
    val = cell_value(val)
    return is_calc_error(val) and not isna(val)


def iserror(val: Any) -> bool:
    # Real Calc error tokens and any NaN. '#hashtag' is text.
    return is_calc_error(cell_value(val))


def iserror_raised(f: Callable[[], Any], kind: str) -> Any:
    """``f()``, an ISERROR, ISERR or ISNA call, or that test's answer when computing its argument raises.

    A raised CalcErrorValue keeps its token, so a computed #N/A gives ISNA TRUE and ISERR FALSE.
    Any other exception (1/0, text in arithmetic) is an error other than #N/A.
    """
    try:
        return f()
    except CodeError:
        raise
    except CalcErrorValue as exc:
        na = isna(exc.token)
    except Exception:
        na = False
    return {"isna": na, "iserr": not na}.get(kind, True)


def _parity(val: Any) -> int | None:
    """Truncated integer, or None when the value is not a finite number.

    ``int(inf)`` maps to not-even/not-odd instead of escaping as OverflowError. NaN is not even and not odd.
    """
    try:
        # int(nan) raises ValueError, which the handler below already turns into not-even / not-odd
        return int(cell_float(val))
    except (ValueError, TypeError, OverflowError):
        return None


def iseven(val: Any) -> bool:
    number = _parity(val)
    return number is not None and number % 2 == 0


def islogical(val: Any) -> bool:
    # np.bool_ is not a subclass of bool; both are logical in Calc.
    return isinstance(cell_value(val), (bool, np.bool_))


def isna(val: Any) -> bool:
    """True for the two tokens egress shows as #N/A or a NaN carrying #N/A."""
    val = cell_value(val)
    if isinstance(val, CalcText):
        # A quoted "#N/A" in the formula is text (ISNA("#N/A") is FALSE).
        return False
    if isinstance(val, str):
        return val.strip() in ("#N/A", "#N/A N/A")
    return is_calc_error(val) and nan_error_code(float(val)) == 0x7FFF


def isnontext(val: Any) -> bool:
    # startswith("#") made isnontext("#hashtag") true while istext of that
    # string is also true. "" had the same contradiction. Error tokens stay
    # non-text because istext already excludes them.
    return not istext(val)


def isnumber(val: Any) -> bool:
    # ScIsValue (interpr1.cxx): errors (including coded/plain NaN from SEARCH/FIND) are not numbers.
    v = cell_value(val)
    return is_number(v) and not is_calc_error(v)


def isodd(val: Any) -> bool:
    number = _parity(val)
    return number is not None and number % 2 != 0


def iso_ceiling(number: Any, significance: Any = OMITTED) -> float | str | np.ndarray:
    """ISO.CEILING (ScCeil_Precise): up toward +inf to a multiple of the significance's size."""
    if significance is OMITTED:
        return map_number_args(lambda x: calc_iso_ceiling(x, OMITTED), number)
    return map_number_args(lambda x, d: calc_iso_ceiling(x, d), number, significance)


@propagate_errors
def isoweeknum(serial: Any) -> float:
    # serial_to_date counts from the document's null date, like every other serial helper.
    d = serial_to_date(serial)
    if d is None:
        return float("nan")
    return float(d.isocalendar()[1])


@propagate_errors
def ispmt(rate: Any, per: Any, nper: Any, pv_val: Any) -> float:
    r = float(rate)
    p = float(per)
    n = float(nper)
    pv_f = float(pv_val)
    # nper == 0 must not raise ZeroDivisionError (pv / nper). Excel/Calc are
    # #NUM!; this module returns NaN. Same guard as pmt.
    if n == 0:
        return float("nan")
    # ISPMT calculates interest for a loan with even principal payments
    # principal payment = pv / nper
    # balance after per periods = pv - (pv / nper) * per
    # interest for period 'per' (0-indexed in ISPMT) = balance * rate
    bal = pv_f - (pv_f / n) * p
    return -(bal * r)


def istext(val: Any) -> bool:
    # Text, except a real Calc error token. '#hashtag' is text.
    val = cell_value(val)
    return isinstance(val, str) and not is_calc_error(val)


# A kana run is normalized together so ｶﾞ becomes ガ, not カ plus a mark.
_JIS_KANA_RE = re.compile(r"[\uff61-\uff9f]+")
_JIS_TRANS = str.maketrans({0x20: "\u3000", **{cp: chr(cp + 0xFEE0) for cp in range(0x21, 0x7F)}})


@propagate_errors
def jis(text: Any) -> str:
    # Convert half-width ASCII (0x21-0x7E) to full-width (U+FF01-U+FF5E), space to
    # U+3000, and half-width katakana (U+FF61-U+FF9F) to full-width via NFKC.
    s = cell_text(text)
    return _JIS_KANA_RE.sub(
        lambda match: unicodedata.normalize("NFKC", match.group()),
        s.translate(_JIS_TRANS),
    )


@propagate_errors
def kurt(*args: Any) -> float:
    # ScKurt (interpr3.cxx). Fewer than 4 numbers, or a zero sample stdev,
    # is #DIV/0!. This is the unbiased excess kurtosis, the same expression as
    # scipy.stats.kurtosis(bias=False), written out so a missing scipy does not
    # make every call NaN.
    arr = extract_numeric_array(*args)
    count = len(arr)
    if count < 4:
        return float("nan")
    with np.errstate(all="ignore"):  # overflow -> non-finite -> nan below
        mean = float(np.mean(arr))
        stdev = float(np.std(arr, ddof=1))
        if stdev == 0.0:
            return float("nan")
        k_d = (count - 2.0) * (count - 3.0)
        k_l = count * (count + 1.0) / ((count - 1.0) * k_d)
        k_t = 3.0 * (count - 1.0) * (count - 1.0) / k_d
        centered = (arr - mean) / stdev
        res = float(np.sum(centered**4) * k_l - k_t)
    return finite_or_nan(res)


@propagate_errors
def large(r: Any, k: Any) -> float:
    # Numbers only. Text such as '5', bools, and a plain NaN are ignored, not sorted in.
    arr = extract_numeric_array(r, propagate_nan=False)
    # non-numeric k is left to the worker exception path, which returns #VALUE!. OverflowError (inf) is #NUM! on that path.
    ki = int(float(k))
    if not 0 < ki <= len(arr):
        return float("nan")
    # The kth largest sits at index -ki. The rest of the array stays unsorted.
    return float(np.partition(arr, -ki)[-ki])


@propagate_errors
def lcm(*args: Any) -> float:
    # ScInterpreter::ScLCM (interpr5.cxx): floors each input, rejects negatives with Err:502,
    # returns 0 if any input (including a scalar blank) is 0, and returns 1 when no values are
    # collected (math.lcm() == 1).
    # Known gap: Calc computes fx * fy / gcd in doubles, so LCM(1e200;1e200) is #NUM! in Calc
    # and 1e200 here.
    vals = collect_nonneg_ints(*args)
    if vals is None:
        return ILLEGAL_ARGUMENT_NAN
    try:
        return float(math.lcm(*vals))
    except OverflowError:
        # An exact LCM beyond the double range becomes inf in Calc; plain NaN shows #NUM!.
        return float("nan")


def _regression_line(args: tuple[Any, ...], kwargs: dict[str, Any], *, log: bool) -> list[float]:
    """Shared fit for LINEST and LOGEST: coefficients in ``[mk, …, m1, b]`` order.

    ``const=False`` forces ``b = 0``. Omitted ``known_x`` (the one-argument call) is ``1..n``;
    a present ``None`` is a blank cell, not an omission (``ScLinest`` uses ``1..n`` only for
    ``IsMissing``). The fourth argument, ``stats``, is ignored because the 5-row statistics
    matrix is not ported.
    """
    if not args:
        raise ValueError
    y, x, with_intercept = regression_inputs(
        args[0],
        None if len(args) <= 1 else np.asarray(args[1], dtype=object),
        kwargs.get("const", args[2] if len(args) > 2 else True),
        log=log,
    )
    center, base, slopes = least_squares(y, x, with_intercept)
    return [float(v) for v in slopes[::-1]] + [float(base - center @ slopes)]


@regression_result
def linest(*args: Any, **kwargs: Any) -> Any:
    # Excel order is [mk, …, m1, b]. const=False forces b = 0. A row-oriented
    # known_x is transposed so it lines up with known_y.
    return _regression_line(args, kwargs, log=False)


@regression_result
def logest(*args: Any, **kwargs: Any) -> Any:
    # Excel order reverses the slopes. const=False forces b = 1. A row-oriented
    # known_x is transposed so it lines up with known_y.
    return [float(np.exp(v)) for v in _regression_line(args, kwargs, log=True)]


@propagate_errors
def left(text: Any, n: Any = 1) -> str | float:
    # ScInterpreter::ScLeft (interpr1.cxx): GetStringPositionArgument; negative count is Err:502.
    count = string_position(n)
    if count < 0:
        return ILLEGAL_ARGUMENT_NAN
    return cell_text(text)[:count]


@propagate_errors
def mid(text: Any, start: Any, n: Any) -> str | float:
    # ScInterpreter::ScMid (interpr1.cxx): GetStringPositionArgument; start < 1 or count < 0 is Err:502.
    pos = string_position(start)
    count = string_position(n)
    if pos < 1 or count < 0:
        return ILLEGAL_ARGUMENT_NAN
    return cell_text(text)[pos - 1 : pos - 1 + count]


def logical(val: Any) -> bool:
    """Truth value of an AND/OR/XOR or comparison result that another part of a formula uses.

    Those helpers return an error value (a token or NaN) instead of a bool. Python would
    treat a token as true and branch on it, so the error is raised here as CalcErrorValue:
    IFERROR catches it, IFNA catches it for #N/A, and otherwise the cell shows that error.
    """
    v = cell_value(val)
    if isinstance(v, (bool, np.bool_)):
        return bool(v)
    raise CalcErrorValue(v)


@propagate_errors
def loginv(p: Any, mean: Any, stdev: Any) -> float:
    prob = float(p)
    m = float(mean)
    s = float(stdev)
    # ScLogNormInv (interpr3.cxx): fP <= 0 or fP >= 1 is
    # IllegalArgument. gaussinv(0) is -inf and gaussinv(1) is +inf.
    if prob <= 0 or prob >= 1 or s <= 0:
        return float("nan")
    # exp(mue + sigma * gaussinv(p)). statistics.NormalDist is that inverse CDF,
    # so a missing scipy does not make every probability NaN.
    # exp(1e308) raises OverflowError, which the worker returns as #NUM!.
    # exp(inf) returns inf, and IFERROR does not treat inf as an error.
    res = math.exp(m + s * statistics.NormalDist().inv_cdf(prob))
    return finite_or_nan(res)


@propagate_errors
def lognormdist(x: Any, mean: Any, stdev: Any, c: Any = 1) -> float:
    x_val = float(x)
    m = float(mean)
    s = float(stdev)
    # ScLogNormDist reads the flag with GetBool (GetDouble() != 0), so a blank cell or an empty fourth argument is the density.
    cum = as_nonzero(c)
    if s <= 0:
        return float("nan")
    # ScLogNormDist (interpr3.cxx): cumulative of x <= 0 is 0. The
    # density is IllegalArgument. The body is integralPhi((ln x - mue)
    # / sigma) and phi(z) / sigma / x. It does not exp(mue), so a huge
    # mean is a tail probability, not an overflow.
    if x_val <= 0:
        return 0.0 if cum else float("nan")
    z = (math.log(x_val) - m) / s
    if cum:
        res = 0.5 * math.erfc(-z / math.sqrt(2.0))
    else:
        res = math.exp(-0.5 * z * z) / (x_val * s * math.sqrt(2.0 * math.pi))
    return finite_or_nan(res)


@propagate_errors
def minute(serial: Any) -> float:
    """MINUTE of a time serial, or of text Calc reads as a time or number."""
    return time_part(serial, "minute")


@propagate_errors
def month(serial: Any) -> float:
    """MONTH of a date serial, or of text Calc reads as a date."""
    return date_part(serial, "month")


def literal_text(text: str) -> CalcText:
    """A quoted text from the formula, such as "#N/A", that a comparison must treat as text and not as an error."""
    return CalcText(text)


def _lookup_keys(data: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """Search vector and the default result vector for ``ScLookup``.

    A 1-D list is that vector. A 2-D table searches the first column when
    it has at least as many rows as columns, and the first row otherwise.
    The other end of that line is the result when no result vector is passed.
    Pick column or row search axis by table shape so LOOKUP does not ravel 2×2 blocks into the wrong vector.
    """
    if data.size == 0:
        return None
    if data.ndim <= 1:
        keys = data.ravel()
        return keys, keys
    if data.ndim != 2:
        return None
    if data.shape[0] >= data.shape[1]:
        return data[:, 0], data[:, -1]
    return data[0, :], data[-1, :]


def lookup(lookup_val: Any, *args: Any) -> Any:
    # dtype=object keeps numbers as numbers. Text compares case-insensitively.
    # ScLookup (interpr1.cxx) requires data <= query and the same type, so a
    # number does not match text: lookup(20, ["10x"]) is #N/A. str(None) must
    # not become the text "None". A miss is #N/A, not Python None.
    if not args:
        return "#N/A"
    lookup_val = cell_value(aggregate_value(lookup_val))
    err = first_error([lookup_val])
    if err is not None:
        return err
    parsed = _lookup_keys(np.asarray(args[0], dtype=object))
    if parsed is None:
        return "#N/A"
    vec, default_result = parsed
    if len(args) == 1:
        result = default_result
    else:
        result_arr = np.asarray(args[1], dtype=object)
        # A result range must be a vector. A block is IllegalParameter.
        if result_arr.ndim > 2 or (
            result_arr.ndim == 2 and result_arr.shape[0] > 1 and result_arr.shape[1] > 1
        ):
            return "#VALUE!"
        result = result_arr.ravel()
    best_idx = sorted_match(lookup_val, vec)
    if best_idx is None or best_idx >= len(result):
        return "#N/A"
    return found_cell(result[best_idx], args[-1], HiddenEmptyCell)


def match(lookup_val: Any, lookup_arr: Any, match_mode: int | float = 0) -> float | str:
    """Calc MATCH (ScMatch, interpr1.cxx): like xmatch, except an empty VLOOKUP/HLOOKUP/LOOKUP
    result is the value 0 (GetStackType reports ScEmptyCellToken as svDouble)."""
    return xmatch(aggregate_value(lookup_val), lookup_arr, match_mode)


def _a_extreme(args: tuple[Any, ...], reduce: Callable[[np.ndarray], Any]) -> float:
    vals = collect_a_values(*args)
    if not vals.size:
        return 0.0
    return float(reduce(vals))


def max_or_zero(values: Any) -> float:
    """MAX of the numbers calc.numbers collected: 0 when there are none (ScMax, interpr1.cxx)."""
    arr = np.asarray(values, dtype=float).ravel()
    return float(np.max(arr)) if arr.size else 0.0


@a_function
def maxa(*args: Any) -> float:
    return _a_extreme(args, np.max)


def _extreme_ifs(values: Any, args: tuple[Any, ...], reduce: Callable[[list[float]], float]) -> float | str:
    # ScMaxIfs_MS / ScMinIfs_MS (interpr1.cxx) return 0.0 when no numeric cell matches.
    pairs = criteria_pairs(args)
    if pairs is None:
        return "#VALUE!"
    res = criteria_reduce(values, pairs, reduce)
    return "#VALUE!" if res is None else res


def maxifs(max_range: Any, *args: Any) -> float | str:
    return _extreme_ifs(max_range, args, lambda v: max(v, default=0.0))


def mdeterm(matrix: Any) -> float:
    # non-numeric or non-square input is left to the worker exception path, which returns #VALUE!
    with np.errstate(all="ignore"):
        return float(np.linalg.det(as_2d(matrix, dtype=float)))


@propagate_errors
def mduration(settlement: Any, maturity: Any, coupon: Any, yld: Any, frequency: Any, basis: Any = 0) -> float:
    macd = duration(settlement, maturity, coupon, yld, frequency, basis)
    if math.isnan(macd):
        return macd
    return macd / (1 + float(yld) / float(frequency))


def min_or_zero(values: Any) -> float:
    """MIN of the numbers calc.numbers collected: 0 when there are none (ScMin, interpr1.cxx)."""
    arr = np.asarray(values, dtype=float).ravel()
    return float(np.min(arr)) if arr.size else 0.0


@a_function
def mina(*args: Any) -> float:
    return _a_extreme(args, np.min)


def minifs(min_range: Any, *args: Any) -> float | str:
    return _extreme_ifs(min_range, args, lambda v: min(v, default=0.0))


def minverse(matrix: Any) -> Any:
    try:
        # ScMatInv of a singular matrix is IllegalArgument (Err:502), not
        # #NUM!. This helper reports that as #VALUE!. A scalar is 1×1, so
        # MINVERSE(5) is [[0.2]] rather than #VALUE!.
        return np.linalg.inv(as_2d(matrix, dtype=float)).tolist()
    except (ValueError, TypeError, OverflowError, np.linalg.LinAlgError):
        return "#VALUE!"


@propagate_errors
def mirr(values: Any, finance_rate: Any, reinvest_rate: Any) -> float | str:
    vals = [float(x) for x in np.asarray(values).ravel()]
    fr = float(finance_rate)
    rr = float(reinvest_rate)
    # rate == -1 must not divide by zero (later negative flows) or return a
    # finite number (reinvest rate -1). numpy-financial's MIRR is undefined
    # there and returns NaN, which is Excel #NUM!.
    return npf_result("mirr", vals, fr, rr)


def mmult(array1: Any, array2: Any) -> Any:
    try:
        left = as_2d(array1, dtype=float)
        right = as_2d(array2, dtype=float)
        return np.matmul(left, right).tolist()
    except (ValueError, TypeError, OverflowError):
        return "#VALUE!"


def _mode_counts(args: tuple[Any, ...]) -> tuple[Counter[float], int] | str:
    # ScModalValue / ScModalValue_MS (interpr3.cxx) keep numbers only (bool is
    # numeric in Calc) and push NoValue (#VALUE!) for empty or no repeat.
    arr = extract_numeric_array(*args, ignore_bool=False, propagate_nan=False)
    if not arr.size:
        return "#VALUE!"
    counts = Counter(arr.tolist())
    best = max(counts.values())
    if best < 2:
        return "#VALUE!"
    return counts, best


@propagate_errors
def mode(*args: Any) -> Any:
    res = _mode_counts(args)
    if isinstance(res, str):
        return res
    counts, best = res
    # Tie-break is the lowest value, the first run after ScModalValue sorts.
    # mode([2, 2, 1, 1]) was 2 when Counter's first key won.
    return float(min(value for value, count in counts.items() if count == best))


@propagate_errors
def mround(number: Any, multiple: Any) -> float:
    n = float(number)
    m = float(multiple)
    # math.floor/ceil raise OverflowError on ±inf and ValueError on NaN.
    # Excel MROUND is #NUM! for a non-finite argument; this module reports that as NaN.
    if not math.isfinite(n) or not math.isfinite(m):
        return float("nan")
    # multiple 0 returns 0. LibreOffice analysis.cxx getMround
    # (if fMult == 0.0 return fMult) and Excel agree; it is not #DIV/0!.
    # n == 0 returns +0. 0 / negative is signed zero, so MROUND(0, -1) was -0.0.
    if m == 0 or n == 0:
        return 0.0
    if (n > 0 and m < 0) or (n < 0 and m > 0):
        return float("nan")
    # Python round() is banker's rounding (half to even), so MROUND(2.5, 1)
    # was 2. Excel/Calc round halves away from zero (result 3). Same-sign
    # inputs make the quotient non-negative; floor(q + 0.5) is that rounding.
    quot = n / m
    # a non-finite quotient raises OverflowError from floor/ceil, which the worker returns as #NUM!
    rounded = math.floor(quot + 0.5) if quot >= 0 else math.ceil(quot - 0.5)
    return float(rounded * m)


def mtrans(matrix: Any) -> Any:
    try:
        raw = np.asarray(matrix)
        # A scalar stays a scalar. as_2d would turn it into 1×1.
        if raw.ndim == 0:
            return raw.tolist()
        return as_2d(raw, dtype=None).T.tolist()
    except (ValueError, TypeError, OverflowError):
        return "#VALUE!"


@propagate_errors
def multinomial(*args: Any) -> float:
    vals: list[int] = []
    for arg in args:
        for value in np.asarray(arg).ravel():
            vals.append(int(float(value)))
    if any(value < 0 for value in vals):
        return float("nan")
    # getMultinomial (analysis.cxx): reject coefficients exceeding float capacity via log-gamma before math.comb.
    acc = 1
    rest = sum(vals)
    limit = math.log(sys.float_info.max)
    for value in vals:
        k = min(value, rest - value)
        if k >= 2:
            try:
                ln = (
                    math.lgamma(rest + 1)
                    - math.lgamma(k + 1)
                    - math.lgamma(rest - k + 1)
                )
            except OverflowError:
                return float("nan")
            if not math.isfinite(ln) or ln > limit:
                return float("nan")
        acc *= math.comb(rest, value)
        if acc.bit_length() > 1024:
            return float("nan")
        rest -= value
    return float(acc)


@propagate_errors
def munit(dimension: Any) -> Any:
    # ScEMat (interpr5.cxx): GetUInt32 truncates, then dimension 0 is IllegalArgument,
    # so np.eye(0) must not return []. Calc pushes MatrixSize only when the square is not
    # allocatable; this helper caps at MAX_GENERATED_CELLS to bound worker memory and returns "#VALUE!".
    try:
        size = int(dimension)
    except (ValueError, TypeError, OverflowError):
        return "#VALUE!"
    if size < 1 or size * size > MAX_GENERATED_CELLS:
        return "#VALUE!"
    # np.eye of a size up to sqrt(MAX_GENERATED_CELLS) (1024) does not raise.
    return np.eye(size).tolist()


@propagate_errors
def mode_sngl(*args: Any) -> Any:
    # ScModalValue_MS(bSingle) (interpr3.cxx) sorts tied modes by their first
    # position in the input and returns the earliest tied value, unlike legacy
    # ScModalValue which returns the lowest tied value.
    res = _mode_counts(args)
    if isinstance(res, str):
        return res
    counts, best = res
    return float(next(value for value, count in counts.items() if count == best))


def _criterion_check(criterion: Any) -> float | str | None:
    # A range criterion in scalar context has no implicit intersection in the venv, so #VALUE! as Calc gives when none applies.
    err = criterion_error([criterion])
    if err is not None:
        return err
    if np.ndim(cell_value(criterion)) > 0:
        return VALUE_NAN
    return None


# Do not @propagate_errors: criteria compare error values by their text (see is_blank_input).
def mask(range_arr: Any, criterion: Any) -> np.ndarray | float | str:
    """Boolean array matching ``range_arr``'s shape where each cell satisfies Calc's ``criterion``.

    Criteria are always matched in wildcard mode because the venv has no document.
    """
    err = _criterion_check(criterion)
    if err is not None:
        return err
    arr = np.asarray(range_arr, dtype=object)
    # One pair, so no shape mismatch and never None.
    return cast("np.ndarray", multi_criteria_mask([(arr, criterion)])).reshape(arr.shape)


# Do not @propagate_errors: criteria compare error values by their text (see is_blank_input).
def matches(value: Any, criterion: Any) -> bool | float | str:
    """True when ``value`` satisfies Calc's ``criterion`` (e.g. ``'>10'``, ``'<>'``, ``'ab*'``).

    Scalar-only (use ``calc.mask`` for ranges or lists). Criteria are always matched in
    wildcard mode because the venv has no document.
    """
    err = _criterion_check(criterion)
    if err is not None:
        return err
    scalar = cell_value(value)
    if np.ndim(scalar) > 0:
        return VALUE_NAN
    return match_criteria(scalar, criterion)
