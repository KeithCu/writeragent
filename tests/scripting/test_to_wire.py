from __future__ import annotations

import collections
import datetime
import decimal
import io
import itertools
import math
import struct
import threading
from typing import Any

import pytest

from plugin.framework.ipc import HOST_PICKLE_LEAF_TYPES, pack_pickle_frame, unpack_pickle_frame
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.payload_codec import (
    BINARY_MIN_CELLS,
    PAYLOAD_CALC_RANGE,
    PAYLOAD_DATAFRAME,
    host_unpack_data,
    is_split_grid,
)
from plugin.scripting.venv.calc_functions_util import CalcErrorToken, CalcText
from plugin.scripting.venv.to_wire import UnsupportedResultTypeError, to_wire
from tests.scripting.sandbox_support import sandbox_run


def test_pickle_scalars_and_leaves():
    """Pickle preserves float nan, bytes, sets; drops tz; rejects sNaN; packs large lists."""
    nan_val = to_wire(float("nan"))
    assert isinstance(nan_val, float)
    assert math.isnan(nan_val)

    assert to_wire(b"ab") == b"ab"
    assert to_wire(bytearray(b"ab")) == bytearray(b"ab")
    assert to_wire({1}) == {1}
    assert to_wire(frozenset({1})) == frozenset({1})

    dt = datetime.datetime(2026, 8, 13, 14, 30, tzinfo=datetime.timezone.utc)
    assert to_wire(dt) == "2026-08-13T14:30:00"

    assert is_split_grid(to_wire(list(range(200))))

    with pytest.raises(ValueError):
        to_wire(decimal.Decimal("sNaN"))


def test_pickle_numpy_scalar_subclasses_become_builtins():
    import pickle

    np = pytest.importorskip("numpy")
    samples = [
        np.str_("hello"),
        [np.str_("nested")],
        {np.str_("in_set")},
        {"k": np.str_("val")},
        np.bytes_(b"raw"),
        np.complex128(1 + 2j),
    ]
    for sample in samples:
        wired = to_wire(sample)
        assert b"numpy" not in pickle.dumps(wired, protocol=5)
    assert type(to_wire(np.str_("hello"))) is str
    assert type(to_wire(np.bytes_(b"raw"))) is bytes
    assert type(to_wire(np.complex128(1 + 2j))) is complex
    assert to_wire(np.complex64(complex("nan"))) is None


def test_pickle_dataframe_depth_nine():
    """Pickle converts DataFrame nested 9 or more lists deep (behaviour change from depth cap 8)."""
    pd = pytest.importorskip("pandas")
    df = pd.DataFrame({"a": [1, 2]})

    cur: Any = df
    for _ in range(9):
        cur = [cur]

    res = to_wire(cur)
    node = res
    for _ in range(9):
        assert isinstance(node, list)
        assert len(node) == 1
        node = node[0]

    assert isinstance(node, dict)
    assert node.get("__wa_payload__") == PAYLOAD_DATAFRAME
    assert node.get("columns") == ["a"]


def test_figure_svg_bytes_are_stable_across_renders():
    """Rendering the same figure twice gives identical SVG bytes, so the Calc digest cache hits."""
    plt = pytest.importorskip("matplotlib.pyplot")
    import hashlib

    from plugin.scripting.venv.to_wire import figure_to_image_payload

    fig, ax = plt.subplots()
    ax.plot([1, 2, 3])
    first = figure_to_image_payload(fig)["data"]
    second = figure_to_image_payload(fig)["data"]
    plt.close(fig)

    # Revert target: metadata={"Date": None} and the fixed svg.hashsalt in figure_to_image_payload
    assert hashlib.sha256(first).hexdigest() == hashlib.sha256(second).hexdigest()


def test_leaf_assertion_on_pickle_result():
    """Walk a pickle result and verify every leaf is in HOST_PICKLE_LEAF_TYPES and dict keys are str."""
    pd = pytest.importorskip("pandas")
    sample_df = pd.DataFrame({"val": [1, 2]})

    data = {
        "date": datetime.date(2026, 8, 13),
        "dec": decimal.Decimal("2.5"),
        "df": sample_df,
        "set": {10, 20},
        "bytes": b"xyz",
    }

    result = to_wire(data)

    def assert_leaves(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                assert type(k) is str
                assert_leaves(v)
        elif isinstance(node, (list, tuple, set, frozenset)):
            for item in node:
                assert_leaves(item)
        else:
            assert isinstance(node, HOST_PICKLE_LEAF_TYPES), f"Leaf {node!r} of type {type(node)} not in HOST_PICKLE_LEAF_TYPES"

    assert_leaves(result)


def test_errors_and_depth_limits():
    """Depth caps, cycle detection, clongdouble, and unknown class raise ValueError."""
    class Unknown:
        pass

    with pytest.raises(UnsupportedResultTypeError, match="A cell can't show .*Unknown"):
        to_wire(Unknown())

    # Deep nesting (> 64) raises
    cur: list[Any] = []
    root = cur
    for _ in range(80):
        nxt: list[Any] = []
        cur.append(nxt)
        cur = nxt
    with pytest.raises(ValueError, match="too deeply nested"):
        to_wire(root)

    # Cycle raises
    cycle: list[Any] = []
    cycle.append(cycle)
    with pytest.raises(ValueError, match="contains itself"):
        to_wire(cycle)

    np = pytest.importorskip("numpy")
    with pytest.raises(ValueError, match="clongdouble"):
        to_wire(np.clongdouble(1 + 2j))


def test_frame_and_series_fallback_grids():
    """DataFrame and Series fallback paths convert object and non-numeric frames to wire format."""
    pd = pytest.importorskip("pandas")

    class RaisingDataFrame(pd.DataFrame):
        @property
        def _constructor(self):
            return RaisingDataFrame

        def to_numpy(self, *args, **kwargs):
            raise RuntimeError("to_numpy failed")

    class RaisingSeries(pd.Series):
        @property
        def _constructor(self):
            return RaisingSeries

        def to_numpy(self, *args, **kwargs):
            raise RuntimeError("to_numpy failed")

    df_raising = RaisingDataFrame(
        {"a": [1, 2], "b": [pd.Timestamp("2024-01-02"), None]}
    )
    wire_df = to_wire(df_raising)
    assert wire_df == {
        "__wa_payload__": "dataframe",
        "columns": ["a", "b"],
        "data": [[1, "2024-01-02T00:00:00"], [2, None]],
    }

    df_obj = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    wire_obj = to_wire(df_obj)
    assert wire_obj == {
        "__wa_payload__": "dataframe",
        "columns": ["a", "b"],
        "data": [[1, "x"], [2, "y"]],
    }

    s_raising = RaisingSeries([1.5, 2.5], name="s")
    wire_s = to_wire(s_raising)
    assert wire_s == {
        "__wa_payload__": "dataframe",
        "columns": ["s"],
        "data": [1.5, 2.5],
    }

    s_unnamed = pd.Series([1.5, 2.5])
    wire_unnamed = to_wire(s_unnamed)
    assert wire_unnamed == [1.5, 2.5]


def test_to_wire_nat_becomes_none():
    pd = pytest.importorskip("pandas")

    assert to_wire(pd.NaT) is None
    assert to_wire([pd.NA, pd.NaT]) == [None, None]
    assert to_wire(pd.Timedelta("NaT")) is None
    assert to_wire([[pd.NaT, 1]]) == [[None, 1]]
    assert to_wire({"a": pd.NaT}) == {"a": None}
    assert to_wire(pd.Timestamp("2024-01-02")) == "2024-01-02T00:00:00"


def test_default_range_index_frame_has_no_header():
    pd = pytest.importorskip("pandas")
    from plugin.scripting.payload_codec import is_dataframe_payload

    df_default = pd.DataFrame([["h1", "h2"], [1, 2]])
    wire_default = to_wire(df_default)
    assert not is_dataframe_payload(wire_default)
    assert wire_default == [["h1", "h2"], [1, 2]]

    # List labels stay a plain Index, so they are real headers. pandas 3 makes
    # dict keys 0..N-1 a RangeIndex, which is indistinguishable from default labels.
    df_explicit_int = pd.DataFrame([[1, 2]], columns=[0, 1])
    wire_explicit = to_wire(df_explicit_int)
    assert is_dataframe_payload(wire_explicit)

    df_empty = pd.DataFrame(columns=pd.RangeIndex(0, 2))
    assert to_wire(df_empty) == []


def test_dense_plot_svg_falls_back_to_png():
    mpl = pytest.importorskip("matplotlib")
    mpl.use("Agg")
    import matplotlib.pyplot as plt
    np = pytest.importorskip("numpy")
    from plugin.scripting.venv.to_wire import figure_to_image_payload, plot_image_payload

    rng = np.random.default_rng(0)
    fig_dense, ax_dense = plt.subplots()
    try:
        ax_dense.scatter(rng.normal(size=20_000), rng.normal(size=20_000), s=1)
        dense_payload = plot_image_payload(fig_dense)
        assert dense_payload["format"] == "png"
        assert dense_payload["data"].startswith(b"\x89PNG")
        svg_payload = figure_to_image_payload(fig_dense)
        assert len(dense_payload["data"]) < len(svg_payload["data"])

        wire_dense = to_wire({"plot": fig_dense})
        assert wire_dense["plot"]["format"] == "png"
    finally:
        plt.close(fig_dense)

    fig_small, ax_small = plt.subplots()
    try:
        ax_small.plot([1, 2, 3], [1, 4, 9])
        assert plot_image_payload(fig_small)["format"] == "svg"
        assert to_wire(fig_small)["format"] == "svg"
    finally:
        plt.close(fig_small)


def test_plot_image_payload_formats_list_picks_the_first():
    mpl = pytest.importorskip("matplotlib")
    mpl.use("Agg")
    import matplotlib.pyplot as plt
    from plugin.scripting.venv.to_wire import plot_image_payload

    fig, ax = plt.subplots()
    try:
        ax.plot([1, 2, 3], [1, 4, 9])
        assert plot_image_payload(fig)["format"] == "svg"
        assert to_wire(fig)["format"] == "svg"
        png = plot_image_payload(fig, formats=("png", "jpeg"))
        assert png["format"] == "png"
        assert png["data"].startswith(b"\x89PNG")
        jpeg = plot_image_payload(fig, formats=("jpeg",))
        assert jpeg["format"] == "jpeg"
        assert jpeg["data"].startswith(b"\xff\xd8\xff")
        webp = to_wire(fig, image_formats=("webp",))
        assert webp["format"] == "webp"
        assert webp["data"][8:12] == b"WEBP"
        assert plot_image_payload(fig, formats=("svg", "png"))["format"] == "svg"
    finally:
        plt.close(fig)


def test_svg_only_list_does_not_fall_back_to_png():
    mpl = pytest.importorskip("matplotlib")
    mpl.use("Agg")
    import matplotlib.pyplot as plt
    np = pytest.importorskip("numpy")
    from plugin.scripting.venv.to_wire import plot_image_payload

    rng = np.random.default_rng(0)
    fig, ax = plt.subplots()
    try:
        ax.scatter(rng.normal(size=20_000), rng.normal(size=20_000), s=1)
        alone = plot_image_payload(fig, formats=("svg",))
        assert alone["format"] == "svg"
        with_png = plot_image_payload(fig, formats=("svg", "png"))
        assert with_png["format"] == "png"
        assert with_png["data"].startswith(b"\x89PNG")
        assert len(with_png["data"]) < len(alone["data"])
    finally:
        plt.close(fig)


def _png_size(data: bytes) -> tuple[int, int]:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def test_raster_dpi_keeps_area_within_collabora_cap():
    mpl = pytest.importorskip("matplotlib")
    mpl.use("Agg")
    import matplotlib.pyplot as plt
    from plugin.scripting.venv.to_wire import plot_image_payload

    # 40x10 in at 150 dpi is 9 Mpx. Collabora accepts that area, so the long
    # side stays above 4096. A per-side cap would shrink it to 4096.
    fig, ax = plt.subplots(figsize=(40, 10))
    try:
        ax.plot([0, 1], [0, 1])
        width, height = _png_size(plot_image_payload(fig, formats=("png",))["data"])
        assert width * height <= 4096 * 4096
        assert width > 4096
    finally:
        plt.close(fig)


def test_outside_legend_stays_within_pixel_area():
    mpl = pytest.importorskip("matplotlib")
    mpl.use("Agg")
    import matplotlib.pyplot as plt
    from plugin.scripting.venv.to_wire import plot_image_payload

    # bbox_inches="tight" includes a legend drawn outside the axes. A dpi
    # taken from the 30 in figure size saves a PNG whose area exceeds
    # 4096*4096, which Collabora's importImage refuses.
    fig, ax = plt.subplots(figsize=(30, 30))
    try:
        ax.plot([0, 1], [0, 1], label="a line with a long legend label here")
        ax.legend(bbox_to_anchor=(1.02, 1), loc="upper left", fontsize=60)
        width, height = _png_size(plot_image_payload(fig, formats=("png",))["data"])
        assert width * height <= 4096 * 4096
    finally:
        plt.close(fig)


def test_raster_plot_from_figure_without_pyplot():
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from plugin.scripting.venv.to_wire import plot_image_payload

    # Figure() uses FigureCanvasBase, which has no get_renderer.
    fig = Figure()
    fig.subplots().plot([0, 1], [0, 1])
    payload = plot_image_payload(fig, formats=("png",))
    assert payload["format"] == "png"
    assert payload["data"].startswith(b"\x89PNG")


def test_constrained_figure_without_pyplot_stays_within_pixel_area():
    pytest.importorskip("matplotlib")
    from matplotlib.figure import Figure
    from plugin.scripting.venv.to_wire import plot_image_payload

    # Constrained layout has not run until the figure is drawn; without that
    # draw, the 30 in box would save at 150 dpi as 4517 px on a side, over the
    # area cap.
    fig = Figure(figsize=(30, 30), layout="constrained")
    ax = fig.subplots()
    ax.set_title("T" * 40, fontsize=80)
    ax.set_ylabel("Y" * 30, fontsize=80)
    ax.plot([0, 1])
    width, height = _png_size(plot_image_payload(fig, formats=("png",))["data"])
    assert width * height <= 4096 * 4096


def test_raster_plot_with_svg_canvas():
    mpl = pytest.importorskip("matplotlib")
    mpl.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.backends.backend_svg import FigureCanvasSVG
    from plugin.scripting.venv.to_wire import plot_image_payload

    # FigureCanvasSVG has no get_renderer. Attaching it leaves the process
    # backend on Agg, and the plot still saves as PNG.
    fig, ax = plt.subplots()
    try:
        ax.plot([0, 1], [0, 1])
        FigureCanvasSVG(fig)
        assert plot_image_payload(fig, formats=("png",))["format"] == "png"
    finally:
        plt.close(fig)


def test_large_object_array_converts_like_small():
    np = pytest.importorskip("numpy")
    pd = pytest.importorskip("pandas")
    from plugin.scripting.payload_codec import host_unpack_data, is_split_grid

    cells = [
        pd.NA,
        pd.NaT,
        pd.Timestamp("2024-01-02"),
        datetime.datetime(2024, 1, 3, 4, 5, 6),
        datetime.timedelta(hours=12),
        np.datetime64("2024-01-04"),
    ]
    arr_1d = np.empty(102, dtype=object)
    for i in range(102):
        arr_1d[i] = cells[i % len(cells)]

    wire_1d = to_wire(arr_1d)
    assert is_split_grid(wire_1d)
    unpacked_1d = host_unpack_data(wire_1d)
    assert isinstance(unpacked_1d[0], float) and math.isnan(unpacked_1d[0])
    assert isinstance(unpacked_1d[1], float) and math.isnan(unpacked_1d[1])
    assert unpacked_1d[2] == "2024-01-02T00:00:00"
    assert unpacked_1d[3] == "2024-01-03T04:05:06"
    assert unpacked_1d[4] == pytest.approx(0.5)
    assert unpacked_1d[5] == "2024-01-04T00:00:00"

    arr_2d = np.empty((20, 6), dtype=object)
    for r in range(20):
        for c in range(6):
            arr_2d[r, c] = cells[c]
    wire_2d = to_wire(arr_2d)
    assert is_split_grid(wire_2d)
    unpacked_2d = host_unpack_data(wire_2d)
    assert unpacked_2d[0][2] == "2024-01-02T00:00:00"
    assert unpacked_2d[0][4] == pytest.approx(0.5)
    assert unpacked_2d[0][5] == "2024-01-04T00:00:00"


def test_calc_range_dict_is_walked_like_any_dict() -> None:
    """A calc_range-shaped dict returned by a script goes through normal dict walking."""
    cyclic: dict[str, Any] = {
        "__wa_payload__": PAYLOAD_CALC_RANGE,
        "shape": [1, 1],
        "data": [],
    }
    cyclic["data"] = [[cyclic]]
    with pytest.raises(ValueError, match="contains itself"):
        to_wire(cyclic)

    pd = pytest.importorskip("pandas")
    env = {
        "__wa_payload__": PAYLOAD_CALC_RANGE,
        "shape": [1, 1],
        "data": [[pd.Timestamp("2020-01-01")]],
    }
    wire = to_wire(env)
    assert wire["data"] == [["2020-01-01T00:00:00"]]


def test_self_referential_scalar_wrappers_raise_value_error() -> None:
    """Self-referential 1x1 CalcRange and 0-d object ndarray hit the depth cap, not RecursionError."""
    cr = CalcRange([[0]])
    cr.values[0][0] = cr
    with pytest.raises(ValueError, match="too deeply nested"):
        to_wire(cr)

    np = pytest.importorskip("numpy")
    arr = np.empty((), dtype=object)
    arr[()] = arr
    with pytest.raises(ValueError, match="too deeply nested"):
        to_wire(arr)


def test_numeric_looking_bytes_stay_bytes_at_any_list_size() -> None:
    """Lists holding bytes or bytearray skip split_grid so float() never turns bytes into numbers."""
    raw_bytes = [b"1.5"] * BINARY_MIN_CELLS
    wire_bytes = to_wire(raw_bytes)
    assert not is_split_grid(wire_bytes)
    assert host_unpack_data(wire_bytes) == raw_bytes

    raw_bytearrays = [bytearray(b"7")] * BINARY_MIN_CELLS
    wire_ba = to_wire(raw_bytearrays)
    assert not is_split_grid(wire_ba)
    assert host_unpack_data(wire_ba) == raw_bytearrays

    grid = [[b"2", b"2"] for _idx in range(BINARY_MIN_CELLS // 2)]
    wire_grid = to_wire(grid)
    assert not is_split_grid(wire_grid)
    assert host_unpack_data(wire_grid) == grid


_ADDIN_ALLOWED_PNG_CHUNKS = frozenset({
    b"IHDR",
    b"PLTE",
    b"tRNS",
    b"pHYs",
    b"tEXt",
    b"IDAT",
    b"IEND",
})


def _png_chunk_types(data: bytes) -> set[bytes]:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    pos = 8
    chunks: set[bytes] = set()
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        chunks.add(data[pos + 4 : pos + 8])
        pos += 12 + length
    return chunks


def test_pil_image_payload_strips_icc_profile() -> None:
    """PIL images sent as PNG drop any ICC profile without mutating the caller's image."""
    Image = pytest.importorskip("PIL.Image")
    ImageCms = pytest.importorskip("PIL.ImageCms")

    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    img = Image.new("RGB", (4, 4), (10, 20, 30))
    img.info["icc_profile"] = profile

    # Confirm Pillow writes an iCCP chunk when icc_profile is not stripped.
    raw = io.BytesIO()
    img.save(raw, format="PNG")
    assert b"iCCP" in _png_chunk_types(raw.getvalue())

    payload = to_wire(img)
    assert payload["format"] == "png"
    assert _png_chunk_types(payload["data"]) <= _ADDIN_ALLOWED_PNG_CHUNKS
    assert img.info.get("icc_profile") == profile


def test_matplotlib_png_chunks_stay_in_addin_allowlist() -> None:
    """Matplotlib PNG payloads emit only chunks accepted by Collabora's =PY() add-in."""
    plt = pytest.importorskip("matplotlib.pyplot")
    from plugin.scripting.venv.to_wire import plot_image_payload

    fig, ax = plt.subplots()
    try:
        ax.plot([1, 2, 3])
        payload = plot_image_payload(fig, formats=("png",))
    finally:
        plt.close(fig)

    assert payload["format"] == "png"
    assert _png_chunk_types(payload["data"]) <= _ADDIN_ALLOWED_PNG_CHUNKS


@pytest.mark.parametrize(
    ("sample", "elem_type"),
    [
        ({1, 2}, set),
        (frozenset({1, 2}), frozenset),
        (1 + 2j, complex),
    ],
)
def test_large_lists_of_sets_and_complex_keep_element_types(sample: Any, elem_type: type[Any]) -> None:
    small = host_unpack_data(to_wire([sample] * 5))
    large_wire = to_wire([sample] * 120)
    assert not is_split_grid(large_wire)
    large = host_unpack_data(large_wire)
    assert len(small) == 5 and all(type(v) is elem_type for v in small)
    assert len(large) == 120 and all(type(v) is elem_type for v in large)
    assert large[0] == small[0]


def test_fraction_overflow_matches_decimal_inf() -> None:
    import fractions

    pos = to_wire(fractions.Fraction(10**400, 1))
    neg = to_wire(fractions.Fraction(-10**400, 1))
    assert isinstance(pos, float) and math.isinf(pos) and pos > 0
    assert isinstance(neg, float) and math.isinf(neg) and neg < 0
    assert to_wire(fractions.Fraction(3, 2)) == 1.5
    assert to_wire(decimal.Decimal("2.5")) == 2.5


@pytest.mark.parametrize("sample", [CalcText("abx"), CalcErrorToken("#REF!")], ids=["calc_text", "calc_error_token"])
def test_text_subclasses_cross_as_plain_str(sample: str) -> None:
    def roundtrip(value: Any) -> Any:
        return unpack_pickle_frame(pack_pickle_frame(to_wire(value))[4:])

    scalar = roundtrip(sample)
    assert type(scalar) is str and scalar == str(sample)

    listed = roundtrip([sample])
    assert type(listed[0]) is str and listed[0] == str(sample)

    mapped = roundtrip({"k": sample})
    assert type(mapped["k"]) is str and mapped["k"] == str(sample)


def test_joined_result_reaches_host_as_plain_str() -> None:
    reply = sandbox_run('result = calc.join(data, "x")', data="ab")
    decoded = unpack_pickle_frame(pack_pickle_frame(reply)[4:])
    assert decoded["status"] == "ok"
    assert type(decoded["result"]) is str and decoded["result"] == "abx"


@pytest.mark.parametrize(
    ("make_value", "expected"),
    [
        pytest.param(lambda: range(4), [0, 1, 2, 3], id="range"),
        pytest.param(lambda: collections.deque([1, 2, 3]), [1, 2, 3], id="deque"),
        pytest.param(lambda: {"a": 1, "b": 2}.keys(), ["a", "b"], id="dict_keys"),
        pytest.param(lambda: {"a": 1, "b": 2}.values(), [1, 2], id="dict_values"),
        pytest.param(lambda: {"a": 1, "b": 2}.items(), [["a", 1], ["b", 2]], id="dict_items"),
        pytest.param(lambda: map(lambda x: x * 2, [1, 2, 3]), [2, 4, 6], id="map"),
        pytest.param(lambda: zip([1, 2], [3, 4]), [[1, 3], [2, 4]], id="zip"),
        pytest.param(lambda: enumerate(["x", "y"]), [[0, "x"], [1, "y"]], id="enumerate"),
        pytest.param(lambda: reversed([1, 2, 3]), [3, 2, 1], id="reversed"),
        pytest.param(lambda: (x * 2 for x in range(3)), [0, 2, 4], id="generator"),
    ],
)
def test_list_like_results_convert_to_lists(make_value: Any, expected: Any) -> None:
    assert to_wire(make_value()) == expected


@pytest.mark.parametrize(
    ("make_value", "expected"),
    [
        pytest.param(lambda pd: pd.DataFrame({"a": [1, 2], "b": [3, 4]}).columns, ["a", "b"], id="columns"),
        pytest.param(lambda pd: pd.DataFrame({"a": [1, 2], "b": [3, 4]}).index, [0, 1], id="index"),
        pytest.param(lambda pd: pd.DataFrame({"a": ["x", "x", "y"]}).a.value_counts().index, ["x", "y"], id="value_counts_index"),
        pytest.param(lambda pd: pd.MultiIndex.from_tuples([("a", 1), ("b", 2)]), [["a", 1], ["b", 2]], id="multiindex"),
        pytest.param(
            lambda pd: (
                df := pd.DataFrame(
                    {"d": pd.to_datetime(["2024-01-15", "2024-02-10", "2024-01-20"]), "v": [1, 2, 3]}
                )
            )
            .groupby(df.d.dt.to_period("M"))
            .v.sum()
            .index,
            ["2024-01", "2024-02"],
            id="period_index",
        ),
        pytest.param(
            lambda pd: pd.cut([1, 5, 15], bins=[0, 10, 20]).value_counts().index,
            ["(0, 10]", "(10, 20]"],
            id="interval_index",
        ),
    ],
)
def test_pandas_index_results_convert_to_lists(make_value: Any, expected: Any) -> None:
    pd = pytest.importorskip("pandas")
    assert to_wire(make_value(pd)) == expected


def test_pandas_period_and_interval_convert_to_str() -> None:
    pd = pytest.importorskip("pandas")

    assert to_wire(pd.Period("2024-01", freq="M")) == "2024-01"
    assert to_wire(pd.Period("NaT", freq="M")) is None
    assert to_wire(pd.Interval(0, 10)) == "(0, 10]"
    assert to_wire(pd.Interval(0, 10, closed="both")) == "[0, 10]"

    assert to_wire(pd.PeriodIndex(["2024-01", pd.NaT], freq="M")) == ["2024-01", None]

    interval_with_nan = to_wire(pd.IntervalIndex([pd.Interval(0, 10), float("nan")]))
    assert interval_with_nan[0] == "(0.0, 10.0]"
    assert math.isnan(interval_with_nan[1])

    df = pd.DataFrame(
        {
            "p": pd.Series([pd.Period("2024-01", freq="M"), pd.NaT]),
            "b": pd.cut(pd.Series([1, 15]), bins=[0, 10, 20]),
        }
    )
    assert to_wire(df) == {
        "__wa_payload__": PAYLOAD_DATAFRAME,
        "columns": ["p", "b"],
        "data": [["2024-01", "(0, 10]"], [None, "(10, 20]"]],
    }

    large_periods = pd.period_range("2020-01", periods=120, freq="M")
    assert host_unpack_data(to_wire(large_periods)) == [str(p) for p in large_periods]


def test_list_like_inside_list_converts() -> None:
    d = {"a": 1, "b": 2}
    assert to_wire([d.keys(), zip([1, 2], [3, 4])]) == [["a", "b"], [[1, 3], [2, 4]]]


def test_self_referential_deque_hits_depth_cap() -> None:
    q: collections.deque[Any] = collections.deque()
    q.append(q)
    with pytest.raises(ValueError, match="too deeply nested"):
        to_wire(q)


def test_io_stream_is_not_consumed_as_iterator() -> None:
    stream = io.StringIO("a\nb\n")
    with pytest.raises(UnsupportedResultTypeError, match="A cell can't show .*StringIO"):
        to_wire(stream)
    assert stream.read() == "a\nb\n"


def test_itertools_groupby_raises_unsupported_result_type_error() -> None:
    with pytest.raises(UnsupportedResultTypeError, match="groupby"):
        to_wire(itertools.groupby("aabbb"))


def test_unsupported_result_type_error_names_type_plainly() -> None:
    with pytest.raises(UnsupportedResultTypeError) as mod_exc:
        to_wire(math)
    assert str(mod_exc.value) == "A cell can't show a module. Return a number, text, list or table."

    with pytest.raises(UnsupportedResultTypeError) as lock_exc:
        to_wire(threading.Lock())
    assert str(lock_exc.value) == "A cell can't show a thread lock. Return a number, text, list or table."

    pd = pytest.importorskip("pandas")
    grouped = pd.DataFrame({"a": [1, 1], "b": [2, 3]}).groupby("a")
    with pytest.raises(UnsupportedResultTypeError) as grp_exc:
        to_wire(grouped)
    assert (
        str(grp_exc.value)
        == "A cell can't show a pandas DataFrameGroupBy. Return a number, text, list or table."
    )


@pytest.mark.parametrize(
    "make_iterator",
    [
        pytest.param(lambda: itertools.cycle("rgb"), id="cycle"),
        pytest.param(itertools.count, id="count"),
    ],
)
def test_endless_iterator_raises_unsupported_result_type_error(make_iterator: Any) -> None:
    with pytest.raises(UnsupportedResultTypeError, match="endless"):
        to_wire(make_iterator())


def test_iterator_error_keeps_exception_type() -> None:
    with pytest.raises(ValueError, match="KeyError"):
        to_wire(map(lambda k: {}[k], ["x"]))


def test_oversized_list_like_raises_too_many_items() -> None:
    over = 1_048_577
    for value in (
        range(over),
        range(10**20),
        [0] * over,
        (0,) * over,
        [[0] * over],
        collections.deque(itertools.repeat(0, over)),
    ):
        with pytest.raises(UnsupportedResultTypeError, match="too many items") as exc_info:
            to_wire(value)
        assert "_deal_shape_ok" not in str(exc_info.value)
        assert "1,048,576" in str(exc_info.value)

    np = pytest.importorskip("numpy")
    for arr in (np.zeros(over, dtype=np.int8), np.zeros((1, over), dtype=np.int8)):
        with pytest.raises(UnsupportedResultTypeError, match="too many items") as exc_info:
            to_wire(arr)
        assert "_deal_shape_ok" not in str(exc_info.value)

    pd = pytest.importorskip("pandas")
    for obj in (pd.RangeIndex(over), pd.Series(np.zeros(over, dtype=np.int8)), pd.DataFrame({"a": np.zeros(over, dtype=np.int8)})):
        with pytest.raises(UnsupportedResultTypeError, match="too many items") as exc_info:
            to_wire(obj)
        assert "_deal_shape_ok" not in str(exc_info.value)
