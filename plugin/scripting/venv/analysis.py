# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Trusted venv analysis compute — runs in user venv worker."""

from __future__ import annotations

from collections.abc import Iterable
import json
import logging
import os
from typing import Any, cast

from plugin.scripting.venv.coerce import (
    coerce_bool,
    coerce_float,
    coerce_int,
    coerce_str_list,
    flat_label,
    parse_date_column,
    resolve_columns,
    resolve_df,
    table_from_df,
    dedupe_column_names,
)
from plugin.scripting.helper_registry import helper
from plugin.scripting.venv.results import HelperError, catch_helper_error, error_result, ok_result
from plugin.scripting.venv.trusted_dispatch import (
    duplicate_column_labels,
    finite_float,
    missing_package_error,
    run_domain,
)
from plugin.scripting.venv.map_range import map_over_range

from plugin.scripting.calc_functions_common import (
    ANALYSIS_MAX_TABLE_ROWS as MAX_TABLE_ROWS,
    ANALYSIS_DATA_TABLE_ROWS as DATA_TABLE_ROWS,
    ANALYSIS_MAX_COLS as MAX_COLS,
)

log = logging.getLogger(__name__)

_AGG_FUNCS = frozenset(
    (
        "count",
        "first",
        "last",
        "max",
        "mean",
        "median",
        "min",
        "nunique",
        "prod",
        "quantile",
        "sem",
        "skew",
        "std",
        "sum",
        "var",
    )
)
_ZERO_FILL_AGGS = frozenset({"sum", "count", "prod", "nunique"})

# --- Core Helper Implementations (Venv Execution Path) ---

def _markdown_table(columns: list[str], rows: list[list[Any]]) -> str:
    header = "| " + " | ".join(str(c) for c in columns) + " |"
    sep = "| " + " | ".join("---" for _unused in columns) + " |"
    body = ["| " + " | ".join("" if v is None else str(v) for v in row) + " |" for row in rows]
    return "\n".join([header, sep, *body])


def _table(name: str, columns: list[Any], rows: list[list[Any]]) -> dict[str, Any]:
    # Plain rows only. truncated is always false. The empty outlier table
    # must keep columns=[], which table_from_df would not do.
    return {
        "name": name,
        "columns": columns,
        "rows": rows,
        "truncated": False,
        "total_rows": len(rows),
    }


def _reject_duplicate_columns(df: Any) -> None:
    dupes = duplicate_column_labels(df)
    if dupes:
        raise HelperError("INVALID_PARAM", f"Duplicate column names: {', '.join(dupes)}")


def _format_single_currency(value: Any, symbol: str = "$", decimals: int = 2) -> str:
    # handle_blanks already returned "" for None, "", NaN, and error tokens.
    # A raise here becomes "#VALUE!" for this cell; non-numeric text stays text.
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{symbol}{num:,.{decimals}f}"


@helper("analysis")
def format_currency(values: Any, *, symbol: str = "$", decimals: int = 2) -> Any:
    """Format numeric values as currency strings (Excel init-script helper)."""
    return map_over_range(
        _format_single_currency,
        values,
        symbol=symbol,
        decimals=decimals,
        handle_blanks=True,
    )


def _format_single_percent(value: Any, decimals: int = 1) -> str:
    # Same blank and per-cell rule as _format_single_currency.
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{num * 100:.{decimals}f}%"


@helper("analysis")
def format_percent(values: Any, *, decimals: int = 1) -> Any:
    """Format numeric values as percentage strings."""
    return map_over_range(
        _format_single_percent,
        values,
        decimals=decimals,
        handle_blanks=True,
    )


def _formatted_cells(formatted: Any) -> list[str]:
    # Flatten nested grid rows into one string list. A scalar string must not be
    # iterated by character, or egress would store one tuple per letter.
    if isinstance(formatted, (list, tuple)):
        cells: list[str] = []
        for item in formatted:
            if isinstance(item, (list, tuple)):
                cells.extend(str(cell) for cell in item)
            else:
                cells.append(str(item))
        return cells
    return [str(formatted)]


def format_cells_result(name: str, formatted: Any) -> dict[str, Any]:
    """Wrap `format_currency` / `format_percent` output as a one-column `formatted` table result.

    `trusted_dispatch.run_domain`'s format arm calls it.
    """
    cells = _formatted_cells(formatted)
    return ok_result(
        name,
        metrics={"count": len(cells)},
        tables=[_table("formatted", ["value"], [[c] for c in cells])],
    )


def _describe_columns_from_profile(
    limited: Any,
    variables: dict[str, Any],
    *,
    include_outliers: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Map YData Profiling variables JSON into our column summary contract."""
    column_summaries: list[dict[str, Any]] = []
    flags: list[str] = []
    # One IQR pass. A per-column detect_outliers call copied the frame for every
    # numeric column (1.84s vs 0.35s for 10 x 2000).
    outlier_counts: dict[str, int] = {}
    if include_outliers:
        outlier_result = detect_outliers(limited, method="iqr")
        outlier_counts = {
            str(name): int(count)
            for name, count in (outlier_result.get("metrics") or {}).get("per_column", {}).items()
        }
    for col in limited.columns:
        col_name = str(col)
        var_info = variables.get(col_name, {})
        summary: dict[str, Any] = {
            "name": col_name,
            "dtype": str(limited[col].dtype),
            "missing_pct": round(float(var_info.get("p_missing", 0.0)), 4),
            "unique_count": var_info.get("n_unique", 0),
        }
        if var_info.get("type") == "Numeric":
            for key in ("mean", "std", "min", "max"):
                summary[key] = finite_float(var_info.get(key))
            summary["median"] = finite_float(var_info.get("50%"))
            if include_outliers:
                outlier_count = outlier_counts.get(col_name, 0)
                if outlier_count:
                    flags.append(f"{outlier_count} outliers in {col_name} (IQR)")
                    summary["outlier_count"] = outlier_count
        column_summaries.append(summary)
    return column_summaries, flags


@helper("analysis")
@catch_helper_error
def describe_data(
    data: Any,
    *,
    include_outliers: bool = True,
    max_cols: int = MAX_COLS,
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """Extended EDA summary — Excel Data Analysis / describe() plus column quality."""
    max_cols_val = coerce_int(max_cols, name="max_cols")
    include_outliers_val = coerce_bool(include_outliers, name="include_outliers", default=True)
    if max_cols_val < 1:
        return error_result("INVALID_PARAM", f"max_cols must be an integer >= 1, got {max_cols_val!r}", helper="describe_data")

    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    df = coerced.df
    if df.empty:
        return ok_result(
            "describe_data",
            metrics={"row_count": 0, "col_count": 0, "cols_analyzed": 0},
            columns=[],
            tables=[],
            flags=["Empty dataset"],
            metadata=coerced.metadata,
        )

    _reject_duplicate_columns(df)

    cols = list(df.columns)[:max_cols_val]
    limited = df[cols].copy()

    # ProfileReport() phones home (requests.get to packages.ydata.ai, no
    # timeout) unless this is set. A stalled connection blocked the call
    # until pytest-timeout killed the xdist worker (GHA 41390860441).
    os.environ["YDATA_PROFILING_NO_ANALYTICS"] = "1"
    try:
        from data_profiling import ProfileReport  # type: ignore[import-not-found, ty:unresolved-import]  # pyright: ignore[reportMissingImports]
    except ImportError:
        return missing_package_error("describe_data", "fg-data-profiling")

    # pool_size=1 avoids OpenBLAS deadlocks from multi-threaded NumPy calls in minimal profiling.
    profile = ProfileReport(limited, minimal=True, progress_bar=False, pool_size=1)
    report_json = json.loads(profile.to_json())
    variables = report_json.get("variables", {})
    profile_messages = report_json.get("messages", [])
    column_summaries, flags = _describe_columns_from_profile(
        limited,
        variables,
        include_outliers=include_outliers_val,
    )

    for alert in profile_messages:
        if isinstance(alert, str):
            flags.append(alert)

    if len(df.columns) > len(cols):
        flags.append(f"Analyzed the first {len(cols)} of {len(df.columns)} columns")

    stats_table = table_from_df(limited.describe(include="all").transpose().reset_index().rename(columns={"index": "column"}), name="describe")

    return ok_result(
        "describe_data",
        metrics={"row_count": int(len(df)), "col_count": int(len(df.columns)), "cols_analyzed": int(len(cols))},
        columns=column_summaries,
        tables=[stats_table],
        flags=flags,
        metadata=coerced.metadata,
        writer_cleanup_hints={
            "bullets": [
                f"{coerced.metadata.get('n_rows', len(df))} rows × {len(cols)} columns analyzed",
                *(flags[:5]),
            ],
        },
    )


@helper("analysis")
@catch_helper_error
def kpi_summary(
    data: Any,
    metrics: Any,
    *,
    agg: Any = ("mean", "min", "max", "sum"),
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """Aggregate KPI table for selected numeric columns (Python-in-Excel init helper)."""
    coerced_metrics = coerce_str_list(metrics, name="metrics")
    if not coerced_metrics:
        return error_result("MISSING_PARAM", "kpi_summary requires metrics", helper="kpi_summary")

    # agg=None is empty; the check below returns the same INVALID_PARAM
    coerced_agg = coerce_str_list(agg, name="agg")
    if not coerced_agg:
        return error_result("INVALID_PARAM", "agg must list at least one aggregation", helper="kpi_summary")

    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    df = coerced.df
    resolved_metrics = resolve_columns(df, coerced_metrics, numeric=True)

    aggs = [str(a).strip().lower() for a in coerced_agg]
    unknown_aggs = [a for a in aggs if a not in _AGG_FUNCS]
    if unknown_aggs:
        return error_result("INVALID_PARAM", f"Unknown aggregation(s): {', '.join(unknown_aggs)}", helper="kpi_summary")

    summary = df[resolved_metrics].agg(aggs).round(6)
    table = table_from_df(summary.reset_index().rename(columns={"index": "metric"}), name="kpi_summary")
    return ok_result(
        "kpi_summary",
        metrics={"metrics": coerced_metrics, "aggregations": list(coerced_agg)},
        tables=[table],
        metadata=coerced.metadata,
        writer_cleanup_hints={"markdown_table": _markdown_table(cast("list[str]", table["columns"]), cast("list[list[Any]]", table["rows"]))},
    )


def _choice(value: Any, allowed: tuple[str, ...], msg: str) -> str:
    # msg is the full INVALID_PARAM sentence and already quotes the original value.
    # The returned token is the allowed spelling: "IQR" -> "iqr", "m" -> "M".
    if isinstance(value, str):
        folded = value.strip().lower()
        for token in allowed:
            if token.lower() == folded:
                return token
    raise HelperError("INVALID_PARAM", msg)


@helper("analysis")
@catch_helper_error
def detect_outliers(
    data: Any,
    *,
    columns: list[str] | None = None,
    method: str = "iqr",
    threshold: float = 1.5,
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """Flag outliers using IQR, z-score, or sklearn IsolationForest."""
    method_name = _choice(
        method,
        ("iqr", "zscore", "isolation_forest"),
        f"method must be iqr, zscore, or isolation_forest, got {method!r}",
    )

    threshold_val = coerce_float(threshold, name="threshold")
    if threshold_val <= 0:
        return error_result("INVALID_PARAM", "threshold must be a number greater than 0", helper="detect_outliers")
    coerced_cols = coerce_str_list(columns, name="columns")

    import numpy as np
    import pandas as pd

    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    df = coerced.df
    if df.empty:
        return ok_result("detect_outliers", metrics={"outlier_count": 0}, tables=[], flags=[], metadata=coerced.metadata)

    numeric_cols = resolve_columns(df, coerced_cols, numeric=True)

    if not numeric_cols:
        return error_result("NO_NUMERIC_COLUMNS", "No numeric columns to analyze.", helper="detect_outliers")

    sample = df[numeric_cols].astype(float)
    mask = pd.Series(False, index=df.index)
    per_column: dict[str, int] = {col: 0 for col in numeric_cols}

    if method_name == "zscore":
        try:
            from scipy import stats as scipy_stats
        except ImportError:
            # The import sat above every method, so IQR required scipy even though
            # only zscore calls scipy.stats.zscore.
            return missing_package_error("detect_outliers", "scipy")
        z = np.abs(cast("Any", scipy_stats.zscore(sample.values, axis=0, nan_policy="omit")))
        col_mask = pd.DataFrame(z > threshold_val, index=sample.index, columns=sample.columns).fillna(False)
        mask = col_mask.any(axis=1)
        per_column = {str(col): int(cast("Any", col_mask[col].sum())) for col in numeric_cols}
    elif method_name == "isolation_forest":
        # Without this guard a missing scikit-learn install raises ImportError and
        # breaks the run_analysis helper contract; return MISSING_PACKAGE instead.
        try:
            from sklearn.ensemble import IsolationForest
        except ImportError:
            return missing_package_error("detect_outliers", "scikit-learn")

        # per_column counted non-null cells after fillna(median), so every column
        # got the row count and the flags blamed each column; IsolationForest
        # scores rows; empty per_column plus one row flag says that.
        per_column = {}
        # df.empty already returned; sample has those same rows
        filled = sample.fillna(sample.median())
        model = IsolationForest(random_state=42, contamination="auto")
        preds = model.fit_predict(filled)
        mask = pd.Series(preds == -1, index=df.index)
    else:
        q1 = sample.quantile(0.25)
        q3 = sample.quantile(0.75)
        iqr = q3 - q1
        zero_iqr = iqr == 0
        lower = q1 - threshold_val * iqr
        upper = q3 + threshold_val * iqr
        col_mask = sample.lt(lower) | sample.gt(upper)
        col_mask = col_mask.mul(~zero_iqr, axis=1)
        mask = col_mask.any(axis=1)
        per_column = {str(col): int(col_mask[col].sum()) for col in numeric_cols}

    outlier_rows = df.loc[mask].copy()
    outlier_rows["_outlier"] = True
    table = table_from_df(outlier_rows, name="outliers") if not outlier_rows.empty else _table("outliers", [], [])
    outlier_count = int(np.asarray(mask, dtype=bool).sum())
    if method_name == "isolation_forest":
        flags = [f"{outlier_count} outlier rows (isolation_forest)"] if outlier_count > 0 else []
    else:
        flags = [f"{count} outliers in {col} ({method_name})" for col, count in per_column.items() if count]
    return ok_result(
        "detect_outliers",
        metrics={"outlier_count": outlier_count, "method": method_name, "per_column": per_column},
        tables=[table],
        flags=flags,
        metadata=coerced.metadata,
    )


class QuickStats:
    """Compact numeric summary card (adapted from Python-in-Excel community patterns)."""

    df: Any
    metadata: dict[str, Any]
    _requested_columns: Any

    def __init__(
        self,
        data: Any,
        *,
        numeric_columns: Any = None,
        headers: bool = True,
        header_row: int = 0,
        sheet_hint: str | None = None,
    ) -> None:
        coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
        self.df = coerced.df
        self.metadata = coerced.metadata
        self._requested_columns = numeric_columns

    def tooltip(self) -> dict[str, Any]:
        # Public method whose errors carry the quick_stats helper name, so it
        # catches HelperError here instead of using the function wrapper.
        try:
            _reject_duplicate_columns(self.df)
            if self._requested_columns is not None:
                cols_list = coerce_str_list(self._requested_columns, name="numeric_columns") or []
                numeric_columns = list(resolve_columns(self.df, cols_list, numeric=True))
            else:
                cols = self.metadata.get("numeric_cols") or resolve_columns(self.df, numeric=True)
                numeric_columns = [c for c in cols if c in self.df.columns]
        except HelperError as exc:
            return error_result(exc.code, str(exc), helper="quick_stats")
        record_count = int(len(self.df))

        columns: list[str] = ["Metric", "Value"]
        rows: list[list[Any]] = [["Records", record_count]]
        for col in numeric_columns[:8]:
            # ±inf counts as missing, so the card reports the finite values.
            series = self.df[col].replace([float("inf"), float("-inf")], float("nan")).dropna()
            if series.empty:
                continue
            rows.append([f"Avg {col}", round(float(series.mean()), 4)])
            rows.append([f"Min {col}", round(float(series.min()), 4)])
            rows.append([f"Max {col}", round(float(series.max()), 4)])
        table = _table("quick_stats", columns, rows)
        return ok_result(
            "quick_stats",
            metrics={"record_count": record_count, "numeric_columns": numeric_columns},
            tables=[table],
            metadata=self.metadata,
            writer_cleanup_hints={"markdown_table": _markdown_table(columns, rows)},
        )


@helper("analysis")
def quick_stats(
    data: Any,
    *,
    numeric_columns: Any = None,
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """Template entry. ``QuickStats`` is the class; Run Python Script imports this name."""
    return QuickStats(
        data,
        numeric_columns=numeric_columns,
        headers=headers,
        header_row=header_row,
        sheet_hint=sheet_hint,
    ).tooltip()


@helper("analysis")
@catch_helper_error
def clean_and_prepare(
    data: Any,
    *,
    drop_duplicates: bool = False,
    fill_numeric: str = "median",
    fill_categorical: str = "mode",
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """Lightweight cleaning — type coercion, optional dedupe, simple imputation."""
    drop_duplicates_val = coerce_bool(drop_duplicates, name="drop_duplicates", default=False)

    if not isinstance(fill_numeric, str):
        return error_result("INVALID_PARAM", f"fill_numeric must be a string, got {fill_numeric!r}", helper="clean_and_prepare")
    if not isinstance(fill_categorical, str):
        return error_result("INVALID_PARAM", f"fill_categorical must be a string, got {fill_categorical!r}", helper="clean_and_prepare")
    if fill_numeric not in ("median", "mean", "zero"):
        return error_result("INVALID_PARAM", f"fill_numeric must be median, mean, or zero, got {fill_numeric!r}", helper="clean_and_prepare")
    if fill_categorical not in ("mode", "blank"):
        return error_result("INVALID_PARAM", f"fill_categorical must be mode or blank, got {fill_categorical!r}", helper="clean_and_prepare")

    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    _reject_duplicate_columns(coerced.df)
    df = coerced.df.copy()
    actions: list[str] = []

    if drop_duplicates_val:
        before = len(df)
        df = df.drop_duplicates()
        removed = before - len(df)
        if removed:
            actions.append(f"Dropped {removed} duplicate rows")

    import pandas as pd

    for col in df.columns:
        series = df[col]
        if not series.isna().any():
            continue
        # pd.api.types.is_numeric_dtype also matches the nullable extension dtypes
        # (Float64, UInt64) a DataFrame passed straight through resolve_df can
        # carry; a dtype-name prefix check would mode-fill those and label them
        # categorical. Bool and complex stay categorical so median cannot drop
        # the imaginary part.
        is_num = bool(pd.api.types.is_numeric_dtype(series.dtype) and not pd.api.types.is_bool_dtype(series.dtype)) and not pd.api.types.is_complex_dtype(series.dtype)
        if is_num:
            how = fill_numeric
            fill_value = series.median() if how == "median" else series.mean() if how == "mean" else 0
            # A nullable integer column (Int64) cannot hold a fractional median or mean.
            if pd.api.types.is_integer_dtype(series.dtype) and pd.notna(fill_value) and not float(fill_value).is_integer():
                series = series.astype("Float64")
            kind = "numeric"
        else:
            # A Categorical rejects a fill value that is not one of its categories ("" for blank).
            if isinstance(series.dtype, pd.CategoricalDtype):
                series = series.astype(object)
            mode = series.mode(dropna=True) if fill_categorical == "mode" else None
            if mode is not None and not mode.empty:
                fill_value, how = mode.iloc[0], "mode"
            else:
                fill_value, how = "", "blank"
            kind = "categorical"
        filled = series.fillna(fill_value)
        # An all-empty column has no median, and a datetime column ignores "": log only real fills.
        if filled.isna().sum() < series.isna().sum():
            df[col] = filled
            actions.append(f"Filled {kind} column {col} with {how}")

    table = table_from_df(df, name="cleaned_data", max_rows=DATA_TABLE_ROWS)
    return ok_result(
        "clean_and_prepare",
        metrics={"row_count": int(len(df)), "col_count": int(len(df.columns))},
        tables=[table],
        flags=actions,
        metadata={**coerced.metadata, "n_rows": int(len(df))},
    )


def _agg_name(value: Any, *, allowed_str: str) -> str:
    if not isinstance(value, str):
        raise HelperError(
            "INVALID_PARAM",
            f"aggfunc must be a string, list of strings, or dict of column to string, got {value!r}",
        )
    name = value.strip().lower()
    if name not in _AGG_FUNCS:
        raise HelperError(
            "INVALID_PARAM",
            f"aggfunc must be one of {allowed_str}, got {value!r}",
        )
    return name


def _normalize_aggfunc(
    aggfunc: Any,
    *,
    key_columns: list[Any] | None,
) -> str | list[str] | dict[Any, str]:
    allowed_str = ", ".join(sorted(_AGG_FUNCS))
    if isinstance(aggfunc, (list, dict)) and not aggfunc:
        raise HelperError(
            "INVALID_PARAM",
            f"aggfunc must name at least one aggregation, got {aggfunc!r}",
        )
    # None is not a str, list, or dict; the final raise is the same INVALID_PARAM
    if isinstance(aggfunc, str):
        return _agg_name(aggfunc, allowed_str=allowed_str)

    if isinstance(aggfunc, list):
        return [_agg_name(item, allowed_str=allowed_str) for item in aggfunc]

    if isinstance(aggfunc, dict):
        if key_columns is None:
            raise HelperError("INVALID_PARAM", "aggfunc dict requires aggregated columns")
        labels = {str(c): c for c in key_columns}
        normalized_dict: dict[Any, str] = {}
        for k, v in aggfunc.items():
            if not isinstance(k, str):
                raise HelperError("INVALID_PARAM", f"aggfunc keys must be column names, got {k!r}")
            key = k.strip()
            if key not in labels:
                raise HelperError(
                    "INVALID_PARAM",
                    f"aggfunc key {key!r} is not in {', '.join(labels)}",
                )
            normalized_dict[labels[key]] = _agg_name(v, allowed_str=allowed_str)
        return normalized_dict

    raise HelperError(
        "INVALID_PARAM",
        f"aggfunc must be a string, list of strings, or dict of column to string, got {aggfunc!r}",
    )


def _flatten_result_columns(df: Any) -> Any:
    import pandas as pd

    if not isinstance(df.columns, pd.MultiIndex):
        return df

    out_cols = [flat_label(col) for col in df.columns]
    deduped = dedupe_column_names(out_cols)
    res = df.copy()
    res.columns = deduped
    return res


@helper("analysis")
@catch_helper_error
def pivot_aggregate(
    data: Any,
    *,
    index: str | list[str],
    columns: str | list[str] | None = None,
    values: str | list[str],
    aggfunc: str | list[str] | dict[str, str] = "sum",
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """Excel PivotTable wrapper around pandas pivot_table."""
    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    df = coerced.df

    key_cols: list[str] | None = None
    if isinstance(aggfunc, dict):
        if isinstance(values, str):
            key_cols = [values]
        elif isinstance(values, (list, tuple)) and all(isinstance(v, str) for v in values):
            key_cols = list(values)
        else:
            return error_result(
                "INVALID_PARAM",
                "aggfunc dict requires values to be a column name or list of column names",
                helper="pivot_aggregate",
            )

    norm_agg = _normalize_aggfunc(aggfunc, key_columns=key_cols)

    # fill_value=0 wrote 0 into missing mean/median groups (South with no Q2 became 0).
    # Zero is an honest empty sum/count/prod/nunique and a lie for the others.
    agg_names: Iterable[str]
    if isinstance(norm_agg, str):
        agg_names = (norm_agg,)
    elif isinstance(norm_agg, dict):
        agg_names = norm_agg.values()
    else:
        # The other success value from _normalize_aggfunc is a list
        agg_names = norm_agg
    all_zero_fill = all(name in _ZERO_FILL_AGGS for name in agg_names)
    fill_value: int | None = 0 if all_zero_fill else None

    # pandas errors propagate; run_analysis returns ANALYSIS_FAILED, and a direct raise is #VALUE!
    pivoted = df.pivot_table(index=index, columns=columns, values=values, aggfunc=norm_agg, fill_value=fill_value)
    flat = pivoted.reset_index()
    flat = _flatten_result_columns(flat)
    table = table_from_df(flat, name="pivot", max_rows=DATA_TABLE_ROWS)
    return ok_result(
        "pivot_aggregate",
        metrics={"row_count": int(len(flat)), "col_count": int(len(flat.columns))},
        tables=[table],
        metadata=coerced.metadata,
        writer_cleanup_hints={"markdown_table": _markdown_table(cast("list[str]", table["columns"]), cast("list[list[Any]]", table["rows"][:10]))},
    )


@helper("analysis")
@catch_helper_error
def group_summary(
    data: Any,
    *,
    by: Any,
    metrics: Any,
    aggfunc: str | list[str] | dict[str, str] = "sum",
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """Group-by aggregate summary (Excel SUBTOTAL / pivot rows)."""
    coerced_by = coerce_str_list(by, name="by")
    if not coerced_by:
        return error_result("MISSING_PARAM", "group_summary requires by and metrics", helper="group_summary")

    coerced_metrics = coerce_str_list(metrics, name="metrics")
    if not coerced_metrics:
        return error_result("MISSING_PARAM", "group_summary requires by and metrics", helper="group_summary")

    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    df = coerced.df
    resolved_by = resolve_columns(df, coerced_by)
    resolved_metrics = resolve_columns(df, coerced_metrics, numeric=True)

    norm_agg = _normalize_aggfunc(aggfunc, key_columns=resolved_metrics)

    grouped = df.groupby(resolved_by)[resolved_metrics].agg(norm_agg).reset_index()
    grouped = _flatten_result_columns(grouped)
    table = table_from_df(grouped, name="group_summary", max_rows=DATA_TABLE_ROWS)
    return ok_result(
        "group_summary",
        metrics={"group_count": int(len(grouped))},
        tables=[table],
        metadata=coerced.metadata,
    )


@helper("analysis")
@catch_helper_error
def compare_periods(
    data: Any,
    *,
    date_col: str,
    value_col: str,
    period: str = "Y",
    calc: str = "pct_change",
    agg: str = "sum",
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """YoY / QoQ style period-over-period change.

    ``agg`` defaults to ``sum`` (revenue). A price or a rate needs ``mean`` or
    ``last`` — summing those was a silent wrong answer.
    """
    # Duplicate labels make df[[date_col, value_col]] a DataFrame, so selection/parsing fails.
    if date_col == value_col:
        return error_result("INVALID_PARAM", f"date_col and value_col must be different columns, got {date_col!r}", helper="compare_periods")

    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    df = coerced.df.copy()
    date_col = resolve_columns(df, [date_col])[0]
    value_col = resolve_columns(df, [value_col], numeric=True)[0]
    if date_col == value_col:
        return error_result("INVALID_PARAM", f"date_col and value_col must be different columns, got {date_col!r}", helper="compare_periods")

    agg_name = str(agg or "sum").strip().lower()
    if agg_name not in ("sum", "mean", "last"):
        return error_result("INVALID_PARAM", f"agg must be sum, mean, or last, got {agg_name!r}", helper="compare_periods")

    freq_map = {"Y": "YE", "Q": "QE", "M": "ME", "YE": "YE", "QE": "QE", "ME": "ME"}
    period_upper = _choice(
        period,
        tuple(freq_map),
        f"period must be Y, Q, M, YE, QE, or ME, got {period!r}",
    )
    freq = freq_map[period_upper]

    calc_lower = _choice(
        calc,
        ("pct_change", "diff"),
        f"calc must be pct_change or diff, got {calc!r}",
    )

    # pd.to_datetime on a Calc serial or a year integer is nanoseconds since 1970,
    # not NaT, so three years became one 1970 period (confirmed: serials 44927,
    # 45292, 45658 and years 2023–2025 each return periods == 1 and revenue 450).
    # read_range leaves serials as floats and resolve_df does not set date_cols.
    # parse_date_column is the same epoch and year window forecast and quant
    # already use. #1486 tightened period / calc / agg and left this line in place.
    df[date_col] = parse_date_column(df[date_col])
    # ±inf counts as missing; otherwise the period sum is inf and both the value and change cells become Calc error cells.
    df[value_col] = df[value_col].replace([float("inf"), float("-inf")], float("nan"))
    df = df.dropna(subset=[date_col, value_col])
    resampled = df.set_index(date_col).sort_index()[value_col].resample(freq)
    # An empty period summed to 0 and pct_change then wrote inf for the next
    # period. min_count leaves the empty bin empty.
    series = resampled.sum(min_count=1) if agg_name == "sum" else resampled.agg(agg_name)
    grouped = series.reset_index()
    if calc_lower == "pct_change":
        # pandas pads empty bins by default and warns about it.
        grouped["change"] = grouped[value_col].pct_change(fill_method=None)
        # A zero base period has no percentage change.
        grouped["change"] = grouped["change"].replace([float("inf"), float("-inf")], float("nan"))
    else:
        grouped["change"] = grouped[value_col].diff()
    table = table_from_df(grouped, name="period_comparison", max_rows=DATA_TABLE_ROWS)
    return ok_result(
        "compare_periods",
        metrics={"periods": int(len(grouped)), "period": period_upper, "calc": calc_lower, "agg": agg_name},
        tables=[table],
        metadata=coerced.metadata,
    )


@helper("analysis")
@catch_helper_error
def correlation_matrix(
    data: Any,
    *,
    method: str = "pearson",
    min_abs: float = 0.0,
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """Pairwise correlations — Excel CORREL matrix, top pairs above threshold."""
    method_name = _choice(
        method,
        ("pearson", "spearman", "kendall"),
        f"method must be pearson, spearman, or kendall, got {method!r}",
    )

    min_abs_val = coerce_float(min_abs, name="min_abs")

    # A negative threshold is below every absolute correlation, so the
    # filter kept every finite pair.
    if min_abs_val < 0:
        return error_result("INVALID_PARAM", f"min_abs must be >= 0, got {min_abs_val!r}", helper="correlation_matrix")

    import pandas as pd

    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    df = coerced.df
    _reject_duplicate_columns(df)
    numeric = df.select_dtypes(include="number")
    if numeric.shape[1] < 2:
        return error_result("NOT_ENOUGH_NUMERIC", "Need at least two numeric columns.", helper="correlation_matrix")
    corr = numeric.corr(method=method_name)
    pairs: list[dict[str, Any]] = []
    cols = list(corr.columns)
    for i, col_a in enumerate(cols):
        for col_b in cols[i + 1 :]:
            value = corr.loc[col_a, col_b]
            # a NaN correlation fails the comparison below, so the pair is already excluded
            if abs(float(value)) >= min_abs_val:
                pairs.append({"column_a": str(col_a), "column_b": str(col_b), "correlation": round(float(value), 6)})
    pairs.sort(key=lambda item: abs(item["correlation"]), reverse=True)

    # Slicing happened before pair_count and total_rows were recorded, and
    # truncated used >=, so the true pair count was replaced by 50.
    pairs_df = pd.DataFrame(pairs, columns=cast("Any", ["column_a", "column_b", "correlation"]))
    table = table_from_df(pairs_df, name="correlations", max_rows=MAX_TABLE_ROWS)

    return ok_result(
        "correlation_matrix",
        metrics={"pair_count": table["total_rows"], "method": method_name},
        tables=[table],
        metadata=coerced.metadata,
    )


@helper("analysis")
@catch_helper_error
def run_regression(
    data: Any,
    *,
    target: str,
    features: Any = None,
    add_constant: bool = True,
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """OLS / linear regression — Excel LINEST / trendline equivalent."""
    if not isinstance(target, str) or not target.strip():
        return error_result("INVALID_PARAM", "target must be a column name", helper="run_regression")

    add_constant_val = coerce_bool(add_constant, name="add_constant", default=True)

    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    df = coerced.df
    target = resolve_columns(df, [target], numeric=True)[0]

    if features is None:
        feature_cols = [c for c in resolve_columns(df, numeric=True) if c != target]
    else:
        feature_cols = resolve_columns(df, coerce_str_list(features, name="features") or [], numeric=True)

    if target in feature_cols:
        return error_result("INVALID_PARAM", f"features must not include target {target!r}", helper="run_regression")
    repeated = [c for c in dict.fromkeys(feature_cols) if feature_cols.count(c) > 1]
    if repeated:
        return error_result("INVALID_PARAM", f"Duplicate feature columns: {', '.join(map(str, repeated))}", helper="run_regression")

    if not feature_cols:
        return error_result("NO_FEATURES", "No feature columns available.", helper="run_regression")

    # dropna keeps ±inf; statsmodels then returned status: ok with r_squared nan
    # and coefficients ±inf (reproduced with y = inf on the third row of
    # 1,2 / 2,4 / 3,inf / 4,8). Replacing inf with NaN and dropping those rows
    # fits the finite sample, or returns INSUFFICIENT_DATA when too few rows remain.
    sample = (
        df[[target, *feature_cols]]
        .replace([float("inf"), float("-inf")], float("nan"))
        .dropna()
    )
    if len(sample) < len(feature_cols) + 1:
        return error_result("INSUFFICIENT_DATA", "Not enough rows after dropping missing values.", helper="run_regression")

    y = sample[target].astype(float)
    x = sample[feature_cols].astype(float)

    try:
        import statsmodels.api as sm
    except ImportError:
        return missing_package_error("run_regression", "statsmodels")

    design = sm.add_constant(x) if add_constant_val else x
    model = sm.OLS(y, design).fit()
    # The fit already has uncertainty. A coefficient alone reads as exact.
    ci = model.conf_int()

    coef_rows = []
    # Zero residual variance makes bse and pvalues NaN; finite_float stores None.
    for name in model.params.index:
        coef_rows.append(
            [
                str(name),
                finite_float(model.params[name]),
                finite_float(model.bse[name]),
                finite_float(model.pvalues[name]),
                finite_float(ci.loc[name].iloc[0]),
                finite_float(ci.loc[name].iloc[1]),
            ]
        )
    metrics = {
        "r_squared": finite_float(model.rsquared),
        "adj_r_squared": finite_float(model.rsquared_adj),
        "n_obs": int(model.nobs),
        "method": "statsmodels_ols",
    }

    coef_table = _table(
        "coefficients",
        ["term", "coefficient", "std_err", "p_value", "ci_low", "ci_high"],
        coef_rows,
    )
    return ok_result(
        "run_regression",
        metrics=metrics,
        tables=[coef_table],
        metadata=coerced.metadata,
    )


@helper("analysis")
@catch_helper_error
def cluster_numeric(
    data: Any,
    *,
    columns: list[str] | None = None,
    n_clusters: int = 3,
    method: str = "kmeans",
    scale: bool = True,
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """Cluster numeric columns with sklearn KMeans.

    Unscaled KMeans treats a column in the thousands as more important than a
    column in the tens, so the clusters follow magnitude instead of shape.
    ``scale=True`` standardizes first and reports centroids in the original units.
    """
    n_clusters_val = coerce_int(n_clusters, name="n_clusters")
    scale_val = coerce_bool(scale, name="scale", default=True)
    coerced_cols = coerce_str_list(columns, name="columns")

    import pandas as pd
    # See missing-package comment above IsolationForest import in detect_outliers.
    try:
        from sklearn.cluster import KMeans
    except ImportError:
        return missing_package_error("cluster_numeric", "scikit-learn")

    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    df = coerced.df
    _reject_duplicate_columns(df)

    numeric_cols = resolve_columns(df, coerced_cols, numeric=True)

    if not numeric_cols:
        return error_result("NO_NUMERIC_COLUMNS", "No numeric columns to cluster.", helper="cluster_numeric")

    # ±inf counts as missing. fillna(median) cannot fill an all-empty column (its median is NaN), and KMeans rejects NaN, so drop it.
    numeric_df = df[numeric_cols].astype(float).replace([float("inf"), float("-inf")], float("nan"))
    numeric_df = numeric_df.dropna(axis=1, how="all")
    empty_cols = [c for c in numeric_cols if c not in numeric_df.columns]
    numeric_cols = list(numeric_df.columns)
    if not numeric_cols:
        return error_result("INSUFFICIENT_DATA", "No numeric values to cluster.", helper="cluster_numeric")
    sample = numeric_df.fillna(numeric_df.median())
    if sample.empty:
        return error_result("INSUFFICIENT_DATA", "No rows available for clustering.", helper="cluster_numeric")

    n_clusters_val = max(1, min(n_clusters_val, len(sample)))
    if method != "kmeans":
        return error_result("UNSUPPORTED_METHOD", f"Unsupported method {method!r}", helper="cluster_numeric")

    values = sample.to_numpy(dtype=float)
    scaler = None
    fitted = values
    if scale_val and values.shape[0] >= 2:
        # See missing-package comment above IsolationForest import in detect_outliers.
        try:
            from sklearn.preprocessing import StandardScaler
        except ImportError:
            return missing_package_error("cluster_numeric", "scikit-learn")

        scaler = StandardScaler()
        fitted = scaler.fit_transform(values)

    # n_init="auto" is a single k-means++ start on current sklearn, which can
    # lock onto a high-range column even after scaling. A few restarts find
    # the standardized groups.
    model = KMeans(n_clusters=n_clusters_val, random_state=42, n_init=10)  # pyright: ignore[reportArgumentType]
    labels = model.fit_predict(fitted)
    counts: dict[int, int] = {}
    for label in labels:
        counts[int(label)] = counts.get(int(label), 0) + 1

    centers = model.cluster_centers_
    if scaler is not None:
        centers = scaler.inverse_transform(centers)
    centroid_rows = [[int(i), *[round(float(v), 6) for v in row]] for i, row in enumerate(centers)]
    centroid_table = _table("centroids", ["cluster", *numeric_cols], centroid_rows)
    labels_df = pd.DataFrame({"row": [str(idx) for idx in sample.index], "cluster": [int(label) for label in labels]})
    labels_table = table_from_df(labels_df, name="labels", max_rows=DATA_TABLE_ROWS)

    metrics: dict[str, Any] = {
        "n_clusters": n_clusters_val,
        "cluster_sizes": counts,
        "method": method,
        "scale": bool(scale_val),
    }
    n_labels = len(counts)
    if n_labels >= 2 and len(labels) > n_labels:
        try:
            from sklearn.metrics import silhouette_score

            metrics["silhouette"] = round(float(silhouette_score(fitted, labels)), 6)
        except Exception:
            log.exception("silhouette_score failed")
    return ok_result(
        "cluster_numeric",
        metrics=metrics,
        tables=[centroid_table, labels_table],
        flags=[f"Dropped all-empty columns: {', '.join(map(str, empty_cols))}"] if empty_cols else [],
        metadata=coerced.metadata,
    )


@helper("analysis")
@catch_helper_error
def monte_carlo(
    data: Any,
    *,
    sims: int = 100,
    bust: float = -1.0,
    goal: float = 0.0,
    headers: bool = True,
    header_row: int = 0,
    sheet_hint: str | None = None,
) -> dict[str, Any]:
    """Monte Carlo simulation on a numeric series (pandas-montecarlo)."""
    sims_val = coerce_int(sims, name="sims")
    bust_val = coerce_float(bust, name="bust")
    goal_val = coerce_float(goal, name="goal")

    try:
        from pandas_montecarlo import montecarlo as pmc_montecarlo
    except ImportError:
        return missing_package_error("monte_carlo", "pandas-montecarlo")

    coerced = resolve_df(data, headers=headers, header_row=header_row, sheet_hint=sheet_hint)
    df = coerced.df

    if df.empty:
        return error_result("INSUFFICIENT_DATA", "No data for monte_carlo", helper="monte_carlo")

    numeric_cols = resolve_columns(df, numeric=True)
    if not numeric_cols:
        return error_result("NO_NUMERIC_COLUMNS", "No numeric columns for monte_carlo", helper="monte_carlo")

    series = df[numeric_cols[0]].dropna()
    if len(series) < 2:
        return error_result("INSUFFICIENT_DATA", "Need at least 2 data points", helper="monte_carlo")

    sims_val = max(2, min(sims_val, 1_000_000))
    result: Any = pmc_montecarlo(series, sims=sims_val, bust=cast("Any", bust_val), goal=cast("Any", goal_val))
    total = getattr(result, "data", None)
    if total is None or not hasattr(total, "cumsum"):
        return error_result("MONTE_CARLO_FAILED", "pandas-montecarlo returned unexpected result", helper="monte_carlo")

    cumsum = total.cumsum()
    if "original" not in cumsum.columns:
        return error_result("MONTE_CARLO_FAILED", "pandas-montecarlo returned unexpected result", helper="monte_carlo")

    import pandas as pd

    # Build one summary row per simulation column. Two "index" keys in a rename
    # dict would collapse; stats must target each path's terminal value, not the
    # full cumulative grid (order shuffles do not change the final total).
    rows_data = []
    for col in cumsum.columns:
        path = cumsum[col]
        rows_data.append({
            "simulation": str(col),
            "final_value": round(float(path.iloc[-1]), 6),
            "trough": round(float(path.min()), 6),
        })
    totals_df = pd.DataFrame(rows_data, columns=cast("Any", ["simulation", "final_value", "trough"]))
    table = table_from_df(totals_df, name="monte_carlo_totals", max_rows=MAX_TABLE_ROWS)

    metrics = {
        "simulations": sims_val,
        "final_value": round(float(cumsum["original"].iloc[-1]), 6),
        "bust_prob": float(result.stats["bust"]),
        "goal_prob": float(result.stats["goal"]),
        "worst_trough": round(float(cumsum.min(axis=0).min()), 6),
    }

    return ok_result(
        "monte_carlo",
        metrics=metrics,
        tables=[table],
        metadata=coerced.metadata,
    )


def run_analysis(
    spec: dict[str, Any] | str,
    data: Any,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Spec-driven dispatcher — single trusted entry for host RPC and future tools."""
    return run_domain("analysis", spec, data, context=context)
