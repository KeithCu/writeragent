# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for CalcRange / labeled-table handoff contract."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from plugin.calc.calc_addin_data import pack_calc_data_for_wire
from plugin.scripting.calc_range import (
    CalcRange,
    dataframe_to_labeled_grid,
    ensure_rectangular_2d,
    materialize_inputs,
    pack_calc_range_envelope,
    result_to_calc_grid,
)
from plugin.scripting.payload_codec import PAYLOAD_DATAFRAME, is_calc_range_payload
from plugin.scripting.venv.coerce import grid_to_dataframe
from tests.harness.strip_bundle import requires_asserts


def test_calc_range_preserves_row_and_column_orientation():
    row = CalcRange([[1, 2, 3]])
    col = CalcRange([[1], [2], [3]])
    assert row.shape == (1, 3)
    assert col.shape == (3, 1)
    assert list(row) == [[1, 2, 3]]
    assert list(col) == [[1], [2], [3]]


def test_to_pandas_header_row_none_and_duplicates():
    grid = [["A", "A", ""], [1, 2, 3]]
    df = CalcRange(grid).to_pandas(header_row=0)
    assert list(df.columns) == ["A", "A_1", "column"]
    collided = [["a", "a", "a_1"], [1, 2, 3]]
    df_collided = CalcRange(collided).to_pandas(header_row=0)
    assert list(df_collided.columns) == ["a", "a_1", "a_1_1"]
    assert len(set(df_collided.columns)) == 3
    df2 = CalcRange(grid).to_pandas(header_row=None)
    assert list(df2.columns) == ["col_0", "col_1", "col_2"]
    assert len(df2) == 2


def test_to_pandas_keeps_text_without_parse_strings():
    grid = [["Zip", "Amt"], ["00123", "$1,200.50"]]
    df = CalcRange(grid).to_pandas(header_row=0, parse_strings=False)
    assert df.loc[0, "Zip"] == "00123"
    assert df.loc[0, "Amt"] == "$1,200.50"
    df_parsed = CalcRange(grid).to_pandas(header_row=0, parse_strings=True)
    assert df_parsed.loc[0, "Amt"] == pytest.approx(1200.50)


def test_to_pandas_index_col():
    grid = [["id", "v"], ["a", 1], ["b", 2]]
    df = CalcRange(grid).to_pandas(header_row=0, index_col=0)
    assert list(df.index) == ["a", "b"]
    assert list(df.columns) == ["v"]


def test_numpy_interop_via_array_protocol():
    import numpy as np

    rng = CalcRange([[1.0], [2.0], [3.0]])
    assert float(np.mean(rng)) == pytest.approx(2.0)
    assert rng.to_numpy().shape == (3, 1)


def test_wire_roundtrip_materialize_inputs():
    wire = pack_calc_data_for_wire([["H1", "H2"], [1, 2]], address="Sheet1.A1:B2")
    assert is_calc_range_payload(wire)
    inputs = materialize_inputs(wire)
    assert len(inputs) == 1
    assert inputs[0].address == "Sheet1.A1:B2"
    assert inputs[0].values == [["H1", "H2"], [1, 2]]


def test_materialize_inner_grid_uses_split_grid_decoder():
    from plugin.scripting.payload_codec import host_pack_data

    numeric_grid = [[1.5, 2.5], [3.5, 4.5]]
    num_wire = host_pack_data(numeric_grid, force="always")
    assert CalcRange(num_wire).values == CalcRange(numeric_grid).values

    mixed_grid = [[1.5, "alpha"], [2.5, "beta"]]
    mixed_wire = host_pack_data(mixed_grid, force="always")
    assert CalcRange(mixed_wire).values == CalcRange(mixed_grid).values


@pytest.mark.parametrize(
    "wire, expected",
    [
        pytest.param([5, [[1, 2]]], [((1, 1), [[5]]), ((1, 2), [[1, 2]])], id="scalar_then_row_range"),
        pytest.param([[[1, 2]], 5], [((1, 2), [[1, 2]]), ((1, 1), [[5]])], id="row_range_then_scalar"),
        pytest.param([5, 6], [((1, 1), [[5]]), ((1, 1), [[6]])], id="two_scalars"),
        pytest.param(["a", [[1]]], [((1, 1), [["a"]]), ((1, 1), [[1]])], id="text_then_range"),
        pytest.param([[[1, 2, 3]], [[4, 5, 6]]], [((1, 3), [[1, 2, 3]]), ((1, 3), [[4, 5, 6]])], id="two_row_ranges"),
        pytest.param([[[1, 2]], [[3], [4]]], [((1, 2), [[1, 2]]), ((2, 1), [[3], [4]])], id="row_and_column_ranges"),
        pytest.param([[1], [2], [3]], [((3, 1), [[1], [2], [3]])], id="column_range"),
        pytest.param([[1, 2, 3]], [((1, 3), [[1, 2, 3]])], id="row_range"),
        pytest.param([[1, 2], [3, 4]], [((2, 2), [[1, 2], [3, 4]])], id="block"),
        pytest.param([[[1, 2], [3, 4]]], [((2, 2), [[1, 2], [3, 4]])], id="one_grid_in_list"),
    ],
)
def test_materialize_inputs_one_input_per_formula_argument(wire, expected):
    inputs = materialize_inputs(wire)
    assert [(r.shape, r.values) for r in inputs] == expected


def test_dataframe_egress_includes_header_row():
    envelope = {
        "__wa_payload__": PAYLOAD_DATAFRAME,
        "columns": ["A", "B"],
        "data": [[1, 2], [3, 4]],
    }
    grid = result_to_calc_grid(envelope)
    assert grid == [["A", "B"], [1, 2], [3, 4]]
    assert dataframe_to_labeled_grid(["X"], [[9]]) == [["X"], [9]]


def test_result_to_calc_grid_ndarray_body_is_data():
    """A leftover ndarray body is the grid, not an empty body under the header."""
    np = pytest.importorskip("numpy")
    envelope = {
        "__wa_payload__": PAYLOAD_DATAFRAME,
        "columns": ["a", "b"],
        "data": np.array([[1.0, 2.0], [3.0, 4.0]]),
    }
    assert result_to_calc_grid(envelope) == [["a", "b"], [1.0, 2.0], [3.0, 4.0]]
    bare = result_to_calc_grid(np.arange(3))
    assert bare == [0, 1, 2]


def test_dataframe_to_labeled_grid_zero_row_is_header_only():
    """0-row DataFrame envelope spills the header row only — not an error and not a new payload kind."""
    assert dataframe_to_labeled_grid(["A", "B"], []) == [["A", "B"]]
    assert dataframe_to_labeled_grid(["A", "B"], None) == [["A", "B"]]
    envelope = {"__wa_payload__": PAYLOAD_DATAFRAME, "columns": ["A", "B"], "data": []}
    assert result_to_calc_grid(envelope) == [["A", "B"]]


def test_grid_to_dataframe_header_row_none():
    result = grid_to_dataframe([[1, 2], [3, 4]], header_row=None)
    assert list(result.df.columns) == ["col_0", "col_1"]
    assert len(result.df) == 2


def test_to_pandas_date_cols_explicit_and_detected():
    import pandas as pd

    # 46242.0 is 2026-08-08 under 1899-12-30 NullDate
    grid = [["Date", "Amount", "OrderDate"], [46242.0, 100.0, "2026-08-08"], [46243.0, 200.0, "2026-08-09"]]
    rng = CalcRange(grid)

    # 1. date_cols=True auto-detects date-like column names
    df = rng.to_pandas(date_cols=True)
    assert pd.api.types.is_datetime64_any_dtype(df["Date"])
    assert df.loc[0, "Date"] == pd.Timestamp("2026-08-08")
    assert pd.api.types.is_datetime64_any_dtype(df["OrderDate"])
    assert df.loc[0, "OrderDate"] == pd.Timestamp("2026-08-08")
    assert df.loc[0, "Amount"] == 100.0

    # 2. Specific column list or scalar by name or index
    df2 = rng.to_pandas(date_cols="Date")
    assert pd.api.types.is_datetime64_any_dtype(df2["Date"])
    assert df2.loc[0, "Date"] == pd.Timestamp("2026-08-08")
    assert df2.loc[0, "OrderDate"] == "2026-08-08"

    # Index 2 (OrderDate) as scalar integer
    df3 = rng.to_pandas(date_cols=2)
    assert pd.api.types.is_datetime64_any_dtype(df3["OrderDate"])
    assert df3.loc[0, "OrderDate"] == pd.Timestamp("2026-08-08")
    # Date was not specified -> stays float
    assert df3.loc[0, "Date"] == 46242.0

    # 3. Custom date_origin (e.g. 1904-01-01)
    # Under 1904-01-01, day 0 is 1904-01-01, day 1 is 1904-01-02
    grid_1904 = [["Date"], [1.0]]
    df_1904 = CalcRange(grid_1904).to_pandas(date_cols=True, date_origin="1904-01-01")
    assert df_1904.loc[0, "Date"] == pd.Timestamp("1904-01-02")


def test_calc_range_1x1_arithmetic_and_scalar_returns():
    data = CalcRange([[2]])
    assert data + 3 == 5
    assert 3 + data == 5
    assert sum([data]) == 2
    assert data * 4 == 8
    assert 4 * data == 8
    assert data - 1 == 1
    assert 10 - data == 8
    assert data / 2 == 1.0
    assert 10 / data == 5.0
    assert data // 2 == 1
    assert 5 // data == 2
    assert data % 2 == 0
    assert 5 % data == 1
    assert data ** 3 == 8
    assert 3 ** data == 9
    assert -data == -2
    assert +data == 2
    assert abs(data) == 2


def test_calc_range_1x1_scalar_conversions_and_formatting():
    import math

    data = CalcRange([[2.5]])
    assert float(data) == 2.5
    assert int(data) == 2
    assert round(data) == 2
    assert round(CalcRange([[2.567]]), 2) == 2.57
    assert math.trunc(data) == 2
    assert math.floor(data) == 2
    assert math.ceil(data) == 3
    assert f"{data:.2f}" == "2.50"
    assert str(data) == "2.5"


def test_calc_range_1x1_comparisons_and_hash():
    d1 = CalcRange([[2]])
    d2 = CalcRange([[2]])
    d3 = CalcRange([[5]])

    assert d1 == 2
    assert 2 == d1
    assert d1 == d2
    assert d1 != 3
    assert d1 != d3
    assert d1 < 3
    assert d1 < d3
    assert d1 <= 2
    assert d1 <= d2
    assert d3 > 2
    assert d3 > d1
    assert d3 >= 5
    assert d3 >= d1
    assert CalcRange.__hash__ is None


def test_calc_range_1x1_string_and_blank():
    s = CalcRange([["hello"]])
    assert s + " world" == "hello world"
    assert "say " + s == "say hello"
    assert s * 2 == "hellohello"
    assert 2 * s == "hellohello"
    assert str(s) == "hello"

    blank = CalcRange([[None]])
    import math

    assert math.isnan(blank + 3)
    assert math.isnan(3 + blank)
    with pytest.raises(TypeError):
        _ = float(blank)
    with pytest.raises(TypeError):
        _ = int(blank)


def test_calc_range_bool_protocol():
    assert bool(CalcRange([[1]])) is True
    assert bool(CalcRange([[0]])) is False
    assert bool(CalcRange([[None]])) is False
    assert bool(CalcRange([["hello"]])) is True
    assert bool(CalcRange([[""]])) is False
    assert bool(CalcRange([])) is False

    multi = CalcRange([[1, 2], [3, 4]])
    with pytest.raises(ValueError, match="ambiguous"):
        _ = bool(multi)


def test_calc_range_chaining_two_ranges():
    r1 = CalcRange([[2]])
    r2 = CalcRange([[3]])
    assert r1 + r2 == 5
    assert r1 * r2 == 6
    assert r2 - r1 == 1


def test_calc_range_multi_cell_arithmetic_broadcasting():
    import numpy as np

    multi = CalcRange([[1, 2], [3, 4]])
    res = multi + 10
    assert isinstance(res, np.ndarray)
    assert res.tolist() == [[11, 12], [13, 14]]

    res2 = 10 + multi
    assert isinstance(res2, np.ndarray)
    assert res2.tolist() == [[11, 12], [13, 14]]

    # 1x1 + multi
    single = CalcRange([[5]])
    res3 = single + multi
    assert isinstance(res3, np.ndarray)
    assert res3.tolist() == [[6, 7], [8, 9]]


def test_calc_range_preserves_attributes_on_1x1():
    r = CalcRange([[42]], address="Sheet1.A1")
    assert r.values == [[42]]
    assert r.shape == (1, 1)
    assert r.nrows == 1
    assert r.ncols == 1
    assert r.address == "Sheet1.A1"
    assert r.to_numpy().shape == (1, 1)
    assert r.to_pandas().shape == (0, 1)  # 1 row as header
    assert r.to_pandas(header_row=None).shape == (1, 1)


def test_calc_range_no_numpy_fallback():
    from unittest.mock import patch

    # 1x1 arithmetic is pure stdlib and never calls to_numpy
    single = CalcRange([[7]])
    with patch.object(CalcRange, "to_numpy", side_effect=ImportError("No module named numpy")):
        assert single + 3 == 10
        assert 10 - single == 3
        assert single * 2 == 14
        assert single == 7

    # Multi-cell arithmetic requires NumPy and cleanly raises TypeError when absent
    multi = CalcRange([[1, 2], [3, 4]])
    with patch.object(CalcRange, "to_numpy", side_effect=ImportError("No module named numpy")):
        with pytest.raises(TypeError, match="Multi-cell arithmetic requires NumPy"):
            _ = multi + 10
        with pytest.raises(TypeError, match="Multi-cell arithmetic requires NumPy"):
            _ = -multi
        with pytest.raises(TypeError, match="Multi-cell arithmetic requires NumPy"):
            _ = multi == 10


def test_tall_sheet_materialize_and_arithmetic_do_not_precontract():
    """A column past SHAPE_DIM is a Calc range. Deal must not assert."""
    from plugin.framework.deal_shim import DEAL_MAX_SHAPE_DIM

    rows = [[i] for i in range(DEAL_MAX_SHAPE_DIM + 1)]
    ranges = materialize_inputs(rows)
    assert len(ranges) == 1
    assert ranges[0].shape == (DEAL_MAX_SHAPE_DIM + 1, 1)
    labeled = dataframe_to_labeled_grid(["n" * 80], rows)
    assert labeled[0] == ["n" * 80]
    assert labeled[1:] == rows
    assert len(labeled) == DEAL_MAX_SHAPE_DIM + 2
    res = CalcRange(rows) + 1
    assert res.shape == (DEAL_MAX_SHAPE_DIM + 1, 1)


def test_calc_range_init_from_ndarray_and_dataframe():
    """CalcRange initialized from ndarray or DataFrame must preserve shape and values."""
    np = pytest.importorskip("numpy")
    pd = pytest.importorskip("pandas")

    arr = np.array([[10, 20], [30, 40]])
    cr = CalcRange(arr)
    assert cr.shape == (2, 2)
    assert cr.values == [[10, 20], [30, 40]]

    df = pd.DataFrame({"col1": [1, 2], "col2": [3, 4]})
    cr_df = CalcRange(df)
    assert cr_df.shape == (2, 2)
    assert cr_df.values == [[1, 3], [2, 4]]


def test_ensure_rectangular_2d_non_sequence_row():
    """Non-sequence row items (e.g. int) become a single cell [row] instead of raising TypeError."""

    assert ensure_rectangular_2d([[1, 2], 3]) == [[1, 2], [3, None]]
    assert ensure_rectangular_2d([[1, 2], 3, [4, 5, 6]]) == [[1, 2, None], [3, None, None], [4, 5, 6]]


def test_array_protocol_copy_parameter():
    """np.array(CalcRange, copy=...) must support copy=True and copy=None without error."""
    np = pytest.importorskip("numpy")
    cr = CalcRange([[1, 2], [3, 4]])
    arr_copy = np.array(cr, copy=True)
    assert arr_copy.shape == (2, 2)
    arr_none = np.array(cr, copy=None)
    assert arr_none.shape == (2, 2)


def test_to_numpy_no_unwanted_string_or_bool_coercion():
    """to_numpy() uses float64 only when cells are real numbers/None; strings and bools stay object array."""
    np = pytest.importorskip("numpy")

    # String numbers must remain strings in an object array, not coerced to float
    cr_str = CalcRange([["1.5"]])
    arr_str = cr_str.to_numpy()
    assert arr_str.dtype == object
    assert arr_str[0, 0] == "1.5"

    # Booleans must remain booleans in an object array, not coerced to float 1.0
    cr_bool = CalcRange([[True]])
    arr_bool = cr_bool.to_numpy()
    assert arr_bool.dtype == object
    assert arr_bool[0, 0] is True

    # Numeric and None cells become float64 with nan
    cr_num = CalcRange([[1, None, 2.5]])
    arr_num = cr_num.to_numpy()
    assert arr_num.dtype == np.float64
    assert arr_num[0, 0] == 1.0
    assert np.isnan(arr_num[0, 1])
    assert arr_num[0, 2] == 2.5


def test_calc_range_1x1_none_arithmetic_produces_nan():
    """1x1 None arithmetic produces nan matching multi-cell behavior, while preserving equality."""
    import math

    blank = CalcRange([[None]])
    assert math.isnan(blank + 10)
    assert math.isnan(10 + blank)
    assert math.isnan(blank - 5)
    assert math.isnan(5 - blank)
    assert math.isnan(blank * 2)
    assert math.isnan(2 * blank)
    assert math.isnan(blank / 2)
    assert math.isnan(2 / blank)
    assert math.isnan(-blank)

    # Equality checks with None are preserved
    assert (blank == None) is True  # noqa: E711
    assert (blank != None) is False  # noqa: E711
    assert (blank == 5) is False
    assert (blank != 5) is True


def test_empty_calc_range_to_numpy_matches_shape():
    """A 0-row range is shape (0, 0). np.array([]) would be (0,)."""
    import numpy as np

    empty = CalcRange([])
    assert empty.shape == (0, 0)
    assert empty.to_numpy().shape == (0, 0)
    assert empty.to_numpy(dtype=object).shape == (0, 0)
    assert empty.to_numpy().dtype == np.float64


def test_materialize_calc_range_split_grid_inner():
    """CalcRange.__init__ materializes. The wrapper must not unpack first."""
    from plugin.scripting.calc_range import materialize_calc_range, pack_calc_range_envelope
    from plugin.scripting.payload_codec import host_pack_data

    grid = [[1, 2], [3, 4]]
    wire = pack_calc_range_envelope(
        grid,
        address="  Sheet1.A1  ",
    )
    wire["data"] = host_pack_data(wire["data"], force="always")
    rng = materialize_calc_range(wire)
    assert rng.values == [[1, 2], [3, 4]]
    assert rng.address == "Sheet1.A1"
    bare = materialize_calc_range(host_pack_data(grid, force="always"))
    assert bare.values == [[1, 2], [3, 4]]
    assert bare.address is None


def test_materialize_calc_range_address_strip():
    """materialize_calc_range strips whitespace from address hints."""
    from plugin.scripting.calc_range import materialize_calc_range, pack_calc_range_envelope

    r1 = materialize_calc_range(pack_calc_range_envelope([[1]], address="  Sheet1.A1  "))
    assert r1.address == "Sheet1.A1"
    r2 = materialize_calc_range(pack_calc_range_envelope([[1]], address="   "))
    assert r2.address is None


def test_to_numpy_explicit_dtype_does_not_rewrite_blanks():
    np = pytest.importorskip("numpy")

    # CalcRange([[1, None]]).to_numpy() is float64, cell 0 is 1.0, cell 1 is NaN.
    arr_default = CalcRange([[1, None]]).to_numpy()
    assert arr_default.dtype == np.float64
    assert arr_default[0, 0] == 1.0
    assert np.isnan(arr_default[0, 1])

    # .to_numpy(dtype=object) is object, cell 0 is 1, cell 1 is None.
    arr_obj = CalcRange([[1, None]]).to_numpy(dtype=object)
    assert arr_obj.dtype == object
    assert arr_obj[0, 0] == 1
    assert arr_obj[0, 1] is None

    # np.array(CalcRange([[1, None]]), dtype=object) cell 1 is None.
    arr_np_obj = np.array(CalcRange([[1, None]]), dtype=object)
    assert arr_np_obj[0, 1] is None

    # CalcRange([[True, None]]).to_numpy(dtype=bool).tolist() is [[True, False]] and dtype.kind == "b".
    arr_bool = CalcRange([[True, None]]).to_numpy(dtype=bool)
    assert arr_bool.tolist() == [[True, False]]
    assert arr_bool.dtype.kind == "b"

    # .to_numpy(dtype=float) on [[1, None]] is float64 with NaN in cell 1.
    arr_float = CalcRange([[1, None]]).to_numpy(dtype=float)
    assert arr_float.dtype == np.float64
    assert np.isnan(arr_float[0, 1])

    # .to_numpy(dtype=int) on [[1, None]] raises TypeError.
    with pytest.raises(TypeError):
        CalcRange([[1, None]]).to_numpy(dtype=int)

    # CalcRange([[1, 2]]).to_numpy(dtype=int) is an integer dtype (np.issubdtype(..., np.integer)) and .tolist() is [[1, 2]].
    arr_int = CalcRange([[1, 2]]).to_numpy(dtype=int)
    assert np.issubdtype(arr_int.dtype, np.integer)
    assert arr_int.tolist() == [[1, 2]]

    # CalcRange([[1, None, "a"]]).to_numpy() and .to_numpy(dtype=object) are both object, cell 1 is None, cell 2 is "a".
    arr_mixed_default = CalcRange([[1, None, "a"]]).to_numpy()
    assert arr_mixed_default.dtype == object
    assert arr_mixed_default[0, 1] is None
    assert arr_mixed_default[0, 2] == "a"
    arr_mixed_obj = CalcRange([[1, None, "a"]]).to_numpy(dtype=object)
    assert arr_mixed_obj.dtype == object
    assert arr_mixed_obj[0, 1] is None
    assert arr_mixed_obj[0, 2] == "a"


def test_multi_cell_arithmetic_propagates_to_numpy_errors():
    from unittest.mock import patch

    with patch.object(CalcRange, "to_numpy", side_effect=ValueError("boom")):
        with pytest.raises(ValueError, match="boom"):
            _ = CalcRange([[1, 2], [3, 4]]) + 1
        with pytest.raises(ValueError, match="boom"):
            _ = -(CalcRange([[1, 2], [3, 4]]))
        with pytest.raises(ValueError, match="boom"):
            _ = CalcRange([[5]]) + CalcRange([[1, 2], [3, 4]])


def test_calc_range_accepts_pandas_frame_and_series_only():
    pd = pytest.importorskip("pandas")

    # CalcRange(pd.Series([1, 2, 3])).values == [[1, 2, 3]] (one row).
    assert CalcRange(pd.Series([1, 2, 3])).values == [[1, 2, 3]]

    # A DataFrame subclass SubFrame(pd.DataFrame) of {"a": [1, 2], "b": [3, 4]} materializes to [[1, 3], [2, 4]].
    class SubFrame(pd.DataFrame):
        pass

    sf = SubFrame({"a": [1, 2], "b": [3, 4]})
    assert CalcRange(sf).values == [[1, 3], [2, 4]]

    # A DataFrame subclass whose to_numpy raises RuntimeError("boom") makes CalcRange(...) raise RuntimeError matching boom.
    class BrokenFrame(pd.DataFrame):
        def to_numpy(self, *args, **kwargs):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        CalcRange(BrokenFrame({"a": [1]}))

    # A class NotPandas with to_numpy returning [[9, 9]] materializes to shape (1, 1) and values[0][0] is that instance.
    class NotPandas:
        def to_numpy(self):
            return [[9, 9]]

    np_instance = NotPandas()
    cr_not_pd = CalcRange(np_instance)
    assert cr_not_pd.shape == (1, 1)
    assert cr_not_pd.values[0][0] is np_instance


@requires_asserts
def test_materialize_calc_range_shape_assertion():
    """materialize_calc_range validates envelope shape against actual grid dimensions."""
    from plugin.scripting.calc_range import materialize_calc_range, pack_calc_range_envelope

    env = pack_calc_range_envelope([[1, 2], [3, 4]])
    cr = materialize_calc_range(env)
    assert cr.shape == (2, 2)

    # Mismatched shape in wire raises AssertionError
    bad_env = dict(env)
    bad_env["shape"] = [3, 2]
    with pytest.raises(AssertionError):
        materialize_calc_range(bad_env)


def test_result_to_calc_grid_total_egress():
    """result_to_calc_grid handles dataframe with None body, iterables, and scalars."""

    # DataFrame payload with None body -> header row only
    df_wire = {
        "__wa_payload__": "dataframe",
        "columns": ["colA", "colB"],
        "data": None,
    }
    assert result_to_calc_grid(df_wire) == [["colA", "colB"]]

    # Generator / set -> list
    gen = (x * 2 for x in [1, 2, 3])
    assert result_to_calc_grid(gen) == [2, 4, 6]
    assert sorted(result_to_calc_grid({3, 1, 2})) == [1, 2, 3]

    # Scalars stay unchanged
    assert result_to_calc_grid(42) == 42
    assert result_to_calc_grid("text") == "text"
    assert result_to_calc_grid(None) is None




def test_whole_number_cells_arrive_as_int():
    import operator

    import numpy as np

    from plugin.scripting.calc_range import materialize_calc_range, pack_calc_range_envelope

    data = materialize_calc_range(pack_calc_range_envelope(10.0, address="Sheet1.A1"))
    assert type(data.values[0][0]) is int and operator.index(data) == 10
    whole = materialize_calc_range(pack_calc_range_envelope([[1.0], [2.0], [None], ["x"]]))
    assert whole.values == [[1], [2], [None], ["x"]] and type(whole.values[0][0]) is int
    ints = materialize_calc_range(pack_calc_range_envelope([[1.0, 2.0], [3.0, 4.0]]))
    assert ints.to_numpy().dtype == np.int64
    mixed = materialize_calc_range(pack_calc_range_envelope([[1.0, 2.5]]))
    assert all(type(c) is float for c in mixed.values[0]) and mixed.to_numpy().dtype == np.float64
    sp = pytest.importorskip("sympy")
    assert sp.prime(data) == 29


@pytest.fixture(autouse=True)
def _require_pandas_and_numpy(request: pytest.FixtureRequest) -> None:
    # Host-side calc_range helpers are NumPy-free (calc_range.py:11); keep their
    # verification tests running without pandas or numpy.
    if request.function in {
        test_ensure_rectangular_2d_invariants,
        test_ensure_rectangular_2d_string_row_is_one_cell,
        test_calc_range_packing_contracts,
    }:
        return
    pytest.importorskip("pandas")
    pytest.importorskip("numpy")


@pytest.mark.verification
@given(grid=st.one_of(
    st.none(),
    st.integers(),
    st.text(),
    st.lists(st.integers()),
    st.lists(st.lists(st.integers())),
))
def test_ensure_rectangular_2d_invariants(grid) -> None:
    res = ensure_rectangular_2d(grid)
    assert isinstance(res, list)
    if res:
        first_len = len(res[0])
        for row in res:
            assert isinstance(row, list)
            assert len(row) == first_len


@pytest.mark.verification
def test_ensure_rectangular_2d_string_row_is_one_cell() -> None:
    """A string row is a cell, not a sequence of characters."""
    assert ensure_rectangular_2d([["a", "b"], "cd"]) == [["a", "b"], ["cd", None]]
    assert ensure_rectangular_2d([["a", "b"], b"cd"]) == [["a", "b"], [b"cd", None]]
    assert ensure_rectangular_2d(["ab", "cd"]) == [["ab", "cd"]]


@pytest.mark.verification
@given(raw_val=st.one_of(st.lists(st.integers()), st.lists(st.lists(st.integers()))))
def test_calc_range_packing_contracts(raw_val) -> None:
    envelope = pack_calc_range_envelope(raw_val, address="A1")
    assert is_calc_range_payload(envelope) is True

    cr = CalcRange(raw_val, address="A1")
    assert isinstance(cr.values, list)
    assert cr.nrows == len(cr.values)
    if cr.values:
        assert cr.ncols == len(cr.values[0])
    assert cr.shape == (cr.nrows, cr.ncols)


def test_pandas_frame_subclass_is_found_through_the_mro():
    from plugin.scripting.calc_range import is_pandas_frame_or_series

    frame = type("DataFrame", (), {"__module__": "pandas.core.frame"})
    user_frame = type("MyFrame", (frame,), {"__module__": "user_code"})
    lookalike = type("DataFrame", (), {"__module__": "pandasish"})

    assert is_pandas_frame_or_series(user_frame())
    assert not is_pandas_frame_or_series(lookalike())


def test_empty_1d_ndarray_is_empty_range() -> None:
    np = pytest.importorskip("numpy")
    assert CalcRange(np.array([])).shape == (0, 0)


def test_to_numpy_ints_past_int64_use_float64() -> None:
    np = pytest.importorskip("numpy")
    arr = CalcRange([[2**70, 1]]).to_numpy()
    assert arr.dtype == np.float64
    assert arr[0, 0] == float(2**70)

    neg = CalcRange([[-(2**70), 1]]).to_numpy()
    assert neg.dtype == np.float64
    assert neg[0, 0] == float(-(2**70))

    edge = CalcRange([[-(2**63), 2**63 - 1]]).to_numpy()
    assert edge.dtype == np.int64
