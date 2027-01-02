# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Tests for payload_codec (host stdlib / child NumPy wire format).

Sections: policy threshold, host pack/unpack, child pack/unpack, round-trips, NaN/missing,
realistic Calc-shaped grids (rectangular 2D). Uneven row lengths raise on split_grid;
the small list path returns them unchanged.
"""

from __future__ import annotations

import array
import math
import sys
from collections import namedtuple
from collections.abc import Callable
from decimal import Decimal
from unittest.mock import patch

import pytest

from plugin.framework.deal_shim import DEAL_MAX_COL_INDEX, DEAL_MAX_ROW_INDEX
from plugin.scripting import payload_codec
from plugin.scripting.calc_range import materialize_inputs
from plugin.scripting.payload_codec import (
    BINARY_MIN_CELLS,
    PAYLOAD_CALC_RANGE,
    PAYLOAD_DATAFRAME,
    PAYLOAD_IMAGE,
    PAYLOAD_MULTI_DATA,
    PAYLOAD_SPLIT_GRID,
    _is_numeric_coercible_impl,
    child_pack_result,
    child_unpack_split_grid,
    describe_wire_value,
    find_image_payloads,
    host_pack_data,
    host_pack_split_grid,
    host_unpack_data,
    host_unpack_split_grid,
    is_dataframe_payload,
    is_image_payload,
    is_multi_data,
    is_numeric_grid,
    is_only_image_payloads,
    is_split_grid,
    pack_dataframe_envelope,
    pack_image_envelope,
    pack_multi_data_envelope,
    should_use_binary_envelope,
    strip_image_payloads,
    wire_cell_count,
)
from tests.harness.import_guards import assert_no_toplevel_import
from tests.scripting.payload_codec_test_support import (
    MIXED_LABEL_GRID,
    MIXED_WITH_ZIP,
    NUMERIC_4X4,
    NUMERIC_AT_THRESHOLD,
    NUMERIC_BELOW_THRESHOLD,
    pickle5_roundtrip,
    rect_shape_for_cell_count,
)
from tests.scripting.serialization_ab_support import cython_accelerator_context


def test_host_module_does_not_import_numpy_at_module_level():
    """Host path must stay NumPy-free at import time (ABI / LO embedded Python)."""
    assert_no_toplevel_import(payload_codec, ("numpy",))


@pytest.mark.parametrize(
    ("ncells", "force", "expected"),
    [
        (BINARY_MIN_CELLS - 1, "auto", False),
        (BINARY_MIN_CELLS, "auto", True),
        (BINARY_MIN_CELLS - 1, "never", False),
        (BINARY_MIN_CELLS - 1, "always", True),
    ],
)
def test_should_use_binary_envelope_boundary(ncells: int, force: str, expected: bool) -> None:
    """Default policy: below BINARY_MIN_CELLS uses nested lists; at/above uses split_grid when force=auto."""
    rows, cols = rect_shape_for_cell_count(ncells)
    shape = (rows, cols)
    assert should_use_binary_envelope(shape, force=force) is expected


def test_should_use_binary_envelope_1d_boundary() -> None:
    assert should_use_binary_envelope((BINARY_MIN_CELLS - 1,), force="auto") is False
    assert should_use_binary_envelope((BINARY_MIN_CELLS,), force="auto") is True


def test_host_pack_auto_uses_split_grid_for_large_rect():
    """Auto policy uses split_grid when cell count >= BINARY_MIN_CELLS."""
    grid = NUMERIC_AT_THRESHOLD
    wire = host_pack_data(grid, force="auto")
    assert isinstance(wire, dict)
    assert wire["__wa_payload__"] == PAYLOAD_SPLIT_GRID
    rows, cols = rect_shape_for_cell_count(BINARY_MIN_CELLS)
    assert wire["shape"] == [rows, cols]


def test_host_pack_auto_uses_list_for_3x3():
    grid = [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0], [7.0, 8.0, 9.0]]
    wire = host_pack_data(grid, force="auto")
    assert isinstance(wire, list)
    assert wire[0][0] == 1.0


def test_round_trip_host_split_grid_child_ndarray():
    np = pytest.importorskip("numpy")
    grid = [[1.0, 2.0], [3.0, 4.0], [5.0, 6.0], [7.0, 8.0]]
    wire = host_pack_data(grid, force="always")
    assert wire["__wa_payload__"] == PAYLOAD_SPLIT_GRID
    arr = child_unpack_split_grid(wire)
    assert isinstance(arr, np.ndarray)
    assert not isinstance(arr, list)  # perf sentinel: pure-numeric split_grid must not regress to list materialization
    assert arr.shape == (4, 2)
    assert arr[0, 0] == pytest.approx(1.0)
    assert arr[3, 1] == pytest.approx(8.0)


def test_round_trip_child_split_grid_host_list():
    np = pytest.importorskip("numpy")
    arr = np.arange(12, dtype=np.float64).reshape(3, 4)
    wire = child_pack_result(arr, force="always")
    assert wire["__wa_payload__"] == PAYLOAD_SPLIT_GRID
    back = host_unpack_data(wire)
    assert len(back) == 3
    assert len(back[0]) == 4
    assert back[0][0] == pytest.approx(0.0)
    assert back[2][3] == pytest.approx(11.0)


def test_uniform_unpack_uses_full_column_kinds_on_wire():
    """Fast decode path must not require a shortened wire tag; column_kinds stays per-column."""
    from plugin.scripting.payload_codec import _uniform_column_kind, envelope_column_kinds

    grid = [[100, 541], [101, 547], [102, 557], [103, 563], [104, 569], [105, 571], [106, 577]]
    wire = host_pack_data(grid, force="always")
    assert wire["column_kinds"] == ["int", "int"]
    assert "uniform_column_kind" not in wire
    assert _uniform_column_kind(envelope_column_kinds(wire, ncols=2)) == "int"


def test_host_unpack_restores_integer_grid():
    grid = [[100, 541], [101, 547], [102, 557], [103, 563], [104, 569], [105, 571], [106, 577]]
    wire = host_pack_data(grid, force="always")
    assert wire["dtype"] == "float64"
    assert wire["column_kinds"] == ["int", "int"]
    back = host_unpack_data(wire)
    assert back == grid
    assert all(isinstance(cell, int) for row in back for cell in row)


def test_host_unpack_mixed_int_float_columns():
    grid = [[100, 1.5], [101, 2.5], [102, 3.5], [103, 4.5], [104, 5.5]]
    wire = host_pack_data(grid, force="always")
    assert wire["column_kinds"] == ["int", "float"]
    back = host_unpack_data(wire)
    assert back[0] == [100, 1.5]
    assert isinstance(back[0][0], int)
    assert isinstance(back[0][1], float)
    assert back[1][0] == 101


def test_child_pack_integer_ndarray_sets_column_kinds():
    np = pytest.importorskip("numpy")

    wire = child_pack_result(np.arange(12, dtype=np.int64).reshape(3, 4), force="always")
    assert wire["dtype"] == "float64"
    assert wire["column_kinds"] == ["int", "int", "int", "int"]
    back = host_unpack_data(wire)
    assert back[0][0] == 0
    assert isinstance(back[0][0], int)


def test_child_pack_bool_ndarray_sets_column_kinds():
    np = pytest.importorskip("numpy")
    from plugin.scripting.payload_codec import child_pack_split_grid

    wire = child_pack_split_grid(np.array([[True, False], [False, True]]))
    assert wire["column_kinds"] == ["bool", "bool"]
    back = host_unpack_data(wire)
    assert back == [[True, False], [False, True]]


def test_split_grid_bool_beside_float_stays_float_in_child():
    """A bool column next to floats stays float64 in the child.

    Host unpack restores True. =PY() sees 1.0. == treats True == 1.0, so
    this checks type identity.
    """
    np = pytest.importorskip("numpy")
    grid = [[1.5, True], [2.5, False]]
    wire = host_pack_data(grid, force="always")
    assert wire["column_kinds"] == ["float", "bool"]
    child = child_unpack_split_grid(wire)
    assert isinstance(child, np.ndarray)
    assert child.dtype == np.float64
    assert type(child[0, 1].item()) is float
    assert child[0, 1].item() == 1.0
    assert type(child[1, 1].item()) is float
    assert child[1, 1].item() == 0.0
    host = host_unpack_data(wire)
    assert host[0][1] is True
    assert host[1][1] is False
    assert type(host[0][0]) is float


def test_decode_split_grid_buffer_rejects_non_bytes() -> None:
    """Pack hands this helper bytes. Do not coerce another buffer type."""
    payload = array.array("d", [1.0]).tobytes()
    base = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "dtype": "float64",
        "shape": [1],
        "strings": {},
    }
    for raw in (bytearray(payload), memoryview(payload)):
        envelope = {**base, "buffer": raw}
        with pytest.raises(TypeError, match="bytes-like"):
            payload_codec._decode_split_grid_buffer(envelope, 1)
    assert payload_codec._decode_split_grid_buffer({**base, "buffer": payload}, 1) == payload


def test_split_grid_mixed_bool_int_column_becomes_int():
    """One column cannot be both bool and int. split_grid promotes to int.

    force=never keeps True. The A/B oracle uses ==, and True == 1, so this
    checks type and identity.
    """
    np = pytest.importorskip("numpy")
    grid = [[True], [1]]
    wire = host_pack_data(grid, force="always")
    assert wire["column_kinds"] == ["int"]
    unpacked = host_unpack_split_grid(wire)
    assert unpacked == [[1], [1]]
    assert type(unpacked[0][0]) is int
    assert type(unpacked[1][0]) is int

    listed = host_pack_data(grid, force="never")
    assert listed[0][0] is True
    assert type(listed[1][0]) is int

    child = child_unpack_split_grid(wire)
    assert child.dtype == np.int64
    assert type(child[0, 0].item()) is int


def test_child_unpack_float_frombuffer_is_readonly():
    """Uniform float and mixed numeric kinds are the read-only frombuffer view.

    Uniform int and bool allocate via astype and ==, so those arrays are
    writable. CalcRange.to_numpy() is the writable copy for =PY().
    """
    np = pytest.importorskip("numpy")
    float_arr = child_unpack_split_grid(host_pack_data([[1.5, 2.5]], force="always"))
    assert float_arr.dtype == np.float64
    assert float_arr.flags.writeable is False
    with pytest.raises(ValueError, match="read-only"):
        float_arr[0, 0] = 9.0

    mixed = child_unpack_split_grid(host_pack_data([[1, 1.5]], force="always"))
    assert mixed.dtype == np.float64
    assert mixed.flags.writeable is False

    int_arr = child_unpack_split_grid(host_pack_data([[1, 2]], force="always"))
    assert int_arr.flags.writeable is True
    bool_arr = child_unpack_split_grid(host_pack_data([[True, False]], force="always"))
    assert bool_arr.dtype == np.bool_
    assert bool_arr.flags.writeable is True


def test_none_becomes_nan_in_split_grid():
    pytest.importorskip("numpy")
    wire = host_pack_data([[1.0, None, 3.0]], force="always")
    arr = child_unpack_split_grid(wire)
    assert arr.shape == (1, 3)
    assert math.isnan(float(arr[0, 1]))


def test_child_pack_plain_python_without_numpy() -> None:
    """Plain Python results serialize when NumPy is unavailable.

    ``sys.modules['numpy'] = None`` makes ``sys.modules.get('numpy')`` return
    ``None`` without intercepting every other module.
    """
    result = {"changes": [["pays", "paid"]]}
    with patch.dict(sys.modules, {"numpy": None}):
        assert child_pack_result(result, force="auto") == result


def test_materialize_inputs_plain_python_without_numpy() -> None:
    """Inbound lists materialize when NumPy is unavailable.

    A numeric row stays a list: there is no ndarray to build. ``split_grid``
    still needs NumPy and is not covered here.
    """
    text = [["pays", "paid"]]
    with patch.dict(sys.modules, {"numpy": None}):
        assert materialize_inputs(text)[0].values == text
        assert materialize_inputs([[1.5, 2.5]])[0].values == [[1.5, 2.5]]


def test_scalar_egress_stays_json():
    wire = child_pack_result(42.5, force="auto")
    assert wire == 42.5


def test_is_numeric_grid_rejects_text():
    assert is_numeric_grid([1.0, "hello"]) is False
    assert is_numeric_grid([[1.0, 2.0], [3.0, 4.0]]) is True


def test_wire_cell_count_split_grid():
    wire = host_pack_data([[1.0] * 4 for _ in range(4)], force="always")
    assert wire_cell_count(wire) == 16


def test_host_pack_split_grid_mixed():
    """Verify that a 2D mixed grid is packed using Split-Grid serialization."""
    grid = [
        [1.0, "apple", 10.0],
        [2.0, "banana", 20.0],
        [3.0, "cherry", 30.0],
        [4.0, "date", 40.0]
    ]
    # Use force="always" to trigger it regardless of threshold
    wire = host_pack_data(grid, force="always")
    assert isinstance(wire, dict)
    assert wire["__wa_payload__"] == payload_codec.PAYLOAD_SPLIT_GRID
    assert wire["shape"] == [4, 3]
    assert "strings" in wire
    assert wire["strings"] == {
        1: "apple",
        4: "banana",
        7: "cherry",
        10: "date",
    }


def test_round_trip_split_grid():
    """Verify that split_grid payload round-trips correctly and reconstructs exact values."""
    pytest.importorskip("numpy")
    grid = [
        [1.5, "apple", 10.1],
        [2.5, "banana", 20.2],
        [3.5, "cherry", None],
        [4.5, "", 40.4]
    ]
    wire = host_pack_data(grid, force="always")
    reconstructed = child_unpack_split_grid(wire)

    assert isinstance(reconstructed, list)
    assert len(reconstructed) == 4
    assert reconstructed[0] == [1.5, "apple", 10.1]
    assert reconstructed[1] == [2.5, "banana", 20.2]
    # None/empty cells should round-trip correctly
    assert reconstructed[2] == [3.5, "cherry", None]
    assert reconstructed[3] == [4.5, "", 40.4]


def test_split_grid_non_2d_fallback():
    """Verify that grids/lists fallback correctly when force="never"."""
    # 1D mixed grid fallback
    grid_1d = [1.0, "apple", 3.0]
    wire_1d = host_pack_data(grid_1d, force="never")
    assert isinstance(wire_1d, list)
    assert wire_1d == [1.0, "apple", 3.0]

    # 2D mixed grid but with force="never"
    grid_2d = [
        [1.0, "apple"],
        [2.0, "banana"]
    ]
    wire_2d = host_pack_data(grid_2d, force="never")
    assert isinstance(wire_2d, list)
    assert wire_2d == [[1.0, "apple"], [2.0, "banana"]]


def test_round_trip_split_grid_1d():
    """Verify that both numeric and mixed 1D flat lists round-trip flawlessly under split_grid."""
    np = pytest.importorskip("numpy")

    # Numeric 1D flat list
    grid_num_1d = [1.5, 2.5, 3.5, 4.5]
    wire_num = host_pack_data(grid_num_1d, force="always")
    assert isinstance(wire_num, dict)
    assert wire_num["__wa_payload__"] == PAYLOAD_SPLIT_GRID
    assert wire_num["shape"] == [4]

    # Unpack in child -> should be purely numeric ndarray
    child_unpacked_num = child_unpack_split_grid(wire_num)
    assert isinstance(child_unpacked_num, np.ndarray)
    assert child_unpacked_num.shape == (4,)
    assert list(child_unpacked_num) == pytest.approx(grid_num_1d)

    # Pack result in child -> should pack 1D array as split_grid
    wire_child_num = child_pack_result(child_unpacked_num, force="always")
    assert wire_child_num["__wa_payload__"] == PAYLOAD_SPLIT_GRID
    assert wire_child_num["shape"] == [4]

    # Unpack on host -> should return a flat list
    host_unpacked_num = host_unpack_data(wire_child_num)
    assert isinstance(host_unpacked_num, list)
    assert host_unpacked_num == pytest.approx(grid_num_1d)

    # Mixed 1D flat list
    grid_mixed_1d = [1.5, "banana", None, 4.5]
    wire_mixed = host_pack_data(grid_mixed_1d, force="always")
    assert isinstance(wire_mixed, dict)
    assert wire_mixed["__wa_payload__"] == PAYLOAD_SPLIT_GRID
    assert wire_mixed["shape"] == [4]
    assert wire_mixed["strings"] == {1: "banana"}

    # Unpack in child -> reconstructed mixed list
    child_unpacked_mixed = child_unpack_split_grid(wire_mixed)
    assert isinstance(child_unpacked_mixed, list)
    assert child_unpacked_mixed == [1.5, "banana", None, 4.5]

    # Pack result in child -> pack 1D mixed list
    wire_child_mixed = child_pack_result(child_unpacked_mixed, force="always")
    assert wire_child_mixed["__wa_payload__"] == PAYLOAD_SPLIT_GRID
    assert wire_child_mixed["shape"] == [4]
    assert wire_child_mixed["strings"] == {1: "banana"}

    # Unpack on host -> flat list.
    # A Python None in the list (hole) was packed via split_grid (nan in buffer, no strings entry).
    # With the egress policy, host unpack now preserves it as nan (Calc will show error for that slot).
    host_unpacked_mixed = host_unpack_data(wire_child_mixed)
    assert host_unpacked_mixed[0] == 1.5
    assert host_unpacked_mixed[1] == "banana"
    assert math.isnan(host_unpacked_mixed[2])
    assert host_unpacked_mixed[3] == 4.5


def test_iter_split_grid_cells_row_major_order() -> None:
    """Row-major (col_idx, flat_idx, val) order for 2D and 1D split-grid flatten iterators."""
    from plugin.scripting.payload_codec import _iter_split_grid_cells

    grid_2d = [[10, 11, 12], [20, 21, 22]]
    assert list(_iter_split_grid_cells(grid_2d, is_2d=True)) == [
        (0, 0, 10),
        (1, 1, 11),
        (2, 2, 12),
        (0, 3, 20),
        (1, 4, 21),
        (2, 5, 22),
    ]

    grid_1d = [10, 11, 12]
    assert list(_iter_split_grid_cells(grid_1d, is_2d=False)) == [
        (0, 0, 10),
        (0, 1, 11),
        (0, 2, 12),
    ]


def test_uneven_row_lengths_rejected_on_split_grid_only() -> None:
    """Split_grid rejects a jagged grid. The small list path returns it unchanged.

    =PY pre-normalizes with ensure_rectangular_2d. child_pack treats a
    non-rectangular result as a list of rows, not one grid.
    """
    jagged = [[1, 2], [3]]
    assert host_pack_data(jagged, force="never") == jagged
    assert host_pack_data(jagged) == jagged
    with pytest.raises(ValueError, match="Uneven row lengths") as exc_info:
        host_pack_data(jagged, force="always")
    assert "row 1 has 1 cells, expected 2" in str(exc_info.value)


def test_uneven_row_lengths_error_message_is_bounded() -> None:
    """Jagged-grid error reports only the first offending row, not all row lengths."""
    jagged = [[1, 2]] * 500 + [[3]] + [[4, 5]] * 500
    with pytest.raises(ValueError, match=r"row 500 has 1 cells, expected 2") as exc_info:
        host_pack_data(jagged, force="always")
    assert len(str(exc_info.value)) < 120


def test_rectangular_tuple_rows_egress_as_lists() -> None:
    """A rectangular tuple-of-tuples becomes a list-of-lists on the list path.

    host_unpack_data would restore tuples that are still tuples on the wire.
    This egress path does not send them. Split_grid cannot keep row types.
    """
    packed = child_pack_result(((1, 2), (3, 4)), force="never")
    assert packed == [[1, 2], [3, 4]]
    assert type(packed) is list
    assert all(type(row) is list for row in packed)
    assert host_unpack_data(packed) == packed
    restored = host_unpack_data(((1, 2), (3, 4)))
    assert type(restored) is tuple
    assert type(restored[0]) is tuple


def test_non_sequence_row_raises_valueerror() -> None:
    """A scalar or string row is ValueError, not TypeError from len().

    Deal's pre rejects the grid before the body. Release builds strip deal,
    so the body must still raise ValueError for non-sequence rows, not TypeError.
    wire_cell_count has no grid pre, so deal does not hide the TypeError;
    is_numeric_grid's pre rejects the grid; the stripped body must still raise
    ValueError.
    """
    from tests.harness.strip_bundle import expect_pre_or_body

    with pytest.raises(ValueError, match="not a list or tuple"):
        payload_codec._split_grid_row_width(3)
    with pytest.raises(ValueError, match="not a list or tuple"):
        payload_codec._validate_rectangular_grid([[1, 2], 3])
    with pytest.raises(ValueError, match="not a list or tuple"):
        payload_codec._validate_rectangular_grid([[1, 2], "ab"])
    for grid in ([[1, 2], 3], [[1, 2], "ab"]):
        expect_pre_or_body(lambda grid=grid: host_pack_data(grid), body_exc=ValueError)
        expect_pre_or_body(
            lambda grid=grid: host_pack_data(grid, force="always"), body_exc=ValueError
        )
        with pytest.raises(ValueError, match="not a list or tuple") as counted:
            wire_cell_count(grid)
        assert type(counted.value) is ValueError
        expect_pre_or_body(lambda grid=grid: is_numeric_grid(grid), body_exc=ValueError)


def test_b64_only_split_grid_envelope_is_not_split_grid() -> None:
    """An envelope with only b64 and no buffer is not split_grid (decision 7).

    host_unpack_data returns it as a plain dict, host_unpack_split_grid rejects
    it under deal pre or ValueError, and _decode_split_grid_buffer raises ValueError.
    """
    import base64
    from tests.harness.strip_bundle import expect_pre_or_body

    raw = array.array("d", [1.5]).tobytes()
    good = base64.b64encode(raw).decode("ascii")
    envelope = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [1],
        "dtype": "float64",
        "column_kinds": ["float"],
        "strings": {},
        "b64": good,
    }
    assert is_split_grid(envelope) is False
    assert host_unpack_data(envelope) == envelope
    expect_pre_or_body(lambda: host_unpack_split_grid(envelope), body_exc=ValueError)
    with pytest.raises(ValueError, match="no buffer"):
        payload_codec._decode_split_grid_buffer(envelope, 1)


def test_envelope_builders_pass_their_detectors() -> None:
    """Envelope builders construct dicts matching the detector and tag constants."""
    img = pack_image_envelope(b"x", "png")
    assert is_image_payload(img) is True
    assert img == {
        "__wa_payload__": PAYLOAD_IMAGE,
        "format": "png",
        "data": b"x",
    }

    md = pack_multi_data_envelope([[1]])
    assert is_multi_data(md) is True
    assert md == {
        "__wa_payload__": PAYLOAD_MULTI_DATA,
        "items": [[1]],
    }

    df = pack_dataframe_envelope(["a"], [[1]])
    assert is_dataframe_payload(df) is True
    assert df == {
        "__wa_payload__": PAYLOAD_DATAFRAME,
        "columns": ["a"],
        "data": [[1]],
    }


def test_envelope_detectors_reject_bool_shape_dims() -> None:
    """Shape extents must be true integers; bool values must not pass as dimensions."""
    from plugin.scripting.payload_codec import is_calc_range_payload

    assert is_split_grid(
        {
            "__wa_payload__": PAYLOAD_SPLIT_GRID,
            "shape": [True, 1],
            "buffer": b"\x00" * 8,
        }
    ) is False
    assert is_calc_range_payload(
        {
            "__wa_payload__": PAYLOAD_CALC_RANGE,
            "shape": [1, False],
            "data": [[1.0]],
        }
    ) is False
    assert is_split_grid(
        {
            "__wa_payload__": PAYLOAD_SPLIT_GRID,
            "shape": [0, 0],
            "buffer": b"",
        }
    ) is True


# --- NaN, empty cells, and inf (realistic Calc / NumPy paths) ---


def test_none_cell_pack_produces_nan_in_buffer() -> None:
    """Calc empty cell (None) encodes as NaN in the split_grid float64 buffer."""
    grid = [[1.0, None, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0], [9.0, 10.0, 11.0, 12.0]]
    wire = host_pack_data(grid, force="always")
    assert wire["__wa_payload__"] == PAYLOAD_SPLIT_GRID

    buf = array.array("d")
    buf.frombytes(wire["buffer"])
    assert math.isnan(buf[1])


def test_none_numeric_ingress_child_gets_np_nan() -> None:
    """Numeric-only ingress: empty Calc cells become np.nan in child ndarray, not Python None."""
    np = pytest.importorskip("numpy")
    grid = [[1.0, None, 3.0, 4.0], [5.0, 6.0, None, 8.0], [9.0, 10.0, 11.0, 12.0]]
    arr = child_unpack_split_grid(host_pack_data(grid, force="always"))
    assert isinstance(arr, np.ndarray)
    assert not isinstance(arr, list)  # perf sentinel: pure-numeric split_grid fast path must return ndarray (not list-of-lists from tolist)
    assert np.isnan(arr[0, 1])
    assert arr[0, 0] == pytest.approx(1.0)


def test_none_mixed_ingress_child_gets_python_none() -> None:
    """Mixed grid ingress: empty cells become None in the nested list (not np.nan)."""
    pytest.importorskip("numpy")
    grid = [[1.0, None, "label"], [2.0, 3.0, "x"]] * 2  # 12 cells, rectangular
    out = child_unpack_split_grid(host_pack_data(grid, force="always"))
    assert isinstance(out, list)
    assert out[0][1] is None


def test_nan_egress_child_pack_host_unpack() -> None:
    """NumPy result with np.nan: host unpack preserves NaN (it becomes a Calc error on =PYTHON() egress)."""
    np = pytest.importorskip("numpy")
    wire = child_pack_result(np.array([1.0, np.nan, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]), force="always")
    back = host_unpack_data(wire)
    assert back[0] == pytest.approx(1.0)
    assert math.isnan(back[1])


def test_none_host_egress_round_trip() -> None:
    """Rectangular numeric grid with holes: host pack -> child ndarray (nan) -> host list preserves nan (Calc will show error).

    We no longer coerce buffer NaN back to Python None on host unpack. A Calc blank that flows through
    a pure-numeric range becomes nan on egress and surfaces as a Calc error (by design).
    """
    np = pytest.importorskip("numpy")
    grid = [[1.0, None, 3.0, 4.0], [5.0, 6.0, None, 8.0], [9.0, 10.0, 11.0, 12.0]]
    wire = host_pack_data(grid, force="always")
    arr = child_unpack_split_grid(wire)
    assert isinstance(arr, np.ndarray)
    back = host_unpack_data(wire)
    assert math.isnan(back[0][1])
    assert math.isnan(back[1][2])


def test_inf_egress_from_numpy_result() -> None:
    """np.inf in worker results is not collapsed to None on host unpack."""
    np = pytest.importorskip("numpy")
    vals = [1.0, float("inf"), -float("inf"), 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
    wire = child_pack_result(np.array(vals, dtype=np.float64), force="always")
    back = host_unpack_data(wire)
    assert back[1] == float("inf")
    assert back[2] == float("-inf")


def test_pickle5_roundtrip_preserves_nan_buffer() -> None:
    """IPC Pickle5 must preserve raw buffer bytes including NaN slots."""
    grid = [[1.0, None, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0], [9.0, 10.0, 11.0, 12.0]]
    wire = pickle5_roundtrip(host_pack_data(grid, force="always"))
    np = pytest.importorskip("numpy")
    arr = child_unpack_split_grid(wire)
    assert isinstance(arr, np.ndarray)
    assert np.isnan(arr[0, 1])


def test_mixed_grid_preserves_zip_code_strings() -> None:
    """Zip-style text must stay in strings map, not be coerced to float."""
    wire = host_pack_data(MIXED_WITH_ZIP, force="always")
    assert wire["strings"][1] == "02138"
    pytest.importorskip("numpy")
    out = child_unpack_split_grid(wire)
    assert out[0][1] == "02138"


def test_mixed_grid_preserves_non_numeric_string() -> None:
    """Non-coercible text stays a string; numeric-looking text that fails float() is kept."""
    grid = [[1.0, "hello", "3.14z", 4.0]] * 3  # 12 cells
    wire = host_pack_data(grid, force="always")
    assert "hello" in wire["strings"].values()
    pytest.importorskip("numpy")
    out = child_unpack_split_grid(wire)
    assert out[0][1] == "hello"


@pytest.mark.parametrize(
    "value, expected",
    [
        # Pasted '   ' is numeric-coercible for Calc but np.float64 cannot convert it.
        pytest.param("   ", "   ", id="test_whitespace_only_cell_does_not_crash_child_unpack"),
        # Bare '' on mixed split_grid must not raise (Calc usually maps '' to None first).
        pytest.param("", "", id="test_empty_string_mixed_split_grid_does_not_crash_child_unpack"),
    ],
)
def test_whitespace_only_cell_does_not_crash_child_unpack(value, expected) -> None:
    pytest.importorskip("numpy")
    grid = [[1.0, value, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0], [9.0, 10.0, 11.0, 12.0]]
    out = child_unpack_split_grid(host_pack_data(grid, force="always"))
    assert isinstance(out, list)
    assert out[0][1] == expected

def test_mixed_grid_real_nan_becomes_none_on_child() -> None:
    """Documented: mixed-grid ingress has no blank-vs-NaN wire bit."""
    pytest.importorskip("numpy")
    grid = [[1.0, float("nan")], ["label", 4.0]]
    out = child_unpack_split_grid(host_pack_data(grid, force="always"))
    assert out[0][1] is None
    assert out[1][0] == "label"


def test_decimal_split_grid_stays_float_not_truncated_int() -> None:
    """stdlib flatten must label Decimal columns float (Cython already did)."""
    pytest.importorskip("numpy")
    grid = [[Decimal("1.5"), Decimal("2.25")], [Decimal("3.0"), Decimal("4.75")]]
    with cython_accelerator_context(enabled=False):
        out = child_unpack_split_grid(host_pack_data(grid, force="always"))
    assert out[0][0] == pytest.approx(1.5)
    assert out[0][1] == pytest.approx(2.25)


def test_decimal_fraction_encoding_ignores_earlier_text() -> None:
    """Decimal and Fraction stay floats after a text cell, same as before one."""
    from fractions import Fraction

    from plugin.scripting.payload_codec import host_pack_split_grid

    def _check() -> None:
        after_text = host_unpack_split_grid(
            host_pack_split_grid([["02138", Decimal("1.25"), Fraction(1, 4)]])
        )
        assert after_text[0][0] == "02138"
        assert after_text[0][1] == pytest.approx(1.25)
        assert after_text[0][2] == pytest.approx(0.25)
        assert type(after_text[0][1]) is float
        assert type(after_text[0][2]) is float

        before_text = host_unpack_split_grid(
            host_pack_split_grid([[Decimal("1.25"), Fraction(1, 4), "02138"]])
        )
        assert before_text[0][0] == pytest.approx(1.25)
        assert before_text[0][1] == pytest.approx(0.25)
        assert before_text[0][2] == "02138"
        assert type(before_text[0][0]) is type(after_text[0][1])
        assert type(before_text[0][1]) is type(after_text[0][2])

        wire = host_pack_split_grid(
            [["label", "x"], [Decimal("1.50"), Fraction(1, 4)]]
        )
        assert "1.50" not in wire["strings"].values()
        assert "1/4" not in wire["strings"].values()
        same_col = host_unpack_split_grid(wire)
        assert same_col[0] == ["label", "x"]
        assert same_col[1][0] == pytest.approx(1.5)
        assert same_col[1][1] == pytest.approx(0.25)
        assert wire["column_kinds"] == ["float", "float"]

    with cython_accelerator_context(enabled=False):
        _check()
    if payload_codec.fast_flatten_grid_2d is not None:
        _check()


class _ObjectKind:
    kind = "O"


class _WeirdFloat:
    """dtype.kind 'O' whose float() succeeds. str() is 'W' so a stringify shows up."""

    dtype = _ObjectKind()

    def __float__(self) -> float:
        return 1.5

    def __str__(self) -> str:
        return "W"


def test_unknown_dtype_kind_promotes_column_like_cython() -> None:
    """kind 'O' that float() accepts is a float column on both packers.

    Pure Python and Cython flatteners must agree on column kind float when
    float() accepts the object kind.
    """
    from plugin.scripting.payload_codec import _flatten_grid_to_components

    grid = [[True, 0], [_WeirdFloat(), 0]]
    with cython_accelerator_context(enabled=False):
        assert _flatten_grid_to_components(grid)[2] == ["float", "int"]
    if payload_codec.fast_flatten_grid_2d is not None:
        assert _flatten_grid_to_components(grid)[2] == ["float", "int"]


def _run_with_and_without_cython(check: Callable[[], None]) -> None:
    with cython_accelerator_context(enabled=False):
        check()
    if payload_codec.fast_flatten_grid_2d is not None:
        check()


def test_int_subclass_basic_and_enum_column_kind_matches_cython() -> None:
    """Int subclasses and IntEnum pack as column kind 'int' on both Python and Cython lanes."""
    import enum

    from plugin.scripting.payload_codec import host_pack_split_grid

    class Widget(int):
        pass

    class Color(enum.IntEnum):
        RED = 1

    def _check() -> None:
        wire_pair = host_pack_split_grid([[Widget(7), Color.RED]])
        assert wire_pair["column_kinds"] == ["int", "int"]
        unpacked_pair = host_unpack_split_grid(wire_pair)
        assert unpacked_pair == [[7, 1]]
        assert type(unpacked_pair[0][0]) is int
        assert type(unpacked_pair[0][1]) is int

        wire_1d = host_pack_split_grid([Widget(-3)])
        assert wire_1d["column_kinds"] == ["int"]
        unpacked_1d = host_unpack_split_grid(wire_1d)
        assert unpacked_1d == [-3]
        assert type(unpacked_1d[0]) is int

        # Mixed int-subclass + str falls back to the slow path; cell 0 stays int, cell 1 is str.
        wire_slow = host_pack_split_grid([[Widget(7), "x"]])
        assert wire_slow["column_kinds"] == ["int", "float"]
        unpacked_slow = host_unpack_split_grid(wire_slow)
        assert unpacked_slow[0][0] == 7
        assert type(unpacked_slow[0][0]) is int
        assert unpacked_slow[0][1] == "x"

        # An int subclass after a text cell must keep column kind 'int' and unpack as int.
        wire_after_text = host_pack_split_grid([["x", Widget(7)]])
        assert wire_after_text["column_kinds"] == ["float", "int"]
        unpacked_after_text = host_unpack_split_grid(wire_after_text)
        assert unpacked_after_text == [["x", 7]]
        assert type(unpacked_after_text[0][1]) is int

        try:
            import numpy as np
        except ImportError:
            np = None
        if np is not None:
            child_arr = child_unpack_split_grid(wire_pair)
            assert child_arr.dtype == np.int64

    _run_with_and_without_cython(_check)


def test_int_subclass_float_and_bool_prefix_names_match_cython() -> None:
    """Int subclasses named float*/bool* or mixed with bool/float keep expected column kinds."""
    from plugin.scripting.payload_codec import host_pack_split_grid

    class Widget(int):
        pass

    class float16(int):
        pass

    class boolish(int):
        pass

    def _check() -> None:
        # Int subclasses whose class names start with float or bool must still be recognized as int.
        wire_float16 = host_pack_split_grid([["x", float16(7)]])
        assert wire_float16["column_kinds"] == ["float", "int"]
        unpacked_float16 = host_unpack_split_grid(wire_float16)
        assert unpacked_float16 == [["x", 7]]
        assert type(unpacked_float16[0][1]) is int

        wire_boolish = host_pack_split_grid([["x", boolish(7)]])
        assert wire_boolish["column_kinds"] == ["float", "int"]
        unpacked_boolish = host_unpack_split_grid(wire_boolish)
        assert unpacked_boolish == [["x", 7]]
        assert type(unpacked_boolish[0][1]) is int

        # A 1D int subclass cell following a text cell in the same column resolves to kind 'int'.
        wire_1d_float16 = host_pack_split_grid(["x", float16(7)])
        assert wire_1d_float16["column_kinds"] == ["int"]
        unpacked_1d_float16 = host_unpack_split_grid(wire_1d_float16)
        assert unpacked_1d_float16 == ["x", 7]
        assert type(unpacked_1d_float16[1]) is int

        wire_bool = host_pack_split_grid([[True], [Widget(1)]])
        assert wire_bool["column_kinds"] == ["int"]

        wire_float = host_pack_split_grid([[1.5], [Widget(1)]])
        assert wire_float["column_kinds"] == ["float"]
        unpacked_float = host_unpack_split_grid(wire_float)
        assert type(unpacked_float[0][0]) is float
        assert type(unpacked_float[1][0]) is float

    _run_with_and_without_cython(_check)


def test_int_subclass_huge_int_falls_back_to_text_matches_cython() -> None:
    """Overflowing int subclasses fall back to decimal text on both Python and Cython lanes."""
    from plugin.scripting.payload_codec import host_pack_split_grid

    class Widget(int):
        pass

    def _check() -> None:
        huge_val = Widget(10**400)
        wire_huge = host_pack_split_grid([[huge_val]])
        assert str(10**400) in wire_huge["strings"].values()
        unpacked_huge = host_unpack_split_grid(wire_huge)
        assert unpacked_huge == [[str(10**400)]]
        assert type(unpacked_huge[0][0]) is str

    _run_with_and_without_cython(_check)


def test_unknown_dtype_kind_numeric_regardless_of_string_position() -> None:
    """The same object is a float before or after a text cell.

    Unknown object kinds must classify the same whether the text cell comes
    before or after the value; position must not change float vs text column kind.
    """
    from plugin.scripting.payload_codec import host_pack_split_grid

    weird = _WeirdFloat()

    def _check() -> None:
        before = host_unpack_split_grid(host_pack_split_grid([[weird, "x"]]))
        assert before[0][0] == pytest.approx(1.5)
        assert type(before[0][0]) is float
        assert before[0][1] == "x"
        after_wire = host_pack_split_grid([["x", weird]])
        assert "W" not in after_wire["strings"].values()
        after = host_unpack_split_grid(after_wire)
        assert after[0][0] == "x"
        assert after[0][1] == pytest.approx(1.5)
        assert type(after[0][1]) is float

    with cython_accelerator_context(enabled=False):
        _check()
    if payload_codec.fast_flatten_grid_2d is not None:
        _check()


def test_numpy_str_stays_text_on_split_grid() -> None:
    """Unicode scalars stay text. float() must not eat a zip-code-like np.str_."""
    np = pytest.importorskip("numpy")
    from plugin.scripting.payload_codec import host_pack_split_grid

    def _check() -> None:
        wire = host_pack_split_grid([[np.str_("02138")]])
        assert "02138" in wire["strings"].values()
        assert host_unpack_split_grid(wire) == [["02138"]]

    with cython_accelerator_context(enabled=False):
        _check()
    if payload_codec.fast_flatten_grid_2d is not None:
        _check()


def test_wide_sheet_above_shape_dim_unpacks() -> None:
    """Pack accepts real sheet widths; unpack must not cap columns at SHAPE_DIM."""
    import deal

    from plugin.framework.deal_shim import DEAL_MAX_COL_INDEX, DEAL_MAX_SHAPE_DIM
    from plugin.scripting.payload_codec import PACK_DIM_CAP, envelope_column_kinds
    from tests.harness.strip_bundle import deal_pre_present

    ncols = DEAL_MAX_SHAPE_DIM + 1
    grid = [[float(i) for i in range(ncols)]]
    wire = host_pack_data(grid, force="auto")
    assert is_split_grid(wire)
    assert wire["shape"] == [1, ncols]
    unpacked = host_unpack_data(wire)
    assert len(unpacked) == 1
    assert len(unpacked[0]) == ncols
    assert unpacked[0][0] == pytest.approx(0.0)
    assert unpacked[0][-1] == pytest.approx(float(ncols - 1))

    np = pytest.importorskip("numpy")
    arr = child_unpack_split_grid(wire)
    assert isinstance(arr, np.ndarray)
    assert arr.shape == (1, ncols)
    assert float(arr[0, -1]) == pytest.approx(float(ncols - 1))

    cap = DEAL_MAX_COL_INDEX + 1
    kinds = envelope_column_kinds({"column_kinds": ["float"] * cap}, ncols=cap)
    assert kinds == ["float"] * cap
    if deal_pre_present(envelope_column_kinds):
        with pytest.raises(deal.PreContractError):
            envelope_column_kinds({}, ncols=PACK_DIM_CAP + 1)


def test_bool_cells_round_trip_in_numeric_grid() -> None:
    """Calc booleans in an all-numeric grid become 0.0/1.0 in child ndarray (float64 lane)."""
    np = pytest.importorskip("numpy")
    grid = [[True, False, 1.0, 2.0], [False, True, 3.0, 4.0], [True, False, 5.0, 6.0]]
    arr = child_unpack_split_grid(host_pack_data(grid, force="always"))
    assert isinstance(arr, np.ndarray)
    assert arr[0, 0] == pytest.approx(1.0)
    assert arr[0, 1] == pytest.approx(0.0)


def test_bool_col_11_split_grid_sums() -> None:
    """11 logical cells use split_grid inside calc_range; bools encode as 0/1."""
    np = pytest.importorskip("numpy")
    from plugin.calc.calc_addin_data import calc_addin_data_to_python, pack_calc_data_for_wire
    from plugin.scripting.calc_range import CalcRange, materialize_inputs
    from plugin.scripting.payload_codec import is_calc_range_payload

    pattern = (True, True, True, False, True, False, True, False, True, True, False)
    # Column range stays N×1 under the shape-preserving contract.
    uno_col = tuple((v,) for v in pattern)
    wire = pack_calc_data_for_wire(calc_addin_data_to_python(uno_col), force="always")
    assert is_calc_range_payload(wire)
    assert is_split_grid(wire["data"])
    assert wire_cell_count(wire) == 11
    assert wire["shape"] == [11, 1]
    (rng,) = materialize_inputs(wire)
    assert isinstance(rng, CalcRange)
    assert rng.shape == (11, 1)
    assert float(np.sum(rng)) == pytest.approx(7.0)


def test_large_string_ndarray_packs_instead_of_raising() -> None:
    """A >=100-cell string or object ndarray must not crash the float64 packer."""
    np = pytest.importorskip("numpy")
    from plugin.scripting.venv.venv_sandbox import serialize_result

    n = BINARY_MIN_CELLS
    texts = np.array(["z"] * (n - 1) + ["02138"])
    wire = child_pack_result(texts)
    assert is_split_grid(wire)
    assert wire["strings"][n - 1] == "02138"
    back = host_unpack_data(wire)
    assert back[0] == "z"
    assert back[-1] == "02138"

    obj = np.empty((10, n // 10), dtype=object)
    obj[:] = "ab"
    obj[-1, -1] = "cd"
    packed = serialize_result(obj)
    assert is_split_grid(packed)
    restored = host_unpack_data(packed)
    assert restored[0][0] == "ab"
    assert restored[-1][-1] == "cd"

    small = np.array(["a", "b"], dtype=object)
    assert child_pack_result(small) == ["a", "b"]


def test_split_grid_boundary_at_binary_min_cells() -> None:
    """BINARY_MIN_CELLS: at threshold uses split_grid; one below stays nested list."""
    wire_at = host_pack_data(NUMERIC_AT_THRESHOLD, force="auto")
    assert is_split_grid(wire_at)
    assert wire_cell_count(wire_at) == BINARY_MIN_CELLS

    wire_below = host_pack_data(NUMERIC_BELOW_THRESHOLD, force="auto")
    assert not is_split_grid(wire_below)
    assert wire_cell_count(wire_below) == BINARY_MIN_CELLS - 1


def test_split_grid_flat_row_10_shape() -> None:
    """1×10 row stays 2D calc_range; inner split_grid is 1×10."""
    np = pytest.importorskip("numpy")
    from plugin.calc.calc_addin_data import calc_addin_data_to_python, pack_calc_data_for_wire
    from plugin.scripting.calc_range import CalcRange, materialize_inputs
    from plugin.scripting.payload_codec import is_calc_range_payload

    wire = pack_calc_data_for_wire(calc_addin_data_to_python((tuple(float(i + 1) for i in range(10)),)), force="always")
    assert is_calc_range_payload(wire)
    assert is_split_grid(wire["data"])
    assert wire["shape"] == [1, 10]
    (rng,) = materialize_inputs(wire)
    assert isinstance(rng, CalcRange)
    assert rng.shape == (1, 10)
    assert float(np.sum(rng)) == pytest.approx(55.0)


def test_child_pack_below_threshold_returns_list() -> None:
    """Small ndarray egress below threshold is a nested list, not an ndarray or split_grid.

    Below BINARY_MIN_CELLS, child_pack must return a nested list, not an ndarray.
    Otherwise small DataFrames and arrays reach Calc as a single header or one string.
    """
    np = pytest.importorskip("numpy")
    n = max(1, BINARY_MIN_CELLS - 1)
    rows, cols = rect_shape_for_cell_count(n)
    small = np.arange(n, dtype=np.float64).reshape(rows, cols)
    wire = child_pack_result(small, force="auto")
    assert not is_split_grid(wire)
    assert isinstance(wire, list)
    assert len(wire) == rows
    assert wire[0][0] == pytest.approx(0.0)


def test_split_grid_unpack_rejects_non_dict_strings() -> None:
    """The strings sidecar must be a dict; non-dicts raise ValueError, not AttributeError."""
    pytest.importorskip("numpy")
    envelope = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [1],
        "buffer": array.array("d", [1.0]).tobytes(),
        "strings": ["not", "a", "dict"],
    }
    with pytest.raises(ValueError, match="strings must be a dict"):
        host_unpack_split_grid(envelope)
    with pytest.raises(ValueError, match="strings must be a dict"):
        child_unpack_split_grid(envelope)


@pytest.mark.parametrize("key", [float("inf"), 1.5, True])
def test_split_grid_rejects_non_integer_string_keys(key: object) -> None:
    """Float, inf, and bool keys must not truncate into another cell.

    String keys must be integral without truncating floats or accepting bool.
    Reject non-integer keys with ValueError so host and child contracts match under deal.
    """
    envelope = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [2],
        "buffer": array.array("d", [7.0, 8.0]).tobytes(),
        "strings": {key: "x"},
    }
    with pytest.raises(ValueError, match="not an integer"):
        host_unpack_split_grid(envelope)
    pytest.importorskip("numpy")
    with pytest.raises(ValueError, match="not an integer"):
        child_unpack_split_grid(envelope)


def test_split_grid_digit_string_key_still_maps() -> None:
    """Legacy harnesses sent stringified indexes. ``-1`` is an int, then out of bounds."""
    ok = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [2],
        "buffer": array.array("d", [7.0, 8.0]).tobytes(),
        "strings": {"0": "zip"},
    }
    assert host_unpack_split_grid(ok) == ["zip", 8.0]
    neg = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [2],
        "buffer": array.array("d", [7.0, 8.0]).tobytes(),
        "strings": {"-1": "x"},
    }
    with pytest.raises(ValueError, match="out of bounds"):
        host_unpack_split_grid(neg)
    pytest.importorskip("numpy")
    assert child_unpack_split_grid(ok) == ["zip", 8.0]


def test_integers_past_float64_mantissa_round_only_on_split_grid() -> None:
    """``2**53 + 1`` survives a nested list and rounds once the float64 buffer is used.

    Locked in docs/calc/py-data-shapes.md (no int64 wire lane). A list-packing
    fallback would change the wire for every oversized integer.
    """
    big = 2**53 + 1
    small = [[big, 1], [2, 3]]
    assert host_unpack_data(host_pack_data(small, force="never")) == small
    assert host_unpack_data(host_pack_data(small, force="always"))[0][0] == 2**53

    grid = [[0] * 10 for unused in range(10)]
    grid[0][0] = big
    packed = host_pack_data(grid)
    assert is_split_grid(packed)
    assert host_unpack_data(packed)[0][0] == 2**53

    np = pytest.importorskip("numpy")
    arr = np.array([[big, 1], [2, 3]], dtype=np.int64)
    assert host_unpack_data(child_pack_result(arr, force="always"))[0][0] == 2**53
    child = child_unpack_split_grid(host_pack_data(grid, force="always"))
    assert int(child[0, 0]) == 2**53


def test_host_unpack_split_grid_rejects_short_buffer() -> None:
    """Declared shape must match the float buffer. A short buffer is not a short grid."""
    buf = array.array("d", [1.0])
    envelope = {
        "__wa_payload__": "split_grid",
        "shape": [2, 2],
        "buffer": buf.tobytes(),
        "strings": {},
    }
    with pytest.raises(ValueError, match="buffer has 1 values"):
        host_unpack_split_grid(envelope)


def test_child_unpack_split_grid_mixed_rejects_size_mismatch() -> None:
    """Mixed-string child unpack must reject a buffer that does not match shape.

    The numeric path already enforces shape. For 1D mixed grids that skip
    reshape, a buffer length mismatch must raise ValueError, not return a partial grid.
    """
    pytest.importorskip("numpy")
    short = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [4],
        "buffer": array.array("d", [1.0, 2.0]).tobytes(),
        "strings": {1: "x"},
    }
    with pytest.raises(ValueError, match="buffer has 2 values"):
        child_unpack_split_grid(short)
    long = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [2, 2],
        "buffer": array.array("d", [1.0, 2.0, 3.0, 4.0, 5.0]).tobytes(),
        "strings": {0: "a"},
    }
    with pytest.raises(ValueError, match="buffer has 5 values"):
        child_unpack_split_grid(long)


def test_child_pack_numpy_scalar_types() -> None:
    """Worker egress normalizes numpy scalar types to plain Python."""
    np = pytest.importorskip("numpy")
    assert child_pack_result(np.int64(7)) == 7
    assert child_pack_result(np.float64(3.5)) == pytest.approx(3.5)
    assert child_pack_result(np.bool_(True)) is True


def test_cython_canary_failure_disables_accelerator() -> None:
    """Verify that a failing canary test prevents activating the accelerator."""
    from plugin.scripting.payload_codec import _verify_accelerator

    def bad_fn2d(data, shape):
        return [0.0], {}, None, [False], False

    def bad_fn1d(data):
        return [0.0], {}, None, [False], False

    assert _verify_accelerator(bad_fn2d, bad_fn1d) is False


def test_child_mixed_2d_returns_list_not_ndarray() -> None:
    """Any string column forces nested lists in child, not ndarray."""
    np = pytest.importorskip("numpy")
    out = child_unpack_split_grid(host_pack_data(MIXED_LABEL_GRID, force="always"))
    assert isinstance(out, list)
    assert not isinstance(out, np.ndarray)


def test_is_numeric_coercible_and_is_numeric_grid() -> None:
    """Helpers gate numeric-only fast paths."""
    assert _is_numeric_coercible_impl("42") is False
    assert _is_numeric_coercible_impl("") is True
    assert _is_numeric_coercible_impl("hello") is False
    # A user type whose name starts with "int" is not a NumPy scalar.
    internal = type("internal", (), {})
    assert _is_numeric_coercible_impl(internal()) is False
    np = pytest.importorskip("numpy")
    assert _is_numeric_coercible_impl(np.int64(3)) is True


def test_pickle5_roundtrip_numeric_4x4() -> None:
    """Production path: split_grid envelope survives Pickle5 unchanged."""
    wire = pickle5_roundtrip(host_pack_data(NUMERIC_4X4, force="always"))
    pytest.importorskip("numpy")
    arr = child_unpack_split_grid(wire)
    assert arr.shape == (4, 4)
    assert arr[0, 0] == pytest.approx(0.0)


def test_1d_numeric_host_to_child_ndarray() -> None:
    """Flat 1D numeric list materializes as 1D ndarray in child."""
    np = pytest.importorskip("numpy")
    grid = [1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5, 8.5, 9.5, 10.5]
    arr = child_unpack_split_grid(host_pack_data(grid, force="always"))
    assert isinstance(arr, np.ndarray)
    assert arr.shape == (10,)


def test_1d_mixed_child_returns_list() -> None:
    """Flat 1D list with a string stays a Python list in child."""
    pytest.importorskip("numpy")
    grid = [1.5, "banana", None, 4.5, 5.5, 6.5, 7.5, 8.5, 9.5, 10.5]
    out = child_unpack_split_grid(host_pack_data(grid, force="always"))
    assert out == [1.5, "banana", None, 4.5, 5.5, 6.5, 7.5, 8.5, 9.5, 10.5]


def test_split_grid_numpy_scalars_in_lists():
    """Verify that lists containing NumPy scalar types are serialized numerically instead of stringified."""
    np = pytest.importorskip("numpy")
    grid = [[np.float64(1.5), np.int64(7)], [np.float64(2.5), np.int64(8)]]

    # Pack on host/child using split_grid
    wire = host_pack_data(grid, force="always")
    assert isinstance(wire, dict)
    assert wire["__wa_payload__"] == PAYLOAD_SPLIT_GRID
    assert wire["column_kinds"] == ["float", "int"]
    assert wire["strings"] == {}  # NumPy scalars should NOT be treated as strings!

    # Round-trip check
    unpacked = child_unpack_split_grid(wire)
    assert isinstance(unpacked, np.ndarray)
    assert unpacked[0, 0] == pytest.approx(1.5)
    assert unpacked[0, 1] == pytest.approx(7.0)


def test_split_grid_boolean_roundtrip_fidelity():
    """Verify that boolean columns roundtrip perfectly to True/False in mixed grids under the 'bool' column kind."""
    pytest.importorskip("numpy")

    # 2D mixed grid containing booleans, strings, and None
    grid = [
        [True, "apple", 10],
        [False, "banana", 20],
        [True, "cherry", None],
        [None, "date", 40]
    ]

    # 1. Test column kinds computed correctly
    kinds = payload_codec._flatten_grid_to_components(grid)[2]
    # Text-only column is float, not int. The int column keeps int even with a None
    # because the grid has strings, so the pure-numeric None promotion does not fire.
    assert kinds == ["bool", "float", "int"]

    # 2. Test round-trip unpacking in child
    wire = host_pack_data(grid, force="always")
    assert wire["column_kinds"] == ["bool", "float", "int"]
    child_unpacked = child_unpack_split_grid(wire)
    assert isinstance(child_unpacked, list)
    assert child_unpacked[0] == [True, "apple", 10]
    assert child_unpacked[1] == [False, "banana", 20]
    assert child_unpacked[2] == [True, "cherry", None]
    assert child_unpacked[3] == [None, "date", 40]

    # 3. Test round-trip unpacking on host.
    # Holes (None) become bare NaN slots (no strings entry). Host unpack preserves nan (Calc error policy).
    host_unpacked = host_unpack_data(wire)
    assert host_unpacked[0] == [True, "apple", 10]
    assert host_unpacked[1] == [False, "banana", 20]
    assert host_unpacked[2][0] is True and host_unpacked[2][1] == "cherry" and math.isnan(host_unpacked[2][2])
    assert math.isnan(host_unpacked[3][0]) and host_unpacked[3][1] == "date" and host_unpacked[3][2] == 40


def test_split_grid_numpy_bool_scalars():
    """Verify that NumPy bool_ scalars are correctly identified as booleans."""
    np = pytest.importorskip("numpy")
    grid = [[np.bool_(True)], [np.bool_(False)]]
    wire = host_pack_data(grid, force="always")
    assert wire["column_kinds"] == ["bool"]
    unpacked = child_unpack_split_grid(wire)
    assert isinstance(unpacked, np.ndarray)
    assert unpacked.dtype == np.bool_
    assert bool(unpacked[0, 0]) is True
    assert bool(unpacked[1, 0]) is False


def test_split_grid_empty_and_edge_cases():
    """Verify that empty and edge case shapes are handled gracefully without errors."""
    # 1. 2D grid with empty row [[]]
    wire = host_pack_data([[]], force="always")
    assert wire["shape"] == [1, 0]
    assert wire["buffer"] == b""
    assert wire["column_kinds"] == []


def test_split_grid_pure_numeric_fast_path():
    """Verify the purely numeric fast path where strings dictionary is empty."""
    np = pytest.importorskip("numpy")
    grid = [[10.5, 20.5], [30.5, 40.5]]

    wire = host_pack_data(grid, force="always")
    assert wire["strings"] == {}
    assert wire["column_kinds"] == ["float", "float"]

    unpacked = child_unpack_split_grid(wire)
    assert isinstance(unpacked, np.ndarray)
    assert unpacked.shape == (2, 2)
    assert unpacked[1, 0] == pytest.approx(30.5)


def test_split_grid_lattice_promotion_comprehensive():
    """Verify structural type promotions and kinds behavior for all scenarios."""
    # 1. Boolean-only column keeps bool kind in mixed grid
    grid1 = [[True, "apple"], [False, "banana"], [None, "cherry"]]
    assert payload_codec._flatten_grid_to_components(grid1)[2] == ["bool", "float"]

    # 2. Boolean mixed with integers becomes int
    grid2 = [[True], [10], [False]]
    assert payload_codec._flatten_grid_to_components(grid2)[2] == ["int"]

    # 3. Integer mixed with float becomes float
    grid3 = [[10], [1.5], [20]]
    assert payload_codec._flatten_grid_to_components(grid3)[2] == ["float"]

    # 4. Purely numeric grid (no strings) with None forces float
    grid4 = [[10], [None], [20]]
    wire = host_pack_data(grid4, force="always")
    assert wire["column_kinds"] == ["float"]  # promoted to float because strings is empty and has None


def test_host_pack_multi_data_numeric_columns():
    np = pytest.importorskip("numpy")
    ranges = [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]]
    wire = {"__wa_payload__": PAYLOAD_MULTI_DATA, "items": [host_pack_data(g, force="always") for g in ranges]}
    assert is_multi_data(wire)
    assert wire["__wa_payload__"] == PAYLOAD_MULTI_DATA
    assert wire_cell_count(wire) == 6
    unpacked = materialize_inputs(wire)
    assert len(unpacked) == 2
    assert float(np.sum(unpacked[0])) == pytest.approx(6.0)
    assert float(np.sum(unpacked[1])) == pytest.approx(15.0)


def test_host_unpack_multi_data_mixed_grids():
    ranges = [[[1.0, "a"], [2.0, "b"]], [[3.0, "c"]]]
    wire = {"__wa_payload__": PAYLOAD_MULTI_DATA, "items": [host_pack_data(g, force="never") for g in ranges]}
    host_decoded = host_unpack_data(wire)
    assert len(host_decoded) == 2
    assert host_decoded[0] == [[1.0, "a"], [2.0, "b"]]
    assert host_decoded[1] == [[3.0, "c"]]
    child_decoded = materialize_inputs(wire)
    assert isinstance(child_decoded, tuple)
    assert len(child_decoded) == 2
    assert [r.values for r in child_decoded] == host_decoded


def test_child_pack_nested_dict_ndarray() -> None:
    """Nested ndarray in dict values gets split_grid envelopes."""
    np = pytest.importorskip("numpy")
    arr = np.arange(12, dtype=np.float64).reshape(3, 4)
    wire = child_pack_result({"mean": arr}, force="always")
    assert is_split_grid(wire["mean"])
    back = host_unpack_data(wire)
    assert len(back["mean"]) == 3
    assert len(back["mean"][0]) == 4


def test_child_pack_list_of_ndarrays() -> None:
    """List of ndarrays packs each element separately."""
    np = pytest.importorskip("numpy")
    a = np.arange(10, dtype=np.float64)
    wire = child_pack_result([a, a], force="always")
    assert len(wire) == 2
    assert is_split_grid(wire[0])
    assert is_split_grid(wire[1])
    back = host_unpack_data(wire)
    assert len(back) == 2
    assert float(np.sum(back[0])) == pytest.approx(45.0)


def test_child_pack_nested_dict_list_ndarray() -> None:
    """Dict containing list containing ndarray is fully marshalled."""
    np = pytest.importorskip("numpy")
    wire = child_pack_result({"a": [np.arange(10, dtype=np.float64)]}, force="always")
    assert is_split_grid(wire["a"][0])
    back = host_unpack_data(wire)
    assert len(back["a"]) == 1
    assert len(back["a"][0]) == 10


def test_child_pack_grid_regression() -> None:
    """Plain 2D nested lists still use single-grid packing, not element-wise."""
    wire = child_pack_result([[1.0, 2.0], [3.0, 4.0]], force="auto")
    assert isinstance(wire, list)
    assert wire == [[1.0, 2.0], [3.0, 4.0]]


def test_child_pack_non_contiguous_slices():
    """Verify that non-contiguous numpy slices pack successfully without zero-copy buffer issues."""
    np = pytest.importorskip("numpy")

    arr = np.arange(100, dtype=np.float64).reshape(10, 10)
    non_contiguous = arr[::2, ::2]  # Step slice creates non-contiguous array

    wire = child_pack_result(non_contiguous, force="always")
    assert wire["__wa_payload__"] == "split_grid"
    assert wire["shape"] == [5, 5]


# ---------------------------------------------------------------------------
# Dataframe payload (pandas egress envelope) tests
# ---------------------------------------------------------------------------


def test_is_dataframe_payload():
    env = {"__wa_payload__": PAYLOAD_DATAFRAME, "columns": ["A", "B"], "data": [[1, 2], [3, 4]]}
    assert is_dataframe_payload(env) is True
    assert not is_dataframe_payload({"foo": 1})


def test_dataframe_envelope_roundtrips_through_host_unpack():
    # Simulate child: a rectangular grid packed, wrapped as df payload.
    grid = [[10, "x"], [20, "y"]]
    inner = child_pack_result(grid, force="always")
    assert is_split_grid(inner)
    df_env = {
        "__wa_payload__": PAYLOAD_DATAFRAME,
        "columns": ["num", "label"],
        "data": inner,
    }
    unpacked = host_unpack_data(df_env)
    assert is_dataframe_payload(unpacked)
    assert unpacked["columns"] == ["num", "label"]
    data = unpacked["data"]
    # After unpack, inner should be list-of-lists
    assert data == [[10, "x"], [20, "y"]]


def test_wire_cell_count_ndarray_dataframe_uses_size():
    """An ndarray body is rows*cols, not the non-list fallback of 1."""
    np = pytest.importorskip("numpy")
    arr = np.zeros((2, 3))
    env = {"__wa_payload__": PAYLOAD_DATAFRAME, "columns": ["a", "b", "c"], "data": arr}
    assert wire_cell_count(env) == 6
    assert "cells~1" not in describe_wire_value(env)
    assert "cells~6" in describe_wire_value(env)


def test_host_unpack_dataframe_keeps_extra_keys():
    """Unknown envelope fields survive. Rebuilding only the three known keys dropped them."""
    env = {
        "__wa_payload__": PAYLOAD_DATAFRAME,
        "columns": ["a"],
        "data": [[1], [2]],
        "index": ["r0", "r1"],
    }
    unpacked = host_unpack_data(env)
    assert unpacked["index"] == ["r0", "r1"]
    assert unpacked["columns"] == ["a"]
    assert unpacked["data"] == [[1], [2]]


def test_host_unpack_calc_range_keeps_extra_keys():
    """Unknown calc_range fields survive, same as the dataframe shallow copy.

    Rebuilding only shape/data/address dropped them. Nested split_grid data
    is still unpacked.
    """
    inner = host_pack_data([[1, 2], [3, 4]], force="always")
    env = {
        "__wa_payload__": PAYLOAD_CALC_RANGE,
        "shape": [2, 2],
        "data": inner,
        "address": "Sheet1.A1:B2",
        "sheet": "Sheet1",
    }
    unpacked = host_unpack_data(env)
    assert unpacked["sheet"] == "Sheet1"
    assert unpacked["address"] == "Sheet1.A1:B2"
    assert unpacked["shape"] == [2, 2]
    assert unpacked["__wa_payload__"] == PAYLOAD_CALC_RANGE
    assert unpacked["data"] == [[1, 2], [3, 4]]


def test_dataframe_host_unpack_preserves_split_grid_for_numeric():
    np = pytest.importorskip("numpy")
    arr = np.array([[1.0, 2.0], [3.0, 4.0]])
    inner = child_pack_result(arr, force="always")
    df_env = {"__wa_payload__": PAYLOAD_DATAFRAME, "columns": ["c0", "c1"], "data": inner}
    unpacked = host_unpack_data(df_env)
    assert unpacked["columns"] == ["c0", "c1"]
    # numeric path keeps list after host unpack (not ndarray on host)
    assert isinstance(unpacked["data"], list)
    assert unpacked["data"][0][0] == pytest.approx(1.0)


def test_date_and_datetime_serialization_handling():
    """Verify how dates and datetimes are handled when passing through the host/child bridge.

    This verifies that:
    1. Python datetime/date objects below threshold (pickle list path) preserve their types.
    2. Python datetime/date objects above threshold (split_grid) are coerced to strings on the wire.
    3. NumPy datetime64 arrays passed straight to child_pack_result raise (no epoch-day floats).
    4. Pandas Timestamps are correctly coerced to strings under split_grid.
    """
    np = pytest.importorskip("numpy")
    pd = pytest.importorskip("pandas")
    import datetime

    # 1. Below threshold (plain list path / pickle)
    d = datetime.date(2026, 6, 25)
    dt = datetime.datetime(2026, 6, 25, 14, 30, 0)

    wire_list = host_pack_data([[d, dt]], force="never")
    (rng,) = materialize_inputs(wire_list)
    assert rng.values == [[d, dt]]

    # 2. Above threshold (split_grid / always binary)
    grid = [[d, dt] * 50]  # 100 cells
    wire_sg = host_pack_data(grid, force="always")
    assert wire_sg["__wa_payload__"] == PAYLOAD_SPLIT_GRID

    # Verify they were treated as strings in the strings dict
    assert 0 in wire_sg["strings"]
    assert wire_sg["strings"][0] == "2026-06-25"
    assert wire_sg["strings"][1] == "2026-06-25 14:30:00"

    # Child unpacks them as strings
    child_unpacked_sg = child_unpack_split_grid(wire_sg)
    assert isinstance(child_unpacked_sg, list)
    assert child_unpacked_sg[0][0] == "2026-06-25"
    assert child_unpacked_sg[0][1] == "2026-06-25 14:30:00"

    # 3. NumPy datetime64 must not become epoch-day floats or ns integers.
    # serialize_result converts these first; a direct pack raises.
    arr = np.array([np.datetime64("2026-06-25"), np.datetime64("2026-06-26")])
    with pytest.raises(ValueError, match="datetime64"):
        child_pack_result(arr, force="always")
    with pytest.raises(ValueError, match="datetime64"):
        payload_codec.child_pack_split_grid(arr)
    with pytest.raises(ValueError, match="timedelta64"):
        child_pack_result(np.array([np.timedelta64(1, "D")]), force="never")

    # 4. Pandas Timestamps under split_grid (above threshold)
    ts = pd.Timestamp("2026-06-25 14:30:00")
    grid_ts = [[ts] * 100]
    wire_ts = host_pack_data(grid_ts, force="always")
    assert wire_ts["__wa_payload__"] == PAYLOAD_SPLIT_GRID
    assert wire_ts["strings"][0] == "2026-06-25 14:30:00"

    child_unpacked_ts = child_unpack_split_grid(wire_ts)
    assert child_unpacked_ts[0][0] == "2026-06-25 14:30:00"


def test_invalidate_host_cython_accelerator_clears_globals_and_modules() -> None:
    import sys
    import types

    prev_2d = payload_codec.fast_flatten_grid_2d
    prev_1d = payload_codec.fast_flatten_grid_1d
    prev_reason = payload_codec._CYTHON_ACCELERATOR_INACTIVE_REASON
    fake = types.ModuleType("writeragent_vec")
    fake.fast_flatten_grid_2d = object()
    sys.modules["writeragent_vec"] = fake
    sys.modules["writeragent_vec.pack"] = types.ModuleType("writeragent_vec.pack")

    try:
        payload_codec.fast_flatten_grid_2d = object()
        payload_codec.fast_flatten_grid_1d = object()
        payload_codec._CYTHON_ACCELERATOR_INACTIVE_REASON = "not found"

        payload_codec.invalidate_host_cython_accelerator()

        assert payload_codec.fast_flatten_grid_2d is None
        assert payload_codec.fast_flatten_grid_1d is None
        assert payload_codec._CYTHON_ACCELERATOR_INACTIVE_REASON is None
        assert "writeragent_vec" not in sys.modules
        assert "writeragent_vec.pack" not in sys.modules
    finally:
        payload_codec.fast_flatten_grid_2d = prev_2d
        payload_codec.fast_flatten_grid_1d = prev_1d
        payload_codec._CYTHON_ACCELERATOR_INACTIVE_REASON = prev_reason
        sys.modules.pop("writeragent_vec", None)
        sys.modules.pop("writeragent_vec.pack", None)


def test_host_cython_status_line_report_only_by_default() -> None:
    prev_2d = payload_codec.fast_flatten_grid_2d
    prev_loc = payload_codec._CYTHON_ACCELERATOR_LOCATION
    prev_reason = payload_codec._CYTHON_ACCELERATOR_INACTIVE_REASON
    try:
        with patch.object(payload_codec, "load_cython_accelerator") as mock_load:
            payload_codec.fast_flatten_grid_2d = None
            payload_codec._CYTHON_ACCELERATOR_LOCATION = None
            payload_codec._CYTHON_ACCELERATOR_INACTIVE_REASON = None
            line = payload_codec.host_cython_status_line()
            mock_load.assert_not_called()
            assert line == "Cython Accelerator: Inactive (Pure Python)"

            payload_codec.fast_flatten_grid_2d = object()
            payload_codec._CYTHON_ACCELERATOR_LOCATION = "writeragent_vec"
            assert (
                payload_codec.host_cython_status_line(reload=True)
                == "Cython Accelerator: Active (Optimized, source: writeragent_vec)"
            )
            mock_load.assert_called_once()
    finally:
        payload_codec.fast_flatten_grid_2d = prev_2d
        payload_codec._CYTHON_ACCELERATOR_LOCATION = prev_loc
        payload_codec._CYTHON_ACCELERATOR_INACTIVE_REASON = prev_reason


def _reloadable_accelerator(monkeypatch: pytest.MonkeyPatch):
    # load_cython_accelerator() rewrites these module globals
    monkeypatch.setattr(payload_codec, "_CYTHON_ACCELERATOR_LOCATION", payload_codec._CYTHON_ACCELERATOR_LOCATION)
    monkeypatch.setattr(payload_codec, "_CYTHON_ACCELERATOR_INACTIVE_REASON", None)
    monkeypatch.setattr(payload_codec, "fast_flatten_grid_1d", payload_codec.fast_flatten_grid_1d)
    monkeypatch.setattr(payload_codec, "fast_flatten_grid_2d", None)
    return payload_codec


def test_host_pack_data_tuple_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    # ensure it doesn't crash cython accelerator due to PyList_GET_ITEM on tuple
    grid = [(1.0, 2.0), (3.0, 4.0)]
    payload_codec = _reloadable_accelerator(monkeypatch)
    payload_codec.load_cython_accelerator()

    # Will crash if bug is present
    wire = host_pack_data(grid, force="always")

    # Verify it packed properly
    assert is_split_grid(wire)
    arr, str_map, types, shape = payload_codec._flatten_grid_to_components(grid)
    assert shape == [2, 2]


def test_host_pack_data_numpy_str(monkeypatch: pytest.MonkeyPatch) -> None:
    np = pytest.importorskip("numpy")

    grid = [["0123", np.str_("0123")]]

    # stdlib test
    monkeypatch.setattr(payload_codec, "fast_flatten_grid_2d", None)
    arr, str_map, types, shape = payload_codec._flatten_grid_to_components(grid)
    assert str_map[0] == "0123"
    assert str_map[1] == "0123"
    # np.str_ must not ride the strings map; host pickle has no NumPy.
    assert type(str_map[0]) is str
    assert type(str_map[1]) is str

    # accel test
    _reloadable_accelerator(monkeypatch)
    payload_codec.load_cython_accelerator()

    if payload_codec.fast_flatten_grid_2d is not None:
        arr, str_map, types, shape = payload_codec._flatten_grid_to_components(grid)
        assert str_map[0] == "0123"
        assert str_map[1] == "0123"
        assert type(str_map[0]) is str
        assert type(str_map[1]) is str


def test_child_pack_result_dict_key_collision_raises() -> None:
    """{1: "a", "1": "b"} must not silently drop "a" when keys are stringified."""
    with pytest.raises(ValueError, match="collide"):
        child_pack_result({1: "a", "1": "b"})
    assert child_pack_result({1: "a"}) == {"1": "a"}


def test_split_grid_unpack_rejects_non_str_string_value() -> None:
    envelope = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [1],
        "buffer": array.array("d", [1.0]).tobytes(),
        "strings": {0: 5},
    }
    with pytest.raises(ValueError, match="must be str"):
        host_unpack_split_grid(envelope)


def test_host_unpack_int_column_inf_raises() -> None:
    """A corrupt int column containing inf is OverflowError, not a swallowed contract miss."""
    wire = payload_codec.host_pack_split_grid([[1, 2], [3, 4]])
    buf = array.array("d")
    buf.frombytes(wire["buffer"])
    buf[0] = float("inf")
    wire["buffer"] = buf.tobytes()
    with pytest.raises(OverflowError):
        host_unpack_split_grid(wire)


def test_flatten_rejects_jagged_before_accelerator() -> None:
    """Jagged rows raise even if a native flattener would pad them."""
    called: list[bool] = []

    def fake_flatten(_grid: list, _ncols: int):
        called.append(True)
        return array.array("d", [1.0, 2.0, 3.0]), {}, [0, 0], [False, False], False

    orig = payload_codec.fast_flatten_grid_2d
    payload_codec.fast_flatten_grid_2d = fake_flatten
    try:
        with pytest.raises(ValueError, match="Uneven"):
            payload_codec._flatten_grid_to_components([[1, 2], [3]])
    finally:
        payload_codec.fast_flatten_grid_2d = orig
    assert called == []


def test_flatten_falls_back_when_accelerator_length_mismatches() -> None:
    """A short accelerator buffer must not replace the stdlib flatten."""

    def fake_flatten(_grid: list, _ncols: int):
        return array.array("d", [9.0]), {}, [3], [False], False

    orig = payload_codec.fast_flatten_grid_2d
    payload_codec.fast_flatten_grid_2d = fake_flatten
    try:
        buf, _strings, kinds, shape = payload_codec._flatten_grid_to_components([[1, 2]])
    finally:
        payload_codec.fast_flatten_grid_2d = orig
    assert shape == [1, 2]
    assert len(buf) == 2
    assert list(buf) == [1.0, 2.0]
    assert kinds == ["int", "int"]


def test_flatten_1d_falls_back_when_accelerator_length_mismatches() -> None:
    """A short 1D native buffer must not replace the stdlib flatten."""

    def fake_flatten(_grid: list):
        return array.array("d", [9.0]), {}, [3], [False], False

    orig = payload_codec.fast_flatten_grid_1d
    payload_codec.fast_flatten_grid_1d = fake_flatten
    try:
        buf, _strings, kinds, shape = payload_codec._flatten_grid_to_components([1, 2, 3])
    finally:
        payload_codec.fast_flatten_grid_1d = orig
    assert shape == [3]
    assert list(buf) == [1.0, 2.0, 3.0]
    assert kinds == ["int"]


def test_child_pack_list_of_grids_does_not_stringify_cells() -> None:
    """A rectangular list of grids is not one split_grid of str(cell)."""
    nested = [[[i], [i]] for i in range(60)]
    back = host_unpack_data(child_pack_result(nested))
    assert back[0] == [[0], [0]]
    assert back[59] == [[59], [59]]
    small = [[[i], [i]] for i in range(10)]
    assert child_pack_result(small) == small


def test_wire_cell_count_cycle_raises() -> None:
    """A self-referential multi_data raises ValueError, and the log summary does not."""
    wire: dict[str, object] = {"__wa_payload__": PAYLOAD_MULTI_DATA, "items": []}
    items = wire["items"]
    assert isinstance(items, list)
    items.append(wire)
    with pytest.raises(ValueError, match="maximum recursion depth"):
        wire_cell_count(wire)
    describe_wire_value(wire)


def test_child_pack_rank3_is_list_of_planes() -> None:
    """Rank 3+ is not a split_grid envelope. Each plane packs on its own."""
    np = pytest.importorskip("numpy")
    arr = np.arange(125).reshape(5, 5, 5)
    packed = child_pack_result(arr, force="always")
    assert isinstance(packed, list)
    assert len(packed) == 5
    assert is_split_grid(packed) is False
    assert is_split_grid(packed[0]) is True
    back = host_unpack_data(packed)
    assert back[0][0][0] == 0
    assert back[4][4][4] == 124

    small = child_pack_result(np.arange(8).reshape(2, 2, 2))
    assert small == [[[0, 1], [2, 3]], [[4, 5], [6, 7]]]


def test_child_pack_split_grid_rejects_rank_and_complex() -> None:
    np = pytest.importorskip("numpy")
    with pytest.raises(ValueError, match="rank 1 or 2"):
        payload_codec.child_pack_split_grid(np.zeros((2, 2, 2)))
    with pytest.raises(ValueError, match="i/u/f/b"):
        payload_codec.child_pack_split_grid(np.zeros((2, 2), dtype=complex))
    assert child_pack_result(np.array(3), force="always") == 3


def test_child_pack_complex_keeps_imaginary_part() -> None:
    """Complex ndarray egress must stringify the full complex literal, not float64 real parts only."""
    np = pytest.importorskip("numpy")
    arr = np.array([[1 + 2j, 3 + 4j], [5 + 6j, 7 + 8j]])
    wire = child_pack_result(arr, force="always")
    assert is_split_grid(wire)
    back = host_unpack_data(wire)
    assert back[0][0] == "(1+2j)"
    assert back[1][1] == "(7+8j)"


def test_host_unpack_nonuniform_bool_two_is_false() -> None:
    """A bool-tagged 2.0 is False on the mixed path, matching the uniform path. NaN stays NaN."""
    two = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "dtype": "float64",
        "shape": [1, 2],
        "buffer": array.array("d", [2.0, 1.5]).tobytes(),
        "strings": {},
        "column_kinds": ["bool", "float"],
    }
    assert host_unpack_split_grid(two) == [[False, 1.5]]
    nan_env = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "dtype": "float64",
        "shape": [1, 2],
        "buffer": array.array("d", [float("nan"), 1.5]).tobytes(),
        "strings": {},
        "column_kinds": ["bool", "float"],
    }
    unpacked = host_unpack_split_grid(nan_env)
    assert math.isnan(unpacked[0][0])
    assert unpacked[0][1] == 1.5


def test_flatten_overflow_int_is_text_on_both_paths() -> None:
    """Integers past float64 range must become text cells, not raise OverflowError.

    The fast lane is a numeric cell with no earlier string. An earlier string
    forces the slow lane. Both paths must agree for both signs, stdlib and Cython.
    """
    from plugin.scripting.payload_codec import host_pack_split_grid

    huge = 10**400
    neg = -huge

    def _check() -> None:
        alone = host_pack_split_grid([[huge, neg]])
        assert alone["strings"][0] == str(huge)
        assert alone["strings"][1] == str(neg)
        assert host_unpack_split_grid(alone) == [[str(huge), str(neg)]]

        mixed = host_pack_split_grid([["02138", huge], [neg, "x"]])
        assert mixed["strings"][1] == str(huge)
        assert mixed["strings"][2] == str(neg)
        assert host_unpack_split_grid(mixed) == [["02138", str(huge)], [str(neg), "x"]]

        flat = host_pack_split_grid([huge, 1, neg])
        assert flat["strings"][0] == str(huge)
        assert flat["strings"][2] == str(neg)
        assert 1 not in flat["strings"]
        assert host_unpack_split_grid(flat) == [str(huge), 1, str(neg)]

        after_text = host_pack_split_grid(["zip", neg])
        assert after_text["strings"][0] == "zip"
        assert after_text["strings"][1] == str(neg)

    with cython_accelerator_context(enabled=False):
        _check()
    if payload_codec.fast_flatten_grid_1d is not None:
        _check()


def test_huge_int_list_serializes_as_text() -> None:
    """Egress of a >=BINARY_MIN_CELLS list of huge ints must not fail the worker."""
    from plugin.scripting.venv.venv_sandbox import serialize_result

    huge = 10**400
    packed = serialize_result([huge, -(huge)] * (BINARY_MIN_CELLS // 2))
    assert is_split_grid(packed)
    assert packed["strings"][0] == str(huge)
    assert packed["strings"][1] == str(-huge)
    restored = host_unpack_data(packed)
    assert restored[0] == str(huge)
    assert restored[1] == str(-huge)


def test_numpy_complex_scalar_keeps_imaginary_part() -> None:
    """NumPy complex scalars must stringify as text, not lose the imaginary part via float().

    np.complex128 is a builtin complex; complex64 and clongdouble are not, so
    the check is dtype.kind == "c". np.full(dtype=object) unboxes complex128
    to builtin complex, which was already text. This builds an object array
    that still holds the NumPy scalars, the path serialize_result packs.
    """
    np = pytest.importorskip("numpy")
    from plugin.scripting.payload_codec import host_pack_split_grid
    from plugin.scripting.venv.venv_sandbox import serialize_result

    cells = [
        np.complex64(1 + 2j),
        np.complex128(1 + 2j),
        np.clongdouble(1 + 2j),
    ]

    def _check() -> None:
        wire = host_pack_split_grid([cells])
        assert wire["strings"] == {i: str(cell) for i, cell in enumerate(cells)}
        assert all("2j" in text for text in wire["strings"].values())
        assert host_unpack_split_grid(wire) == [[str(cell) for cell in cells]]

        after = host_pack_split_grid([["02138", cells[0]]])
        assert after["strings"][0] == "02138"
        assert "2j" in after["strings"][1]
        assert host_unpack_split_grid(after)[0][1] != 1.0

        flat = host_pack_split_grid(cells)
        assert flat["strings"][0] == str(cells[0])
        assert "2j" in flat["strings"][1]
        assert "2j" in flat["strings"][2]

    with cython_accelerator_context(enabled=False):
        _check()
    if payload_codec.fast_flatten_grid_2d is not None:
        _check()

    obj = np.empty((BINARY_MIN_CELLS, 2), dtype=object)
    for row in range(BINARY_MIN_CELLS):
        obj[row, 0] = cells[0]
        obj[row, 1] = cells[1]
    assert type(obj[0, 0]) is np.complex64
    assert type(obj[0, 1]) is np.complex128
    packed = serialize_result(obj)
    # to_wire keeps builtin complex values out of split_grid, so serialize_result
    # preserves complex objects instead of stringifying them.
    assert not is_split_grid(packed)
    restored = host_unpack_data(packed)
    assert restored[0] == [1 + 2j, 1 + 2j]
    assert all(type(v) is complex for v in restored[0])

    bad_obj = np.empty((BINARY_MIN_CELLS, 1), dtype=object)
    bad_obj[:] = np.clongdouble(1 + 2j)
    with pytest.raises(ValueError, match="clongdouble"):
        serialize_result(bad_obj)


def test_flatten_overflow_fraction_is_text_without_accelerator() -> None:
    """A huge Fraction is text on the stdlib path, matching Cython _flatten_cell.

    The fast path catches OverflowError and retries the slow helper. An earlier
    text cell forces the slow path directly. Both paths must encode huge Fraction as text.
    """
    from fractions import Fraction

    huge = Fraction(10**309)
    orig = payload_codec.fast_flatten_grid_2d
    payload_codec.fast_flatten_grid_2d = None
    try:
        alone = payload_codec.host_pack_split_grid([[huge]])
        assert alone["strings"][0] == str(huge)
        mixed = payload_codec.host_pack_split_grid([["02138", huge]])
        assert mixed["strings"][0] == "02138"
        assert mixed["strings"][1] == str(huge)
    finally:
        payload_codec.fast_flatten_grid_2d = orig


def test_split_grid_unpack_rejects_duplicate_stringified_keys() -> None:
    """Keys that int() to the same index (1 and \"1\") must not last-wins."""
    pytest.importorskip("numpy")
    envelope = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [2],
        "buffer": array.array("d", [float("nan"), 1.0]).tobytes(),
        "strings": {0: "a", "0": "b"},
        "column_kinds": ["float"],
    }
    with pytest.raises(ValueError, match="collide"):
        host_unpack_split_grid(envelope)
    with pytest.raises(ValueError, match="collide"):
        child_unpack_split_grid(envelope)


def test_host_pack_empty_rows_skip_binary_shortcut() -> None:
    """Zero-width rows are not a split_grid. A non-empty first row still is."""
    empty = [[] for _ in range(BINARY_MIN_CELLS)]
    assert not is_split_grid(host_pack_data(empty, force="auto"))
    filled = [[1.0] for _ in range(BINARY_MIN_CELLS)]
    assert is_split_grid(host_pack_data(filled, force="auto"))


def test_child_pack_namedtuple_of_ndarrays_is_plain_tuple() -> None:
    """Tuple subclasses collapse to tuple and do not call type(obj)(items)."""
    from collections import namedtuple

    np = pytest.importorskip("numpy")
    Point = namedtuple("Point", "x y")
    arr = np.zeros((4, 4))
    out = child_pack_result(Point(arr, arr), force="always")
    assert type(out) is tuple
    assert len(out) == 2
    assert is_split_grid(out[0])
    assert is_split_grid(out[1])
    unpacked = host_unpack_data(Point(1, 2))
    assert type(unpacked) is tuple
    assert unpacked == (1, 2)


def test_host_unpack_depth_cap_raises_before_recursion_error() -> None:
    """The cap stays under the default recursion limit, so a cycle is ValueError."""
    from plugin.scripting.payload_codec import _MAX_UNPACK_DEPTH

    nested: object = 0
    for unused in range(_MAX_UNPACK_DEPTH):
        nested = [nested]
    out = host_unpack_data(nested)
    for unused in range(_MAX_UNPACK_DEPTH):
        assert isinstance(out, list) and len(out) == 1
        out = out[0]
    assert out == 0

    one_past: object = 0
    for unused in range(_MAX_UNPACK_DEPTH + 1):
        one_past = [one_past]
    with pytest.raises(ValueError, match="maximum recursion depth"):
        host_unpack_data(one_past)

    cyclic: list[object] = []
    cyclic.append(cyclic)
    with pytest.raises(ValueError, match="maximum recursion depth"):
        host_unpack_data(cyclic)


def test_find_image_payloads_shared_image_and_wrapper() -> None:
    """A shared image dict counts twice. A shared wrapper is walked once."""
    from plugin.scripting.payload_codec import PAYLOAD_IMAGE, find_image_payloads

    img = {"__wa_payload__": PAYLOAD_IMAGE, "data": b"png", "format": "png"}
    assert find_image_payloads({"a": img, "b": img}) == [img, img]
    box = {"image": img}
    assert find_image_payloads({"a": box, "b": box}) == [img]


def test_is_only_image_payloads_cycles_do_not_rely_on_depth_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cyclic list, tuple or multi_data is rejected by identity, not by reaching the depth cap."""
    # With the cap out of reach, only the identity check stops the recursion.
    monkeypatch.setattr(payload_codec, "_MAX_IMAGE_DEPTH", sys.maxsize)
    img = pack_image_envelope(b"x", "png")

    cyclic_list: list[object] = [img]
    cyclic_list.append(cyclic_list)
    assert is_only_image_payloads(cyclic_list) is False

    inner: list[object] = [img]
    cyclic_tuple = (inner,)
    inner.append(cyclic_tuple)
    assert is_only_image_payloads(cyclic_tuple) is False

    items: list[object] = [img]
    envelope = pack_multi_data_envelope(items)
    items.append(envelope)
    assert is_only_image_payloads(envelope) is False


def test_is_only_image_payloads_accepts_shared_wrappers() -> None:
    """The same wrapper used by two siblings is not a cycle."""
    img = pack_image_envelope(b"x", "png")
    shared_list = [img]
    assert is_only_image_payloads([shared_list, shared_list]) is True
    shared_envelope = pack_multi_data_envelope([img])
    assert is_only_image_payloads(pack_multi_data_envelope([shared_envelope, shared_envelope])) is True
    assert is_only_image_payloads([shared_list, shared_list, 1]) is False


def test_is_only_image_payloads_multi_data_depth_matches_find() -> None:
    """Nested multi_data envelopes reach the depth cap at the same level as find_image_payloads."""
    img = pack_image_envelope(b"x", "png")
    # Each envelope is two levels (the dict and its items list), so the image sits at 2 * levels.
    # Its parent list sits at 2 * levels - 1, and that must not be past the cap.
    deepest_ok = (payload_codec._MAX_IMAGE_DEPTH + 1) // 2
    node: dict[str, object] = img
    for _idx in range(deepest_ok):
        node = pack_multi_data_envelope([node])
    assert find_image_payloads(node) == [img]
    assert is_only_image_payloads(node) is True

    node = pack_multi_data_envelope([node])
    assert find_image_payloads(node) == []
    assert is_only_image_payloads(node) is False


def test_strip_image_payloads() -> None:
    from plugin.scripting.payload_codec import PAYLOAD_IMAGE, strip_image_payloads

    image = {"__wa_payload__": PAYLOAD_IMAGE, "data": b"123", "format": "png"}
    assert strip_image_payloads(image) == "<image>"

    res_list = strip_image_payloads([1, None, image, 3])
    assert res_list == [1, None, "<image>", 3]
    assert len(res_list) == 4

    assert strip_image_payloads([[1, 2]]) == [[1, 2]]

    res_dict = strip_image_payloads({"a": None, "b": image})
    assert res_dict == {"a": None, "b": "<image>"}

    assert strip_image_payloads([1, image, {"a": image}]) == [1, "<image>", {"a": "<image>"}]


def test_strip_image_payloads_cycle_shared_subtree_and_colliding_keys() -> None:
    """A cyclic result is bounded, not RecursionError; 1 vs '1' keys refuse to drop a value."""
    from plugin.scripting.payload_codec import PAYLOAD_IMAGE, strip_image_payloads

    image = {"__wa_payload__": PAYLOAD_IMAGE, "data": b"1", "format": "png"}
    node: list = [{"img": image}]
    node.append(node)
    out = strip_image_payloads(node)
    assert out[0] == {"img": "<image>"}

    shared = {"a": image, "b": image}
    assert strip_image_payloads(shared) == {"a": "<image>", "b": "<image>"}

    with pytest.raises(ValueError):
        strip_image_payloads({1: "a", "1": "b"})


def test_write_image_payload_to_temp_unlinks_when_write_fails() -> None:
    """When payload bytes are invalid, delete=False temps must still be unlinked."""
    import os
    import tempfile

    from plugin.scripting.payload_codec import write_image_payload_to_temp

    created: list[str] = []
    real = tempfile.NamedTemporaryFile

    def _tracking(*args, **kwargs):
        tmp = real(*args, **kwargs)
        created.append(tmp.name)
        return tmp

    with patch("plugin.scripting.payload_codec.tempfile.NamedTemporaryFile", _tracking):
        with pytest.raises(TypeError):
            write_image_payload_to_temp({"data": object(), "format": "png"})
    assert len(created) == 1
    assert not os.path.exists(created[0])


def test_mixed_int_float_child_stays_float64_host_emits_ints() -> None:
    """Empty-strings mixed kinds: child is one float64 view; host ints the int column.

    normalize_for_oracle turns integral floats into int, so the A/B suite
    does not catch this. A homogeneous ndarray cannot store both dtypes.
    """
    np = pytest.importorskip("numpy")
    envelope = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "dtype": "float64",
        "shape": [1, 2],
        "buffer": array.array("d", [2.0, 1.5]).tobytes(),
        "strings": {},
        "column_kinds": ["int", "float"],
    }
    child = child_unpack_split_grid(envelope)
    assert isinstance(child, np.ndarray)
    assert child.dtype == np.float64
    assert child.flags.writeable is False
    assert float(child[0, 0]) == 2.0
    assert float(child[0, 1]) == 1.5
    host = host_unpack_split_grid(envelope)
    assert host == [[2, 1.5]]
    assert type(host[0][0]) is int


@pytest.mark.parametrize(
    "value, value_2",
    [
        pytest.param("png", b"\x89PNG\r\n\x1a\nfake", id="test_is_image_payload_valid_png"),
        pytest.param("svg", b"<svg xmlns=...></svg>", id="test_is_image_payload_valid_svg"),
    ],
)
def test_is_image_payload_valid_png(value, value_2):
    payload = {"__wa_payload__": "image", "format": value, "data": value_2}
    assert is_image_payload(payload) is True


@pytest.mark.parametrize(
    "value, value_2",
    [
        pytest.param("__wa_payload__", "image", id="test_is_image_payload_missing_data"),
        pytest.param("foo", "bar", id="test_is_image_payload_unrelated_dict"),
    ],
)
def test_is_image_payload_missing_data(value, value_2):
    assert is_image_payload({value: value_2}) is False


def test_is_image_payload_wrong_type():
    assert is_image_payload({"__wa_payload__": "image", "data": "not bytes"}) is False


def test_is_image_payload_non_dict():
    assert is_image_payload([1, 2, 3]) is False
    assert is_image_payload(42) is False
    assert is_image_payload(None) is False


def test_describe_wire_value_image():
    payload = {"__wa_payload__": "image", "format": "png", "data": b"\x89PNG" * 10}
    desc = describe_wire_value(payload)
    assert "image" in desc
    assert "png" in desc
    assert "40" in desc  # 4 bytes * 10


def test_host_unpack_data_passthrough():
    payload = {"__wa_payload__": "image", "format": "png", "data": b"\x89PNGtest"}
    result = host_unpack_data(payload)
    assert result is payload


def _class_in_module(name: str, module: str) -> type:
    cls = type(name, (), {})
    cls.__module__ = module
    return cls


def test_type_module_root_is_the_top_level_package():
    assert payload_codec.type_module_root(_class_in_module("MaskedArray", "numpy.ma.core")) == "numpy"
    assert payload_codec.type_module_root(int) == "builtins"


def test_is_ndarray_accepts_an_ndarray_defined_in_a_numpy_submodule():
    assert payload_codec.is_ndarray(_class_in_module("ndarray", "numpy.lib.mixins")())
    assert not payload_codec.is_ndarray(_class_in_module("MaskedArray", "numpy.ma.core")())
    assert not payload_codec.is_ndarray(_class_in_module("ndarray", "numpyish")())


def test_split_grid_unpack_refuses_empty_shape_larger_than_sheet() -> None:
    """Zero-cell split_grid envelopes past Calc sheet extents raise ValueError on host and child."""
    too_tall = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [DEAL_MAX_ROW_INDEX + 2, 0],
        "buffer": b"",
        "strings": {},
    }
    too_wide = {
        "__wa_payload__": PAYLOAD_SPLIT_GRID,
        "shape": [0, DEAL_MAX_COL_INDEX + 2],
        "buffer": b"",
        "strings": {},
    }
    with pytest.raises(ValueError, match="exceeds Calc sheet limits"):
        host_unpack_split_grid(too_tall)
    with pytest.raises(ValueError, match="exceeds Calc sheet limits"):
        host_unpack_split_grid(too_wide)

    assert host_unpack_split_grid(
        {"__wa_payload__": PAYLOAD_SPLIT_GRID, "shape": [3, 0], "buffer": b"", "strings": {}}
    ) == [[], [], []]
    assert host_unpack_split_grid(
        {"__wa_payload__": PAYLOAD_SPLIT_GRID, "shape": [0, 4], "buffer": b"", "strings": {}}
    ) == []

    pytest.importorskip("numpy")
    with pytest.raises(ValueError, match="exceeds Calc sheet limits"):
        child_unpack_split_grid(too_tall)
    with pytest.raises(ValueError, match="exceeds Calc sheet limits"):
        child_unpack_split_grid(too_wide)


def test_host_pack_split_grid_hands_accelerator_exact_list_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-list rows (tuples, namedtuples) are copied to exact lists before fast_flatten_grid_2d."""
    pair = namedtuple("Pair", ("a", "b"))
    recorded: list[type] = []

    def fake(grid: list[list[object]], _ncols: int) -> object:
        recorded.extend(type(row) for row in grid)
        raise RuntimeError("fallback to stdlib")

    monkeypatch.setattr(payload_codec, "fast_flatten_grid_2d", fake)
    wire = host_pack_split_grid([(1, 2), pair(3, 4)])
    assert recorded == [list, list]
    assert host_unpack_split_grid(wire) == [[1, 2], [3, 4]]


def test_image_payload_at_depth_cap_is_found_and_stripped_together() -> None:
    """find_image_payloads and strip_image_payloads agree at and past the image depth cap."""
    img = pack_image_envelope(b"\x89PNGdata", "png")

    at_cap: object = img
    for _idx in range(13):
        at_cap = [at_cap]
    assert find_image_payloads(at_cap) == [img]
    stripped = strip_image_payloads(at_cap)
    node = stripped
    for _idx in range(13):
        assert isinstance(node, list) and len(node) == 1
        node = node[0]
    assert node == "<image>"

    past_cap = [at_cap]
    assert find_image_payloads(past_cap) == []
    unchanged = strip_image_payloads(past_cap)
    node = unchanged
    for _idx in range(14):
        assert isinstance(node, list) and len(node) == 1
        node = node[0]
    assert node == img
