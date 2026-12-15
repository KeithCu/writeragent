# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Calc formula parity helpers for =PY() and spreadsheet import (auto-imported as ``calc``).

Spreadsheet import translates sheet functions to these helpers; where Calc and Excel differ they follow Calc (see calc_functions_util).
"""

from __future__ import annotations

import calendar
import datetime as dt
import math
import re
from decimal import Decimal
from fractions import Fraction
from typing import Any

import numpy as np

from plugin.scripting.calc_range import CalcRange

from .calc_functions_util import (
    ILLEGAL_ARGUMENT_NAN,
    ILLEGAL_PARAMETER_NAN,
    MAX_GENERATED_CELLS,
    NA_NAN,
    OMITTED,
    VALUE_NAN,
    approx_floor,
    approx_value,
    argument_error,
    as_2d,
    as_nonzero,
    build_holiday_set,
    cell_text,
    cell_value,
    clean_paired_arrays,
    collect_a_values,
    date_to_serial,
    datetime_to_serial,
    extract_numeric_array,
    finite_or_nan,
    first_error,
    format_quantized,
    is_blank_input,
    is_calc_error,
    is_coded_error,
    is_number,
    is_range_blank,
    map_scalar_args,
    number_text,
    pad_value,
    params_error,
    parse_datetime_serial,
    parse_number_text,
    parse_time_serial,
    parse_weekend,
    propagate_errors,
    py_str,
    regression_result,
    round_half_up,
    scipy_stats,
    serial_to_date,
    shaped_grid,
    sorted_match,
    stack_grids,
    trend_fit,
    value_matcher,
    variance,
    whole_number,
    wildcard_fullmatch,
    yearfrac,
)
from .coerce import is_blank_value, is_error_token


__all__ = [
    "fmt",
    "t",
    "t_inv_2t",
    "take",
    "tdist",
    "text",
    "textafter",
    "textbefore",
    "textjoin",
    "textsplit",
    "time",
    "timevalue",
    "tinv",
    "tocol",
    "todate",
    "torow",
    "toserial",
    "trend",
    "trim",
    "trimmean",
    "trimrange",
    "ttest",
    "type",
    "unichar",
    "unicode",
    "unique",
    "value",
    "vara",
    "varpa",
    "vlookup",
    "vstack",
    "weekday",
    "weeknum",
    "weibull",
    "workday",
    "workday_intl",
    "wrapcols",
    "wraprows",
    "xirr",
    "xlookup",
    "xmatch",
    "xnpv",
    "xor",
    "yearfrac",
    "yielddisc",
    "yieldmat",
    "z_test",
    "ztest",
]


@propagate_errors
def t(value: Any) -> str:
    return value if isinstance(value, str) else ""


@propagate_errors
def tdist(x: Any, df: Any, tails: Any) -> float:
    val = float(x)
    # ScTDist (interpr3.cxx) floors df and tails with approxFloor; float()
    # keeps large df accepted by scipy (it refuses ints above int64).
    d = float(approx_floor(float(df)))
    # ``t`` is the public T() function, so the local is tail_count. A text
    # tails raises ValueError (#VALUE!) and inf raises OverflowError (#NUM!)
    # in the worker.
    tail_count = approx_floor(float(tails))
    if d < 1 or tail_count not in (1, 2) or val < 0:
        return ILLEGAL_ARGUMENT_NAN
    st = scipy_stats()
    if st is None:
        return float("nan")

    # tdist in Calc/Excel returns 1 - cdf(val) for 1 tail
    # and 2 * (1 - cdf(val)) for 2 tails
    p = st.t.sf(val, d)
    return float(p if tail_count == 1 else 2 * p)


# Excel/Calc numeric formats, not Python format specs.
_TEXT_NUMBER_FORMATS: dict[str, tuple[int, bool, int, str]] = {
    "0": (0, False, 1, ""),
    "0.0": (1, False, 1, ""),
    "0.00": (2, False, 1, ""),
    "0.000": (3, False, 1, ""),
    "#,##0": (0, True, 1, ""),
    "#,##0.0": (1, True, 1, ""),
    "#,##0.00": (2, True, 1, ""),
    "#,##0.000": (3, True, 1, ""),
    "0%": (0, False, 100, "%"),
    "0.0%": (1, False, 100, "%"),
    "0.00%": (2, False, 100, "%"),
}

_DATE_FORMATS: dict[str, str] = {
    "yyyy-mm-dd": "%Y-%m-%d",
    "yyyy/mm/dd": "%Y/%m/%d",
    "dd/mm/yyyy": "%d/%m/%Y",
    "mm/dd/yyyy": "%m/%d/%Y",
    "dd-mm-yyyy": "%d-%m-%Y",
    "yyyy": "%Y",
    "yy": "%y",
    "mm": "%m",
    "dd": "%d",
    "mmm": "%b",
    "mmmm": "%B",
    "ddd": "%a",
    "dddd": "%A",
}


def _format_number_pattern(value: float, places: int, grouped: bool, *, scale: int = 1) -> str:
    """Round half away from zero and apply numeric TEXT specs.

    ``scale`` is applied in Decimal. Multiplying the float first turned
    0.285 into 28.499999999999996, so TEXT(0.285,"0%") was "28%" instead
    of the "29%" Calc's percent format produces.
    """
    if not math.isfinite(value):
        return str(value)
    return format_quantized(round_half_up(Decimal(str(value)) * scale, places), places, commas=grouped)


def text(val: Any, fmt: Any) -> str | float:
    val = cell_value(val)
    fmt_str = py_str(fmt).strip('"').strip("'")
    # TEXT(blank;"0.00") is "0.00" in Calc; an empty format gives "".
    if val is None:
        val = 0.0 if fmt_str else ""
    try:
        spec = _TEXT_NUMBER_FORMATS.get(fmt_str)
        if spec is not None:
            places, grouped, scale, suffix = spec
            number = float(val)
            formatted = _format_number_pattern(number, places, grouped, scale=scale)
            # A non-finite value is not a percent. "inf%" would look formatted.
            if suffix and math.isfinite(number):
                return f"{formatted}{suffix}"
            return formatted
        lower = fmt_str.lower()
        date_fmt = _DATE_FORMATS.get(lower)
        if date_fmt is not None or lower == "mmm d, yyyy":
            # serial_to_date is the same +693594 ordinal. A bad serial stays
            # the original text, as the hand-rolled fromordinal path did.
            # "%d" would zero-pad the day; this format does not.
            day = serial_to_date(val)
            if day is None:
                return str(val)
            if date_fmt is not None:
                return day.strftime(date_fmt)
            return f"{day.strftime('%b')} {day.day}, {day.year}"
        if lower == "hh:mm:ss":
            total_sec = round(float(val) * 86400.0) % 86400
            h, rem = divmod(total_sec, 3600)
            m, s = divmod(rem, 60)
            return f"{h:02d}:{m:02d}:{s:02d}"
    except (ValueError, TypeError, OverflowError):
        return str(val)
    # ScText calls NFGetPreviewStringGuess and PushIllegalArgument (Err:502)
    # when the format is rejected. The tables above are the whole set this
    # helper implements. str(val) made text(1234.5, "$#,##0.00") return
    # "1234.5". An empty format stays the value's text. A known format that
    # cannot parse the value still returns str(val) above.
    if fmt_str == "":
        return str(val)
    return float("nan")


# Alias for spreadsheet-import emission: Calc's formula lexer treats ``TEXT(`` inside
# ``=PY("calc.text(...)")`` as a spreadsheet function (#NAME?). ``formula_edit`` also
# rewrites ``.text(`` to ``.fmt(``. The name has to be in ``__all__``: the venv
# facade star-imports this module, so an unlisted alias would not become an attribute
# and ``=TEXT(...)`` recalc would raise AttributeError (no attribute ``fmt``).
fmt = text


def _text_before_or_after(text: Any, delimiter: Any, instance_num: Any, match_mode: Any, match_end: Any, if_not_found: Any, *, after: bool) -> Any:
    try:
        # bool("0") is true, so a zero flag invented a virtual delimiter.
        # ScTextBeforeOrAfter uses GetBool(), which is GetDouble() != 0.
        use_end = as_nonzero(match_end)
        s = py_str(text)
        delim = py_str(delimiter)
        inst = whole_number(instance_num)
        if inst == 0 or not s:
            # Calc 26.8 gives #N/A for empty text even with if_not_found.
            return NA_NAN
        # ScTextBeforeOrAfter (interpr1.cxx) walks left to right and steps
        # past each delimiter. lower() of İ is i + combining dot, so an index
        # into the lowered string no longer lines up with s: textbefore of
        # "aİb" on "b" included the b. rfind also sees overlapping matches
        # ("aaa" / "aa" at 1) that the split count above it did not.
        flags = re.IGNORECASE if as_nonzero(match_mode) else 0
        # An empty delimiter matches nothing (re.finditer("") would otherwise match at
        # every position), while match_end still adds its boundary.
        spans = [(m.start(), m.end()) for m in re.finditer(re.escape(delim), s, flags=flags)] if delim else []
        n_matches = len(spans)
        abs_inst = abs(inst)
        if abs_inst > n_matches:
            # One past the last real match is the match_end boundary.
            # Virtual delimiter is at 0 when the instance is negative, and
            # at the end otherwise. Text after a leading one is the whole
            # string; text before it is empty. The other sign is the opposite.
            # Both signs must not return the same string.
            if use_end and abs_inst == n_matches + 1:
                return s if (inst < 0) == after else ""
            return if_not_found
        # A negative instance counts from the end of that same list.
        chosen = spans[inst - 1] if inst > 0 else spans[inst]
        # TEXTAFTER cuts at the chosen span's end and TEXTBEFORE at its start, for
        # positive and negative instances alike. A case-folded match can be a
        # different length than the delimiter, so the cut is the span's own end,
        # not start + len(delim).
        idx = chosen[1] if after else chosen[0]
        return s[idx:] if after else s[:idx]
    except (ValueError, TypeError):
        return VALUE_NAN
    except OverflowError:
        # whole_number(inf) raises OverflowError; return plain NaN (#NUM!).
        return float("nan")


@propagate_errors
def textafter(text: Any, delimiter: Any, instance_num: Any = 1, match_mode: Any = 0, match_end: Any = 0, if_not_found: Any = NA_NAN) -> Any:
    return _text_before_or_after(text, delimiter, instance_num, match_mode, match_end, if_not_found, after=True)


@propagate_errors
def textbefore(text: Any, delimiter: Any, instance_num: Any = 1, match_mode: Any = 0, match_end: Any = 0, if_not_found: Any = NA_NAN) -> Any:
    return _text_before_or_after(text, delimiter, instance_num, match_mode, match_end, if_not_found, after=False)


def _textjoin_piece(val: Any) -> str:
    """Cell text for TEXTJOIN.

    Numbers use Calc's General text (ScTextJoin_MS, interpr8.cxx), a bool is ``"True"``,
    and any other value is ``str(val)``.
    """
    if isinstance(val, (float, np.floating)):
        return number_text(float(val))
    return str(val)


def textjoin(delim: Any, ignore_empty: Any, *args: Any) -> str | float:
    # ScTextJoin_MS (interpr8.cxx) reads the delimiter first, then the flag, so delimiter errors win.
    for arg in (delim, ignore_empty):
        err = argument_error(arg)
        if err is not None:
            return err
    # bool("0") and bool("FALSE") are true, so a zero or text flag skipped
    # empty cells. ScTextJoin_MS uses GetDouble() != 0.
    try:
        skip_empty = as_nonzero(ignore_empty)
    except (ValueError, TypeError, OverflowError):
        # A text flag is #VALUE!, as in Calc (pinned by test_flag_strings_follow_getdouble).
        return "#VALUE!"
    parts = []
    for arg in args:
        # asarray of a ragged list is an object array of lists, and
        # _flatten_range does not recurse into those elements. Flatten the
        # Python range first. A string is not a range (_is_calc_range).
        values = _flatten_range(arg) if _is_calc_range(arg) else np.asarray(arg, dtype=object).ravel()
        for val in values:
            # Formula errors stop TEXTJOIN like Calc; blanks use is_blank_value, not is_missing_value, so #VALUE! is not silently dropped.
            err = first_error([val])
            if err is not None:
                return err
            if is_blank_value(val):
                if not skip_empty:
                    parts.append("")
            else:
                parts.append(_textjoin_piece(val))
    return py_str(delim).join(parts)


def _split_pieces(text: str, delimiter: Any, case_insensitive: bool, skip_empty: bool) -> list[str]:
    # lcl_SplitText (interpr1.cxx) skips an empty delimiter, including a blank cell.
    delim = "" if delimiter is None else py_str(delimiter)
    if not delim:
        parts = [text]
    elif case_insensitive:
        parts = re.split(re.escape(delim), text, flags=re.IGNORECASE)
    else:
        parts = text.split(delim)
    return [part for part in parts if part] if skip_empty else parts


def textsplit(text: Any, col_delimiter: Any, row_delimiter: Any = None, ignore_empty: Any = False, match_mode: Any = 0, pad_with: Any = NA_NAN) -> Any:
    # Case-insensitive split still returns the original text. lower() would
    # change the pieces, not just the match.
    try:
        s = py_str(text)
        # ScTextSplit pushes IllegalParameter on empty text, so empty text is NaN,
        # not [[""]].
        if s == "":
            return float("nan")
        ci = (match_mode == 1)  # only 1 is case-insensitive; other modes split case-sensitively
        # bool("0") is true, so a zero flag dropped empty pieces.
        # ScTextSplit uses GetBool(), which is GetDouble() != 0.
        skip_empty = as_nonzero(ignore_empty)

        if col_delimiter is None and row_delimiter is None:
            return float("nan")

        rows = _split_pieces(s, row_delimiter, ci, skip_empty)
        res = [_split_pieces(row, col_delimiter, ci, skip_empty) for row in rows]
        # pad with pad_with to make rectangle
        max_cols = max(len(row) for row in res) if res else 0
        for row in res:
            # Omitted pad_with is NA_NAN (#N/A): ScTextSplit PutError(NotAvailable).
            # Do not use xlookup's "#N/A" string here.
            row.extend([pad_with] * (max_cols - len(row)))
        return res
    except (ValueError, TypeError, OverflowError, re.error):
        # Narrow on purpose: a broad Exception hid programming errors as NaN.
        # Parse/conversion failures (e.g. non-numeric ignore_empty) become NaN.
        return float("nan")


@propagate_errors
def time(hour: Any, minute: Any, second: Any) -> float:
    # ScInterpreter::ScGetTime (sc/source/core/tool/interpr2.cxx) does
    # fmod(hour*3600 + minute*60 + second, 86400) / 86400. Truncating each
    # component and dividing by 86400 made time(24,0,0) return 1 and let a
    # negative total stay negative. A negative remainder is Calc Err:502;
    # this helper returns NaN for that, same as its other numeric failures.
    # math.fmod keeps the dividend's sign, matching C fmod.
    total = float(hour) * 3600.0 + float(minute) * 60.0 + float(second)
    if not math.isfinite(total):
        return float("nan")
    wrapped = math.fmod(total, 86400.0)
    if wrapped < 0.0 or not math.isfinite(wrapped):
        return float("nan")
    if wrapped == 0.0:
        return 0.0
    return wrapped / 86400.0


@propagate_errors
def timevalue(text: Any) -> float:
    serial = parse_time_serial(str(text))
    return float("nan") if serial is None else serial


@propagate_errors
def tinv(prob: Any, df: Any) -> float:
    # float(10**400) raises OverflowError. The handler only caught
    # ValueError and TypeError, so TINV of a huge probability raised.
    try:
        p = float(prob)
    except OverflowError:
        return float("nan")
    # ScTInv (interpr3.cxx) floors df with approxFloor; float() keeps large
    # df accepted by scipy (it refuses ints above int64).
    d = float(approx_floor(float(df)))
    if p <= 0 or p > 1 or d < 1:
        return ILLEGAL_ARGUMENT_NAN
    st = scipy_stats()
    if st is None:
        return float("nan")

    # TINV is the 2-tailed inverse. ppf(1 - p/2) rounds the
    # probability to 1 once p is about 1e-16, so the result was inf.
    # ScTInv inverts the t distribution; isf(p/2) is that upper tail.
    # isf(0.5) is a tiny negative, and TINV is a non-negative critical value.
    return float(abs(st.t.isf(p / 2, d)))


@regression_result
def trend(*args: Any) -> Any:
    if not args:
        return "#VALUE!"
    return trend_fit(
        args[0],
        args[1] if len(args) > 1 else None,
        args[2] if len(args) > 2 else None,
        args[3] if len(args) > 3 else True,
    )


@propagate_errors
def trim(text: Any) -> str:
    # ScInterpreter::ScTrim (interpr1.cxx): strips leading/trailing ASCII spaces and collapses internal space runs; tabs and other whitespace stay intact.
    return re.sub(r" {2,}", " ", cell_text(text).strip(" "))


@propagate_errors
def trimmean(r: Any, percent: Any) -> float:
    # Skip blanks, text, and bools. Coded errors and tokens propagate via @propagate_errors; a plain NaN propagates via propagate_nan=True.
    arr = extract_numeric_array(r, propagate_nan=True)
    if len(arr) == 0 or np.any(np.isnan(arr)):
        return float("nan")
    # float(10**400) raises OverflowError. The handler only caught
    # ValueError and TypeError, so TRIMMEAN of a huge percent raised.
    try:
        p = float(percent)
    except OverflowError:
        return float("nan")
    if p < 0 or p >= 1:
        return ILLEGAL_ARGUMENT_NAN
    k = approx_floor(len(arr) * p) // 2
    if k == 0:
        return float(np.mean(arr))
    arr.sort()
    return float(np.mean(arr[k:-k]))


@propagate_errors
def ttest(data1: Any, data2: Any, tails: Any, type_: Any) -> float:
    # ``t`` is the public T() function. A local with that name would hide it.
    tail_count = approx_floor(float(tails))
    type_num = approx_floor(float(type_))
    if tail_count not in (1, 2) or type_num not in (1, 2, 3):
        return ILLEGAL_ARGUMENT_NAN

    if type_num == 1:
        cleaned = clean_paired_arrays(data1, data2)
        if cleaned is None:
            return float("nan")
        d1_clean, d2_clean = cleaned
    else:
        d1_clean = extract_numeric_array(data1, propagate_nan=False)
        d2_clean = extract_numeric_array(data2, propagate_nan=False)

    if len(d1_clean) < 2 or len(d2_clean) < 2:
        return float("nan")

    st = scipy_stats()
    if st is None:
        return float("nan")

    res = st.ttest_rel(d1_clean, d2_clean) if type_num == 1 else st.ttest_ind(d1_clean, d2_clean, equal_var=type_num == 2)
    p = float(res[1])
    if tail_count == 1:
        p /= 2.0
    return p


def type(val: Any) -> float:
    # ScType (interpr1.cxx): a single cell is that cell (a blank is 1) and svMatrix is 64.
    # A one-cell range is that cell. A multi-cell CalcRange has no formula position for the
    # implicit intersection PopDoubleRefOrSingleRef applies to an svDoubleRef (interpr4.cxx),
    # so it is an array, same as a list.
    val = cell_value(val)
    if isinstance(val, CalcRange):
        return 64.0
    # np.bool_ is logical (4), same as bool (bool subclasses int).
    if is_calc_error(val):
        return 16.0
    if isinstance(val, (bool, np.bool_)):
        return 4.0
    if isinstance(val, str):
        return 2.0
    if isinstance(val, (list, np.ndarray)):
        return 64.0
    # Numbers, blank cells (None), and unknown values are 1.0.
    return 1.0


@propagate_errors
def unichar(number: Any) -> str | float:
    val = int(float(number))
    if val <= 0 or val > 0x10FFFF:
        return float("nan")
    return chr(val)


@propagate_errors
def unicode(text: Any) -> float:
    s = py_str(text)
    if not s:
        return float("nan")
    return float(ord(s[0]))


def _unique_key(item: Any) -> Any:
    """Identity for UNIQUE.

    ScUnique (interpr1.cxx) lowercases each cell's display string. This
    helper does not stringify across types: 1 and "1" stay distinct.
    Strings still compare with casefold. Bool is not a number, so True
    does not merge with 1 (bool is an int subclass, and 1 == 1.0). Every
    NaN shares one key; float NaN is not equal to itself, so a dict of
    the raw values kept each error cell.
    """
    if isinstance(item, tuple):
        return tuple(_unique_key(part) for part in item)
    if isinstance(item, (bool, np.bool_)):
        return ("b", bool(item))
    if isinstance(item, (int, float, np.integer, np.floating)):
        try:
            number = float(item)
        except OverflowError:
            return ("o", item)
        if math.isnan(number):
            return ("nan",)
        return ("n", number)
    if isinstance(item, str):
        return ("s", item.casefold())
    return ("o", item)


def _unique_items(items: list[Any], exactly_once: bool) -> list[Any]:
    # Dict insertion order is the first-seen order. The stored value is the
    # original cell, not the comparison key.
    seen: dict[Any, list[Any]] = {}
    for item in items:
        key = _unique_key(item)
        slot = seen.get(key)
        if slot is None:
            seen[key] = [item, 1]
        elif exactly_once:
            slot[1] += 1
    if exactly_once:
        return [item for item, count in seen.values() if count == 1]
    return [item for item, _count in seen.values()]


def unique(arr: Any, by_col: bool = False, unique_only: bool = False) -> list[Any] | str:
    # bool("FALSE") is true, so a text flag selected columns or the
    # exactly-once filter. ScUnique uses GetDouble() != 0, and a
    # non-numeric string is #VALUE!.
    try:
        by_column = as_nonzero(by_col)
        once = as_nonzero(unique_only)
    except (ValueError, TypeError, OverflowError):
        # A text flag is #VALUE!, as in Calc (pinned by test_flag_strings_follow_getdouble).
        return "#VALUE!"
    # dtype=object. A bare asarray makes 1 and '1' the same string.
    data = np.asarray(arr, dtype=object)
    if data.size == 0:
        return []
    if data.ndim == 1 and any(isinstance(x, (list, tuple)) for x in data):
        max_len = max(len(x) if isinstance(x, (list, tuple)) else 1 for x in data)
        padded = []
        for x in data:
            if isinstance(x, (list, tuple)):
                padded.append(list(x) + [""] * (max_len - len(x)))
            else:
                padded.append([x] + [""] * (max_len - 1))
        data = np.asarray(padded, dtype=object)
    if data.ndim < 2:
        return _unique_items(data.reshape(-1).tolist(), once)
    if not by_column:
        rows = [tuple(row) for row in data.tolist()]
        return [list(row) for row in _unique_items(rows, once)]
    cols = [tuple(data[:, i].tolist()) for i in range(data.shape[1])]
    kept = _unique_items(cols, once)
    return [list(row) for row in zip(*kept)]


def _value_scalar(text: Any) -> float:
    if text is None:
        return 0.0
    if isinstance(text, (bool, np.bool_)):
        return 1.0 if text else 0.0
    if is_number(text):
        return finite_or_nan(float(text))
    s = py_str(text).strip()
    if not s:
        return ILLEGAL_ARGUMENT_NAN

    # Accept "$", "€", "£", "¥" as a leading sign only, and both "-$5" and "$-5" (the venv has no
    # document locale, so EUR/GBP/JPY prefixes are accepted on purpose). Known gaps: trailing currency
    # signs such as "5 €", accounting negatives "(1,234)", fractional seconds "12:30:45.5", and
    # month/day dates with no year such as "1/2" (Err:502 here; en-US Calc accepts M/D).
    sign = ""
    body = s
    if body[0] in "+-":
        sign, body = body[0], body[1:].lstrip()
    if body and body[0] in "$€£¥":
        body = body[1:].lstrip()
    if not sign and body and body[0] in "+-":
        sign, body = body[0], body[1:].lstrip()

    parsed = parse_number_text(sign + body, for_value=True)
    if parsed is not None:
        return parsed

    dt_ser = parse_datetime_serial(s)
    return ILLEGAL_ARGUMENT_NAN if dt_ser is None else dt_ser


@propagate_errors
def value(text: Any) -> float | np.ndarray:
    # ScInterpreter::ScValue (interpr1.cxx): empty cell is 0, numbers/booleans pass through,
    # and strings parse grouped numbers, currency/percent, dates, and times (Err:502 on failure).
    # ScValue parses with the default-locale formatter; the venv has no document locale,
    # so en-US separators and these currency symbols are assumed; day-first date forms are
    # accepted on purpose because parse_date_serial is shared with DATEVALUE.
    return map_scalar_args(_value_scalar, text)


@propagate_errors
def vara(*args: Any) -> float:
    return variance(collect_a_values(*args), 1)


@propagate_errors
def varpa(*args: Any) -> float:
    return variance(collect_a_values(*args), 0)


# return_type 11..17: the day numbered 1, as date.weekday() (Monday=0).
# WEEKNUM uses the same 11–17 starts. This is not _WEEKEND_MAPPING:
# weekend code 11 means Sunday is the day off, not that the week starts Monday.
# System-1 WEEKNUM week start, same Monday=0 numbering. 21 and 150 are ISO.
# weekday return_type 3 is date.weekday() and is not in this table.
_WEEKNUM_WEEK_START: dict[int, int] = {
    1: 6, 2: 0, 11: 0, 12: 1, 13: 2, 14: 3, 15: 4, 16: 5, 17: 6,
}


@propagate_errors
def weekday(serial: Any, return_type: int | float = 1) -> float:
    # serial_to_date returns None for a bad serial. A non-numeric return_type
    # raises ValueError, which the worker returns as #VALUE!.
    d = serial_to_date(serial)
    rt = int(float(return_type))
    if d is None:
        return float("nan")
    wd = d.weekday()
    # date.weekday() is already Monday=0 .. Sunday=6, which is return_type 3.
    # (wd+6)%7 numbered Sunday as 0, so a Sunday came back as 5. Types 11-17
    # were missing and fell through to Monday=1 .. Sunday=7. An unknown type
    # is Calc Err:502; return NaN rather than that fallthrough.
    if rt == 3:
        return float(wd)
    start = _WEEKNUM_WEEK_START.get(rt)
    if start is None:
        return float("nan")
    return float((wd - start) % 7 + 1)


def _system1_week_number(day: dt.date, week_start: int) -> int:
    """Week containing January 1 is week 1 (LibreOffice Date::GetWeekOfYear, min days 1).

    tools/source/datetime/tdate.cxx. week_start uses Monday=0, matching
    DayOfWeek and date.weekday(). A late December date that sits in next
    year's week 1 is numbered 1, not 53 or 54.
    """
    jan1 = dt.date(day.year, 1, 1)
    first = (jan1.weekday() + (7 - week_start)) % 7
    day_of_year = day.timetuple().tm_yday - 1
    week = (first + day_of_year) // 7 + 1
    if week == 54:
        return 1
    if week == 53:
        # date(year + 1, 1, 1) raises ValueError for year 9999, and that
        # call sat outside weeknum's try, so WEEKNUM of 9999-12-31 raised.
        # Date::GetWeekOfYear uses Date(1, 1, GetNextYear()), and year
        # 10000 is legal there. Next 1 January is days_in_year weekdays
        # after this 1 January.
        days_in_year = 366 if calendar.isleap(day.year) else 365
        next_weekday = (jan1.weekday() + days_in_year) % 7
        next_first = (next_weekday + (7 - week_start)) % 7
        if day_of_year > (days_in_year - next_first - 1):
            return 1
    return week


@propagate_errors
def weeknum(serial: Any, return_type: int | float = 1) -> float:
    # The body ignored return_type and always returned the ISO week. ISO is
    # only return_type 21 (and 150, the Gnumeric alias). isoweeknum already
    # covers that path; system 1 is a different numbering.
    day = serial_to_date(serial)
    rt = int(float(return_type))
    if day is None:
        return float("nan")
    if rt in (21, 150):
        return float(day.isocalendar()[1])
    start = _WEEKNUM_WEEK_START.get(rt)
    if start is None:
        return float("nan")
    return float(_system1_week_number(day, start))


@propagate_errors
def weibull(x: Any, alpha: Any, beta: Any, cumulative: Any = True) -> float:
    # float(10**400) raises OverflowError, which this handler missed.
    try:
        val = float(x)
        a = float(alpha)
        b = float(beta)
    except OverflowError:
        return float("nan")
    if val < 0 or a <= 0 or b <= 0:
        return float("nan")
    st = scipy_stats()
    if st is None:
        return float("nan")

    # In scipy, c=alpha (shape), scale=beta. Note: Calc calls alpha shape and beta scale.
    # bool("0") is true, so a zero flag returned the CDF.
    # ScWeibull uses GetDouble() == 0 for the density.
    if as_nonzero(cumulative):
        return float(st.weibull_min.cdf(val, a, scale=b))
    return float(st.weibull_min.pdf(val, a, scale=b))


def _advance_workdays(
    start: dt.date,
    remaining: int,
    weekend_days: set[int],
    holidays: set[dt.date],
) -> dt.date | None:
    """Move ``remaining`` working days from ``start`` (start itself is not counted).

    The previous loop added one calendar day per iteration, so the work was
    proportional to ``|days|`` and a large count froze the UI thread. Any 7
    consecutive days contain each weekday once, so whole weeks can be jumped.
    A holiday on a working day inside the span does not count; each one adds
    another working-day step, and that pass is bounded by the holiday set.
    A week with no working day cannot advance (Excel ``#NUM!``). A result
    outside the datetime range is the same ``#NUM!``.
    """
    if remaining == 0:
        return start
    step = 1 if remaining > 0 else -1
    work_per_week = 7 - len(weekend_days)
    if work_per_week <= 0:
        return None
    n_left = abs(remaining)

    def advance_ignoring_holidays(origin: dt.date, n_work: int) -> dt.date:
        full_weeks, rem = divmod(n_work, work_per_week)
        cursor = origin + dt.timedelta(days=step * full_weeks * 7)
        if rem == 0:
            # Landing on the same weekday overshoots when that weekday is not
            # a workday. The n-th workday is the last workday at or before
            # the landing date in the direction of travel.
            while cursor.weekday() in weekend_days:
                cursor -= dt.timedelta(days=step)
            return cursor
        left = rem
        while left:
            cursor += dt.timedelta(days=step)
            if cursor.weekday() not in weekend_days:
                left -= 1
        return cursor

    try:
        end = advance_ignoring_holidays(start, n_left)
        counted: set[dt.date] = set()
        while True:
            if step > 0:
                lo = start + dt.timedelta(days=1)
                hi = end
            else:
                lo = end
                hi = start - dt.timedelta(days=1)
            new = {h for h in holidays if lo <= h <= hi and h.weekday() not in weekend_days} - counted
            counted |= new
            if not new:
                return end
            end = advance_ignoring_holidays(end, len(new))
    except (OverflowError, ValueError, OSError):
        return None


def _workday_serial(
    start_date: Any,
    days: Any,
    weekend_days: set[int],
    holidays: Any | None,
) -> float:
    curr = serial_to_date(start_date)
    if curr is None:
        return float("nan")
    # days sat outside the start-date try, so a text days cell raised.
    try:
        remaining = int(float(days))
    except (ValueError, TypeError, OverflowError):
        return float("nan")
    end = _advance_workdays(curr, remaining, weekend_days, build_holiday_set(holidays))
    if end is None:
        return float("nan")
    # The return retyped 693594. date_to_serial subtracts _SERIAL_OFFSET,
    # the one Excel epoch in this package.
    return date_to_serial(end)


@propagate_errors
def workday(start_date: Any, days: Any, holidays: Any | None = None) -> float:
    # Excel WORKDAY weekend is Saturday and Sunday (weekday() 5 and 6).
    return _workday_serial(start_date, days, {5, 6}, holidays)


@propagate_errors
def workday_intl(start_date: Any, days: Any, weekend: Any = 1, holidays: Any | None = None) -> float:
    wk_days = parse_weekend(weekend)
    if not isinstance(wk_days, set):
        return float("nan")
    return _workday_serial(start_date, days, wk_days, holidays)


def xirr(values: Any, dates: Any, guess: Any = 0.1) -> float:
    try:
        vals = np.asarray(values, dtype=float).ravel()
        # getXirr takes sal_Int32 dates. A fractional serial was divided
        # as-is, so day 365.9 was not one year.
        dts = np.trunc(np.asarray(dates, dtype=float).ravel())
        if len(vals) != len(dts) or len(vals) == 0:
            return float("nan")
        x = float(guess)
        # getXirr (financial.cxx) rejects a guess <= -1. A later step onto
        # that rate makes (1+rate)**fraction a complex, which only became
        # NaN because the broad handler caught it.
        if not math.isfinite(x) or x <= -1.0:
            return float("nan")
        d0 = float(dts[0])
        for _unused in range(100):
            if 1.0 + x <= 0.0 or not math.isfinite(x):
                return float("nan")
            f = 0.0
            df = 0.0
            for v, d in zip(vals, dts):
                year_offset = (float(d) - d0) / 365.0
                f += v / ((1.0 + x) ** year_offset)
                df -= year_offset * v / ((1.0 + x) ** (year_offset + 1.0))
            # getXirr stops when abs(NPV) or the Newton step is <= 1e-10.
            # abs(f) < 1e-7 returned the 0.1 guess for cash flows near 1e-6
            # (NPV there is about 9e-8) and never succeeded for flows near 1e10.
            if abs(f) <= 1e-10:
                return float(x)
            # df == 0 missed a tiny slope. Newton then stepped by f/df
            # (up to ~1e300) before the derivative underflowed to 0.
            if abs(df) < 1e-15:
                break
            step = f / df
            if abs(step) <= 1e-10:
                return float(x - step)
            x = x - step
        return float("nan")
    except (ValueError, TypeError, OverflowError, ZeroDivisionError):
        return float("nan")


# ScXLookup / ScXMatch (interpr1.cxx) modes supported here.
_MATCH_MODES = (-1, 0, 1, 2)
_SEARCH_MODES = (-2, -1, 1, 2)


def _modes_supported(match_mode: int | float, search_mode: int | float) -> tuple[int, int] | None:
    # ScXLookup / ScXMatch (interpr1.cxx) validate match_mode and search_mode before searching (callers return Err:504);
    # mode 3 (regex) is valid in Calc but gets Err:504 here because it is not supported.
    mm = int(float(match_mode))
    sm = int(float(search_mode))
    return (mm, sm) if mm in _MATCH_MODES and sm in _SEARCH_MODES else None


def _find_match_index(
    lookup_val: Any,
    lookup_arr: Any,
    match_mode: int = 0,
    search_mode: int = 1,
) -> int | None:
    """Find 0-based index matching Excel lookup semantics (exact, smaller, larger, wildcard)."""
    # dtype=object keeps numbers as numbers. Text matches case-insensitively.
    # A text match_mode or search_mode is left to the worker exception path, which returns #VALUE!.
    l_flat = np.asarray(lookup_arr, dtype=object).ravel()
    indices = list(range(len(l_flat)))
    if search_mode == -1:
        indices.reverse()
    mm = match_mode

    def _is_exact(cell: Any, target: Any) -> bool:
        if isinstance(cell, str) and isinstance(target, str):
            return cell.casefold() == target.casefold()
        if isinstance(cell, (bool, np.bool_)) or isinstance(target, (bool, np.bool_)):
            return isinstance(cell, (bool, np.bool_)) and isinstance(target, (bool, np.bool_)) and bool(cell) is bool(target)
        try:
            return float(cell) == float(target)
        except (ValueError, TypeError, OverflowError):
            return cell == target

    if mm == 2 and isinstance(lookup_val, str):
        return next(
            (idx for idx in indices if isinstance(l_flat[idx], str) and wildcard_fullmatch(lookup_val, l_flat[idx])),
            None,
        )
    exact = next((idx for idx in indices if _is_exact(l_flat[idx], lookup_val)), None)
    if mm == 0 or mm == 2 or exact is not None:
        return exact
    best_idx: int | None = None
    best_diff: float | None = None
    try:
        target_f = float(lookup_val)
    except (ValueError, TypeError, OverflowError):
        return None
    for idx in indices:
        try:
            diff = float(l_flat[idx]) - target_f
        except (ValueError, TypeError, OverflowError):
            continue
        if (mm == -1 and diff < 0 and (best_diff is None or diff > best_diff)) or (
            mm == 1 and diff > 0 and (best_diff is None or diff < best_diff)
        ):
            best_idx, best_diff = idx, diff
    return best_idx


def _scalar_if_singleton(values: list[Any]) -> Any:
    if len(values) == 1:
        return values[0]
    return values


def _return_axis(lookup: np.ndarray, ret: np.ndarray) -> int | None:
    """The axis of ret that runs along the lookup vector, or None on a size mismatch (ScXLookup, interpr1.cxx).

    A flat lookup has no orientation, so it may run along either axis, rows first.
    """
    n = lookup.size
    if lookup.ndim == 2 and min(lookup.shape) > 1:
        return None
    if ret.ndim != 2:
        return 0 if ret.size == n else None
    if lookup.ndim == 2:
        axes: tuple[int, ...] = (1,) if lookup.shape[1] > 1 else (0,)
    else:
        axes = (0, 1) if n > 1 else (0,)
    return next((a for a in axes if ret.shape[a] == n), None)


def vlookup(lookup_val: Any, table: Any, col_index: Any, is_sorted: Any = True) -> Any:
    # CalculateLookup (interpr1.cxx) reads is_sorted, then the index and its range check, then the lookup value.
    err = first_error([cell_value(is_sorted), cell_value(col_index)])
    if err is not None:
        return err
    try:
        approximate = as_nonzero(is_sorted)
        col = whole_number(col_index) - 1
    except (ValueError, TypeError, OverflowError):
        return "#VALUE!"
    arr = as_2d(table)
    if not 0 <= col < arr.shape[1]:
        return "Err:502"
    val = cell_value(lookup_val)
    err = first_error([val])
    if err is not None:
        return err
    keys = arr[:, 0]
    if approximate:
        row = sorted_match(val, keys)
    elif is_blank_value(val):
        row = None
    else:
        matches = value_matcher("=", val)
        row = next((i for i, key in enumerate(keys) if matches(key)), None)
    return NA_NAN if row is None else arr[row, col]


def xlookup(lookup_val: Any, lookup_arr: Any, return_arr: Any, if_not_found: Any = OMITTED, match_mode: int | float = 0, search_mode: int | float = 1) -> Any:
    modes = _modes_supported(match_mode, search_mode)
    if modes is None:
        return "Err:504"
    mm, sm = modes
    # dtype=object keeps a mixed return such as ["x", 5] from turning into a
    # text array, so the hit is the number 5, not "5". The lookup path keeps
    # numbers as numbers the same way.
    ret = np.asarray(return_arr, dtype=object)
    axis = _return_axis(np.asarray(lookup_arr, dtype=object), ret)
    if axis is None:
        return "Err:504"
    lookup_val = cell_value(lookup_val)
    err = first_error([lookup_val])
    best_idx = None if err is not None else _find_match_index(lookup_val, lookup_arr, mm, sm)
    if best_idx is None:
        # ScXLookup pushes #N/A (or the lookup error) when the 4th argument is omitted.
        # An explicit None is still returned.
        if if_not_found is OMITTED:
            return "#N/A" if err is None else err
        return if_not_found
    if ret.ndim == 2:
        return _scalar_if_singleton(ret.take(best_idx, axis=axis).tolist())
    # A 1-D numeric return is an np.int64 / np.float64, so unwrap numpy scalars.
    cell = ret.ravel()[best_idx]
    return cell.item() if isinstance(cell, np.generic) else cell


def xmatch(lookup_val: Any, lookup_arr: Any, match_mode: int | float = 0, search_mode: int | float = 1) -> float | str:
    modes = _modes_supported(match_mode, search_mode)
    if modes is None:
        return ILLEGAL_PARAMETER_NAN
    mm, sm = modes
    lookup_val = cell_value(lookup_val)
    err = first_error([lookup_val])
    if err is not None:
        return err
    best_idx = _find_match_index(lookup_val, lookup_arr, mm, sm)
    if best_idx is not None:
        return float(best_idx + 1)
    return NA_NAN


def xnpv(rate: Any, values: Any, dates: Any) -> float:
    try:
        r = float(rate)
        vals = np.asarray(values).ravel()
        # getXnpv takes sal_Int32 dates, same truncation as getXirr.
        dts = np.trunc(np.asarray(dates, dtype=float).ravel())
        if len(vals) != len(dts) or len(vals) == 0:
            return float("nan")
        # Excel XNPV returns #NUM! when rate <= -1. (1+rate)**fraction is
        # complex for a negative base, and rate == -1 is 0**0 == 1 on a
        # cash flow dated with the anchor (or ZeroDivisionError later), so a
        # finite total or a complex must not leak out of this float return.
        if 1.0 + r <= 0.0:
            return float("nan")
        res = 0.0
        d0 = float(dts[0])
        for v, d in zip(vals, dts):
            res += float(v) / ((1.0 + r) ** ((float(d) - d0) / 365.0))
        return finite_or_nan(res)
    except (ValueError, TypeError, OverflowError, ZeroDivisionError):
        # A broad Exception hid programming errors as NaN. Bad values
        # still fail float() and stay NaN.
        return float("nan")


def _is_calc_range(arg: Any) -> bool:
    if isinstance(arg, np.ndarray):
        return arg.ndim >= 1
    return isinstance(arg, (list, tuple, CalcRange))


def _flatten_range(arg: Any) -> list[Any]:
    if isinstance(arg, CalcRange):
        return _flatten_range(arg.values)
    if isinstance(arg, np.ndarray):
        return [v.item() if isinstance(v, np.generic) else v for v in arg.ravel()]
    flat: list[Any] = []
    for val in arg:
        if _is_calc_range(val):
            flat.extend(_flatten_range(val))
        else:
            flat.append(val)
    return flat


def xor(*args: Any) -> bool | float | str:
    # bool(list) is True for any non-empty list, so a range of two TRUEs was
    # True. bool(ndarray) raises ValueError ("ambiguous truth value"). Walk
    # scalars instead. Calc ignores text in a range, rejects a text argument
    # with #VALUE!, and propagates an error token from a cell.
    trues = 0
    saw = False
    for arg in args:
        in_range = _is_calc_range(arg)
        values = _flatten_range(arg) if in_range else (arg,)
        for val in values:
            # List cells and bare numpy scalars are not unwrapped by _flatten_range.
            # np.longdouble.item() stays np.longdouble, so the float test stays.
            if isinstance(val, np.generic):
                val = val.item()
            if isinstance(val, int):
                bit = val != 0
            elif isinstance(val, (float, np.floating)):
                number = float(val)
                if math.isnan(number):
                    return number
                bit = number != 0.0
            elif isinstance(val, str) and is_error_token(val):
                return val.strip()
            elif in_range and (val is None or isinstance(val, str)):
                continue
            else:
                return "#VALUE!"
            saw = True
            if bit:
                trues += 1
    if not saw:
        return "#VALUE!"
    return trues % 2 == 1


@propagate_errors
def yielddisc(settlement: Any, maturity: Any, pr: Any, redemption: Any, basis: Any = 0) -> float:
    """Annual yield of a discounted security (e.g. Treasury bill)."""
    p = float(pr)
    red = float(redemption)
    settle = float(settlement)
    mature = float(maturity)
    # getYielddisc throws when settlement >= maturity. yearfrac swaps
    # those dates, so a reversed pair must not return a positive yield.
    if p <= 0 or red <= 0 or settle >= mature:
        return float("nan")
    yf = yearfrac(settle, mature, basis)
    if math.isnan(yf) or yf <= 0:
        return float("nan")
    return float(((red - p) / p) / yf)


@propagate_errors
def yieldmat(settlement: Any, maturity: Any, issue: Any, rate: Any, pr: Any, basis: Any = 0) -> float:
    """Annual yield of a security that pays interest at maturity."""
    r = float(rate)
    p = float(pr)
    settle = float(settlement)
    mature = float(maturity)
    issued = float(issue)
    # getYieldmat throws when settlement >= maturity or settlement < issue.
    # Equal issue and settlement is allowed. yearfrac would hide the order.
    if r < 0 or p <= 0 or settle >= mature or settle < issued:
        return float("nan")
    dim_b = yearfrac(issued, mature, basis)
    dis_b = yearfrac(issued, settle, basis)
    dsm_b = yearfrac(settle, mature, basis)
    if math.isnan(dim_b) or math.isnan(dis_b) or math.isnan(dsm_b) or dsm_b <= 0:
        return float("nan")
    denom = (p / 100.0) + r * dis_b
    if denom == 0:
        return float("nan")
    num = (1.0 + r * dim_b) / denom - 1.0
    return float(num / dsm_b)


@propagate_errors
def ztest(data: Any, x: Any, sigma: Any = OMITTED) -> float:
    # ScZTest counts numeric cells, including TRUE as 1, and skips text and blanks.
    # A plain NaN propagates via propagate_nan=True; coded errors and tokens propagate
    # via @propagate_errors. Fewer than 2 numbers is #DIV/0! even when sigma is supplied.
    d = extract_numeric_array(data, ignore_bool=False, propagate_nan=True)
    if len(d) < 2 or np.any(np.isnan(d)):
        return float("nan")
    val = float(x)
    n = len(d)
    m = np.mean(d)
    if sigma is OMITTED:
        s = np.std(d, ddof=1)
    elif sigma is None:
        s = 0.0
    else:
        s = float(sigma)

    # sigma <= 0 is #NUM!. An infinite sigma would give z = 0 and a survival function of 0.5.
    if not math.isfinite(s) or s <= 0:
        return float("nan")

    z = (m - val) / (s / math.sqrt(n))
    st = scipy_stats()
    if st is None:
        return float("nan")

    return float(st.norm.sf(z))


# Excel 2010 names: interpr4.cxx dispatches ocTInv_2T/ocTInv and ocZTest_MS/ocZTest
# to the same handlers (ScTInv, ScZTest).
t_inv_2t = tinv
z_test = ztest


def take(array: Any, rows: Any = OMITTED, cols: Any = OMITTED) -> list[list[Any]] | float | str:
    # ScTakeOrDrop (interpr1.cxx): positive takes from start, negative from end; 0 leaves an empty result (#N/A).
    err = params_error(rows, cols)
    if err is not None:
        return err
    grid = shaped_grid(array)
    if not isinstance(grid, np.ndarray):
        return grid
    n_rows, n_cols = grid.shape
    if rows is OMITTED:
        row_slice = slice(None)
    else:
        r = whole_number(rows)
        if r == 0:
            return NA_NAN
        row_slice = slice(None, r) if r > 0 else slice(max(0, n_rows + r), None)
    if cols is OMITTED:
        col_slice = slice(None)
    else:
        c = whole_number(cols)
        if c == 0:
            return NA_NAN
        col_slice = slice(None, c) if c > 0 else slice(max(0, n_cols + c), None)
    return grid[row_slice, col_slice].tolist()


def _flatten_to_vector(array: Any, ignore: Any, by_col: Any) -> list[Any] | float | str:
    # ScToColOrRow (interpr1.cxx): ignore outside 0..3 is Err:504; bit 1 skips blanks (None or plain NaN), bit 2 skips coded errors; empty result is #N/A.
    err = params_error(ignore, by_col)
    if err is not None:
        return err
    ign = whole_number(ignore)
    if ign not in (0, 1, 2, 3):
        return ILLEGAL_PARAMETER_NAN
    scan_by_col = as_nonzero(by_col)
    grid = shaped_grid(array)
    if not isinstance(grid, np.ndarray):
        return grid
    flat = (grid.T if scan_by_col else grid).ravel()
    skip_blanks = bool(ign & 1)
    skip_errors = bool(ign & 2)
    kept: list[Any] = []
    for cell in flat:
        if skip_blanks and is_range_blank(cell):
            continue
        if skip_errors and is_coded_error(cell):
            continue
        kept.append(cell)
    return kept if kept else NA_NAN


def tocol(array: Any, ignore: Any = 0, by_col: Any = False) -> list[list[Any]] | float | str:
    res = _flatten_to_vector(array, ignore, by_col)
    return [[v] for v in res] if isinstance(res, list) else res


def torow(array: Any, ignore: Any = 0, by_col: Any = False) -> list[list[Any]] | float | str:
    res = _flatten_to_vector(array, ignore, by_col)
    return [res] if isinstance(res, list) else res


def trimrange(array: Any, trim_rows: Any = 3, trim_cols: Any = 3) -> list[list[Any]] | float | str:
    # Excel 365 TRIMRANGE: 0=none, 1=leading, 2=trailing, 3=both for rows and columns; blanks arrive as None or plain NaN.
    err = params_error(trim_rows, trim_cols)
    if err is not None:
        return err
    tr = whole_number(trim_rows)
    tc = whole_number(trim_cols)
    if tr not in (0, 1, 2, 3) or tc not in (0, 1, 2, 3):
        return VALUE_NAN
    grid = shaped_grid(array)
    if not isinstance(grid, np.ndarray):
        return grid
    n_rows, n_cols = grid.shape
    nonblank = np.fromiter((not is_range_blank(v) for v in grid.ravel()), dtype=bool, count=grid.size).reshape(n_rows, n_cols)
    rows = np.flatnonzero(nonblank.any(axis=1))
    if tr == 0:
        r0, r1 = 0, n_rows
    elif not rows.size:
        r0, r1 = 0, 0
    else:
        r0 = int(rows[0]) if tr & 1 else 0
        r1 = int(rows[-1]) + 1 if tr & 2 else n_rows
    cols = np.flatnonzero(nonblank[r0:r1].any(axis=0)) if r0 < r1 else np.empty(0, dtype=int)
    if tc == 0:
        c0, c1 = 0, n_cols
    elif not cols.size:
        c0, c1 = 0, 0
    else:
        c0 = int(cols[0]) if tc & 1 else 0
        c1 = int(cols[-1]) + 1 if tc & 2 else n_cols
    if r0 >= r1 or c0 >= c1:
        # Excel does not document an all-blank result; keep untrimmed axis extent and collapse trimmed axes to 1.
        return [[None] * max(1, c1 - c0) for _idx in range(max(1, r1 - r0))]
    return grid[r0:r1, c0:c1].tolist()


def vstack(*arrays: Any) -> list[list[Any]] | float:
    return stack_grids(arrays, axis=0)


def _wrap_vector(vector: Any, wrap_count: Any, pad_with: Any, *, by_cols: bool) -> list[list[Any]] | float | str:
    # ScWrapColsOrRows (interpr1.cxx): reads wrap_count first (only 0 hits Calc's nWrap <= 0 branch because nWrap is SCSIZE;
    # this helper also returns Err:504 for negative counts), then requires a 1-D vector (Err:502 for 2-D).
    err = params_error(wrap_count, pad_with)
    if err is not None:
        return err
    count = whole_number(wrap_count)
    if count < 1:
        return ILLEGAL_PARAMETER_NAN
    grid = shaped_grid(vector)
    if not isinstance(grid, np.ndarray):
        return grid
    if grid.shape[0] > 1 and grid.shape[1] > 1:
        return ILLEGAL_ARGUMENT_NAN
    n_chunks = (grid.size + count - 1) // count
    if count * n_chunks > MAX_GENERATED_CELLS:
        return VALUE_NAN
    pad = pad_value(pad_with)
    items = grid.ravel().tolist()
    chunks = [items[i : i + count] for i in range(0, len(items), count)]
    if chunks and len(chunks[-1]) < count:
        chunks[-1].extend([pad] * (count - len(chunks[-1])))
    if not by_cols:
        return chunks
    return [[chunks[c][r] for c in range(len(chunks))] for r in range(count)]


def wrapcols(vector: Any, wrap_count: Any, pad_with: Any = OMITTED) -> list[list[Any]] | float | str:
    return _wrap_vector(vector, wrap_count, pad_with, by_cols=True)


def wraprows(vector: Any, wrap_count: Any, pad_with: Any = OMITTED) -> list[list[Any]] | float | str:
    return _wrap_vector(vector, wrap_count, pad_with, by_cols=False)


def _parse_serial_str(text: str) -> float | None:
    # value (parse_datetime_serial) and datevalue (parse_date_serial) parse only Calc-style formats,
    # to match Calc; todate and toserial are script conveniences, so they try datetime.fromisoformat
    # first (whose accepted forms depend on the venv's Python version).
    s = text.strip()
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return parse_datetime_serial(s)
    return datetime_to_serial(parsed)


_DATETIME64_BOUNDS: dict[str, tuple[int, int]] = {
    unit: (
        int(np.datetime64("0001-01-01" if unit in ("Y", "M", "W", "D") else "0001-01-01T00:00:00", unit).view("int64")),
        int(np.datetime64("9999-12-31" if unit in ("Y", "M", "W", "D") else "9999-12-31T23:59:59.999999", unit).view("int64")),
    )
    for unit in ("Y", "M", "W", "D", "h", "m", "s", "ms", "us")
}


def _datetime64_in_range(val: np.datetime64) -> bool:
    """Return True when val fits inside datetime.date/datetime without astype([us]) int64 overflow."""
    unit, step = np.datetime_data(val.dtype)
    bounds = _DATETIME64_BOUNDS.get(unit)
    if bounds is None:
        return True
    raw = int(val.view("int64")) * step
    return bounds[0] <= raw <= bounds[1]


# Do not @propagate_errors: plain NaN (error code 0) is a numeric-range blank and returns None; coded errors still propagate.
def todate(serial: Any) -> dt.date | dt.datetime | float | str | None:
    """Convert a Calc serial, date/time string, or date object to ``datetime.date`` or ``datetime.datetime``.

    Whole serials return ``datetime.date`` and fractional serials return ``datetime.datetime``;
    ``None``, plain NaN, ``NaT``, and blank text return ``None`` (coded errors propagate, and
    multi-cell values return ``#VALUE!``). Serials (including parsed strings, which go text ->
    serial -> 15-digit approximation -> date/datetime) snap via Calc's 15-digit approximation
    before splitting (about 9 us resolution for current dates). Strings accept
    ``datetime.fromisoformat`` forms (including ``YYYYMMDD`` on Python 3.11+) and Calc-style
    date, time, or space-separated date+time strings (US ``m/d/Y`` before ``d/m/Y``); numeric
    text that is not an ISO date (e.g. ``"45306"``) and ``"15.01.2024"`` return ``Err:502``.
    Note that ``date`` and ``datetime`` cannot be ordered against each other in Python (e.g.
    ``sorted``/``min``/``max`` on a mixed column raises ``TypeError``).
    """
    serial = cell_value(serial)
    # pd.NaT and np.datetime64("NaT") are date/datetime instances (let toserial turn them into None);
    # the branches below preserve exact microsecond precision (the serial path snaps to about 9 us).
    if isinstance(serial, np.datetime64) and not is_blank_input(serial):
        if not _datetime64_in_range(serial):
            return ILLEGAL_ARGUMENT_NAN
        # Try .item() first so D-unit stays dt.date; ns-unit .item() returns int, hence the [us] fallback.
        item = serial.item()
        if isinstance(item, dt.date):
            return item
        us_val = serial.astype("datetime64[us]").item()
        return us_val if isinstance(us_val, dt.date) else ILLEGAL_ARGUMENT_NAN
    if isinstance(serial, dt.date) and not is_blank_input(serial):
        return serial
    v = toserial(serial)
    if not isinstance(v, float) or not math.isfinite(v):
        return v
    v = approx_value(v)
    whole = math.floor(v)
    d = serial_to_date(whole)
    if d is None:
        return ILLEGAL_ARGUMENT_NAN
    res = dt.datetime(d.year, d.month, d.day) + dt.timedelta(days=v - whole)
    return res.date() if res.time() == dt.time(0) else res


# Do not @propagate_errors: plain NaN (error code 0) is a numeric-range blank and returns None; coded errors still propagate.
def toserial(val: Any) -> float | str | None:
    """Convert a ``datetime.date``, ``datetime.datetime``, number, bool, or date/time string to a Calc day serial.

    ``None``, plain NaN, ``NaT``, and blank text return ``None`` (coded errors propagate, and
    multi-cell values return ``#VALUE!``). Strings accept ``datetime.fromisoformat`` forms
    (including ``YYYYMMDD`` on Python 3.11+) and Calc-style date, time, or space-separated
    date+time strings (US ``m/d/Y`` before ``d/m/Y``); numeric text that is not an ISO date
    (e.g. ``"45306"``), ``"15.01.2024"``, unparseable strings, and infinite/overflowing numbers
    return ``Err:502`` (``ILLEGAL_ARGUMENT_NAN``).
    """
    val = cell_value(val)
    if is_range_blank(val):
        return None
    err = argument_error(val)
    if err is not None:
        return err
    if np.ndim(val) > 0:
        return VALUE_NAN
    if is_blank_input(val):
        return None
    if isinstance(val, np.datetime64):
        if not _datetime64_in_range(val):
            return ILLEGAL_ARGUMENT_NAN
        us_val = val.astype("datetime64[us]").item()
        return datetime_to_serial(us_val) if isinstance(us_val, dt.datetime) else ILLEGAL_ARGUMENT_NAN
    if isinstance(val, dt.datetime):
        return datetime_to_serial(val)
    if isinstance(val, dt.date):
        return date_to_serial(val)
    if isinstance(val, str):
        ser = _parse_serial_str(val)
        return ILLEGAL_ARGUMENT_NAN if ser is None else ser
    # np.timedelta64 subclasses np.signedinteger, so is_number would accept its raw count.
    if isinstance(val, np.timedelta64):
        return ILLEGAL_ARGUMENT_NAN
    if is_number(val) or isinstance(val, (bool, np.bool_, Decimal, Fraction)):
        try:
            v = float(val)
        except (ValueError, OverflowError):
            return ILLEGAL_ARGUMENT_NAN
        return v if math.isfinite(v) else ILLEGAL_ARGUMENT_NAN
    return ILLEGAL_ARGUMENT_NAN
