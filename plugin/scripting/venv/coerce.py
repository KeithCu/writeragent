# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Grid-to-DataFrame coercion for trusted venv analysis helpers.

The single conversion core is :func:`grid_to_dataframe` (also used by
:meth:`plugin.scripting.calc_range.CalcRange.to_pandas`). Header policy is
explicit via ``header_row``; string→number/date guessing is opt-in via
``parse_strings``. Also holds numeric-column selection helpers.
"""

from __future__ import annotations

import math
import re
import sys
import warnings
from dataclasses import dataclass
from typing import Any, cast

from plugin.framework.deal_shim import deal
from plugin.scripting.calc_range import CalcRange, ensure_rectangular_2d
from plugin.scripting.venv.results import HelperError

LO_ERROR_TOKENS = frozenset(
    {
        "#N/A",
        "#DIV/0!",
        "#VALUE!",
        "#REF!",
        "#NAME?",
        "#NUM!",
        "#NULL!",
        "#N/A N/A",
    }
)
# IGNORECASE is required because is_missing_value passes upper-cased text ("ERR:502").
_ERR_NUMBER_RE = re.compile(r"Err:[0-9]{3}", re.IGNORECASE)

# Capture one leading/trailing sign before the currency symbol so negatives like "-1,234.50" and "$-123" parse correctly; two signs mean not a number.
_SIGN = r"([+-])?"
_NUMBER = r"([\d,]+(?:\.\d+)?)"
_CURRENCY_CHARS = r"[$€£¥₹]"
_PERCENT_RE = re.compile(rf"^\s*{_SIGN}\s*{_NUMBER}\s*%\s*$")
_NUMERIC_RE = re.compile(rf"^\s*{_SIGN}\s*{_CURRENCY_CHARS}*\s*{_SIGN}\s*{_NUMBER}\s*$")

# --- Coercion & CoerceResult ---

@dataclass(frozen=True)
class CoerceResult:
    """DataFrame plus structural metadata for analysis helpers."""
    df: Any
    metadata: dict[str, Any]


@deal.post(lambda result: isinstance(result, list) and len(set(result)) == len(result))
def dedupe_column_names(names: list[str]) -> list[str]:
    """Unique labels, one per input, on the default ``CalcRange.to_pandas`` path.

    Suffix counters skip labels already emitted so ``['a', 'a', 'a_1']`` does not duplicate ``a_1`` and trip the deal uniqueness postcondition.
    """
    seen: set[str] = set()
    out: list[str] = []
    for raw in names:
        base = (raw or "column").strip() or "column"
        candidate = base
        suffix = 1
        while candidate in seen:
            candidate = f"{base}_{suffix}"
            suffix += 1
        seen.add(candidate)
        out.append(candidate)
    return out


def is_error_token(text: str) -> bool:
    """True for the text of a Calc error: a ``LO_ERROR_TOKENS`` name or ``Err:<n>``.

    Online sends an error cell of a =PY() range as this text (``lcl_ErrorText``,
    sc/source/core/tool/rangeseq.cxx, Gerrit 21286): seven names, else ``Err:`` and the code.
    """
    token = text.strip()
    return token in LO_ERROR_TOKENS or _ERR_NUMBER_RE.fullmatch(token) is not None


def is_missing_value(value: Any) -> bool:
    """Check if value represents a missing cell, blank string, error token, or NaN/None."""
    if value is None:
        return True
    # Hot path: most cells are ints; exact type() keeps np.int64 and int subclasses on the full path.
    if type(value) in (int, bool):
        return False
    if isinstance(value, str):
        # Lower-case spellings such as "#n/a" count here; is_calc_error and xor need the exact token.
        return value.strip() == "" or is_error_token(value.upper())
    if isinstance(value, float):
        return math.isnan(value)
    np = sys.modules.get("numpy")
    if np is not None:
        if isinstance(value, np.floating) and np.isnan(value):
            return True
        # numpy.datetime64 and timedelta64 NaT are not np.floating, so the NaN
        # check misses them. Test them explicitly with np.isnat.
        if isinstance(value, (np.datetime64, np.timedelta64)) and np.isnat(value):
            return True
    pd = sys.modules.get("pandas")
    if pd is not None and (value is pd.NA or value is pd.NaT):
        return True
    return False


class EmptyCell(float):
    """An empty cell that INDEX or XLOOKUP found: 0 as a number, "" as text, and shown as 0 (ScEmptyCellToken)."""

    __slots__: tuple[str, ...] = ()
    shown: float | str = 0.0


class HiddenEmptyCell(EmptyCell):
    """An empty cell that VLOOKUP, HLOOKUP or LOOKUP found: the same, but the formula's cell looks empty."""

    __slots__: tuple[str, ...] = ()
    shown: float | str = ""


def is_blank_value(value: Any) -> bool:
    """True for None, an empty cell a lookup found, or a stripped empty string. Errors and NaN are not blank."""
    if value is None or isinstance(value, EmptyCell):
        return True
    return isinstance(value, str) and value.strip() == ""


def _signed_magnitude(sign_a: str | None, sign_b: str | None, digits: str) -> float | None:
    """Apply one leading sign. Two signs means the text is not a single number."""
    if sign_a and sign_b:
        return None
    try:
        return float((sign_a or sign_b or "") + digits.replace(",", ""))
    except ValueError:
        return None


def _parse_numeric_string(text: str) -> float | None:
    stripped = text.strip()
    if not stripped:
        return None
    pct = _PERCENT_RE.match(stripped)
    if pct:
        value = _signed_magnitude(pct.group(1), None, pct.group(2))
        return None if value is None else value / 100.0
    num = _NUMERIC_RE.match(stripped)
    if num:
        return _signed_magnitude(num.group(1), num.group(2), num.group(3))
    return None


def header_label(value: Any) -> str:
    """Column-name text for a header cell.

    Calc numeric cells arrive as floats. ``str(2024.0)`` is ``\"2024.0\"``, so
    ``df[\"2024\"]`` and a DSUM field ``\"2024\"`` missed the column. Whole-number
    floats use the integer spelling. Callers must not run ``parse_strings`` on
    headers first: ``\"00123\"`` is a label, not the number 123.
    """
    if value is None:
        return ""
    # bool and int labels are str(value); only a whole-number float needs a different spelling
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _coerce_cell(value: Any, *, parse: bool) -> Any:
    """Normalize blanks and errors. Parse currency/percent/numeric text only when parse is true."""
    if is_missing_value(value):
        return None
    if isinstance(value, str):
        if parse:
            parsed = _parse_numeric_string(value)
            if parsed is not None:
                return parsed
        return value.strip()
    return value


def _normalize_input_grid(data: Any) -> list[list[Any]]:
    if data is None:
        return []
    if isinstance(data, CalcRange):
        return ensure_rectangular_2d(data.values)
    if isinstance(data, dict):
        columns = data.get("columns")
        rows = data.get("rows")
        if isinstance(columns, list) and isinstance(rows, list):
            return [list(columns)] + [list(row) if isinstance(row, (list, tuple)) else [row] for row in rows]
    if isinstance(data, (list, tuple)):
        if not data:
            return []
        first = data[0]
        if isinstance(first, dict):
            keys: list[str] = []
            for row in data:
                if isinstance(row, dict):
                    for key in row:
                        if key not in keys:
                            keys.append(key)
            return [list(keys)] + [[row.get(key) if isinstance(row, dict) else None for key in keys] for row in data]
        return ensure_rectangular_2d(data)
    # 0-D and 1-D/2-D ndarrays expand to grids; higher rank stays a single wrapped cell.
    np = sys.modules.get("numpy")
    if np is not None and isinstance(data, np.ndarray):
        arr = cast("Any", data)
        if arr.ndim == 0:
            return [[arr.item()]]
        if arr.ndim in (1, 2):
            return ensure_rectangular_2d(arr.tolist())
        return [[data]]
    pd = sys.modules.get("pandas")
    if pd is not None and isinstance(data, pd.Series):
        return ensure_rectangular_2d(cast("Any", data).tolist())
    if isinstance(data, (int, float, str, bool)):
        return [[data]]
    raise ValueError(f"Cannot normalize input of type {type(data).__name__} to 2D grid")


_DATE_NAME_TOKENS = frozenset({
    "date",
    "time",
    "timestamp",
    "datetime",
    "day",
    "month",
    "year",
    "created",
    "updated",
    "expires",
    "dob",
    "start",
    "end",
})
_CAMEL_CASE_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def _is_date_like_column_name(name: str) -> bool:
    """True when the column name has a whole temporal token (date, time, ...).

    Splitting camelCase humps and then matching whole tokens accepts
    ``OrderDate`` and ``datetime`` and rejects ``candidate`` and ``runtime``.
    A substring test would accept the last two; a word-boundary regex would
    miss the first two.
    """
    # Regex sub on a symbolic string crashes CrossHair.
    # crosshair: off
    spaced = _CAMEL_CASE_RE.sub(" ", str(name))
    tokens = _TOKEN_RE.findall(spaced.lower())
    return any(tok in _DATE_NAME_TOKENS for tok in tokens)


def date_column(df: Any) -> Any:
    """Find the first column in *df* whose name looks like a date/time token."""
    return next(
        (col for col in df.columns if _is_date_like_column_name(str(col))),
        None,
    )


def flat_label(col: Any) -> str:
    """Flatten a pandas column label. MultiIndex tuples become ``A / x`` with empty levels skipped."""
    if isinstance(col, tuple):
        parts = [str(part).strip() for part in col if part is not None and str(part).strip() != ""]
        return " / ".join(parts) if parts else "value"
    return str(col)


def _coerce_column_types(
    df: Any,
    *,
    parse_strings: bool,
    date_cols: list[str | int] | bool = False,
    date_origin: str = "1899-12-30",
) -> Any:
    """Optional string→numeric/datetime inference and explicit date_cols conversion."""
    if date_cols is True:
        items = None
    elif isinstance(date_cols, (int, str)) and not isinstance(date_cols, bool):
        items = [date_cols]
    elif isinstance(date_cols, (list, tuple, set)):
        items = list(date_cols)
    else:
        items = []
    if not parse_strings and items == []:
        return df
    import numpy as np
    import pandas as pd
    out = df.copy()

    # 1. Explicit date_cols handling (by column position so duplicate labels work)
    target_date_cols: set[int] = set()
    if items is None:
        for idx, col in enumerate(out.columns):
            if _is_date_like_column_name(str(col)):
                target_date_cols.add(idx)
    else:
        col_str_map: dict[str, list[int]] = {}
        for idx, c in enumerate(out.columns):
            col_str_map.setdefault(str(c), []).append(idx)
        for item in items:
            if isinstance(item, int) and 0 <= item < len(out.columns):
                target_date_cols.add(item)
            elif item in out.columns:
                target_date_cols.update(idx for idx, c in enumerate(out.columns) if c == item)
            else:
                target_date_cols.update(col_str_map.get(str(item), []))

    for idx in sorted(target_date_cols):
        series = out.iloc[:, idx]
        # Every date column, numeric dtypes included (nullable Float64 too),
        # goes through parse_date_column, which reads Calc serials and bare
        # years; pd.to_datetime alone would read a serial as nanoseconds
        # since 1970.
        out.isetitem(idx, parse_date_column(series, date_origin=date_origin))

    # 2. General string inference if requested
    if parse_strings:
        for idx in range(len(out.columns)):
            if idx in target_date_cols:
                continue
            series = out.iloc[:, idx]
            # Text columns are object dtype on pandas 2 but the "str" StringDtype
            # on pandas 3 ("string" when requested explicitly). Testing the dtype
            # class covers all three; a dtype-name test misses "str", so date and
            # number text would stay unparsed.
            if series.dtype == object or isinstance(series.dtype, pd.StringDtype):
                coerced = series.map(lambda value: _coerce_cell(value, parse=True))
                non_null = 0
                all_numeric = True
                for v in coerced:
                    if v is not None and not (isinstance(v, float) and math.isnan(v)):
                        non_null += 1
                        # bool is an int subclass; True/False/None would become 1.0/0.0/NaN.
                        if isinstance(v, (bool, np.bool_)) or not isinstance(
                            v, (int, float, np.integer, np.floating)
                        ):
                            all_numeric = False
                if non_null > 0 and all_numeric:
                    out.isetitem(idx, pd.to_numeric(coerced, errors="coerce"))
                elif non_null > 0:
                    try:
                        dt: Any = pd.to_datetime(coerced, errors="coerce", utc=False, format="mixed")
                    except ValueError:
                        # pandas 3 raises ValueError("Mixed timezones detected") when a column
                        # mixes UTC offsets; keep the text instead of shifting times to UTC.
                        dt = None
                    if dt is not None and dt.notna().sum() == non_null:
                        out.isetitem(idx, dt)
                    else:
                        out.isetitem(idx, coerced)
                else:
                    out.isetitem(idx, coerced)
    return out


def _column_labels(df: Any) -> list[str]:
    """Return DataFrame columns as a list of string labels."""
    return [flat_label(c) for c in df.columns]


def _build_metadata(df: Any, *, sheet_hint: str | None, dropped_rows: int) -> dict[str, Any]:
    # Classify columns with df.dtypes by position so duplicate header labels do not make df[col] a sub-frame without .dtype.
    import pandas as pd

    numeric_cols: list[str] = []
    categorical_cols: list[str] = []
    datetime_cols: list[str] = []
    for label, dtype in zip(_column_labels(df), df.dtypes):
        if bool(pd.api.types.is_datetime64_any_dtype(dtype)):
            datetime_cols.append(label)
        elif bool(pd.api.types.is_numeric_dtype(dtype) and not pd.api.types.is_bool_dtype(dtype)):
            numeric_cols.append(label)
        else:
            categorical_cols.append(label)

    meta: dict[str, Any] = {
        "n_rows": int(len(df)),
        "n_cols": int(len(df.columns)),
        "numeric_cols": numeric_cols,
        "categorical_cols": categorical_cols,
        "datetime_cols": datetime_cols,
        "dropped_rows": dropped_rows,
    }
    if sheet_hint:
        meta["sheet_hint"] = sheet_hint
    return meta


def resolve_df(
    data: Any,
    *,
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> CoerceResult:
    """Coerce *data* to a DataFrame without treating an existing frame's columns as a header row."""
    if isinstance(data, CoerceResult):
        return data
    # DataFrame duck-type. Do not send it through grid_to_dataframe: that would
    # treat column names as a header row. CalcRange is unwrapped by
    # _normalize_input_grid inside grid_to_dataframe.
    if hasattr(data, "columns") and hasattr(data, "index"):
        df = data.copy()
        return CoerceResult(df=df, metadata=_build_metadata(df, sheet_hint=sheet_hint, dropped_rows=0))
    hint = (sheet_hint or data.address) if isinstance(data, CalcRange) else sheet_hint
    resolved_header: int | None = header_row if headers else None
    return grid_to_dataframe(
        data,
        header_row=resolved_header,
        parse_strings=True,
        sheet_hint=hint,
    )


def _as_datetime64_ns(series: Any) -> Any:
    import pandas as pd

    try:
        return series.astype("datetime64[ns]")
    except pd.errors.OutOfBoundsDatetime:
        # pandas 3 parses dates past 2262 at s/us resolution and raises
        # OutOfBoundsDatetime on .astype("datetime64[ns]"); coerce out-of-range
        # values to NaT like pandas 2 did.
        bounded = series.where(
            series.isna() | ((series >= pd.Timestamp.min) & (series <= pd.Timestamp.max)),
            pd.NaT,
        )
        return bounded.astype("datetime64[ns]")


def parse_date_column(series: Any, *, date_origin: str = "1899-12-30") -> Any:
    """Parse date series supporting datetime64, years, serials, strings, and mixed.

    pd.to_datetime on a Calc serial is nanoseconds since 1970 (45292.0 ->
    1970-01-01 00:00:00.000045292). read_range without format info leaves serial
    floats on purpose. The year window is separate because 1900-2200 would
    otherwise become 1905.
    """
    # CrossHair cannot deep-copy pandas Series internals.
    # crosshair: off
    import numpy as np
    import pandas as pd

    if not isinstance(series, pd.Series):
        series = pd.Series(series)

    if pd.api.types.is_datetime64_any_dtype(series):
        if series.dt.tz is not None:
            series = series.dt.tz_localize(None)
        return _as_datetime64_ns(series)

    if pd.api.types.is_bool_dtype(series):
        return pd.Series(pd.NaT, index=series.index, name=series.name, dtype="datetime64[ns]")

    if pd.api.types.is_numeric_dtype(series):
        return _parse_numeric_date_series(series, date_origin=date_origin)

    # Object or string dtype
    is_num_cell: Any = series.map(
        lambda x: isinstance(x, (int, float, np.integer, np.floating))
        and not isinstance(x, bool)
        and not bool(pd.isna(x))
    )

    result = pd.Series(pd.NaT, index=series.index, name=series.name, dtype="datetime64[ns]")

    if is_num_cell.any():
        num_slice = series[is_num_cell]
        parsed_num = _parse_numeric_date_series(num_slice, date_origin=date_origin)
        result.loc[is_num_cell] = parsed_num

    not_num = ~is_num_cell
    if not_num.any():
        str_slice = series[not_num]
        # format="mixed" parses heterogeneous date strings per cell; fallback handles mixed time zones without dropping rows in tearsheet paths.
        # Mixed offsets make pandas 2 emit a FutureWarning; the fallback result is intended
        # (one offset, NaT for the rest), so silence just that warning. pandas 3 raises
        # ValueError ("Mixed timezones detected") instead; take the same fallback.
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*mixed time zones.*", category=FutureWarning)
            try:
                parsed_str: Any = pd.to_datetime(str_slice, errors="coerce", format="mixed")
            except ValueError:
                parsed_str = None
            if parsed_str is None or not pd.api.types.is_datetime64_any_dtype(parsed_str):
                try:
                    parsed_str = pd.to_datetime(str_slice, errors="coerce")
                except ValueError:
                    parsed_str = None
            # Only offset-aware strings with different offsets ("+01:00" and "+05:00"):
            # the plain fallback returns object on pandas 2 (.dt raised AttributeError)
            # and raises ValueError on pandas 3. Convert every cell to UTC instead.
            if parsed_str is None or not pd.api.types.is_datetime64_any_dtype(parsed_str):
                parsed_str = pd.to_datetime(str_slice, errors="coerce", format="mixed", utc=True)
        if parsed_str.dt.tz is not None:
            parsed_str = parsed_str.dt.tz_localize(None)
        result.loc[not_num] = _as_datetime64_ns(parsed_str)

    return result


def _parse_numeric_date_series(series: Any, *, date_origin: str = "1899-12-30") -> Any:
    import numpy as np
    import pandas as pd

    non_null = series.dropna()
    is_year = False
    if len(non_null) > 0:
        try:
            arr = non_null.to_numpy(dtype=float)
            if np.isfinite(arr).all():
                is_int = (arr % 1 == 0)
                in_range = (arr >= 1900) & (arr <= 2200)
                if is_int.all() and in_range.all():
                    is_year = True
        except (TypeError, ValueError):
            pass

    if is_year:
        year_strs = series.map(
            lambda v: f"{int(v):04d}-01-01"
            if pd.notna(v) and np.isfinite(float(v))
            else pd.NaT
        )
        return _as_datetime64_ns(pd.to_datetime(year_strs, errors="coerce"))

    def to_serial(v: Any) -> float:
        if pd.isna(v):
            return float("nan")
        try:
            fv = float(v)
            if np.isfinite(fv) and 0 < fv <= 2958465:
                return fv
        except (TypeError, ValueError):
            pass
        return float("nan")

    serials = series.map(to_serial)
    return _as_datetime64_ns(pd.to_datetime(serials, unit="D", origin=date_origin, errors="coerce"))


def _num_types() -> tuple[tuple[type, ...], tuple[type, ...]]:
    np = sys.modules.get("numpy")
    if np is not None:
        return (int, np.integer), (float, np.floating)
    return (int,), (float,)


def _whole_number(value: Any) -> int | None:
    if math.isfinite(value) and float(value).is_integer():
        return int(value)
    return None


def coerce_int(value: Any, name: str = "value") -> int:
    """Coerce *value* to int or raise HelperError (INVALID_PARAM)."""
    if isinstance(value, bool):
        raise HelperError("INVALID_PARAM", f"{name} must be an integer, got {value!r}")
    int_types, float_types = _num_types()

    if isinstance(value, int_types):
        return int(cast("Any", value))
    if isinstance(value, float_types):
        whole = _whole_number(value)
        if whole is not None:
            return whole
    elif isinstance(value, str):
        try:
            whole = _whole_number(float(value.strip()))
            if whole is not None:
                return whole
        except ValueError:
            pass
    raise HelperError("INVALID_PARAM", f"{name} must be an integer, got {value!r}")


def coerce_optional_int(value: Any, name: str = "value") -> int | None:
    if value is None:
        return None
    return coerce_int(value, name=name)


def _coerce_number(value: Any) -> float | None:
    """Coerce value to a finite float or return None (overflow, inf and NaN included)."""
    if isinstance(value, bool):
        return None
    int_types, float_types = _num_types()
    try:
        if isinstance(value, int_types + float_types):
            f = float(cast("Any", value))
        elif isinstance(value, str):
            parsed = _parse_numeric_string(value)
            f = parsed if parsed is not None else float(value.strip())
        else:
            return None
    except (OverflowError, ValueError):
        return None
    return f if math.isfinite(f) else None


def coerce_float(value: Any, name: str = "value") -> float:
    """Coerce *value* to float or raise HelperError (INVALID_PARAM)."""
    f = _coerce_number(value)
    if f is not None:
        return f
    raise HelperError("INVALID_PARAM", f"{name} must be a float, got {value!r}")


def coerce_optional_float(value: Any, name: str = "value") -> float | None:
    if value is None:
        return None
    return coerce_float(value, name=name)


def coerce_bool(value: Any, *, name: str = "value", default: bool = False) -> bool:
    """Coerce *value* to bool or raise HelperError (INVALID_PARAM)."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    np = sys.modules.get("numpy")
    # np.bool_ is converted with bool() before integer 0/1 checks because it is not a Python bool subclass.
    if np is not None and isinstance(value, np.bool_):
        return bool(value)

    int_types, float_types = _num_types()
    if isinstance(value, int_types + float_types):
        whole = _whole_number(value)
        if whole == 1:
            return True
        if whole == 0:
            return False
    elif isinstance(value, str):
        stripped = value.strip().lower()
        if stripped in ("1", "true", "yes", "y"):
            return True
        if stripped in ("0", "false", "no", "n"):
            return False

    raise HelperError("INVALID_PARAM", f"{name} must be a boolean, got {value!r}")


def coerce_str_list(value: Any, name: str = "value") -> list[str] | None:
    """Coerce *value* to a list of column names or raise HelperError (INVALID_PARAM).

    Callers pass column-list parameters through this so a bare string such as
    ``"Sales"`` becomes ``["Sales"]`` instead of being iterated
    character-by-character (``S,a,l,e,s``) by pandas indexing or ``groupby``.
    """
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise HelperError("INVALID_PARAM", f"{name} must be a column list, got {value!r}")
        if "," in value:
            parts = [p.strip() for p in value.split(",") if p.strip()]
            if not parts:
                raise HelperError("INVALID_PARAM", f"{name} must be a column list, got {value!r}")
            return parts
        return [stripped]
    if isinstance(value, (list, tuple)):
        result: list[str] = []
        for item in value:
            # str(None) is the column name "None", which then raised UNKNOWN_COLUMN.
            if item is None:
                continue
            s = str(item).strip()
            if s:
                result.append(s)
        return result
    raise HelperError("INVALID_PARAM", f"{name} must be a column list, got {value!r}")


def _id_like(series: Any) -> bool:
    import numpy as np
    import pandas as pd

    if len(series) < 2:
        return False
    if pd.api.types.is_bool_dtype(series) or not pd.api.types.is_numeric_dtype(series):
        return False
    try:
        arr = series.to_numpy(dtype=float)
        if not np.isfinite(arr).all():
            return False
        if not (arr % 1 == 0).all():
            return False
        if len(np.unique(arr)) != len(arr):
            return False
        diffs = np.diff(arr)
        if (diffs > 0).all() or (diffs < 0).all():
            return True
    except (TypeError, ValueError):
        pass
    return False


def auto_numeric(
    df: Any,
    requested: list[str] | None,
    flags: list[str] | None = None,
) -> list[Any]:
    if requested is not None:
        return resolve_columns(df, requested, numeric=False)
    # Labels are returned as-is (int column 0 stays int) because df[str(0)] raises KeyError.
    # Date/id-like columns are skipped unless the caller passes an explicit column list.
    num_df = df.select_dtypes(include="number")
    kept: list[Any] = []
    for idx, col in enumerate(num_df.columns):
        name = str(col)
        reason: str | None = None
        if _is_date_like_column_name(name):
            reason = f"Skipped column {name} (looks like a date); pass the column list explicitly to include it."
        elif _id_like(num_df.iloc[:, idx]):
            reason = f"Skipped column {name} (looks like an id); pass the column list explicitly to include it."
        else:
            kept.append(col)
        if reason is not None and flags is not None:
            flags.append(reason)
    return kept


def column_by_label(df: Any, name: Any) -> Any:
    """Resolve a column label in *df*, matching exact label first, then str(col) == str(name)."""
    if name is None:
        return None
    try:
        if name in df.columns:
            return name
    except TypeError:
        pass
    name_str = str(name)
    for col in df.columns:
        if str(col) == name_str:
            return col
    return None


def resolve_columns(
    df: Any,
    requested: Any = None,
    *,
    numeric: bool = False,
) -> list[Any]:
    """Resolve requested column names against *df*.

    Matches by exact label first, then by str(col) == str(name).
    When numeric=True, rejects non-numeric columns.
    Returns matching labels; raises HelperError (UNKNOWN_COLUMN / NON_NUMERIC_COLUMN).
    """
    if requested is None:
        if numeric:
            return list(df.select_dtypes(include="number").columns)
        return list(df.columns)

    if isinstance(requested, (str, int, float)):
        req_list = [requested]
    else:
        req_list = list(requested)

    if not req_list:
        return []

    matched: list[Any] = []
    missing: list[str] = []
    for req in req_list:
        col = column_by_label(df, req)
        if col is None:
            missing.append(str(req))
        else:
            matched.append(col)

    if missing:
        raise HelperError("UNKNOWN_COLUMN", f"Unknown columns: {', '.join(missing)}")

    if numeric:
        num_set = set(df.select_dtypes(include="number").columns)
        bad = [str(c) for c in matched if c not in num_set]
        if bad:
            raise HelperError("NON_NUMERIC_COLUMN", f"Non-numeric columns: {', '.join(bad)}")

    return matched


def _apply_index_col(df: Any, index_col: int | None) -> Any:
    # A negative index would select the last column. Reject it.
    if index_col is None:
        return df
    idx = int(index_col)
    n_cols = len(df.columns)
    if n_cols == 0:
        raise ValueError(f"index_col {idx} is outside the columns (no columns)")
    if idx < 0 or idx >= n_cols:
        raise ValueError(f"index_col {idx} is outside the columns (0..{n_cols - 1})")
    return df.set_index(df.columns[idx])


def grid_to_dataframe(
    data: Any,
    *,
    header_row: int | None = 0,
    index_col: int | None = None,
    parse_strings: bool = False,
    date_cols: list[str | int] | bool = False,
    date_origin: str = "1899-12-30",
    sheet_hint: str | None = None,
) -> CoerceResult:
    """Convert a rectangular grid / CalcRange into a typed DataFrame.

    A DataFrame input is copied, keeps its columns, and ignores header_row.
    Out-of-range header_row and index_col raise ValueError. date_cols converts
    numeric serials/date strings or 1900..2200 integer years to datetime64.
    date_origin applies only to numeric serials (not to integer years).

    Args:
        header_row: Row used as column names, or ``None`` for ``col_0..``.
            Raises ValueError if outside the grid. Ignored for DataFrame input.
        index_col: Optional body column to become the index. Raises ValueError
            if outside the columns.
        parse_strings: Opt-in currency/percent/numeric/datetime string parsing.
        date_cols: Specific column names/indices or True to coerce numeric
            serials/date strings or 1900..2200 integer years to datetime64.
        date_origin: Base epoch for serial numbers (default '1899-12-30').
            Applies only to serials, not integer years.
        sheet_hint: Optional metadata tag.
    """
    import pandas as pd

    if isinstance(data, pd.DataFrame):
        df = data.copy()
        dropped_rows = 0
    else:
        grid = _normalize_input_grid(data)
        if not grid:
            empty = pd.DataFrame()
            return CoerceResult(df=empty, metadata=_build_metadata(empty, sheet_hint=sheet_hint, dropped_rows=0))

        if header_row is not None:
            header_idx = int(header_row)
            if header_idx < 0 or header_idx >= len(grid):
                raise ValueError(f"header_row {header_idx} is outside the grid (0..{len(grid) - 1})")
            # Labels, not values. parse_strings on this row turned "00123" into the
            # column name "123.0" and str(2024.0) into "2024.0".
            raw_headers = [_coerce_cell(cell, parse=False) for cell in grid[header_idx]]
            col_names = dedupe_column_names([header_label(h) for h in raw_headers])
            body = grid[header_idx + 1 :]
        else:
            width = max((len(row) for row in grid), default=0)
            col_names = [f"col_{i}" for i in range(width)]
            body = grid

        dropped_rows = 0
        rows: list[list[Any]] = []
        for row in body:
            padded = list(row) + [None] * (len(col_names) - len(row))
            coerced_row = [_coerce_cell(cell, parse=parse_strings) for cell in padded[: len(col_names)]]
            if all(cell is None for cell in coerced_row):
                dropped_rows += 1
                continue
            rows.append(coerced_row)

        df = pd.DataFrame(rows, columns=cast("Any", col_names))

    df = _coerce_column_types(df, parse_strings=parse_strings, date_cols=date_cols, date_origin=date_origin)
    df = _apply_index_col(df, index_col)
    return CoerceResult(df=df, metadata=_build_metadata(df, sheet_hint=sheet_hint, dropped_rows=dropped_rows))


def df_rows(df: Any) -> list[list[Any]]:
    """Return DataFrame rows as Python lists with NaN/NaT converted to None."""
    # Cast to object first: where(..., None) on a float column stores NaN
    # again, and NaN reaches JSON as the token NaN and Calc as error cells.
    obj_df = df.astype(object).where(df.notna(), None)
    return obj_df.values.tolist()


def table_from_df(df: Any, *, name: str, max_rows: int = 50) -> dict[str, Any]:
    limited = df.head(max_rows)
    return {
        "name": name,
        "columns": [str(c) for c in limited.columns],
        "rows": df_rows(limited),
        "truncated": len(df) > max_rows,
        "total_rows": int(len(df)),
    }
