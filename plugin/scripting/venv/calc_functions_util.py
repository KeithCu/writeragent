# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared helpers for the calc_functions_* letter files. Names without a leading underscore are what
the letter files import; underscore names are used only inside this module.

Where Calc and Excel differ, helpers follow Calc: it is what the sheet shows and what spreadsheet-import verification compares against.

How a helper reports a sheet error. Each function uses one of these, and its tests pin which:

1. Raise. The exception reaches the =PY() worker, which picks the cell error from its type
   (worker_exception_error_code, plugin/calc/python/addin_values.py): ZeroDivisionError is #DIV/0!,
   OverflowError is #NUM!, anything else (ValueError, TypeError) is #VALUE!. Text in a numeric
   argument takes this path in every distribution function, as Calc's GetDouble turns text it
   cannot convert into #VALUE! (ScGlobal::ConvertStringToValue, sc/source/core/data/global2.cxx).
2. Return float("nan"). The cell shows #NUM! (a plain NaN is IllegalFPOperation in
   GetDoubleErrorValue). Used for arguments outside a function's domain, for results that
   are not finite (finite_or_nan), for roundsig overflow (as Calc's RoundSignificant),
   for +inf digits with nonzero x in roundsig, and for dec2bin/dec2oct non-finite input (double_to).
   A few helpers return NaN where Excel shows #VALUE!, #DIV/0!
   or #N/A (e.g. days360 and euroconvert text flags); the comment at that return says which.
   NA_NAN shows #N/A (na, xmatch miss, textsplit padding, textafter/textbefore miss or empty text, prob size
   mismatch, take count 0, empty tocol/torow, stack/expand/wrap padding), NESTED_ARRAY_NAN shows Err:533 (filter with no match and no if_empty),
   VALUE_NAN shows #VALUE! (textafter/textbefore bad flag or instance, encodeurl and numbervalue empty text,
   find/search miss, empty pattern, start outside the text (FIND) / past the text (SEARCH), trimrange mode, empty vstack()/hstack(), generated-array size cap,
   matches/todate/toserial on a multi-cell value, matches/mask with a multi-cell criterion, dec2bin/dec2hex/dec2oct text they cannot read as a number, and pearson/covar with no numeric pairs),
   DIV0_NAN shows #DIV/0! (gammadist density at 0 with alpha < 1, averageif/averageifs no match, sln, and pearson with zero variance or one pair), ILLEGAL_PARAMETER_NAN
   shows Err:504 (xmatch bad mode, choose* index, tocol ignore, wrap count), and ILLEGAL_ARGUMENT_NAN shows Err:502 (the domain checks
   of negbinomdist, hypgeomdist, combina, fact, the bit functions, decimal radix, db, ddb,
   cumipmt/cumprinc, ipmt/ppmt, rate, pduration, rri, ttest, tdist, tinv, fdist, finv, percentrank significance, trimmean percent,
   left, mid, quotient, right, search, substitute, gcd, lcm, value, expand shrink, 2-D wrap, sequence/randarray sizes
   and bounds, roundsig, todate, toserial, pearson/covar shape mismatch, and the base conversions (bin2dec ... oct2hex: bad digit, length,
   range, places)).
3. Return an error token string ("#VALUE!", "#N/A", "#NUM!", "#DIV/0!", "Err:502", "Err:504",
   or a propagated Err:<n> token). The add-in shows that error. Used where the cell must show
   a token other than #NUM! and the helper catches its own parse errors (lookup, text, array
   and regression helpers), the criterion error of matches/mask/criteria_reduce, and the first error of a range
   (@propagate_errors, first_error: npv, sumsq, sumproduct, subtotal, aggregate; first_coded_error (a plain NaN is a
   blank): criteria_reduce (SUMIF(S), AVERAGEIF(S), MAXIFS, MINIFS) and D*). "Err:502" /
   "Err:504" come from base, filter shape, index, vlookup/hlookup, xlookup bad mode or return size, growth, trend,
   linest and logest. "#VALUE!" also from mode with no repeat, fact above 170, and
   averageifs/countifs/maxifs/minifs arity or shape mismatch.
   @propagate_errors returns an argument's own error (token or coded NaN) before the helper runs,
   and unwraps one-cell ranges.
4. @calc_function. A ValueError, TypeError or OverflowError inside the helper becomes NaN
   (#NUM!); any other exception still raises.
"""

from __future__ import annotations

import calendar
from dataclasses import replace
import datetime as dt
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation, Overflow, localcontext
from functools import lru_cache, wraps
import math
import operator
import re
import unicodedata
import sys
import struct
from typing import Any, Callable, Iterable, NoReturn, Sequence

import numpy as np

from plugin.scripting.calc_range import CalcRange

from .coerce import EmptyCell, HiddenEmptyCell, is_blank_value, is_error_token, is_missing_value
from .doc_settings import doc_settings, reset_doc_settings, set_doc_settings
from .number_format import clock


def _formula_error_nan(code: int) -> float:
    """Quiet NaN carrying a LibreOffice FormulaError code in its low bits (GetDoubleErrorValue, include/formula/errorcodes.hxx)."""
    return struct.unpack("d", struct.pack("Q", 0x7FF8000000000000 | code))[0]


# 0x7FFF is FormulaError::NotAvailable, 502 is FormulaError::IllegalArgument,
# 504 is FormulaError::IllegalParameter, 519 is FormulaError::NoValue,
# 532 is FormulaError::DivisionByZero, 533 is FormulaError::NestedArray.
# They are ordinary NaNs in Python; the worker does not import plugin.calc.
NA_NAN: float = _formula_error_nan(0x7FFF)
ILLEGAL_ARGUMENT_NAN: float = _formula_error_nan(502)
ILLEGAL_PARAMETER_NAN: float = _formula_error_nan(504)
VALUE_NAN: float = _formula_error_nan(519)
NESTED_ARRAY_NAN: float = _formula_error_nan(533)
DIV0_NAN: float = _formula_error_nan(532)


def nan_error_code(val: float) -> int:
    """Low 32 bits of a NaN (FormulaError code), or 0 for a plain NaN (GetDoubleErrorValue, include/formula/errorcodes.hxx)."""
    return struct.unpack("Q", struct.pack("d", val))[0] & 0xFFFFFFFF


_ERROR_CODE_TOKENS: dict[int, str] = {
    0: "#NUM!",  # a plain NaN is IllegalFPOperation
    503: "#NUM!",
    519: "#VALUE!",
    521: "#NULL!",
    524: "#REF!",
    525: "#NAME?",
    532: "#DIV/0!",
    0x7FFF: "#N/A",
}


def error_token(val: Any) -> str:
    """Calc's text for an error value: the token itself, or the token a NaN's code stands for (Err:<n> otherwise)."""
    if isinstance(val, str) and is_error_token(val):
        token = val.strip()
        return "#N/A" if token.upper().startswith("#N/A") else token
    if isinstance(val, (float, np.floating)) and math.isnan(float(val)):
        code = nan_error_code(float(val))
        return _ERROR_CODE_TOKENS.get(code, f"Err:{code}")
    return "#VALUE!"


def error_nan(token: str) -> float:
    """The coded NaN for a Calc error token (#DIV/0!, #N/A, Err:504); #VALUE! when the token is not known."""
    t = token.strip().upper()
    if t.startswith("#N/A"):
        return NA_NAN
    for code, name in _ERROR_CODE_TOKENS.items():
        if code and name == t:
            return _formula_error_nan(code)
    match = re.fullmatch(r"ERR:([0-9]{3})", t)
    return _formula_error_nan(int(match.group(1))) if match else VALUE_NAN


class CalcErrorValue(Exception):
    """A Calc error raised where Python needs a plain value (calc.logical inside IF, NOT or arithmetic,
    or calc.py_str inside &, CONCATENATE and text functions).

    The message is the error's token (#DIV/0!, #N/A, Err:504). The =PY() worker reads it back
    (worker_exception_error_code, plugin/calc/python/addin_values.py), so the cell shows the
    error Calc would. It is not a ValueError, so IFNA catches it only for #N/A.
    """

    token: str

    def __init__(self, value: Any) -> None:
        self.token = error_token(value)
        super().__init__(self.token)


class RegressionError(Exception):
    """A regression input Calc rejects. ``exc.args[0]`` is the error the cell shows (a token or a coded NaN)."""


def regression_result(fn: Callable[..., Any]) -> Callable[..., Any]:
    """LINEST/LOGEST/TREND/GROWTH: a RegressionError is its cell error (exc.args[0]); ValueError, TypeError,
    OverflowError, ZeroDivisionError and LinAlgError are "#VALUE!"."""
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except RegressionError as exc:
            return exc.args[0]
        except (ValueError, TypeError, OverflowError, ZeroDivisionError, np.linalg.LinAlgError):
            return "#VALUE!"

    return wrapper


def _require_samples(n: int, k: int, const: bool) -> None:
    """Require at least one sample per fitted coefficient: K slopes plus the intercept when const is on.

    Fewer samples have no unique fit, and Calc reports an error (LINEST(5;3), TREND(5;3),
    and GROWTH(5;3) are Err:504; CalculateRGPRKP and CalculateTrendGrowth, interpr5.cxx).
    """
    if n < k + int(const):
        raise RegressionError("Err:504")


# Sentinel for an omitted optional argument: a present None is a blank cell, so it cannot mean "omitted".
OMITTED: Any = object()
# Cap generated arrays to bound sandbox worker memory to about 1M Python objects (a full
# 1,048,576-row column; Calc's own limit in ScMatrix::IsSizeAllocatable is higher).
MAX_GENERATED_CELLS: int = 1024 * 1024

_WEEKEND_MAPPING: dict[int, tuple[int, ...]] = {
    1: (5, 6),
    2: (6, 0),
    3: (0, 1),
    4: (1, 2),
    5: (2, 3),
    6: (3, 4),
    7: (4, 5),
    11: (6,),
    12: (0,),
    13: (1,),
    14: (2,),
    15: (3,),
    16: (4,),
    17: (5,),
}


def calc_function(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn ValueError, TypeError and OverflowError raised inside fn into NaN (#NUM!). Other exceptions propagate."""
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (ValueError, TypeError, OverflowError):
            return float("nan")

    return wrapper


def cell_value(val: Any) -> Any:
    """The cell of a one-cell CalcRange, None for an empty cell a lookup found; any other value unchanged."""
    return None if isinstance(val, EmptyCell) else _unwrapped(val)


def cell_float(val: Any) -> float:
    """``val`` as a float, with an empty cell a lookup found as 0.0; other blanks raise TypeError."""
    return 0.0 if isinstance(val, EmptyCell) else float(cell_value(val))


def aggregate_value(val: Any) -> Any:
    """``val`` as SUM, AVERAGE, AND, NPV, MATCH, VLOOKUP, HLOOKUP, LOOKUP and SWITCH read an empty
    cell a lookup found: INDEX and XLOOKUP give a reference (None), while VLOOKUP, HLOOKUP and
    LOOKUP give a value (0.0)."""
    return val if not isinstance(val, EmptyCell) else 0.0 if isinstance(val, HiddenEmptyCell) else None


def _unwrapped(val: Any) -> Any:
    """The cell of a one-cell CalcRange; any other value unchanged."""
    return val.values[0][0] if isinstance(val, CalcRange) and val.shape == (1, 1) else val


def is_empty_in(cell: Any, source: Any) -> bool:
    """True when a ``cell`` of ``source`` is empty: None, or a plain NaN in a range of several cells.

    In a one-cell range or a computed array, such as SQRT(A1:A2), a plain NaN is an error.
    """
    return cell is None or (isinstance(source, CalcRange) and source.shape != (1, 1) and is_range_blank(cell))


def lazy_value(val: Any) -> Any:
    """Call a deferred argument (passed as a function so Calc's short-circuiting holds), or return any other value unchanged."""
    return val() if callable(val) and not isinstance(val, CalcRange) else val


def found_cell(cell: Any, source: Any, empty: type[EmptyCell] = EmptyCell) -> Any:
    """The cell a lookup found in the range or array ``source``: ``empty()`` for an empty one.

    A string in a ``CalcRange`` that spells a Calc error is returned as ``CalcText``: on stock Calc
    a real error cell in a range stops ``=PY()`` before Python runs (``docs/calc/py-data-shapes.md``),
    so a string there is always text.
    """
    if is_empty_in(cell, source):
        return empty()
    if isinstance(source, CalcRange) and isinstance(cell, str) and is_error_token(cell):
        return CalcText(cell)
    return cell


def as_2d(arr: Any, dtype: Any = object) -> np.ndarray:
    """Normalize a scalar, 1-D vector, or 2-D range/array into a 2-D ndarray (higher rank uses the first plane).

    A scalar is 1×1 and a flat list is a row, matching Calc's matrix rules; 1-D MMULT of two vectors
    must not become a dot product.
    """
    grid = np.asarray(arr, dtype=dtype)
    if grid.ndim > 2:
        if len(grid) == 0:
            raise ValueError("empty matrix")
        grid = grid[0]
    if grid.ndim == 0:
        return grid.reshape(1, 1)
    if grid.ndim == 1:
        return grid.reshape(1, -1)
    return grid


def shaped_grid(array: Any) -> np.ndarray | float:
    """Normalize an array-shaping input with ``as_2d``, returning ``ILLEGAL_ARGUMENT_NAN`` (Err:502) for an empty grid.

    A blank of a multi-cell ``CalcRange`` is restored to ``None`` so TAKE, CHOOSEROWS and the
    other shaping helpers return it as a blank rather than a plain NaN.
    """
    grid = as_2d(arg_cells(array))
    return ILLEGAL_ARGUMENT_NAN if grid.size == 0 else grid


def stack_grids(arrays: tuple[Any, ...], axis: int) -> list[list[Any]] | float:
    """ScHorizontalOrVerticalStack (interpr1.cxx): stack 2-D grids along axis, padding the other axis with #N/A."""
    if not arrays:
        # Calc cannot reach this (MustHaveParamCountMin rejects it; unreachable "No result" would be #N/A).
        return VALUE_NAN
    grids: list[np.ndarray] = []
    for arr in arrays:
        grid = shaped_grid(arr)
        if not isinstance(grid, np.ndarray):
            return grid
        grids.append(grid)
    other = 1 - axis
    max_other = max(g.shape[other] for g in grids)
    if sum(g.shape[axis] for g in grids) * max_other > MAX_GENERATED_CELLS:
        return VALUE_NAN
    padded: list[np.ndarray] = []
    for g in grids:
        if g.shape[other] < max_other:
            shape = (max_other, g.shape[1]) if axis == 1 else (g.shape[0], max_other)
            box = np.full(shape, NA_NAN, dtype=object)
            box[: g.shape[0], : g.shape[1]] = g
            padded.append(box)
        else:
            padded.append(g)
    return (np.hstack(padded) if axis == 1 else np.vstack(padded)).tolist()


def argument_error(arg: Any) -> float | str | None:
    """The error of one argument: any error of a scalar, the first coded error of a range.

    A one-cell range is that cell, so a plain NaN there is an error. In a wider
    range a plain NaN is skipped (a blank of a numeric range can arrive as one).
    """
    arg = cell_value(arg)
    cells = np.asarray(arg, dtype=object)
    return first_error(cells.ravel()) if cells.ndim == 0 else first_coded_error(cells.ravel())


def params_error(*params: Any) -> float | str | None:
    """First error across parameters in last-argument-wins order (see ``propagate_errors``).

    Callers leave out the data array because shaping functions carry the array's cell errors through
    as data (like ``lcl_FillCell``).
    """
    for param in reversed(params):
        err = argument_error(param)
        if err is not None:
            return err
    return None


def py_str(val: Any) -> str:
    """Text of a value as Calc writes it: "" for a blank cell, TRUE or FALSE for a logical cell,
    and a number in Calc's General format (see number_text). A Calc error raises CalcErrorValue
    so the formula shows the error instead of joining it as text. Inline =PY() code calls it to
    avoid the str( token."""
    from_cell = isinstance(val, CalcRange)
    val = cell_value(val)
    # On stock Calc a real error cell stops =PY() before Python runs (docs/calc/py-data-shapes.md),
    # so a string from a cell is text even when it spells "#N/A". Online's Gerrit 21286 sends a real
    # error cell in A1:A1 as the same string, so there it joins as text; coded NaNs and computed
    # error tokens (such as calc.index's "#REF!") still raise.
    if is_calc_error(val) and not (from_cell and isinstance(val, str)):
        raise CalcErrorValue(val)
    if val is None:
        return ""
    if isinstance(val, (bool, np.bool_)):
        return "TRUE" if val else "FALSE"
    if isinstance(val, (int, float, np.integer, np.floating)):
        return number_text(float(val))
    return str(val)


def pad_value(pad_with: Any) -> Any:
    """Normalize an optional pad_with scalar: OMITTED -> #N/A, blank -> "", multi-cell -> TypeError (#VALUE!)."""
    if pad_with is OMITTED:
        return NA_NAN
    pad = cell_value(pad_with)
    if isinstance(pad, (CalcRange, np.ndarray, list, tuple)):
        raise TypeError("expected a scalar pad_with value, not a multi-cell range or array")
    return "" if pad is None else pad


def cell_text(val: Any) -> str:
    """Text of a cell read as a string argument, as py_str writes it: 111.0 is "111".

    Infinity is not an integer, so it keeps its str() text; Calc errors raise CalcErrorValue
    through py_str. A multi-cell range or array raises TypeError (mapped to #VALUE! by the =PY()
    worker) because a visible error beats a silently wrong count or slice on "CalcRange(...)".
    """
    val = cell_value(val)
    if isinstance(val, (CalcRange, np.ndarray, list)):
        raise TypeError("expected a scalar text value, not a multi-cell range or array")
    return py_str(val)


def whole_number(val: Any) -> int:
    """An index argument as GetInt32 reads it (interpr4.cxx): approxFloor toward zero, a blank cell is 0.

    A text cell is read by Calc's number scan, so the text TRUE is 1 and "2" is 2
    (poi-lookup-test-cases: VLOOKUP(F18;J2:L11;G18;H18) with G18 the text TRUE reads column 1).
    """
    val = cell_value(val)
    if isinstance(val, str) and not is_calc_error(val):
        logical = _LOGICAL_TEXT.get(val.strip().upper())
        parsed = parse_number_text(val.strip(), for_value=True) if logical is None and val.strip() else None
        if logical is None and parsed is None:
            raise ValueError(f"not a number: {val!r}")
        val = logical if logical is not None else parsed
    number = 0.0 if val is None else float(val)
    return approx_floor(number) if number >= 0 else -approx_floor(-number)


_SAL_MAX_INT32: int = 2**31 - 1


def string_position(val: Any) -> int:
    """String position/count (CheckStringPositionArgument, GetStringPositionArgument in interpre.hxx): approxFloor, blank is 0, negative, non-finite, or floored > SAL_MAX_INT32 is -1."""
    number = 0.0 if val is None else float(val)
    if not math.isfinite(number):
        return -1
    floored = approx_floor(number)
    return -1 if floored < 0 or floored > _SAL_MAX_INT32 else floored


def map_scalar_args(fn: Callable[..., float], *args: Any) -> float | np.ndarray:
    """Apply a scalar ``fn`` (returning ``float``) elementwise when any arg is a multi-cell range or array.

    ``map_over_range`` does not fit here: it iterates a primary vector and returns lists with
    ``"#VALUE!"`` strings, whereas this helper does elementwise 2-D broadcasting and keeps the
    output as a float ndarray carrying coded NaNs. Callers are ``@propagate_errors``, which
    already returns a range's first coded error before ``fn`` runs. A blank in a multi-cell
    numeric ``CalcRange`` arrives as a plain NaN and is mapped to ``None``; a NaN in a computed
    array or a one-cell range is that element's error and stays. Per-element ``ValueError`` /
    ``TypeError`` becomes ``VALUE_NAN`` (``#VALUE!``).
    """
    arrays = [arg_cells(a) for a in args]
    if all(a.ndim == 0 for a in arrays):
        return fn(*args)
    broadcasted = np.broadcast_arrays(*arrays)
    shape = broadcasted[0].shape
    out = np.empty(shape, dtype=float)
    for idx in np.ndindex(shape):
        elems = [
            None if v is None or isinstance(v, EmptyCell) else v
            for v in (a[idx] for a in broadcasted)
        ]
        try:
            out[idx] = fn(*elems)
        except (ValueError, TypeError):
            out[idx] = VALUE_NAN
    return out



def map_number_args(fn: Callable[..., float], *args: Any) -> float | str | np.ndarray:
    """``map_scalar_args`` for number arguments, reading a one-cell reference as one value.

    A blank one-cell reference arrives as 0, so a None there is empty text (``=""``), which a
    number argument reads as #VALUE!. Inside a larger range a None is a blank and stays 0.
    A coded error inside a referenced range is the result. In a computed array, such as a
    vectorized column, each element keeps its own error: a NaN element (a row whose SQRT failed,
    an inner CEILING's Err:502) is that element's result and never a blank, so one bad row does
    not change the others.
    """
    one = [
        (VALUE_NAN if a.values[0][0] is None else a.values[0][0]) if isinstance(a, CalcRange) and a.shape == (1, 1) else a
        for a in args
    ]
    # A coded error inside a referenced range is the result, as for a helper with propagate_errors.
    err = params_error(*[a for a in one if isinstance(a, CalcRange)])
    if err is not None:
        return err
    # A blank in a large numeric range arrives as a plain NaN; it is 0 like a None blank. A NaN in a
    # computed array is that element's error and stays.
    arrays = [arg_cells(a) for a in one]
    if all(a.ndim == 0 for a in arrays):
        return _number_call(fn, one)
    broadcasted = np.broadcast_arrays(*arrays)
    out = np.empty(broadcasted[0].shape, dtype=float)
    for idx in np.ndindex(out.shape):
        out[idx] = _number_call(fn, [a[idx] for a in broadcasted])
    return out


def _range_blanks_as_none(rng: CalcRange) -> np.ndarray:
    """A referenced range's values as an object array, with its blanks (None or a plain NaN) as None."""
    arr = np.asarray(rng.values, dtype=object)
    out = arr.copy()
    for idx in np.ndindex(arr.shape):
        if is_range_blank(arr[idx]):
            out[idx] = None
    return out


def arg_cells(arg: Any) -> np.ndarray:
    """An argument's cells as an object array; a blank of a multi-cell CalcRange (None or a plain NaN) is None."""
    return _range_blanks_as_none(arg) if isinstance(arg, CalcRange) and arg.shape != (1, 1) else np.asarray(arg, dtype=object)


def _number_call(fn: Callable[..., float], values: list[Any]) -> float:
    """fn of one set of number arguments; the last NaN argument (Calc pops from the last) is the result.

    An overflow (a quotient too large to round) is #NUM! for that element only.
    """
    for v in reversed(values):
        if isinstance(v, (float, np.floating)) and math.isnan(v):
            return float(v)
    try:
        return fn(*values)
    except OverflowError:
        return error_nan("#NUM!")
    except (ValueError, TypeError):
        return VALUE_NAN

def propagate_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Return the error of an argument instead of calling fn.

    A one-cell range is unwrapped to its cell. A scalar error, including a plain
    NaN, always propagates; in a range only an error with a code does. The last
    argument wins, because the interpreter pops arguments from the last (EDATE(A1;B1)
    shows B1's error).
    """
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        args = tuple(_unwrapped(a) for a in args)
        kwargs = {k: _unwrapped(v) for k, v in kwargs.items()}
        err = params_error(*args, *kwargs.values())
        if err is not None:
            return err
        return fn(*args, **kwargs)

    return wrapper


def serial_to_date(serial: Any) -> dt.date | None:
    """Convert a Calc serial date number (counted from the document's null date), a date object, or text Calc reads as a date, or None.

    Calc converts a date argument given as text ("1999-06-30", "6/30/1999") with its number
    formatter before a date function runs (ScInterpreter::GetDouble), so text goes through
    ``text_to_serial``.
    """
    if isinstance(serial, dt.datetime):
        return serial.date()
    if isinstance(serial, dt.date):
        return serial
    if isinstance(serial, str):
        serial = text_to_serial(serial)
        if serial is None:
            return None
    try:
        return dt.date.fromordinal(int(float(serial)) + doc_settings().serial_offset)
    except (ValueError, TypeError, OverflowError):
        return None


def date_to_serial(d: dt.date) -> float:
    """Convert a datetime.date object to a Calc serial date number counted from the document's null date."""
    return float(d.toordinal() - doc_settings().serial_offset)


def _seconds_fraction(t: dt.time | dt.datetime) -> float:
    # Host twin: plugin/calc/datetime_wire.py (time_day_fraction / datetime_serial); venv cannot import plugin.calc.
    return (t.hour * 3600 + t.minute * 60 + t.second + t.microsecond / 1_000_000.0) / 86400.0


def datetime_to_serial(val: dt.datetime) -> float:
    """Convert a ``datetime.datetime`` to a Calc day serial, keeping wall-clock time."""
    # Calc serials carry no zone; keep the wall-clock time the cell shows.
    return date_to_serial(val.date()) + _seconds_fraction(val)


def parse_date_serial(text: str) -> float | None:
    """Parse common date strings to a Calc date serial, or None when unrecognized."""
    s = text.strip().strip('"')
    for date_fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%d-%b-%Y", "%b %d, %Y", "%b%d, %Y", "%B %d, %Y"):
        try:
            return date_to_serial(dt.datetime.strptime(s, date_fmt))
        except ValueError:
            continue
    return None


def text_to_serial(text: str, dec: str = ".", grp: str = ",") -> float | None:
    """A number or date/time typed as text, read the way Calc's en-US formatter would, or None.

    *dec* and *grp* are the separators of a number in another locale; dates are read as in en-US.
    """
    s = text.strip()
    if not s:
        return None
    number = parse_number_text(s, dec, grp, for_value=True)
    return number if number is not None else parse_datetime_serial(s)


def date_part(val: Any, part: str) -> float:
    """YEAR, MONTH or DAY (``part`` is "year", "month" or "day") of one date argument.

    Like ScGetYear/ScGetMonth/ScGetDay (interpr2.cxx): the serial is floored, TRUE/FALSE are
    1/0, a blank is 0, text Calc reads as a number or date is used, and other text is #VALUE!.
    """
    v = cell_value(val)
    if v is None:
        v = 0.0
    if isinstance(v, (bool, np.bool_)):
        v = float(v)
    if isinstance(v, str):
        if is_calc_error(v):
            return error_nan(v)
        serial = text_to_serial(v)
        if serial is None:
            return VALUE_NAN
        v = serial
    try:
        f = float(v)
    except (TypeError, ValueError):
        return VALUE_NAN
    if math.isnan(f):
        return f
    # approxFloor: arithmetic that lands just below a whole day still means that day.
    d = serial_to_date(approx_floor(f))
    return ILLEGAL_ARGUMENT_NAN if d is None else float(getattr(d, part))


def time_part(val: Any, part: str) -> float:
    """HOUR, MINUTE or SECOND (``part`` is "hour", "minute" or "second") of one time argument.

    Matches ScGetHour/ScGetMin/ScGetSec (sc/source/core/tool/interpr2.cxx) using
    ``number_format.clock`` (the ``tools::Time::GetClock`` port): SECOND rounds half a second up
    mod 60. An empty cell a lookup found (``EmptyCell``) is 0; a ``=""`` cell arrives as ``None``
    and is #VALUE!.
    """
    if isinstance(val, EmptyCell):
        return 0.0
    v = cell_value(val)
    if v is None:
        return VALUE_NAN
    if isinstance(v, str):
        if is_calc_error(v) and not isinstance(v, CalcText):
            return error_nan(v)
        # Calc reads the text TRUE/FALSE as 1/0 (time 0), and text_to_serial does not parse it.
        if v.strip().upper() in _LOGICAL_TEXT:
            return 0.0
        serial = text_to_serial(v)
        if serial is None:
            return VALUE_NAN
        v = serial
    try:
        f = float(v)
    except (TypeError, ValueError):
        return VALUE_NAN
    if math.isnan(f):
        return f
    if not math.isfinite(f):
        return ILLEGAL_ARGUMENT_NAN
    hour, minute, second, fraction = clock(f, 0)
    if part == "hour":
        return float(hour)
    if part == "minute":
        return float(minute)
    return float((second + 1) % 60 if fraction >= 0.5 else second)


def parse_time_serial(text: str) -> float | None:
    """Parse common time strings to a Calc fractional-day serial, or None when unrecognized."""
    s = text.strip().strip('"')
    for time_fmt in ("%H:%M:%S", "%H:%M", "%I:%M:%S %p", "%I:%M %p"):
        try:
            return _seconds_fraction(dt.datetime.strptime(s, time_fmt).time())
        except ValueError:
            continue
    return None


def parse_datetime_serial(s: str) -> float | None:
    """Parse a stripped date, time, or space-separated date+time string to a Calc serial, or None."""
    date_ser = parse_date_serial(s)
    if date_ser is not None:
        return date_ser
    time_ser = parse_time_serial(s)
    if time_ser is not None:
        return time_ser
    if " " in s:
        d_part, t_part = s.split(None, 1)
        d_ser = parse_date_serial(d_part)
        t_ser = parse_time_serial(t_part)
        if d_ser is not None and t_ser is not None:
            return d_ser + t_ser
    return None


# Whole-string decimal that rtl_math_stringToDouble accepts. Python float()
# also accepts "inf", "nan", and "1_000", which ScNumberValue rejects.
_NUMBER_TEXT = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def parse_number_text(
    s: str,
    dec: str = ".",
    grp: str = ",",
    *,
    for_value: bool = False,
) -> float | None:
    """Parse a number string per ScNumberValue (interpr1.cxx), or None if invalid.

    When ``for_value`` is True (VALUE's en-US scan), three rules differ from NUMBERVALUE:
    - grouped digits must be in threes;
    - inner spaces are kept (not stripped as separators);
    - a space is allowed before ``%``.
    """
    # ScNumberValue order: group separators removed first, then whitespace, then trailing '%'.
    # When the group separator equals the decimal separator, do not strip it.
    # numbervalue("1,5", ",") is 1.5, not 15.
    if grp != dec:
        # A decimal mark inside the group separator is IllegalArgument.
        if dec in grp:
            return None
        # Group marks are removed from the integer part only. Stripping
        # them from the fraction would turn "1.2,3" into 1.23.
        split_at = s.find(dec)
        head, tail = (s, "") if split_at < 0 else (s[:split_at], s[split_at:])
        if for_value and grp and grp in head:
            if not re.fullmatch(rf"[+-]?\d{{1,3}}(?:{re.escape(grp)}\d{{3}})+(?:\s*%)*", head):
                return None
        for ch in grp:
            head = head.replace(ch, "")
        s = head + tail
    if dec != ".":
        if "." in s:
            return None  # neither separator, so "1.5" is no number where "," is the decimal one
        s = s.replace(dec, ".", 1)
    if not for_value:
        # Spaces, tabs, and line breaks are removed, then each trailing '%'
        # divides by 100. float("5%") and float("1 000") must not be NaN.
        s = "".join(ch for ch in s if ch not in " \t\r\n")
    percent = 0
    while s.endswith("%"):
        s = s[:-1].rstrip() if for_value else s[:-1]
        percent += 1
    if _NUMBER_TEXT.fullmatch(s) is None:
        return None
    return finite_or_nan(float(s) * (10.0 ** (-2 * percent)))


def collect_nonneg_ints(*args: Any) -> list[int] | None:
    """Floored non-negative ints for GCD/LCM (ScGCD/ScLCM, interpr5.cxx), or None if any is negative.

    Scalar blanks count as 0.0 (GetDouble of an empty single-cell ref); blanks and text inside a
    multi-cell range are skipped. Non-numeric scalar text raises ValueError (Calc GetDouble -> #VALUE!).
    """
    nums: list[float] = []
    for arg in args:
        arr = np.asarray(arg, dtype=object)
        if arr.ndim == 0:
            nums.append(0.0 if arg is None else float(arg))
        else:
            nums.extend(extract_numeric_array(arg, ignore_bool=False, propagate_nan=False).tolist())
    out: list[int] = []
    for x in nums:
        floored = approx_floor(x)
        if floored < 0:
            return None
        out.append(floored)
    return out


def days360_dates(sd: dt.date, ed: dt.date, european: bool = False) -> float:
    """Days between two dates using 30/360 rules (NASD US or European)."""
    d1, m1, y1 = sd.day, sd.month, sd.year
    d2, m2, y2 = ed.day, ed.month, ed.year
    if european:
        if d1 == 31:
            d1 = 30
        if d2 == 31:
            d2 = 30
    else:
        if d1 == 31 or (m1 == 2 and d1 == calendar.monthrange(y1, m1)[1]):
            d1 = 30
        if d2 == 31 and d1 == 30:
            d2 = 30
    return float((y2 - y1) * 360 + (m2 - m1) * 30 + (d2 - d1))


def _days_between_dates(sd: dt.date, ed: dt.date, basis: int) -> float:
    """Days between two dates under financial basis (0=US 30/360, 1=Act/Act, 2=Act/360, 3=Act/365, 4=Eur 30/360)."""
    # 30/360 day count, including the 31st and end-of-month adjustments from DAYS360.
    if basis in (0, 4):
        return days360_dates(sd, ed, european=(basis == 4))
    return float((ed - sd).days)


def _days_between(d1: Any, d2: Any, basis: int) -> float:
    """Days between two serial dates under financial basis (0=US 30/360, 1=Act/Act, 2=Act/360, 3=Act/365, 4=Eur 30/360)."""
    sd = serial_to_date(d1)
    ed = serial_to_date(d2)
    if sd is None or ed is None:
        return float("nan")
    return _days_between_dates(sd, ed, basis)


def _actual_actual_year_length(start: dt.date, end: dt.date) -> float:
    """Year length for YEARFRAC basis 1.

    GetYearFrac (analysishelper.cxx, ODFF 1.2 §4.11.7.7). ``start`` is on
    or before ``end``. A span longer than one year uses the average length
    of each calendar year it touches. A shorter span uses 366 when it sits
    in one leap year or includes 29 February, otherwise 365. Dividing by
    a flat 365.25 made 2023-01-01 through 2024-01-01 about 0.99932.
    """
    y1, m1, d1 = start.year, start.month, start.day
    y2, m2, d2 = end.year, end.month, end.day
    years_differ = y1 != y2
    longer_than_one_year = years_differ and (
        y2 != y1 + 1 or m1 < m2 or (m1 == m2 and d1 < d2)
    )
    if longer_than_one_year:
        day_count = sum(366 if calendar.isleap(year) else 365 for year in range(y1, y2 + 1))
        return day_count / (y2 - y1 + 1)
    if not years_differ and calendar.isleap(y1):
        return 366.0
    includes_feb29 = years_differ and (
        (calendar.isleap(y1) and (m1 < 2 or (m1 == 2 and d1 <= 29)))
        or (calendar.isleap(y2) and (m2 > 2 or (m2 == 2 and d2 == 29)))
    )
    if includes_feb29:
        return 366.0
    return 365.0


def _yearfrac_days_us(sd: dt.date, ed: dt.date) -> float:
    """YEARFRAC basis 0 (US 30/360) day count, as GetYearFrac in analysishelper.cxx.

    It differs from DAYS360's US rule at the end of February: the end date moves
    to the 30th only when the start date is also the last day of February, so
    2010-02-28 to 2011-02-28 is 360 days (DAYS360 gives 358).
    """
    y1, m1, d1 = sd.year, sd.month, sd.day
    y2, m2, d2 = ed.year, ed.month, ed.day
    if d1 == 31:
        d1 = 30
    if d1 == 30 and d2 == 31:
        d2 = 30
    elif m1 == 2 and d1 == calendar.monthrange(y1, 2)[1]:
        d1 = 30
        if m2 == 2 and d2 == calendar.monthrange(y2, 2)[1]:
            d2 = 30
    return float((y2 - y1) * 360 + (m2 - m1) * 30 + (d2 - d1))


@propagate_errors
def yearfrac(start_date: Any, end_date: Any, basis: Any = 0) -> float:
    # Swap when start is after end. Excel and LibreOffice GetYearFrac return
    # a non-negative fraction either way. Bond callers check order themselves.
    if isinstance(start_date, str):
        start_date = text_to_serial(start_date)
    if isinstance(end_date, str):
        end_date = text_to_serial(end_date)
    try:
        # Text that is not a date is None here. float(None) raises the TypeError caught below.
        s = float(start_date)  # ty: ignore[invalid-argument-type]
        e = float(end_date)  # ty: ignore[invalid-argument-type]
        b = int(float(basis))
    except (ValueError, TypeError, OverflowError):
        return float("nan")
    if b < 0 or b > 4 or not math.isfinite(s) or not math.isfinite(e):
        return float("nan")
    if s > e:
        s, e = e, s
    # yearfrac reaches DAYS360 through _days_between_dates → days360_dates rather than d_h.days360, because calc_functions_d_h imports yearfrac from this module.
    sd = serial_to_date(s)
    ed = serial_to_date(e)
    if sd is None or ed is None:
        return float("nan")
    days = _yearfrac_days_us(sd, ed) if b == 0 else _days_between_dates(sd, ed, b)
    if b == 1:
        return days / _actual_actual_year_length(sd, ed)
    return days / (365.0 if b == 3 else 360.0)


def _get_coupon_dates(
    settlement: Any, maturity: Any, frequency: Any, basis: Any = 0
) -> tuple[float, float, float, float, int]:
    """Calculate previous and next coupon dates stepping backwards from maturity in calendar months.

    Returns (prev_serial, curr_serial, days_in_period, num_coupons, basis_code).
    """
    # Step back by calendar months from maturity. freq in (1, 2, 4), basis in
    # (0..4), settlement < maturity. A bad frequency (1e9) never terminates,
    # and a fixed day step (180, 182.5) drifts off the coupon date.
    freq = int(float(frequency))
    b = int(float(basis))
    if freq not in (1, 2, 4) or b not in (0, 1, 2, 3, 4):
        raise ValueError("Invalid coupon frequency or basis")
    s_date = serial_to_date(settlement)
    m_date = serial_to_date(maturity)
    if s_date is None or m_date is None or s_date >= m_date:
        raise ValueError("Invalid settlement or maturity date")

    m_step = 12 // freq
    d_mat = m_date.day
    mat_is_eom = d_mat == calendar.monthrange(m_date.year, m_date.month)[1]
    mat_month_idx = m_date.year * 12 + m_date.month - 1
    k = 0
    curr = m_date
    prev = m_date
    while curr > s_date:
        k += 1
        m_idx = mat_month_idx - k * m_step
        y = m_idx // 12
        m = (m_idx % 12) + 1
        dim = calendar.monthrange(y, m)[1]
        d = dim if (mat_is_eom or d_mat > dim) else d_mat
        prev = dt.date(y, m, d)
        if prev <= s_date:
            break
        curr = prev

    p_ser = date_to_serial(prev)
    c_ser = date_to_serial(curr)
    if b in (0, 2, 4):
        days_in_per = 360.0 / freq
    elif b == 3:
        days_in_per = 365.0 / freq
    else:
        days_in_per = float((curr - prev).days)

    return p_ser, c_ser, days_in_per, float(k), b


def coupon_schedule(settlement: Any, maturity: Any, frequency: Any, basis: Any = 0) -> tuple[float, float, float, float, float, float]:
    """Compute coupon schedule: (p_ser, c_ser, days_in_per, k, a_days, dsc_days)."""
    p_ser, c_ser, days_in_per, k, b = _get_coupon_dates(settlement, maturity, frequency, basis)
    # _days_between truncates each serial to its calendar day, so a fractional settlement counts from that day.
    a_days = float(_days_between(p_ser, settlement, b))
    dsc_days = float(_days_between(settlement, c_ser, b))
    return p_ser, c_ser, days_in_per, k, a_days, dsc_days


def round_half_up(val: float | Decimal, decimals: int) -> Decimal:
    """Round a float or Decimal half away from zero (Excel/Calc rounding). A Decimal input is used as is, so a caller can scale it exactly first."""
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    if not d.is_finite():
        raise ValueError("Non-finite value cannot be rounded")
    # Widen decimal context for large place counts so quantize failures become ValueError and formulas return NaN instead of InvalidOperation escaping.
    try:
        exp = Decimal("1e" + str(-decimals))
        with localcontext() as ctx:
            ctx.prec = max(28, abs(d.adjusted()) + abs(decimals) + 2)
            return d.quantize(exp, rounding=ROUND_HALF_UP)
    except (InvalidOperation, Overflow):
        raise ValueError("decimal quantize failed") from None


def round_sig(x: float, sig: int) -> float:
    """Round float to significant digits using half-up rounding. Keeps non-finite values unchanged."""
    if not math.isfinite(x):
        return x
    if x == 0:
        return 0.0
    exponent = math.floor(math.log10(abs(x)))
    decimals = sig - 1 - exponent
    try:
        return float(round_half_up(x, decimals))
    except ValueError:
        return float("nan")


def approx_value(x: float) -> float:
    """Calc's 15-digit approximate float value (rtl_math_approxValue, sal/rtl/math.cxx)."""
    # Keep integers, values with at most 11 fractional bits, and values from 2**41 up unchanged;
    # 15-digit rounding would change those.
    if not math.isfinite(x) or abs(x) >= 2**41 or float(x * 2048.0).is_integer():
        return x
    return round_sig(x, 15)


def approx_floor(x: float) -> int:
    """Floor with Calc's approximate-value nudge (rtl::math::approxFloor, include/rtl/math.hxx)."""
    # inf raises OverflowError (#NUM!), NaN raises ValueError, like int().
    return math.floor(approx_value(x))


def approx_ceil(x: float) -> int:
    """Ceiling with Calc's approximate-value nudge (rtl::math::approxCeil)."""
    return math.ceil(approx_value(x))


def _round_arg(val: Any) -> float:
    """A rounding function's number argument: a blank is 0, TRUE/FALSE are 1/0, numeric text such
    as "50%" or "1,000" is its number, the text TRUE or FALSE is 1 or 0 (ROUND("TRUE";0) is 1) and
    other text is #VALUE! (GetDouble)."""
    v = cell_value(val)
    if v is None:
        return 0.0
    if isinstance(v, str):
        # An error token from a helper such as calc.index (#REF!) keeps its error.
        # A quoted text from the formula (calc.literal_text) is text even when it spells an error.
        if is_error_token(v) and not isinstance(v, CalcText):
            return error_nan(v)
        logical = _LOGICAL_TEXT.get(v.strip().upper())
        if logical is not None:
            return logical
        parsed = parse_number_text(v.strip(), for_value=True) if v.strip() else None
        return VALUE_NAN if parsed is None else parsed
    try:
        return float(v)
    except (TypeError, ValueError):
        return VALUE_NAN


def calc_round(value: Any, digits: Any, rounding: str) -> float:
    """ROUND, ROUNDUP or ROUNDDOWN of one value (ScRound, interpr2.cxx; rtl::math::round).

    Calc rounds the value it shows to 15 significant digits, so 2.675 rounds to 2.68 and two
    values that differ only past the 15th digit round alike. ``rounding`` is a decimal module
    mode: ROUND_HALF_UP, ROUND_UP (away from zero) or ROUND_DOWN (toward zero). A count of
    places is truncated toward zero; ``digits`` OMITTED is the one-argument form (0 places).

    ROUNDUP of a positive value with a count of places under 12 first cuts the value to 12
    significant digits (tdf#124286, ScInterpreter::RoundNumber), so ROUNDUP(8.06-8;2) is 0.06,
    not 0.07. ROUNDDOWN, negative values and the one-argument form skip that step.
    """
    omitted = digits is OMITTED
    x = _round_arg(value)
    d = 0.0 if omitted else _round_arg(digits)
    if math.isnan(x) or not math.isfinite(d):
        return x if math.isnan(x) else (d if math.isnan(d) else ILLEGAL_ARGUMENT_NAN)
    if math.isinf(x) or x == 0.0:
        return x
    places = int(approx_value(d))
    if rounding == ROUND_UP and not omitted and x > 0 and places < 12 and x < 1e12:
        x = _truncate_significant(x, 12)
    v = Decimal(repr(approx_value(x)))
    # Past the 17th significant digit there is nothing left to round.
    if places > 17 - v.adjusted():
        return x
    if places < -400:
        return 0.0
    with localcontext() as ctx:
        ctx.prec = max(40, v.adjusted() + places + 5)
        return float(v.quantize(Decimal(1).scaleb(-places), rounding=rounding))


def _truncate_significant(x: float, digits: int) -> float:
    """x cut to ``digits`` significant digits, after taking the 15-digit value Calc shows.

    Calc's ROUNDUP drops the digits past the 12th (5.000000000007 rounds up to 5), and the
    15-digit step keeps 1.15, stored as 1.1499999..., at 1.15.
    """
    v = Decimal(repr(approx_value(x)))
    with localcontext() as ctx:
        ctx.prec = 40
        return float(v.quantize(Decimal(1).scaleb(v.adjusted() - digits + 1), rounding=ROUND_DOWN))


def calc_ceil_floor(value: Any, significance: Any, mode: Any, ceil: bool) -> float:
    """ODF CEILING or FLOOR of one value (ScCeil/ScFloor with bODFF, interpr2.cxx).

    A zero value or significance is 0, opposite signs are Err:502, and a negative value rounds
    toward zero unless ``mode`` is non-zero (then away from zero). ``significance`` OMITTED means
    the one-argument form, whose significance is 1 with the value's sign; a blank (None) is 0.
    """
    x = _round_arg(value)
    dec = (-1.0 if x < 0 else 1.0) if significance is OMITTED else _round_arg(significance)
    m = 0.0 if mode is OMITTED else _round_arg(mode)
    for arg in (x, dec, m):
        if math.isnan(arg):
            return arg
    if not (math.isfinite(x) and math.isfinite(dec)):
        return ILLEGAL_ARGUMENT_NAN
    away = m != 0
    if x == 0.0 or dec == 0.0:
        return 0.0
    # Compare signs, not the product: 1E-200 * -1E-200 underflows to -0.0.
    if (x < 0) != (dec < 0):
        return ILLEGAL_ARGUMENT_NAN
    q = x / dec
    toward_floor = ceil == (not away and x < 0)
    return float(approx_floor(q) if toward_floor else approx_ceil(q)) * dec


def _finite_or_num_error(x: float) -> float:
    """x, or #NUM! when a rounded product overflowed to infinity."""
    return x if math.isfinite(x) else error_nan("#NUM!")


def calc_ceil_floor_xcl(value: Any, significance: Any, ceil: bool) -> float:
    """CEILING.XCL or FLOOR.XCL of one value (ScCeil_MS/ScFloor_MS, interpr2.cxx): the Excel
    CEILING and FLOOR that an .xlsx opens with.

    The value rounds to a multiple of the significance, up (CEILING) or down (FLOOR) on the
    quotient, so a negative value with a positive significance rounds toward +inf for CEILING.
    A zero value is 0. A zero significance is 0 for CEILING and Err:502 for FLOOR. Calc tests the
    product of the two: positive rounds on x/significance, a negative value rounds on
    x/-significance the other way, and anything else is Err:502, so a positive value with a
    negative significance, or a positive product too small for a double (1E-200 and 1E-200),
    is Err:502. An infinite argument (EXP(1000)) or a rounded result past the largest double is
    #NUM!.
    """
    x = _round_arg(value)
    dec = _round_arg(significance)
    for arg in (x, dec):
        if math.isnan(arg):
            return arg
    if not (math.isfinite(x) and math.isfinite(dec)):
        return error_nan("#NUM!")
    if x == 0.0:
        return 0.0
    if dec == 0.0:
        return 0.0 if ceil else ILLEGAL_ARGUMENT_NAN
    # A rounded product past the largest double (CEILING.XCL(1E308;9E307)) is #NUM!.
    if x * dec > 0:
        q = x / dec
        return _finite_or_num_error(float(approx_ceil(q) if ceil else approx_floor(q)) * dec)
    if x < 0:
        q = x / -dec
        return _finite_or_num_error(float(approx_floor(q) if ceil else approx_ceil(q)) * -dec)
    return ILLEGAL_ARGUMENT_NAN


def calc_iso_ceiling(value: Any, significance: Any) -> float:
    """ISO.CEILING of one value (ScCeil_Precise, interpr2.cxx): up toward +inf to a multiple of
    the significance's size; a zero value or significance is 0. ``significance`` OMITTED is 1."""
    x = _round_arg(value)
    dec = 1.0 if significance is OMITTED else abs(_round_arg(significance))
    for arg in (x, dec):
        if math.isnan(arg):
            return arg
    if not (math.isfinite(x) and math.isfinite(dec)):
        return error_nan("#NUM!")
    if x == 0.0 or dec == 0.0:
        return 0.0
    # A result past the largest double (ISO.CEILING(1E308;9E307)) is #NUM!.
    return _finite_or_num_error(float(approx_ceil(x / dec)) * dec)


def _ddb_term(cost: float, salvage: float, life: float, period: float, factor: float) -> float:
    """ScGetDDB (interpr2.cxx): double-declining depreciation of one period."""
    rate = factor / life
    if rate >= 1.0:
        rate = 1.0
        old = cost if period == 1.0 else 0.0
    else:
        old = cost * math.pow(1.0 - rate, period - 1.0)
    new = cost * math.pow(1.0 - rate, period)
    ddb = old - salvage if new < salvage else old - new
    return max(ddb, 0.0)


def _inter_vdb(cost: float, salvage: float, life: float, life1: float, period: float, factor: float) -> float:
    """ScInterVDB (interpr2.cxx): declining balance that switches to straight line when that is larger."""
    vdb = 0.0
    int_end = approx_ceil(period)
    remaining = cost - salvage
    now_sln = False
    sln = 0.0
    for i in range(1, int_end + 1):
        if not now_sln:
            ddb = _ddb_term(cost, salvage, life, float(i), factor)
            sln = remaining / (life1 - float(i - 1))
            if sln > ddb:
                term = sln
                now_sln = True
            else:
                term = ddb
                remaining -= ddb
        else:
            term = sln
        if i == int_end:
            term *= period + 1.0 - int_end
        vdb += term
    return vdb


def calc_vdb(cost: Any, salvage: Any, life: Any, start: Any, end: Any, factor: Any, no_switch: Any) -> float:
    """VDB of one set of arguments (ScVDB, interpr2.cxx)."""
    c, s, life_val, st, en, f, ns = (_round_arg(v) for v in (cost, salvage, life, start, end, factor, no_switch))
    # ScVDB pops its arguments last first, and the first error set stays, so the last argument's
    # error is the result: VDB("x";0;5;0;1;2;NA()) is #N/A.
    for v in (ns, f, en, st, life_val, s, c):
        if math.isnan(v):
            return v
    if st < 0.0 or en < st or en > life_val or c < 0.0 or s > c or f <= 0.0:
        return ILLEGAL_ARGUMENT_NAN
    int_start = approx_floor(st)
    int_end = approx_ceil(en)
    if ns != 0.0:
        terms = []
        for i in range(int_start + 1, int_end + 1):
            term = _ddb_term(c, s, life_val, float(i), f)
            # A partial period at the start or the end counts its share.
            if i == int_start + 1:
                term *= min(en, int_start + 1.0) - st
            elif i == int_end:
                term *= en + 1.0 - int_end
            terms.append(term)
        return finite_or_nan(math.fsum(terms))
    part = 0.0
    if not _approx_equal(st, float(int_start)):
        value = c - _inter_vdb(c, s, life_val, life_val, float(int_start), f)
        part += (st - int_start) * _inter_vdb(value, s, life_val, life_val - int_start, 1.0, f)
    if not _approx_equal(en, float(int_end)):
        tmp_start = int_end - 1.0
        value = c - _inter_vdb(c, s, life_val, life_val, tmp_start, f)
        part += (int_end - en) * _inter_vdb(value, s, life_val, life_val - tmp_start, int_end - tmp_start, f)
    c -= _inter_vdb(c, s, life_val, life_val, float(int_start), f)
    # An infinite result is #NUM!: VDB(1E308;-1E308;1;0;1).
    return finite_or_nan(_inter_vdb(c, s, life_val, life_val - int_start, float(int_end - int_start), f) - part)


_RADIX_DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
# _BASE_MAX_PLACES == SCA_MAXPLACES (analysis.cxx)
_BASE_MAX_PLACES = 10


def radix_digits(radix: int) -> str:
    """ASCII digit characters (upper and lower) for radix 2..36."""
    upper = _RADIX_DIGITS[:radix]
    return upper + upper.lower()


def base_to_dec(val: Any, base: int) -> float:
    """Parse base-2/8/16 text; negatives are 10-digit two's complement (ConvertToDec, analysishelper.cxx)."""
    s = cell_text(val)
    if len(s) > _BASE_MAX_PLACES:
        return ILLEGAL_ARGUMENT_NAN
    if not s:
        return 0.0
    valid = radix_digits(base)
    # Python int() accepts "_", surrounding whitespace and non-ASCII digits; ConvertToDec accepts only ASCII 0-9/A-Z/a-z.
    if any(ch not in valid for ch in s):
        return ILLEGAL_ARGUMENT_NAN
    n = int(s, base)
    if len(s) == _BASE_MAX_PLACES and int(s[0], base) >= base // 2:
        n -= base**_BASE_MAX_PLACES
    return float(n)


def dec_to_base(val: int | float, base: int, places: Any) -> str | float:
    """Format a decimal number as base-2/8/16 text; negatives are 10-digit two's complement (ConvertFromDec, analysishelper.cxx).

    A NaN input is the caller's error and is returned unchanged.
    """
    if math.isnan(val):
        return val
    if not math.isfinite(val):
        return ILLEGAL_ARGUMENT_NAN
    n = approx_floor(val)
    # == SCA_MAX{2,8,16}+1 in analysis.cxx: the range is set by the target base
    half = (base**_BASE_MAX_PLACES) // 2
    if n < -half or n >= half:
        return ILLEGAL_ARGUMENT_NAN
    # OMITTED and "" both mean not given (ScaAnyConverter::getDouble, analysishelper.cxx).
    # isinstance(places, str) is needed because an ndarray places would compare elementwise.
    use_places = places is not OMITTED and not (isinstance(places, str) and places == "")
    p = 0
    if use_places:
        # Calc passes a blank places cell as 0.0 (Err:502; ScExternal GetCellValue, interpr4.cxx);
        # here None fails float(), which gives the same Err:502.
        try:
            pf = float(places)
        except (ValueError, TypeError):
            return ILLEGAL_ARGUMENT_NAN
        if not math.isfinite(pf):
            return ILLEGAL_ARGUMENT_NAN
        # ScaAnyConverter::getInt32 (analysishelper.cxx) truncates with static_cast<sal_Int32>, no approx nudge.
        p = int(pf)
        if p <= 0 or p > _BASE_MAX_PLACES:
            return ILLEGAL_ARGUMENT_NAN
    is_neg = n < 0
    if is_neg:
        n = base**_BASE_MAX_PLACES + n
    out = np.base_repr(n, base)
    # ConvertFromDec: places is range-checked but unused for negatives; two's complement is always 10 digits.
    if use_places and not is_neg:
        if len(out) > p:
            return ILLEGAL_ARGUMENT_NAN
        out = out.zfill(p)
    return out


def convert_base(val: Any, from_base: int, to_base: int, places: Any) -> str | float:
    """Convert between bases 2, 8, and 16 via ConvertToDec + ConvertFromDec (analysishelper.cxx, analysis.cxx)."""
    return dec_to_base(base_to_dec(val, from_base), to_base, places)


def _approx_equal(a: float, b: float) -> bool:
    """Calc's approximate float equality (rtl_math_approxEqual, sal/rtl/math.cxx)."""
    if a == b:
        return True
    if a == 0.0 or b == 0.0 or (a < 0.0) != (b < 0.0):
        return False
    diff = abs(a - b)
    if not math.isfinite(diff):
        return False
    low = min(abs(a), abs(b))
    if diff >= max(low * 2.0**-48, 10.0 ** math.floor(math.log10(low)) * 5e-15):
        return False
    # Two different integers below 2**53 are exact, so they are different numbers.
    return not (float(a).is_integer() and float(b).is_integer() and max(abs(a), abs(b)) < 2**53)


def format_quantized(q: Decimal, decimals: int, *, commas: bool) -> str:
    """Format a quantized Decimal to a fixed place count, optionally grouping thousands."""
    places = max(0, decimals)
    # Decimal('-0.00') formats as "-0.00". A rounded zero has no sign.
    if q == 0:
        q = abs(q)
    return f"{q:,.{places}f}" if commas else f"{q:.{places}f}"


_LOGICAL_TEXT: dict[str, float] = {"TRUE": 1.0, "FALSE": 0.0}


def as_nonzero(val: Any) -> bool:
    """Calc ``GetBool`` (``GetDouble() != 0``) for a scalar flag argument.

    A one-cell range is that cell. A blank cell (``None`` or ``""``) is false.
    The text ``TRUE`` and ``FALSE`` (any case, surrounding spaces ignored) are
    those booleans, because Calc's number scanner reads them
    (ScGlobal::ConvertStringToValue, LOCALE branch,
    sc/source/core/data/global2.cxx). Numeric text such as ``"0"`` is its
    number. Any other text raises ValueError, which the cell shows as #VALUE!.
    """
    val = cell_value(val)
    if val is None or val == "":
        return False
    if isinstance(val, str):
        val = _LOGICAL_TEXT.get(val.strip().upper(), val)
    return bool(float(val))


def build_holiday_set(holidays: Any | None = None) -> set[dt.date]:
    """Build a set of datetime.date from a holiday argument (scalar or array)."""
    h_dates: set[dt.date] = set()
    if holidays is not None:
        for h in np.asarray(holidays).ravel():
            if h is not None and h != "":
                d = serial_to_date(h)
                if d is not None:
                    h_dates.add(d)
    return h_dates


def parse_weekend(weekend: Any = 1) -> set[int] | float:
    """Parse a Calc weekend argument into weekday integers, or NaN if invalid.

    GetWeekendAndHolidayMasks_MS (interpr2.cxx) accepts a string only when it
    is exactly seven characters of ``0`` or ``1``. ``"abc"`` and ``"1"`` used
    to become a mask (empty, or Monday) because any other character was
    ignored and the string was truncated to seven. The string is Monday-first,
    matching the masks workday tests already build. Numeric codes 1–7 and
    11–17 stay in ``_WEEKEND_MAPPING``.
    """
    if isinstance(weekend, str):
        if len(weekend) != 7 or any(ch not in "01" for ch in weekend):
            return float("nan")
        return {i for i, ch in enumerate(weekend) if ch == "1"}
    try:
        w_idx = int(float(weekend))
    except (ValueError, TypeError, OverflowError):
        return float("nan")
    # Excel weekend codes. An unknown code returns NaN (Excel returns #NUM!).
    if w_idx not in _WEEKEND_MAPPING:
        return float("nan")
    return set(_WEEKEND_MAPPING[w_idx])



def is_calc_error(val: Any) -> bool:
    """Return True if val is a Calc error (NaN or a Calc error token such as #VALUE! or Err:502)."""
    if isinstance(val, (bool, np.bool_, CalcText)):
        return False  # a quoted "#N/A" in the formula is text
    if isinstance(val, (float, np.floating)):
        return math.isnan(float(val))
    if isinstance(val, str):
        return is_error_token(val)
    return False


def first_error(cells: Iterable[Any]) -> float | str | None:
    """Return the first Calc error in ``cells`` (stripped token or NaN with its code), or None."""
    for v in cells:
        if is_calc_error(v):
            return v.strip() if isinstance(v, str) else float(v)
    return None


def is_range_blank(val: Any) -> bool:
    """True for None or a plain NaN (error code 0), which is how numeric-range blanks arrive."""
    if val is None or isinstance(val, EmptyCell):
        return True
    return isinstance(val, (float, np.floating)) and math.isnan(float(val)) and nan_error_code(float(val)) == 0


def is_coded_error(val: Any) -> bool:
    """True for a Calc error token string or a NaN carrying a non-zero FormulaError code."""
    if isinstance(val, CalcText):
        return False  # a quoted "#N/A" in the formula is text
    if isinstance(val, str):
        return is_error_token(val)
    return isinstance(val, (float, np.floating)) and math.isnan(float(val)) and nan_error_code(float(val)) != 0


def first_coded_error(cells: Iterable[Any]) -> float | str | None:
    """Like ``first_error``, but a plain NaN is skipped, because a blank cell of a numeric range can arrive as one (docs/calc/py-data-shapes.md)."""
    return first_error(v for v in cells if is_coded_error(v))


def is_number(val: Any) -> bool:
    """Return True if val is a numeric type (int, float, np.integer, np.floating), excluding booleans."""
    # np.integer and np.floating count. bool and np.bool_ do not: they are logical.
    return isinstance(val, (int, float, np.integer, np.floating)) and not isinstance(val, (bool, np.bool_))


def finite_or_nan(x: float) -> float:
    """x, or NaN when x is inf or NaN.

    Calc turns an infinite result into #NUM! (GetDoubleErrorValue, include/formula/errorcodes.hxx).
    Here NaN is the error value; IFERROR and is_calc_error do not treat inf as an error.
    """
    return x if math.isfinite(x) else float("nan")


def number_text(val: float) -> str:
    """A number as Calc's General format shows it: 15 significant digits, "E+020" exponents.

    COUNTIF patterns and TEXTJOIN compare and join this text (ScQueryEvaluator::getCellString,
    sc/source/core/data/queryevaluator.cxx; SvNFEngine::GetInputLineString, svl/source/numbers/zforlist.cxx).
    """
    if not math.isfinite(val):
        return str(val)
    if float(val).is_integer() and abs(val) < 2**53:
        return str(int(val))
    mantissa, exp = f"{val:.14e}".split("e")
    power = int(exp)
    if -15 < power < 15:
        return f"{Decimal(f'{val:.15g}'):f}"
    return f"{mantissa.rstrip('0').rstrip('.')}E{power:+04d}"


def clean_paired_arrays(data1: Any, data2: Any) -> tuple[np.ndarray, np.ndarray] | None:
    """Extract 1D float arrays of matching length, keeping only pairs where both cells are finite numbers."""
    # conversion failures are left to the worker exception path, which returns #VALUE!
    d1 = np.asarray(data1, dtype=object).ravel()
    d2 = np.asarray(data2, dtype=object).ravel()
    if len(d1) != len(d2) or len(d1) == 0:
        return None
    c1: list[float] = []
    c2: list[float] = []
    for x, y in zip(d1, d2):
        # Calc leaves out a pair with any text cell, also one that holds a number as text.
        if isinstance(x, (bool, np.bool_, str)) or isinstance(y, (bool, np.bool_, str)):
            continue
        xf = _to_float_or_none(x)
        yf = _to_float_or_none(y)
        if xf is not None and yf is not None and math.isfinite(xf) and math.isfinite(yf):
            c1.append(xf)
            c2.append(yf)
    if not c1:
        return None
    return np.asarray(c1, dtype=float), np.asarray(c2, dtype=float)


def _paired_cell(val: Any) -> float | str | None:
    """One cell for CalculatePearsonCovar: finite number, error (token or NaN), or None to skip."""
    if is_coded_error(val):
        return val.strip() if isinstance(val, str) else float(val)
    if isinstance(val, _NUMERIC_TYPES):
        # A remaining plain NaN is a computed error; multi-cell CalcRange blanks were already None.
        return finite_or_nan(float(val))
    return None


def pearson_covar(data1: Any, data2: Any, *, correlation: bool, sample: bool = False) -> float | str:
    """Correlation (PEARSON/CORREL) or covariance (COVAR / COVARIANCE.S) of paired numeric cells.

    Follows ScInterpreter::CalculatePearsonCovar (sc/source/core/tool/interpr3.cxx), except
    that PEARSON, CORREL and RSQ return the true correlation when the product of the two
    variance sums overflows or underflows (Calc shows 0 on overflow and #NUM! on underflow):
    scalar or one-cell error arguments propagate first (second argument first, matching
    Calc's popped stack order). Both arguments must otherwise share the same 2-D shape
    (Err:502 on mismatch). Column-major scanning skips any pair where either cell is blank
    or non-error text (including numeric text); an error paired with a blank or text cell
    is skipped, while an error paired with a numeric or error cell propagates (second
    argument first on the same cell, matching Calc's popped pMat1/pMat2). Fewer than 1
    numeric pair (or fewer than 2 when *sample* is True) returns #VALUE!; for correlation,
    zero variance (including one pair) returns #DIV/0!, whereas population covariance
    returns 0.0.
    """
    scalar_err = first_error(v for arg in (data2, data1) if not is_range_like(v := cell_value(arg)))
    if scalar_err is not None:
        return scalar_err

    g1 = as_2d(arg_cells(data1))
    g2 = as_2d(arg_cells(data2))
    if g1.shape != g2.shape:
        return ILLEGAL_ARGUMENT_NAN
    if g1.size == 0:
        return VALUE_NAN

    xs: list[float] = []
    ys: list[float] = []
    rows, cols = g1.shape
    for c in range(cols):
        for r in range(rows):
            v1 = _paired_cell(g1[r, c])
            v2 = _paired_cell(g2[r, c])
            if v1 is None or v2 is None:
                continue
            # Calc pops arg2 as pMat1 and reads it before pMat2 (arg1).
            if isinstance(v2, str) or math.isnan(v2):
                return v2
            if isinstance(v1, str) or math.isnan(v1):
                return v1
            xs.append(v1)
            ys.append(v2)

    n = len(xs)
    if n < (2 if sample else 1):
        return VALUE_NAN

    # Compensated summation (matching Calc's KahanSum) avoids tiny nonzero variance
    # on constant columns, which would otherwise return a number instead of #DIV/0!.
    try:
        mx = math.fsum(xs) / n
        my = math.fsum(ys) / n
        sxy = math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys))
        if not correlation:
            return finite_or_nan(sxy / (n - 1 if sample else n))
        sxx = math.fsum((x - mx) * (x - mx) for x in xs)
        syy = math.fsum((y - my) * (y - my) for y in ys)
    except (OverflowError, ValueError):
        return float("nan")
    # CalculatePearsonCovar (interpr3.cxx, tdf#94962): sums below DBL_MIN produce #DIV/0!.
    # When the product of the two sums overflows or underflows, the denominator is
    # sqrt(sxx) * sqrt(syy) and the result is the true correlation. That is a deliberate
    # difference from Calc, which divides by sqrt(sxx * syy) and shows 0 on overflow and
    # #NUM! on underflow (CalculatePearsonCovar, sc/source/core/tool/interpr3.cxx).
    # A single non-finite sum is #NUM!, as in Calc.
    if sxx < sys.float_info.min or syy < sys.float_info.min:
        return DIV0_NAN
    if not (math.isfinite(sxx) and math.isfinite(syy)):
        return float("nan")
    product = sxx * syy
    denom = math.sqrt(sxx) * math.sqrt(syy) if product == 0.0 or not math.isfinite(product) else math.sqrt(product)
    return finite_or_nan(sxy / denom)


def _orient_columns(arr: np.ndarray, known_y: np.ndarray, size: int, axis: int) -> np.ndarray:
    """A regression range with one variable per column.

    A scalar (0-d, which GetMatrix in interpr5.cxx stores as a 1×1 matrix) or a
    1-D range is one column. When known_y is 2-D, it fixes the orientation
    (CheckMatrix in sc/source/core/tool/interpr5.cxx): a column y keeps arr, a
    row y transposes it. When known_y is 1-D, a 2-D block whose ``axis`` length
    is not ``size`` while its other axis is ``size`` is transposed.
    """
    if arr.ndim <= 1:
        return arr.reshape(-1, 1)
    if arr.ndim > 2:
        return arr
    if known_y.ndim == 2:
        return arr if known_y.shape[1] == 1 else arr.T
    if arr.shape[axis] != size and arr.shape[1 - axis] == size:
        return arr.T
    return arr


def _numeric_cells(arg: Any) -> tuple[np.ndarray, float | str | None]:
    """Floats of a regression range and its first error; error cells are NaN in the array.

    A text or blank cell raises Err:502 (CheckMatrix, interpr5.cxx). A plain NaN in a range is a
    blank, because a blank cell of a numeric range can arrive as one.
    """
    cells = np.asarray(arg, dtype=object)
    find = first_error if cells.ndim == 0 else first_coded_error
    err = find(cells.ravel())
    if err is not None and cells.size == 1:  # GetMatrix of one error cell sets the error itself
        raise RegressionError(err)
    values = []
    for v in cells.ravel():
        if find([v]) is not None:
            values.append(float("nan"))
        elif v is None or isinstance(v, str) or math.isnan(v):
            raise RegressionError("Err:502")
        else:
            values.append(float(v))
    return np.asarray(values, dtype=float).reshape(cells.shape), err


def regression_inputs(
    known_y: Any, known_x: Any, const: Any, *, log: bool
) -> tuple[np.ndarray, np.ndarray, bool]:
    """Parse and validate known_y, known_x and const for LINEST, LOGEST, TREND and GROWTH.

    Checks y <= 0 (for LOGEST, Err:502), then shape (Err:502), then sample count
    (Err:504): CheckMatrix and CalculateRGPRKP (interpr5.cxx). Same-shaped known_x
    and known_y are one x variable (CheckMatrix nCase 1), a 2-D block y accepts only
    an x of its own shape, and omitted known_x (None) is 1..n. Input cell errors are
    raised after shape and sample checks so Err:502 / Err:504 take precedence.
    """
    y, y_err = _numeric_cells(known_y)
    if log:
        if np.any(y <= 0):
            raise RegressionError("Err:502")
        y = np.log(y)
    n = y.size
    if known_x is None:
        x, x_err = np.arange(1, n + 1, dtype=float).reshape(-1, 1), None
    else:
        x, x_err = _numeric_cells(known_x)
        same_shape = x.shape == y.shape
        if y.ndim == 2 and min(y.shape) > 1 and not same_shape:
            raise RegressionError("Err:502")
        # CheckMatrix refuses a scalar x against a vector y, which numpy would otherwise broadcast.
        x = x.reshape(-1, 1) if same_shape else _orient_columns(x, y, n, axis=0)
        if x.ndim != 2 or x.shape[0] != n:
            raise RegressionError("Err:502")
    with_intercept = as_nonzero(const)
    _require_samples(n, x.shape[1], with_intercept)
    err = y_err if x_err is None else x_err
    if err is not None:
        raise RegressionError(err)
    return y, x, with_intercept


def least_squares(
    y: np.ndarray, x: np.ndarray, with_intercept: bool
) -> tuple[np.ndarray, float, np.ndarray]:
    """(center, base, slopes) of the fit base + (x - center) @ slopes."""
    # Calc fits x - mean and y - mean. Uncentred values near 1e8 make the x column and the
    # intercept column indistinguishable to lstsq.
    with np.errstate(all="ignore"):
        center = x.mean(axis=0) if with_intercept else np.zeros(x.shape[1])
        base = float(y.mean()) if with_intercept else 0.0
        # A constant column (or an all-zero one without intercept) has no slope: PushNoValue.
        spread = np.ptp(x, axis=0) if with_intercept else np.abs(x).max(axis=0)
        if np.any(spread == 0):
            raise RegressionError("#VALUE!")
        slopes = np.linalg.lstsq((x - center) / spread, y.ravel() - base, rcond=None)[0] / spread
    return center, base, slopes


def trend_fit(known_y: Any, known_x: Any, new_x: Any, const: Any, *, log: bool = False) -> list[Any]:
    """Least-squares prediction of TREND, and of GROWTH on log y (ScInterpreter::CalculateTrendGrowth, interpr5.cxx).

    With one x variable, new_x may have any shape. Shape and sample rejections raise
    RegressionError with Calc's token; other rejections raise ValueError. const is
    checked here only (LINEST ignores a const error), and a new_x error affects only
    its own result element.
    """
    const_err = argument_error(const)
    if const_err is not None:
        raise RegressionError(const_err)
    y, x, with_intercept = regression_inputs(known_y, known_x, const, log=log)
    k = x.shape[1]
    cells = x if new_x is None else np.asarray(new_x, dtype=object)
    at = _numeric_cells(cells)[0]
    if new_x is not None:
        # An (m, 1) new_x would broadcast against a k-wide center instead of failing.
        cells, at = (a.reshape(-1, 1) if k == 1 else _orient_columns(a, y, k, axis=1) for a in (cells, at))
    if at.ndim != 2 or at.shape[1] != k:
        raise RegressionError("Err:502")
    center, base, slopes = least_squares(y, x, with_intercept)
    fitted = (at - center) @ slopes + base
    errors = [first_error(row) for row in cells]
    result = np.array([f if e is None else e for f, e in zip((np.exp(fitted) if log else fitted).tolist(), errors)], dtype=object)
    # With one x variable the result has the shape of the x values it predicts for.
    predicted = np.asarray(next(v for v in (new_x, known_x, known_y) if v is not None), dtype=object)
    return (result.reshape(predicted.shape) if k == 1 and predicted.ndim == 2 else result).tolist()


def scipy_stats() -> Any | None:
    """Return scipy.stats module if available, else None."""
    try:
        import scipy.stats  # optional and heavy: loaded on first use so calc imports without scipy
        return scipy.stats
    except ImportError:
        return None


def collect_a_values(*args: Any) -> np.ndarray:
    """Values for the *A functions (AVERAGEA, MAXA, MINA, STDEVA, VARA and their P forms).

    An empty cell is skipped. Text in a referenced cell counts as 0, even "1.1" (MINA of cells
    holding the text 1, 1.1 and 3 is 0). A logical cell arrives as its number, so a bool in a
    reference is not a cell's logical and counts as 0 too. A direct or computed TRUE is 1 and direct text is 0. Callers check errors first.
    """
    vals: list[float] = []
    for arg in args:
        in_ref = isinstance(arg, CalcRange)
        for v in np.asarray(arg.values if in_ref else arg, dtype=object).ravel():
            if is_range_blank(v) if in_ref else aggregate_value(v) is None:
                continue
            if isinstance(v, str) or (in_ref and isinstance(v, (bool, np.bool_))):
                vals.append(0.0)
                continue
            # A Python int bigger than the float range raises OverflowError, which
            # _to_float_or_none turns into None so the cell counts as 0 like other non-numbers.
            f = _to_float_or_none(v)
            vals.append(0.0 if f is None else f)
    return np.asarray(vals, dtype=float)


def a_function(fn: Callable[..., Any]) -> Callable[..., Any]:
    """``propagate_errors`` for the *A functions, which keeps a one-cell range as a range so
    collect_a_values can tell a referenced cell from a direct value."""
    @wraps(fn)
    def wrapper(*args: Any) -> Any:
        err = params_error(*args)
        return err if err is not None else fn(*args)

    return wrapper


def variance(values: np.ndarray, ddof: int, *, root: bool = False) -> float:
    """Variance (ddof 1 sample, 0 population), or its square root when root.
    values.size <= ddof is NaN (ScVar/ScStDev/ScVarP/ScStDevP, interpr1.cxx, are #DIV/0! there; this
    returns #NUM! as before) without numpy's RuntimeWarning. Overflow gives inf (#NUM! in the cell)
    without a warning."""
    if values.size <= ddof:
        return float("nan")
    with np.errstate(all="ignore"):
        var = float(np.var(values, ddof=ddof))
    return math.sqrt(var) if root else var


def npf_result(kind: str, *args: Any) -> float:
    """One numpy-financial scalar, or NaN where Calc/Excel are #NUM! / #DIV/0!.

    The library returns ±inf for a zero period count and for an NPER that
    never amortizes, and raises when ``when`` is not 0 or 1. Callers pass
    0 or 1. A missing install is the same NaN as a missing scipy helper.
    """
    try:
        import numpy_financial as npf  # optional and heavy: loaded on first use so calc imports without numpy_financial
    except ImportError:
        return float("nan")
    try:
        # np.where in pmt/pv evaluates the zero-rate branch and warns on
        # divide-by-zero even when the other branch is the result.
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            result = float(np.sum(getattr(npf, kind)(*args)))
    except (AttributeError, OverflowError, ValueError, ZeroDivisionError, TypeError):
        return float("nan")
    return finite_or_nan(result)


def _double_argument(val: Any) -> float:
    """A numeric argument as GetDouble reads it, used by PMT, PV, FV, NPER and ``is_case``: the
    text TRUE or FALSE is 1 or 0 and numeric or date text such as "0.01", "1,000" or "2024-01-15"
    is its number (PMT("0.01";"12";"200";"-300";"TRUE") works in Calc). Other text raises
    ValueError, shown as #VALUE!."""
    unwrapped = cell_value(val)
    if isinstance(unwrapped, str):
        text = unwrapped.strip()
        logical = _LOGICAL_TEXT.get(text.upper())
        if logical is not None:
            return logical
        parsed = text_to_serial(text)
        if parsed is None:
            raise ValueError(f"not a number: {unwrapped!r}")
        return parsed
    return cell_float(val)


def _calc_pmt(rate: float, nper: float, pv: float, fv: float, in_advance: bool) -> float:
    """ScGetPMT (interpr2.cxx), with log1p and expm1 so a tiny rate such as 1E-16 stays accurate."""
    if rate == 0.0:
        return -(pv + fv) / nper
    # rtl::math::log1p(-1) is -inf, so a rate of -100% pays 0 (Python's log1p raises there).
    log_growth = -math.inf if rate == -1.0 else math.log1p(rate)
    growth = nper * log_growth
    if in_advance:
        payment = (fv + pv * math.exp(growth)) * rate / (math.expm1((nper + 1) * log_growth) - rate)
    else:
        payment = (fv + pv * math.exp(growth)) * rate / math.expm1(growth)
    return -payment


def npf_annuity(kind: str, a: Any, b: Any, c: Any, d: Any, type_val: Any) -> float:
    """FV, NPER, PMT or PV, with any nonzero type as beginning-of-period (GetBool, like Calc)."""
    # float() of an oversized int raises OverflowError, which the worker returns as #NUM! (Excel: #VALUE!).
    a_f = _double_argument(a)
    b_f = _double_argument(b)
    c_f = _double_argument(c)
    d_f = _double_argument(d)
    t = calc_bool_flag(type_val)
    if t is None:
        return float("nan")
    if kind == "pmt":
        try:
            return finite_or_nan(_calc_pmt(a_f, b_f, c_f, d_f, bool(t)))
        except (OverflowError, ZeroDivisionError, ValueError):
            # A rate below -100% has no logarithm; Calc's log1p gives NaN there (#NUM!).
            return float("nan")
    return npf_result(kind, a_f, b_f, c_f, d_f, t)


def calc_bool_flag(val: Any) -> int | None:
    """Convert a Calc boolean flag (GetBool() via as_nonzero) to 0 or 1, or None if non-finite.

    ScIpmt/ScPpmt/ScRate (interpr2.cxx) use GetBool(), treating any finite non-zero number as 1.
    Returning None keeps the long-standing ipmt behaviour of treating a script-made inf as #NUM!,
    since no Calc cell can hold one, and numpy-financial only accepts 0 or 1.
    """
    if is_number(val) and not math.isfinite(float(val)):
        return None
    return int(as_nonzero(val))


def npf_period_payment(kind: str, rate: Any, per: Any, nper: Any, pv_val: Any, fv_val: Any, type_val: Any) -> float:
    """Shared validation and numpy-financial dispatch for IPMT and PPMT (ScIpmt / ScPpmt, interpr2.cxx)."""
    r = float(rate)
    per_f = float(per)
    n = float(nper)
    pv_f = float(pv_val)
    fv_f = float(fv_val)
    t = calc_bool_flag(type_val)
    if t is None:
        return float("nan")
    # Calc computes at the fractional period (ScGetIpmt / ScPpmt, interpr2.cxx); keeping
    # int(per_f) is a deliberate, deferred divergence, kept until an importer cell fails
    # (plugin/scripting/AGENTS.md parity rule) — numpy-financial accepts fractional periods and
    # would match Calc without the int(). numpy-financial also returns 0 once per > nper, hence
    # the raw range check first (Err:502).
    if per_f < 1.0 or per_f > n:
        return ILLEGAL_ARGUMENT_NAN
    p = int(per_f)
    return npf_result(kind, r, p, n, pv_f, fv_f, t)


def wildcard_to_regex(pattern: str, *, ignore_case: bool = True) -> re.Pattern[str]:
    """Compile an Excel/Calc wildcard pattern (*, ?, ~ escape) with DOTALL, and IGNORECASE unless asked not to.

    DOTALL matches WildcardSrchFrwrd (i18npool/source/search/textsearch.cxx), which gives newline
    no special treatment.
    """
    # pattern is re.escape'd; re.error cannot occur
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == "~" and i + 1 < n and pattern[i + 1] in ("*", "?", "~"):
            out.append(re.escape(pattern[i + 1]))
            i += 2
        elif c == "*":
            out.append(".*")
            i += 1
        elif c == "?":
            out.append(".")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out), flags=(re.IGNORECASE if ignore_case else 0) | re.DOTALL)


def wildcard_fullmatch(pattern: str, text: str) -> bool:
    """Excel-style *, ? and ~ wildcard match against the whole text (case-insensitive)."""
    return wildcard_to_regex(pattern).fullmatch(text) is not None


def search_mode() -> str:
    """The document's search settings (``DocSettings.search``), or the ``calc.searching`` override."""
    return doc_settings().search


def with_search_mode(mode: str, f: Callable[[], Any]) -> Any:
    """``f()`` with search settings ``mode`` in force in place of the document's own."""
    token = set_doc_settings(replace(doc_settings(), search=mode))
    try:
        return f()
    finally:
        reset_doc_settings(token)


# ICU syntax that Python's re spells differently or lacks. POSIX bracket classes, \Q...\E
# quoting and the common \p{...} properties are rewritten; anything else re rejects raises,
# so the cell shows an error instead of silently matching nothing.
_POSIX_CLASSES = {
    # ICU alpha is the Alphabetic property: letters, letter numbers and some marks (the marks,
    # Other_Alphabetic, aren't in unicodedata and are left out).
    "alpha": "\\p{L}\\p{Nl}", "digit": "\\d", "alnum": "\\p{L}\\p{Nl}\\d", "space": "\\s", "upper": "\\p{Lu}",
    "lower": "\\p{Ll}", "punct": "\\p{P}", "xdigit": "0-9A-Fa-f", "word": "\\w",
}


@lru_cache(maxsize=64)
def _category_ranges(name: str) -> str:
    """The code points of Unicode general category ``name`` (one letter for the whole group,
    like L, or two, like Lu) as character-class ranges for ``re``.

    An unknown name, such as a script or binary property ICU knows, raises ``re.error``.
    """
    if not (len(name) in (1, 2) and name[0] in "LMNPSZC" and name.isalpha()):
        raise re.error(f"unsupported Unicode property {name!r}")
    parts: list[str] = []
    start = -1
    for cp in range(sys.maxunicode + 2):
        hit = cp <= sys.maxunicode and unicodedata.category(chr(cp)).startswith(name)
        if hit and start < 0:
            start = cp
        elif not hit and start >= 0:
            last = cp - 1
            parts.append(re.escape(chr(start)) if start == last else f"{re.escape(chr(start))}-{re.escape(chr(last))}")
            start = -1
    if not parts:
        raise re.error(f"unsupported Unicode property {name!r}")
    return "".join(parts)


def _unicode_properties(pattern: str) -> str:
    r"""Replace ICU's ``\p{..}`` and ``\P{..}`` with exact classes (``re`` has neither)."""
    out: list[str] = []
    depth = 0
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            nxt = pattern[i + 1]
            if nxt in "pP" and pattern.startswith("{", i + 2):
                close = pattern.find("}", i + 3)
                if close < 0:
                    raise re.error("unterminated Unicode property")
                ranges = _category_ranges(pattern[i + 3 : close])
                if depth:
                    if nxt == "P":
                        raise re.error("negated Unicode property inside a set")
                    out.append(ranges)
                else:
                    out.append(f"[{'^' if nxt == 'P' else ''}{ranges}]")
                i = close + 1
                continue
            out.append(pattern[i : i + 2])
            i += 2
            continue
        if ch == "[":
            depth += 1
        elif ch == "]" and depth:
            depth -= 1
        out.append(ch)
        i += 1
    return "".join(out)


def _icu_to_python(pattern: str) -> str:
    out = re.sub(r"\\Q(.*?)(?:\\E|$)", lambda m: re.escape(m.group(1)), pattern, flags=re.S)
    out = re.sub(r"\[\[:(\w+):\]\]", lambda m: f"[{_POSIX_CLASSES[m.group(1)]}]" if m.group(1) in _POSIX_CLASSES else m.group(0), out)
    return _unicode_properties(out)


@lru_cache(maxsize=256)
def search_regex(pattern: str, mode: str, ignore_case: bool) -> re.Pattern[str]:
    """``pattern`` compiled for the pattern kind of ``mode``.

    A regular expression Python can't read raises ``re.error`` (the cell shows an error) rather
    than becoming a criterion that never matches.
    """
    flags = re.IGNORECASE if ignore_case else 0
    if mode.startswith("r"):
        # ICU's "." does not match a line break (RegexMatcher without UREGEX_DOTALL), so no re.DOTALL.
        return re.compile(_icu_to_python(pattern), flags)
    if mode.startswith("p"):
        return re.compile(re.escape(pattern), flags)
    return wildcard_to_regex(pattern, ignore_case=ignore_case)


def first_search_match(rx: re.Pattern[str], text: str) -> re.Match[str] | None:
    """The leftmost match the way Calc's TextSearch (RESrchFrwrd) takes it: an empty match is
    skipped, except one at the end of the text for a pattern anchored there ("$")."""
    for m in rx.finditer(text):
        if m.end() > m.start() or (m.start() == len(text) and rx.pattern.endswith("$")):
            return m
    return None


def criterion_text_match(pattern: str, text: str) -> bool:
    """A text criterion's ``=`` test of ``text``, under the document's search settings.

    For a regular expression Calc takes the leftmost match and needs it to cover the whole cell
    (so "a|ab" does not match "ab"); wildcards and plain text must match the whole cell.
    """
    mode = search_mode()
    rx = search_regex(pattern, mode, True)
    if "x" in mode:
        return first_search_match(rx, text) is not None
    if mode.startswith("r"):
        m = first_search_match(rx, text)
        return m is not None and m.span() == (0, len(text))
    return rx.fullmatch(text) is not None


_NUMERIC_TYPES = (int, float, np.integer, np.floating, np.bool_)  # bool is an int

_CMP = {
    "=": operator.eq,
    "<>": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}


def _to_float_or_none(value: Any) -> float | None:
    # NaN is a successful float. Criterion "nan" must stay NaN so a non-numeric
    # value still takes `op == "<>"` instead of a string compare.
    try:
        return float(value)
    except (ValueError, TypeError, OverflowError):
        return None


def is_blank_input(value: Any) -> bool:
    """None, blank text, NaN, NaT or pd.NA.

    Error text such as "#N/A" counts as text, not blank, because criteria compare an error cell
    by its displayed text (ScQueryEvaluator::getCellString, sc/source/core/data/queryevaluator.cxx).
    """
    return is_blank_value(value) if isinstance(value, str) else is_missing_value(value)


def criterion_error(crits: Iterable[Any]) -> float | str | None:
    """Error of COUNTIF-style criteria: a NaN, or a one-cell range that holds an error. The last one wins.

    A Python string is text, because COUNTIF(A1:A5;"#N/A") counts cells in Calc.
    """
    return first_error(reversed([cell_value(c) for c in crits if not isinstance(c, str)]))


def _lookup_number(val: Any) -> float | None:
    """The number in a numeric cell (a bool is 0 or 1); text, blanks and an over-range int are None."""
    # a NaN key compares false and is already a miss (#N/A)
    return _to_float_or_none(val) if isinstance(val, _NUMERIC_TYPES) else None


def sorted_match(lookup_val: Any, keys: Iterable[Any]) -> int | None:
    """Position of the last key <= lookup_val of the same type (ScLookup, interpr1.cxx). Text compares case-insensitively."""
    query_num = _lookup_number(lookup_val)

    def _matches(value: Any) -> bool:
        if query_num is not None:
            cell = _lookup_number(value)
            return cell is not None and cell <= query_num
        if isinstance(lookup_val, str) and lookup_val != "" and isinstance(value, str) and value != "":
            return value.casefold() <= lookup_val.casefold()
        return False

    return max((i for i, value in enumerate(keys) if _matches(value)), default=None)


# ASCII punctuation and symbols in ICU's root collation order, which Calc's collator follows.
_ICU_PUNCTUATION_ORDER = "_-,;:!?.'\"()[]{}@*/\\&#%`^+<=>|~$"


def collation_key(text: str) -> tuple[tuple[tuple[int, str], ...], str]:
    """An approximation of Calc's case-insensitive collator (ICU) for comparing two texts.

    Letters compare without accents first and accents break a tie, case is ignored, and spaces,
    then punctuation, then digits sort before letters.
    """
    folded = unicodedata.normalize("NFD", text.casefold())
    base = "".join(ch for ch in folded if not unicodedata.combining(ch))

    def rank(ch: str) -> tuple[int, str]:
        if ch.isspace():
            return (0, ch)
        if ch.isdigit():
            return (2, ch)
        if ch.isalpha():
            return (3, ch)
        order = _ICU_PUNCTUATION_ORDER.find(ch)
        return (1, chr(order + 32) if order >= 0 else ch)

    return tuple(rank(ch) for ch in base), folded


def _collate(a: str, b: str) -> int:
    ka, kb = collation_key(a), collation_key(b)
    return (ka > kb) - (ka < kb)


def _is_search_pattern(text: str, mode: str) -> bool:
    """True when Calc reads *text* as a pattern under the search settings *mode*
    (DetectSearchType with MayBeWildcard or MayBeRegExp, interpr1.cxx)."""
    if mode.startswith("w"):
        return any(ch in text for ch in "*?~")
    if mode.startswith("r"):
        return any(ch in text for ch in ".[]{}()*+?\\^$|")
    return False


def sorted_lookup(lookup_val: Any, keys: Sequence[Any], *, by_row: bool = True) -> int | None:
    """Position VLOOKUP or HLOOKUP finds with sorted lookup on, as Calc finds it in a cell range.

    A port of ScQueryCellIterator::FindEqualOrSortedLastInRange with BinarySearch
    (sc/source/core/data/queryiter.cxx), which VLOOKUP and HLOOKUP use for a range
    (CalculateLookup, interpr1.cxx). Calc first tries a binary search for the last key <= the
    value (VLOOKUP only, rows), then walks on from there or from the start and stops at the first
    key that does not fit, so unsorted keys give Calc's answer rather than the last smaller key.
    A number looks only at number cells; text looks at text and passes over numbers but
    cannot end on one. An equal key moves to the last of a run of equal keys. Empty cells are
    skipped.
    """
    if isinstance(lookup_val, str) and _is_search_pattern(lookup_val, search_mode()):
        # With a wildcard or regular expression Calc keeps on looking for a key that matches
        # the pattern and takes the last of the first run of matching keys
        # (FindEqualOrSortedLastInRange, queryiter.cxx); with none it keeps the sorted answer.
        matches = [isinstance(k, str) and criterion_text_match(lookup_val, k) for k in keys]
        if any(matches):
            first = matches.index(True)
            last = first
            while last + 1 < len(matches) and matches[last + 1]:
                last += 1
            return last
    cells: list[Any] = [None if is_range_blank(v) else v for v in keys]
    by_text = isinstance(lookup_val, str)
    number_query = None if by_text else _lookup_number(lookup_val)
    if not by_text and number_query is None:
        return None
    query: float = 0.0 if number_query is None else number_query
    n = len(cells)

    def is_text(v: Any) -> bool:
        return isinstance(v, str) and not is_coded_error(v)

    def number(v: Any) -> float | None:
        return None if v is None or isinstance(v, str) or is_coded_error(v) else _lookup_number(v)

    def valid(v: Any, op: str, range_lookup: bool) -> tuple[bool, bool]:
        """(matches, equal) for one non-empty cell, like ScQueryEvaluator::ValidQuery."""
        if by_text:
            if is_text(v):
                res = _collate(v, lookup_val)
                return (res <= 0 if op == "<=" else res == 0), res == 0
            # A number is below any text in a range lookup (compareByRangeLookup).
            return (range_lookup and op == "<=" and number(v) is not None), False
        num = number(v)
        if num is None:
            return False, False
        eq = _approx_equal(num, query)
        return (eq or (op == "<=" and num < query)), eq

    def perform(start: int, op: str, range_lookup: bool, ignore_strings: bool) -> tuple[int | None, bool]:
        """ScQueryCellIteratorBase::PerformQuery with stop on mismatch: (row, equal)."""
        all_string_ignore = ignore_strings and not by_text
        first_string_ignore = ignore_strings and by_text and start == 0
        i = start
        while i < n:
            v = cells[i]
            if v is None:
                # Across rows an empty cell keeps the first-text allowance; HLOOKUP moves to the
                # next column, which ends it.
                first_string_ignore = first_string_ignore and by_row
                i += 1
                continue
            if all_string_ignore and is_text(v):
                i += 1
                first_string_ignore = False
                continue
            ok, eq = valid(v, op, range_lookup)
            if ok:
                return i, eq
            if not (first_string_ignore and is_text(v)):
                return None, False
            i += 1
            first_string_ignore = False
        return None, False

    def binary_search() -> tuple[bool, int]:
        """ScQueryCellIteratorBase::BinarySearch for <=: (in range, start row)."""
        row = 0
        if by_text and row < n and is_text(cells[row]) and _collate(cells[row], lookup_val) > 0:
            row += 1
        while row < n and cells[row] is None:
            row += 1
        if not by_text:
            while row < n and (cells[row] is None or is_text(cells[row])):
                row += 1
        rows = [r for r in range(row, n) if cells[r] is not None]
        if not rows:
            return False, n
        lo, hi = 0, len(rows) - 1
        last_in_range = lo
        first = cells[rows[0]]
        last_num = number(first) if not is_text(first) else None
        last_value = -sys.float_info.max if last_num is None else last_num
        last_text = first if is_text(first) else ""
        found: int | None = None
        order_broken = False
        while lo <= hi:
            mid = (lo + hi) // 2
            v = cells[rows[mid]]
            if is_text(v) and by_text:
                res = _collate(v, lookup_val)
                if res < 0:
                    if _collate(last_text, v) <= 0:
                        last_text, last_in_range = v, mid
                    else:
                        order_broken = True
                        break
            elif not is_text(v) and not by_text:
                num = number(v)
                num = 0.0 if num is None else num
                if num < query and not _approx_equal(num, query):
                    res = -1
                    if last_value <= num:
                        last_value, last_in_range = num, mid
                    else:
                        order_broken = True
                        break
                elif num > query and not _approx_equal(num, query):
                    res = 1
                else:
                    res = 0
            elif by_text:
                res = -1  # a number is below any text
                last_in_range = mid
            else:
                res = 1  # text is above any number
            if res < 0:
                lo = mid + 1
            elif res > 0:
                if mid == 0:
                    break
                hi = mid - 1
            else:
                found, last_in_range, lo = mid, mid, mid + 1
        if order_broken:
            return False, rows[0]
        if found is not None:
            lo, in_range = found, True
        else:
            in_range = lo != 0
            lo = last_in_range
        if lo <= hi:
            return in_range, rows[lo]
        return False, n

    in_range, start = binary_search() if by_row else (False, 0)
    if in_range:
        found, equal = perform(start, "<=", False, True)
        range_lookup = False
    else:
        found, equal = perform(0, "<=", True, True)
        range_lookup = True
    if found is None:
        return None
    while not equal:
        nxt, nxt_equal = perform(found + 1, "<=", range_lookup, True)
        if nxt is None:
            break
        found, equal = nxt, nxt_equal
    if not equal:
        if range_lookup and not valid(cells[found], "<=", False)[0]:
            return None
        return found
    # On an equal key, move to the last of the run of equal keys.
    while True:
        nxt, _stopped = perform(found + 1, "=", range_lookup, False)
        if nxt is None:
            return found
        found = nxt


def _parse_criterion(crit: Any) -> Callable[[Any], bool]:
    """Parse an Excel/Calc condition (e.g. '>5', '<=10', '<>apple', '*item*', '=') into a matcher callable."""
    # ScCountIf (interpr1.cxx) falls to default (fVal = 0.0) for an empty referenced cell as well as
    # ScEmptyCellToken, so both INDEX and VLOOKUP empty results match 0 rather than blank cells.
    crit = 0.0 if isinstance(crit, EmptyCell) else cell_value(crit)
    if is_blank_input(crit):
        return is_blank_input

    if isinstance(crit, str):
        m = re.match(r"^(<=|>=|<>|<|>|==|=)(?![<>=])(.*)$", crit, re.DOTALL)
        if m:
            return value_matcher("=" if m.group(1) == "==" else m.group(1), m.group(2))
    return value_matcher("=", crit)


def value_matcher(op: str, operand: Any) -> Callable[[Any], bool]:
    """Matcher for an operator and an already-separated operand."""
    val_str = operand if isinstance(operand, str) else None
    c_num: float | None = None
    if val_str is not None:
        logical = _LOGICAL_TEXT.get(val_str.strip().upper())
        if logical is not None:
            c_num = logical
        else:
            # Calc reads the criterion with its number formatter, so "<5/3/2011" is a date and
            # "<=0,005" is 5 in en-US (ScQueryParamBase::FillInExcelSyntax, queryparam.cxx).
            c_num = _to_float_or_none(val_str)
            if c_num is None:
                c_num = text_to_serial(val_str)
    elif isinstance(operand, _NUMERIC_TYPES):
        c_num = _to_float_or_none(operand)
    # Only a text criterion matches text cells; COUNTIF(A1;1) and COUNTIF(A1;TRUE()) do not match the text "1" or "TRUE".
    c_pattern = val_str if val_str is not None else str(operand)

    def matcher(val: Any) -> bool:
        val_is_blank = is_blank_input(val)
        if val_str == "":
            if op == "=":
                return val_is_blank
            if op == "<>":
                return not val_is_blank

        if val_is_blank:
            return op == "<>"

        v_num = _lookup_number(val)
        if c_num is not None and v_num is not None:
            # compareByValue (queryevaluator.cxx): approxEqual counts as equal for every operator.
            return _CMP[op](v_num, v_num if _approx_equal(v_num, c_num) else c_num)
        if c_num is not None:
            if isinstance(val, str) and val_str is not None and op in ("=", "<>"):
                matched = criterion_text_match(c_pattern, val)
                return matched if op == "=" else not matched
            return op == "<>"
        # With a text criterion Calc compares every cell by its text for = and <>
        # (isQueryByString, queryevaluator.cxx).
        if isinstance(val, (bool, np.bool_)):
            v_str = "TRUE" if val else "FALSE"
        elif v_num is None:
            v_str = str(val)
        else:
            v_str = number_text(v_num)
        if op == "=":
            return criterion_text_match(c_pattern, v_str)
        if op == "<>":
            return not criterion_text_match(c_pattern, v_str)
        # Ordering criteria with text skip numbers and errors (COUNTIF(…;">a")).
        if v_num is not None or is_error_token(v_str):
            return False
        return _CMP[op](v_str.casefold(), c_pattern.casefold())

    return matcher


def match_criteria(val: Any, crit: Any) -> bool:
    """Evaluate an Excel/Calc condition (e.g. '>5', '<=10', '<>apple', '*item*', '=')."""
    return _parse_criterion(crit)(val)


def criterion_text(crit: Any) -> Any:
    """The text D* functions match.

    A criterion cell is read as text (doubleref.cxx passes the cell string to FillInExcelSyntax),
    and a boolean is "1" or "0".
    """
    num = _lookup_number(crit)
    return crit if num is None else number_text(num)


def extract_numeric_array(
    *args: Any,
    ignore_bool: bool = True,
    propagate_nan: bool = True,
) -> np.ndarray:
    """Collect flat float array from arguments, filtering out non-numeric cells per Excel conventions."""
    vals: list[float] = []
    for arg in args:
        for x in np.asarray(arg, dtype=object).ravel():
            if ignore_bool and isinstance(x, (bool, np.bool_)):
                continue
            if isinstance(x, str):
                continue
            v = _to_float_or_none(aggregate_value(x))
            if v is None or (not propagate_nan and math.isnan(v)):
                continue
            vals.append(v)
    return np.asarray(vals, dtype=float)


def criteria_pairs(args: tuple[Any, ...]) -> list[tuple[Any, Any]] | None:
    """Criteria pairs for AVERAGEIFS, COUNTIFS, MAXIFS, and MINIFS. None means invalid arity.

    Calc's ScAverageIfs, ScCountIfs, ScMinIfs_MS, and ScMaxIfs_MS each reject arity with
    FormulaError::ParameterExpected (Err:511), and IterateParametersIfs gives Err:502 for a
    shape mismatch. This family keeps Excel's "#VALUE!" so it reports one code for arity
    and shape errors. SUMIFS also uses the pairing, but maps None to NaN and treats no pairs
    as 0.0 (see sumifs).
    """
    if len(args) % 2 != 0 or not args:
        return None
    return [(args[i], args[i + 1]) for i in range(0, len(args), 2)]


def criteria_reduce(
    values: Any,
    pairs: Sequence[tuple[Any, Any]],
    reduce: Callable[[list[float]], float],
) -> float | str | None:
    """First matched error, else ``reduce`` of the matched numbers; booleans are 1 or 0, text is skipped; None on a shape mismatch; a plain NaN is a blank and is skipped (a Calc blank in a 100-plus-cell numeric range arrives as one; IterateParametersIfs skips blanks via hasNumeric)."""
    err = criterion_error(c for _r, c in pairs)
    if err is not None:
        return err
    v_arr = np.asarray(values, dtype=object)
    mask = multi_criteria_mask(pairs, base_shape=v_arr.shape)
    if mask is None:
        return None
    cells = v_arr.ravel()[mask]
    err = first_coded_error(cells)
    return float(reduce(extract_numeric_array(cells, ignore_bool=False, propagate_nan=False).tolist())) if err is None else err


def from_complex(c: complex, suffix: str = "i") -> str:
    """Convert Python complex to Calc string, as ``Complex::GetString`` (``analysishelper.cxx``).

    Each part is written with ``%.15g`` (``GetString(double, bLeadingSign, 15)``), so IMCOS("1+j")
    is 0.833730025131149-0.988897705762865j, not Python's 17-digit repr. An imaginary part of 1 or
    -1 is written as the unit alone.

    ``GetString`` calls ``finiteOrThrow`` on both parts. Non-finite components raise ValueError
    instead of printing ``inf`` strings. macOS libm returns a non-finite complex for
    ``(1+1j)**inf`` and does not raise. Linux raises ``OverflowError``.
    Callers map this ``ValueError`` to ``#VALUE!``.
    """
    if not (math.isfinite(c.real) and math.isfinite(c.imag)):
        raise ValueError("non-finite complex")
    real = c.real
    imag = c.imag
    has_imag = imag != 0.0
    has_real = not has_imag or real != 0.0
    text = "%.15g" % real if has_real else ""
    if has_imag:
        if imag == 1.0:
            text += "+" if has_real else ""
        elif imag == -1.0:
            text += "-"
        else:
            text += ("%+.15g" if has_real else "%.15g") % imag
        text += "j" if suffix == "j" else "i"
    return text


def multi_criteria_mask(
    pairs: Sequence[tuple[Any, Any]],
    base_shape: tuple[int, ...] | None = None,
) -> np.ndarray | None:
    """Evaluate multiple (criteria_range, criterion) pairs.

    Returns a 1D boolean mask, or None when a range differs in shape.
    Ravelling first would make a 2x3 and a 3x2 range look equal. None means a
    shape mismatch; each caller picks its error (#VALUE! for
    AVERAGEIFS/COUNTIFS/MAXIFS/MINIFS, NaN for SUMIF(S)/AVERAGEIF).
    """
    parsed: list[tuple[np.ndarray, Any]] = []
    target = base_shape
    for r, c in pairs:
        arr = np.asarray(r, dtype=object)
        if target is None:
            target = arr.shape
        elif arr.shape != target:
            return None
        parsed.append((arr.ravel(), c))
    width = len(parsed[0][0])
    mask = np.ones(width, dtype=bool)
    for flat, crit in parsed:
        matcher = _parse_criterion(crit)
        mask &= np.fromiter((matcher(v) for v in flat), dtype=bool, count=width)
    return mask


def range_cells(val: CalcRange) -> list[list[Any]]:
    """A range's cells with blanks as None (a numeric range of 100 or more cells sends blanks as plain NaNs)."""
    return [[None if is_range_blank(v) else v for v in row] for row in val.values]


class CalcText(str):
    """Text that must stay text even when spelled like a Calc error ("#N/A"): a quoted formula
    literal, joined text (``join``), the text of a one-cell range (``_compare_operand``), or
    error-spelled cell text returned from a ``CalcRange`` by ``found_cell``."""

    __slots__: tuple[str, ...] = ()


class CalcErrorToken(str):
    """An error a helper produced, such as calc.index's "#REF!" when it is out of bounds, as opposed to
    a cell's text that happens to spell an error. It reads as the error everywhere a plain token does,
    and arithmetic on it raises ``CalcErrorValue(self)`` so expressions like ``(calc.compare(...) * 1.0)``
    or ``(INDEX(A1:A2;9)="x")+1`` keep the original error instead of turning into ``#VALUE!``."""

    __slots__: tuple[str, ...] = ()

    def __add__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __radd__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __sub__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __rsub__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __mul__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __rmul__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __truediv__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __rtruediv__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __floordiv__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __rfloordiv__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __mod__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __rmod__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __pow__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __rpow__(self, _other: Any) -> NoReturn:
        raise CalcErrorValue(self)

    def __neg__(self) -> NoReturn:
        raise CalcErrorValue(self)

    def __pos__(self) -> NoReturn:
        raise CalcErrorValue(self)


def compare_cells(a: Any, b: Any) -> int | Any:
    """Compare two cell values the way Calc does: -1, 0 or 1, or the error value when either is one.

    sc::CompareFunc (sc/source/core/tool/compare.cxx): a blank is 0 next to a number, "" next to
    text, and equal to another blank; booleans are numbers; any number is less than any text;
    text compares without case unless the document is case sensitive; numbers that are approximately equal (rtl_math_approxEqual) are equal.
    """
    a, b = cell_value(a), cell_value(b)
    for v in (a, b):
        if is_calc_error(v) and not isinstance(v, CalcText):
            return CalcErrorToken(v.strip()) if isinstance(v, str) else float(v)
    if isinstance(a, (bool, np.bool_)):
        a = float(a)
    if isinstance(b, (bool, np.bool_)):
        b = float(b)
    if a is None and b is None:
        return 0
    if a is None:
        a = "" if isinstance(b, str) else 0.0
    if b is None:
        b = "" if isinstance(a, str) else 0.0
    if isinstance(a, str) and isinstance(b, str):
        left, right = (a.casefold(), b.casefold()) if doc_settings().ignore_case else (a, b)
        return 0 if left == right else (-1 if left < right else 1)
    if isinstance(a, str) or isinstance(b, str):
        return 1 if isinstance(a, str) else -1
    x, y = float(a), float(b)
    if _approx_equal(x, y):
        return 0
    return -1 if x < y else 1


def _is_computed_error(val: Any) -> bool:
    """True for a NaN or CalcErrorToken; plain strings (cell text such as "#N/A") are not errors here."""
    return isinstance(val, CalcErrorToken) or (isinstance(val, (float, np.floating)) and math.isnan(float(val)))


def is_case(value: Any, case: Any) -> bool:
    """One SWITCH comparison (ScSwitch_MS, sc/source/core/tool/interpr8.cxx).

    ``value`` decides the type: text or an empty cell compares case-insensitively as text
    (even when the document is case sensitive), converting ``case`` to text; a number (including
    an empty cell from VLOOKUP/HLOOKUP/LOOKUP) compares with ``_approx_equal``, reading a text
    ``case`` as a number or date. A non-matching error or non-numeric text case is skipped, except
    against 0 or "" where Calc's fallback 0.0/"" matches and surfaces the error.
    """
    val = cell_value(aggregate_value(value))
    if is_calc_error(val) and not (isinstance(value, CalcRange) and isinstance(val, str)):
        raise CalcErrorValue(val)
    case_val = cell_value(case)
    if is_range_like(val) or is_range_like(case_val):
        raise TypeError("expected scalar values in SWITCH, not a multi-cell range or array")
    if val is None or isinstance(val, str):
        left_text = "" if val is None else val
        try:
            right_text = py_str(case)
        except CalcErrorValue:
            if left_text == "":
                raise
            return False
        return left_text.casefold() == right_text.casefold()
    left_num = float(val)
    if case_val is None:
        return _approx_equal(left_num, 0.0)
    if _is_computed_error(case_val):
        if left_num == 0.0:
            raise CalcErrorValue(case_val)
        return False
    try:
        right_num = _double_argument(case)
    except (ValueError, OverflowError):
        if left_num == 0.0:
            raise
        return False
    return _approx_equal(left_num, right_num)


def is_range_like(arg: Any) -> bool:
    if isinstance(arg, np.ndarray):
        return arg.ndim >= 1
    return isinstance(arg, (list, tuple, CalcRange))


def flatten_range(arg: Any) -> list[Any]:
    if isinstance(arg, CalcRange):
        return flatten_range(arg.values)
    if isinstance(arg, np.ndarray):
        return [v.item() if isinstance(v, np.generic) else v for v in arg.ravel()]
    flat: list[Any] = []
    for val in arg:
        if is_range_like(val):
            flat.extend(flatten_range(val))
        else:
            flat.append(val)
    return flat


def logical_bits(args: tuple[Any, ...]) -> list[bool] | float | str:
    """Truth values of AND/OR/XOR arguments, or the error the function returns.

    bool(list) is True for any non-empty list and bool(ndarray) raises, so each
    scalar is walked instead. Calc (ScInterpreter::ScAnd/ScOr/ScXor, interpr1.cxx)
    skips text and blanks inside a range, rejects a text argument with #VALUE!,
    propagates an error token or coded NaN from a cell, and returns #VALUE! when
    nothing was a number or a logical. A plain NaN is a blank only in a multi-cell
    CalcRange; in a computed array or a one-cell range it is an error.
    """
    bits: list[bool] = []
    for arg in args:
        in_range = is_range_like(arg)
        range_blanks = isinstance(arg, CalcRange) and arg.shape != (1, 1)
        values = flatten_range(arg) if in_range else (arg,)
        for val in values:
            if val is not None and aggregate_value(val) is None:
                continue
            # List cells and bare numpy scalars are not unwrapped by flatten_range.
            # np.longdouble.item() stays np.longdouble, so the float test stays.
            if isinstance(val, np.generic):
                val = val.item()
            if isinstance(val, int):
                bits.append(val != 0)
            elif isinstance(val, (float, np.floating)):
                number = float(val)
                if range_blanks and is_range_blank(number):
                    # A blank of a numeric range can arrive as a plain NaN (docs/calc/py-data-shapes.md).
                    continue
                if math.isnan(number):
                    return number
                if math.isinf(number):
                    # Calc has no infinity; the overflow that made it is #NUM! there.
                    return float("nan")
                bits.append(number != 0.0)
            elif isinstance(val, str) and not isinstance(val, CalcText) and is_error_token(val):
                return val.strip()
            elif in_range and (val is None or isinstance(val, str)):
                continue
            else:
                return "#VALUE!"
    if not bits:
        return "#VALUE!"
    return bits
