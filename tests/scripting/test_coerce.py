# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for grid numeric-string coercion."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from plugin.framework.deal_shim import DEAL_MAX_SHAPE_DIM, DEAL_MAX_TOKEN
from plugin.scripting.venv.coerce import _parse_numeric_string, dedupe_column_names


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("-5", -5.0),
        ("-1,234.50", -1234.5),
        ("$-123", -123.0),
        ("-$123", -123.0),
        ("-10%", -0.1),
        ("+7", 7.0),
        ("$1,234", 1234.0),
        ("(5)", None),
        ("+-5", None),
    ],
)
def test_parse_numeric_string_keeps_sign(text: str, expected: float | None):
    assert _parse_numeric_string(text) == expected


def test_numeric_headers_and_mixed_columns_keep_their_text():
    """Whole-number headers stay \"2024\", and a mixed column does not become NaN."""
    pytest.importorskip("pandas")
    from plugin.scripting.venv.coerce import grid_to_dataframe

    years = grid_to_dataframe([[2024.0, 2025.5], [1.0, 2.0]])
    assert list(years.df.columns) == ["2024", "2025.5"]

    labels = grid_to_dataframe([["2024", "00123"], [1, "00456"]], parse_strings=True)
    assert list(labels.df.columns) == ["2024", "00123"]
    assert labels.df.iloc[0, 1] == pytest.approx(456.0)

    mixed = grid_to_dataframe([["mix"], [10], ["x"], [30], [40], [50]], parse_strings=True)
    assert mixed.df.loc[1, "mix"] == "x"
    assert float(mixed.df.loc[0, "mix"]) == 10.0
    assert str(mixed.df["mix"].dtype) == "object"

    err_num = grid_to_dataframe([["x"], [1.0], ["Err:502"], [3.0]], header_row=0)
    assert str(err_num.df["x"].dtype) == "float64"
    assert err_num.df["x"].mean() == pytest.approx(2.0)


def test_is_missing_value_covers_pandas_and_numpy():
    """is_missing_value recognizes None, strings/errors, float NaN, numpy NaN, pd.NA and pd.NaT."""
    from plugin.scripting.venv.coerce import is_missing_value
    import math

    assert is_missing_value(None) is True
    assert is_missing_value("") is True
    assert is_missing_value("   ") is True
    assert is_missing_value("#N/A") is True
    assert is_missing_value("#n/a") is True
    assert is_missing_value("#DIV/0!") is True
    assert is_missing_value("#div/0!") is True
    assert is_missing_value("#VALUE!") is True
    assert is_missing_value("Err:502") is True
    assert is_missing_value("err:502") is True
    assert is_missing_value("Err:502 ") is True
    assert is_missing_value("Err:5") is False
    assert is_missing_value("Err:5020") is False
    assert is_missing_value("Error: 502") is False
    assert is_missing_value(math.nan) is True
    assert is_missing_value(float("nan")) is True

    # Real values
    assert is_missing_value(0) is False
    assert is_missing_value(0.0) is False
    assert is_missing_value(False) is False
    assert is_missing_value(True) is False
    assert is_missing_value("hello") is False

    np = pytest.importorskip("numpy")
    assert is_missing_value(np.nan) is True
    assert is_missing_value(np.float32(float("nan"))) is True
    assert is_missing_value(np.float64(float("nan"))) is True
    assert is_missing_value(np.float32(1.0)) is False
    assert is_missing_value(np.datetime64("NaT")) is True
    assert is_missing_value(np.timedelta64("NaT")) is True
    assert is_missing_value(np.datetime64("2020-01-01")) is False

    pd = pytest.importorskip("pandas")
    assert is_missing_value(pd.NA) is True
    assert is_missing_value(pd.NaT) is True


def test_dedupe_column_names_in_coerce():
    """dedupe_column_names produces unique labels and avoids colliding with pre-existing numbered suffixes."""

    assert dedupe_column_names(["a", "a", "a_1"]) == ["a", "a_1", "a_1_1"]
    assert dedupe_column_names(["x", "x", "x"]) == ["x", "x_1", "x_2"]
    assert dedupe_column_names(["", ""]) == ["column", "column_1"]


def test_parse_date_column_serial_year_iso_and_mixed():
    import pandas as pd
    from plugin.scripting.venv.coerce import parse_date_column

    # serial 45292 -> 2024-01-01
    s_serial = parse_date_column(pd.Series([45292]))
    assert s_serial.iloc[0] == pd.Timestamp("2024-01-01")

    # serial 45292.5 -> 2024-01-01 12:00
    s_half = parse_date_column(pd.Series([45292.5]))
    assert s_half.iloc[0] == pd.Timestamp("2024-01-01 12:00:00")

    # years 2019, 2020 -> 1 January
    s_years = parse_date_column(pd.Series([2019, 2020]))
    assert s_years.iloc[0] == pd.Timestamp("2019-01-01")
    assert s_years.iloc[1] == pd.Timestamp("2020-01-01")

    # ISO "2024-01-15" stays
    s_iso = parse_date_column(pd.Series(["2024-01-15"]))
    assert s_iso.iloc[0] == pd.Timestamp("2024-01-15")

    # mixed [45292.0, "2024-06-01"] is both in 2024 and neither in 1970
    s_mixed = parse_date_column(pd.Series([45292.0, "2024-06-01"]))
    assert s_mixed.iloc[0] == pd.Timestamp("2024-01-01")
    assert s_mixed.iloc[1] == pd.Timestamp("2024-06-01")

    # 0 and -1 are NaT
    s_neg = parse_date_column(pd.Series([0, -1]))
    assert pd.isna(s_neg.iloc[0])
    assert pd.isna(s_neg.iloc[1])

    s_mixed_formats = parse_date_column(pd.Series(["2024-01-01", "01/02/2024", "not-a-date"]))
    assert s_mixed_formats.iloc[0] == pd.Timestamp("2024-01-01")
    assert s_mixed_formats.iloc[1] == pd.Timestamp("2024-01-02")
    assert pd.isna(s_mixed_formats.iloc[2])

    s_date_time = parse_date_column(pd.Series(["2024-01-01", "2024-01-02 15:30:00"]))
    assert s_date_time.iloc[0] == pd.Timestamp("2024-01-01")
    assert s_date_time.iloc[1] == pd.Timestamp("2024-01-02 15:30:00")

    s_year_strs = parse_date_column(pd.Series(["2024", "2025"]))
    assert s_year_strs.iloc[0] == pd.Timestamp("2024-01-01")
    assert s_year_strs.iloc[1] == pd.Timestamp("2025-01-01")

    s_utc = parse_date_column(pd.Series(["2024-01-01T00:00:00Z", "2024-06-01T00:00:00Z"]))
    assert s_utc.iloc[0] == pd.Timestamp("2024-01-01")
    assert s_utc.iloc[1] == pd.Timestamp("2024-06-01")
    assert s_utc.dt.tz is None

    s_mixed_tz = parse_date_column(pd.Series(["2024-01-01T00:00:00Z", "01/02/2024"]))
    assert s_mixed_tz.iloc[0] == pd.Timestamp("2024-01-01")
    assert pd.isna(s_mixed_tz.iloc[1])
    assert s_mixed_tz.dt.tz is None


@pytest.mark.parametrize(
    "values, expected",
    [
        (
            ["2024-01-01T00:00:00+01:00", "2024-01-02T00:00:00+05:00"],
            ["2023-12-31 23:00:00", "2024-01-01 19:00:00"],
        ),
        (
            ["2024-01-01T00:00:00+01:00", None, "2024-01-02T00:00:00+05:00", "not-a-date"],
            ["2023-12-31 23:00:00", None, "2024-01-01 19:00:00", None],
        ),
    ],
)
def test_parse_date_column_aware_strings_with_different_offsets(values, expected):
    """Only offset-aware strings with different offsets convert to naive UTC.

    pandas 2.3 returned object dtype (AttributeError on .dt) and pandas 3 raised
    ValueError("Mixed timezones detected") before the utc=True fallback.
    """
    import pandas as pd
    from plugin.scripting.venv.coerce import parse_date_column

    out = parse_date_column(pd.Series(values, dtype=object))
    assert str(out.dtype) == "datetime64[ns]"
    assert out.dt.tz is None
    for got, want in zip(out.tolist(), expected):
        if want is None:
            assert pd.isna(got)
        else:
            assert got == pd.Timestamp(want)


def test_table_from_df_nan_is_none():
    import json
    import numpy as np
    import pandas as pd
    from plugin.scripting.venv.coerce import table_from_df

    df = pd.DataFrame({"a": [1.0, np.nan, 3.0]})
    table = table_from_df(df, name="test")
    assert table["rows"] == [[1.0], [None], [3.0]]
    # json.dumps allow_nan=False must succeed
    dumped = json.dumps(table["rows"], allow_nan=False)
    assert dumped == "[[1.0], [null], [3.0]]"


def test_numeric_columns_string_is_one_name():
    import pandas as pd
    from plugin.scripting.venv.coerce import resolve_columns

    df = pd.DataFrame({"AAPL": [1.0, 2.0], "MSFT": [3.0, 4.0]})
    cols = resolve_columns(df, "AAPL")
    assert cols == ["AAPL"]


def test_date_like_names_are_tokens():
    from plugin.scripting.venv.coerce import _is_date_like_column_name

    false_friends = [
        "candidate",
        "validate",
        "update",
        "consolidate",
        "mandate",
        "runtime",
        "lifetime",
        "overtime",
        "downtime",
        "Update",
        "Consolidated",
        "Runtime",
        "amount",
        "Monday",
        "payday",
        "ORDERDATE",
    ]
    for name in false_friends:
        assert not _is_date_like_column_name(name), f"{name} should not be date-like"

    date_names = [
        "Date",
        "OrderDate",
        "datetime",
        "DateTime",
        "updated",
        "created_at",
        "timestamp",
        "dob",
        "Start Date",
        "fiscal_year",
        "my_date",
        "time",
        "start",
        "end",
        "year",
        "start_price",
        "end_balance",
        "day_of_week",
    ]
    for name in date_names:
        assert _is_date_like_column_name(name), f"{name} should be date-like"


def test_date_cols_true_keeps_false_friend_columns():
    import pandas as pd
    from plugin.scripting.venv.coerce import grid_to_dataframe

    grid = [
        ["Consolidated", "Runtime", "Update", "Amount", "Date", "OrderDate"],
        [10.0, 20.0, 30.0, 45292.0, 45292.0, "2024-01-01"],
    ]
    res = grid_to_dataframe(grid, date_cols=True)
    df = res.df
    assert pd.api.types.is_datetime64_any_dtype(df["Date"])
    assert pd.api.types.is_datetime64_any_dtype(df["OrderDate"])
    assert not pd.api.types.is_datetime64_any_dtype(df["Consolidated"])
    assert not pd.api.types.is_datetime64_any_dtype(df["Runtime"])
    assert not pd.api.types.is_datetime64_any_dtype(df["Update"])
    assert not pd.api.types.is_datetime64_any_dtype(df["Amount"])
    assert pd.api.types.is_numeric_dtype(df["Consolidated"])
    assert pd.api.types.is_numeric_dtype(df["Runtime"])
    assert pd.api.types.is_numeric_dtype(df["Update"])
    assert pd.api.types.is_numeric_dtype(df["Amount"])


def test_float64_serial_uses_date_origin():
    import pandas as pd
    from plugin.scripting.venv.coerce import _coerce_column_types

    df = pd.DataFrame({"Date": pd.Series([45292, 45293], dtype="Float64")})
    out = _coerce_column_types(df, parse_strings=False, date_cols=True, date_origin="1899-12-30")
    assert out["Date"].iloc[0] == pd.Timestamp("2024-01-01")


def test_resolve_df_integer_columns_are_not_both_kinds():
    import pandas as pd
    from plugin.scripting.venv.coerce import resolve_df

    df = pd.DataFrame({1: [1.0, 2.0], 2: ["a", "b"]})
    res = resolve_df(df)
    assert res.metadata["numeric_cols"] == ["1"]
    assert res.metadata["categorical_cols"] == ["2"]
    assert res.metadata["datetime_cols"] == []


def test_ndarray_and_series_are_grids():
    import numpy as np
    import pandas as pd
    from plugin.scripting.venv.coerce import grid_to_dataframe

    # A 2x2 numpy array becomes a 2x2 frame of those values, not a 1x1 cell
    arr_2d = np.array([[1, 2], [3, 4]])
    res_2d = grid_to_dataframe(arr_2d, header_row=None)
    assert res_2d.df.shape == (2, 2)
    assert res_2d.df.values.tolist() == [[1, 2], [3, 4]]

    # A 1-d array [1, 2, 3] is one row of three columns
    arr_1d = np.array([1, 2, 3])
    res_1d = grid_to_dataframe(arr_1d, header_row=None)
    assert res_1d.df.shape == (1, 3)
    assert res_1d.df.values.tolist() == [[1, 2, 3]]

    # A 0-d array numpy.array(7) is a 1x1 frame whose cell is 7 (a Python int, not an array)
    arr_0d = np.array(7)
    res_0d = grid_to_dataframe(arr_0d, header_row=None)
    assert res_0d.df.shape == (1, 1)
    val = res_0d.df.iloc[0, 0]
    assert val == 7
    assert isinstance(val, (int, np.integer))

    # A pandas.Series([10, 20]) is one row, two columns
    s = pd.Series([10, 20])
    res_s = grid_to_dataframe(s, header_row=None)
    assert res_s.df.shape == (1, 2)
    assert res_s.df.values.tolist() == [[10, 20]]

    # A 3-d array stays a 1x1 cell
    arr_3d = np.zeros((2, 2, 2))
    res_3d = grid_to_dataframe(arr_3d, header_row=None)
    assert res_3d.df.shape == (1, 1)
    assert res_3d.df.iloc[0, 0] is arr_3d


def test_grid_dataframe_round_trip():
    # Item 28: round-trip tests: grid_to_dataframe → dataframe_to_labeled_grid
    # keeps values and header for int, float, text, blank and dates.
    from plugin.scripting.calc_range import dataframe_to_labeled_grid
    from plugin.scripting.venv.coerce import grid_to_dataframe

    input_grid = [
        ["int_col", "float_col", "text_col", "blank_col", "date_col"],
        [10, 1.25, "hello", "", "2024-01-01"],
        [20, 2.5, "world", None, "2024-01-02"],
    ]
    res = grid_to_dataframe(input_grid, parse_strings=False, date_cols=["date_col"])
    labeled = dataframe_to_labeled_grid([str(c) for c in res.df.columns], res.df.values.tolist())
    assert labeled[0] == ["int_col", "float_col", "text_col", "blank_col", "date_col"]
    assert labeled[1][0] == 10
    assert labeled[1][1] == 1.25
    assert labeled[1][2] == "hello"
    assert labeled[1][3] in ("", None)
    assert str(labeled[1][4]).startswith("2024-01-01")
    assert labeled[2][0] == 20
    assert labeled[2][1] == 2.5
    assert labeled[2][2] == "world"
    assert labeled[2][3] in ("", None)
    assert str(labeled[2][4]).startswith("2024-01-02")


def test_numeric_columns_empty_list_is_empty():
    import pandas as pd
    from plugin.scripting.venv.coerce import resolve_columns

    df = pd.DataFrame({"AAPL": [1.0, 2.0], "MSFT": [3.0, 4.0]})
    assert resolve_columns(df, []) == []
    assert resolve_columns(df, numeric=True) == ["AAPL", "MSFT"]


def test_resolve_columns_mixed_frame_numeric_and_explicit():
    import pandas as pd
    from plugin.scripting.venv.coerce import resolve_columns

    df = pd.DataFrame({"num": [1.0], "txt": ["a"]})
    assert resolve_columns(df, numeric=True) == ["num"]
    assert resolve_columns(df) == ["num", "txt"]
    assert resolve_columns(df, ["txt"]) == ["txt"]


def test_numeric_columns_integer_labels_keeps_original_type():
    import pandas as pd
    from plugin.scripting.venv.coerce import resolve_columns

    # Auto numeric column resolution must preserve integer column labels, not stringify them to "0".
    df = pd.DataFrame([[1.0, 2.0], [3.0, 4.0]], columns=[0, 1])
    cols = resolve_columns(df, numeric=True)
    assert cols == [0, 1]
    assert all(isinstance(c, int) for c in cols)
    assert resolve_columns(df, [0]) == [0]


def test_auto_numeric_unknown_column_raises():
    import pandas as pd
    from plugin.scripting.venv.coerce import auto_numeric
    from plugin.scripting.venv.results import HelperError

    df = pd.DataFrame({"a": [1.0]})
    with pytest.raises(HelperError, match="Unknown columns: nope") as exc_info:
        auto_numeric(df, ["nope"])
    assert exc_info.value.code == "UNKNOWN_COLUMN"


def test_resolve_columns_raises_coded_error():
    import pandas as pd
    from plugin.scripting.venv.coerce import resolve_columns
    from plugin.scripting.venv.results import HelperError

    df = pd.DataFrame({"Region": ["N", "S"], "Sales": [10, 20]})
    with pytest.raises(HelperError, match="Unknown columns: Nope") as missing_exc:
        resolve_columns(df, ["Nope"])
    assert missing_exc.value.code == "UNKNOWN_COLUMN"

    with pytest.raises(HelperError, match="Non-numeric columns: Region") as non_num_exc:
        resolve_columns(df, ["Region"], numeric=True)
    assert non_num_exc.value.code == "NON_NUMERIC_COLUMN"


def test_coercers_raise_invalid_param():
    from plugin.scripting.venv.coerce import coerce_int, coerce_str_list
    from plugin.scripting.venv.results import HelperError

    with pytest.raises(HelperError, match="n must be an integer, got 'x'") as int_exc:
        coerce_int("x", name="n")
    assert int_exc.value.code == "INVALID_PARAM"

    with pytest.raises(HelperError, match="m must be a column list, got 5") as list_exc:
        coerce_str_list(5, name="m")
    assert list_exc.value.code == "INVALID_PARAM"


@pytest.mark.parametrize("value", ["9" * 400, "-" + "9" * 400, 10**400, -(10**400)])
def test_coerce_float_rejects_overflow(value):
    from plugin.scripting.venv.coerce import coerce_float
    from plugin.scripting.venv.results import HelperError

    with pytest.raises(HelperError) as exc_info:
        coerce_float(value, name="x")
    assert exc_info.value.code == "INVALID_PARAM"
    assert coerce_float(10**15, name="x") == 1e15


def test_resolve_columns_integer_labels_and_flat_label():
    import pandas as pd
    from plugin.scripting.venv.coerce import date_column, flat_label, resolve_columns

    df = pd.DataFrame([[1.0, "x"], [3.0, "y"]], columns=[0, "date"])
    assert resolve_columns(df, [0], numeric=True) == [0]
    assert resolve_columns(df, ["0"], numeric=True) == [0]
    assert date_column(df) == "date"
    assert flat_label(("Sales", "Q1")) == "Sales / Q1"
    assert flat_label(("Region", None, "")) == "Region"
    assert flat_label("Simple") == "Simple"


def test_coerce_str_list_skips_none():
    from plugin.scripting.venv.coerce import coerce_str_list

    assert coerce_str_list(None) is None
    assert coerce_str_list([None]) == []
    assert coerce_str_list([None, "A"]) == ["A"]
    assert coerce_str_list([1]) == ["1"]


def test_resolve_df_calc_range_uses_address_hint():
    from plugin.scripting.calc_range import CalcRange
    from plugin.scripting.venv.coerce import resolve_df

    res = resolve_df(CalcRange([["a", "b"], [1, 2]], address="Sheet1.A1"))
    assert res.metadata["sheet_hint"] == "Sheet1.A1"
    assert list(res.df.columns) == ["a", "b"]


def test_date_cols_integer_years_are_january_first():
    import pandas as pd
    from plugin.scripting.venv.coerce import grid_to_dataframe

    res = grid_to_dataframe([["HireYear", "Name"], [2019, "a"], [2020, "b"]], date_cols=True)
    df = res.df
    assert df["HireYear"].iloc[0] == pd.Timestamp("2019-01-01")
    assert df["HireYear"].iloc[1] == pd.Timestamp("2020-01-01")
    assert list(df["Name"]) == ["a", "b"]


def test_date_cols_mixed_year_and_serial_stays_serial():
    import pandas as pd
    from plugin.scripting.venv.coerce import grid_to_dataframe

    res = grid_to_dataframe([["Date"], [2019], [45292]], date_cols=True)
    df = res.df
    assert df["Date"].iloc[0] == pd.Timestamp("1905-07-11")
    assert df["Date"].iloc[1] == pd.Timestamp("2024-01-01")


def test_date_cols_zero_is_first_column():
    import pandas as pd
    from plugin.scripting.venv.coerce import grid_to_dataframe

    res = grid_to_dataframe([["Code", "N"], [45292, 1]], date_cols=0, parse_strings=False)
    df = res.df
    assert df["Code"].iloc[0] == pd.Timestamp("2024-01-01")
    assert df["N"].iloc[0] == 1


def test_grid_to_dataframe_copies_a_dataframe():
    import pandas as pd
    from plugin.scripting.venv.coerce import grid_to_dataframe, resolve_df

    orig = pd.DataFrame({"a": [1, 2]})
    res = grid_to_dataframe(orig, header_row=5, parse_strings=False)
    assert res.df.shape == (2, 1)
    assert list(res.df.columns) == ["a"]
    assert res.df.values.tolist() == [[1], [2]]
    res.df.iloc[0, 0] = 9
    assert orig.iloc[0, 0] == 1

    res_resolve = resolve_df(orig)
    assert list(res_resolve.df.columns) == ["a"]
    assert res_resolve.df.values.tolist() == [[1], [2]]


def test_resolve_df_duplicate_columns_have_dtypes():
    import pandas as pd
    from plugin.scripting.venv.coerce import resolve_df

    df = pd.DataFrame([[1, 2], [3, 4]], columns=["a", "a"])
    res = resolve_df(df)
    assert res.metadata["n_cols"] == 2
    assert res.metadata["numeric_cols"] == ["a", "a"]
    assert res.metadata["categorical_cols"] == []
    assert res.metadata["datetime_cols"] == []


def test_coerce_bool_numpy_bool():
    import numpy as np
    from plugin.scripting.venv.coerce import coerce_bool

    assert coerce_bool(np.bool_(True)) is True
    assert coerce_bool(np.bool_(False)) is False
    assert coerce_bool(np.int64(1)) is True
    with pytest.raises(ValueError):
        coerce_bool(np.int64(2))


def test_header_row_and_index_col_out_of_range():
    from plugin.scripting.venv.coerce import grid_to_dataframe

    grid = [["h"], [1]]
    with pytest.raises(ValueError, match=r"header_row 5"):
        grid_to_dataframe(grid, header_row=5)
    with pytest.raises(ValueError, match=r"header_row -1"):
        grid_to_dataframe(grid, header_row=-1)

    res_valid = grid_to_dataframe(grid, header_row=1)
    assert list(res_valid.df.columns) == ["1"]
    assert len(res_valid.df) == 0

    with pytest.raises(ValueError, match=r"index_col 3"):
        grid_to_dataframe(grid, index_col=3)
    with pytest.raises(ValueError, match=r"index_col -1"):
        grid_to_dataframe(grid, index_col=-1)

    empty_res = grid_to_dataframe([], header_row=5, index_col=0)
    assert len(empty_res.df) == 0


def test_parse_strings_parses_text_date_and_number_columns():
    pd = pytest.importorskip("pandas")
    from plugin.scripting.venv.coerce import grid_to_dataframe

    res = grid_to_dataframe([["when", "label"], ["2024-01-05", "a"], ["2024-02-01", "b"]], parse_strings=True)
    df = res.df
    assert pd.api.types.is_datetime64_any_dtype(df["when"])
    assert df["when"].iloc[0] == pd.Timestamp("2024-01-05")
    assert df["label"].tolist() == ["a", "b"]

    df_in = pd.DataFrame({"when": ["2024-01-05", "2024-02-01"], "n": ["1", "2.5"]})
    res_df = grid_to_dataframe(df_in, parse_strings=True)
    assert pd.api.types.is_datetime64_any_dtype(res_df.df["when"])
    assert res_df.df["n"].tolist() == [1.0, 2.5]


@pytest.mark.verification
@given(names=st.lists(st.text(max_size=DEAL_MAX_TOKEN), max_size=DEAL_MAX_SHAPE_DIM))
def test_dedupe_column_names_uniqueness(names: list[str]) -> None:
    deduped = dedupe_column_names(names)
    assert isinstance(deduped, list)
    assert len(deduped) == len(names)
    assert len(set(deduped)) == len(deduped)


def test_coerce_column_types_preserves_bool_with_none() -> None:
    pd = pytest.importorskip("pandas")
    from plugin.scripting.venv.coerce import _coerce_column_types

    df = pd.DataFrame({"flag": pd.Series([True, False, None], dtype=object)})
    out = _coerce_column_types(df, parse_strings=True)
    assert not pd.api.types.is_numeric_dtype(out["flag"])
    assert out["flag"].tolist() == [True, False, None]


def test_duplicate_column_names_do_not_crash_coerce_or_auto_numeric() -> None:
    pd = pytest.importorskip("pandas")
    from plugin.scripting.venv.coerce import _coerce_column_types, auto_numeric

    df = pd.DataFrame(
        [
            ["2024-01-01", "10", 10, 5],
            ["2024-01-02", "20", 5, 5],
            ["2024-01-03", "15", 10, 5],
        ],
        columns=["d", "d", "v", "v"],
    )
    out = _coerce_column_types(df, date_cols=[0], parse_strings=True)
    assert pd.api.types.is_datetime64_any_dtype(out.iloc[:, 0])
    assert out.iloc[:, 1].tolist() == [10, 20, 15]

    kept = auto_numeric(out, None)
    assert kept == ["d", "v", "v"]


def test_parse_date_column_past_2262_falls_back_to_nat() -> None:
    pd = pytest.importorskip("pandas")
    from plugin.scripting.venv.coerce import parse_date_column

    out_str = parse_date_column(pd.Series(["2500-01-01", "2024-01-01"], dtype=object))
    assert str(out_str.dtype) == "datetime64[ns]"
    assert pd.isna(out_str.iloc[0])
    assert out_str.iloc[1] == pd.Timestamp("2024-01-01")

    out_serial = parse_date_column(pd.Series([2958465, 45000]))
    assert str(out_serial.dtype) == "datetime64[ns]"
    assert pd.isna(out_serial.iloc[0])
    assert pd.notna(out_serial.iloc[1])

    out_dt = parse_date_column(pd.Series(["2500-01-01", "2024-01-01"]).astype("datetime64[s]"))
    assert str(out_dt.dtype) == "datetime64[ns]"
    assert pd.isna(out_dt.iloc[0])
    assert out_dt.iloc[1] == pd.Timestamp("2024-01-01")


def test_grid_to_dataframe_mixed_timezone_strings_stay_text() -> None:
    pd = pytest.importorskip("pandas")
    from plugin.scripting.venv.coerce import grid_to_dataframe

    mixed = grid_to_dataframe(
        [["ts"], ["2024-01-01 10:00+01:00"], ["2024-01-01 10:00+02:00"]],
        parse_strings=True,
    )
    assert not pd.api.types.is_datetime64_any_dtype(mixed.df["ts"].dtype)
    assert mixed.df["ts"].tolist() == ["2024-01-01 10:00+01:00", "2024-01-01 10:00+02:00"]

    uniform = grid_to_dataframe(
        [["ts"], ["2024-01-01 10:00+01:00"], ["2024-01-02 10:00+01:00"]],
        parse_strings=True,
    )
    assert pd.api.types.is_datetime64_any_dtype(uniform.df["ts"].dtype)

    naive = grid_to_dataframe(
        [["ts"], ["2024-01-01"], ["2024-01-02"]],
        parse_strings=True,
    )
    assert pd.api.types.is_datetime64_any_dtype(naive.df["ts"].dtype)
