# WriterAgent - Random real-data results and ingress parity tests
# Copyright (c) 2026 KeithCu
# SPDX-License-Identifier: GPL-3.0-or-later
"""Random real-data result checks and HTTP ingress parity tests for compute_service.

Part 1 runs cells through ``formula_worker._handle_request`` in-process using
a table of ``(expr, expected_json)`` pieces nested up to three deep. It checks
strict JSON output, exact expected values (including ``-0.0``, ``bool`` vs
``int``, and extracted plot/image envelopes), repeatability on a second run,
and two planted-fault guards.

Part 2 is a ``slow`` + ``integration`` test against one real compute server
verifying parity across JSON, multipart, ``?session_id=``, and
``/v1/session/sync`` + ``/v1/session/results`` for 60 random grids and mixed
init-script, ``calc_settings``, and large-result boundary cases.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import math
import random
from typing import Any

import pytest

from compute_service import error_codes as ec
from compute_service import json_egress
from compute_service.formula_worker import _handle_request
from scripts.benchmark_compute_service import ManagedBenchmarkServer, RequestResponse, execute_request_detail
from tests.compute_service.multipart_encode import encode_multipart_execute
from tests.harness.order_runs import OrderFailure, OrderRun, planted, run_orders

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_DEFAULT_ORDERS = 5
# 98 leaves + 5 * 39 random + 6 picture checks = 299 cells (under the 300-cell cap).
_CELLS_PER_ORDER = 39
_MAX_DEPTH = 3

_MPL_HELPER = (
    "def _wa_fig():\n"
    "    f = Figure(figsize=(1, 1))\n"
    "    ax = f.add_subplot(111)\n"
    "    ax.plot([0, 1], [0, 1])\n"
    "    return f\n"
)

_ECHO_DATA_CODE = (
    "if data is None:\n"
    "    result = None\n"
    "elif isinstance(data, list):\n"
    "    result = [r.values for r in data]\n"
    "else:\n"
    "    result = data.values\n"
)

_ECHO_DATA_AND_BONUS_CODE = (
    "if data is None:\n"
    "    _d = None\n"
    "elif isinstance(data, list):\n"
    "    _d = [r.values for r in data]\n"
    "else:\n"
    "    _d = data.values\n"
    "result = {'data': _d, 'bonus': BONUS}\n"
)


@dataclass(frozen=True)
class _Piece:
    expr: str
    expected: Any
    imports: tuple[str, ...] = ()
    images: tuple[str, ...] = ()
    helpers: tuple[str, ...] = ()
    kind: str = ""
    # Large arrays and tables stay at the top level to keep nested trees fast and compact.
    nestable: bool = True


_IMP_NP = ("import numpy as np",)
_IMP_PD = ("import pandas as pd",)
_IMP_DT = ("import datetime",)
_IMP_DEC = ("from decimal import Decimal",)
_IMP_FRAC = ("from fractions import Fraction",)
_IMP_MPL = ("from matplotlib.figure import Figure",)
_IMP_PIL = ("from PIL import Image",)

_DICT_KEYS: tuple[str, ...] = (
    "k",
    "",
    "=1+1",
    "café",
    "emoji😀",
    'q"u\'\\o',
    "ctrl\t\n",
)

_PLAIN_LEAVES: tuple[_Piece, ...] = (
    _Piece("0", 0, kind="int"),
    _Piece("-1", -1, kind="int"),
    _Piece("2**53 + 1", 2**53 + 1, kind="int"),
    _Piece("2**63", 2**63, kind="int"),
    _Piece("-2**63", -(2**63), kind="int"),
    _Piece("10**400", 10**400, kind="int"),
    _Piece("-(10**400)", -(10**400), kind="int"),
    _Piece("5e-324", 5e-324, kind="float"),
    _Piece("-0.0", -0.0, kind="float"),
    _Piece("0.0", 0.0, kind="float"),
    _Piece("1.5", 1.5, kind="float"),
    _Piece("1e308", 1e308, kind="float"),
    _Piece("float('nan')", None, kind="nonfinite"),
    _Piece("float('inf')", None, kind="nonfinite"),
    _Piece("float('-inf')", None, kind="nonfinite"),
    _Piece("None", None, kind="none"),
    _Piece("True", True, kind="bool"),
    _Piece("False", False, kind="bool"),
    _Piece("''", "", kind="str"),
    _Piece("'=1+1'", "=1+1", kind="str"),
    _Piece("'café naïve'", "café naïve", kind="str"),
    _Piece("'😀🚀'", "😀🚀", kind="str"),
    _Piece("'\\x00\\x01\\t\\n\\r\\x1f'", "\x00\x01\t\n\r\x1f", kind="str"),
    _Piece("""'a"b\\'c\\\\d'""", 'a"b\'c\\d', kind="str"),
    _Piece("'x' * 3000", "x" * 3000, kind="str"),
    _Piece("b'hi\\x00\\xff'", "b'hi\\x00\\xff'", kind="bytes"),
    _Piece("complex(1, -2)", "(1-2j)", kind="complex"),
    _Piece("complex(float('nan'), 1)", "(nan+1j)", kind="complex"),
    _Piece("{3, 1, 2}", [1, 2, 3], kind="set"),
    _Piece("{'b', 'a'}", ["a", "b"], kind="set"),
)

_NUMPY_SCALAR_LEAVES: tuple[_Piece, ...] = (
    _Piece("np.int8(-128)", -128, _IMP_NP, kind="np_scalar"),
    _Piece("np.int16(-32768)", -32768, _IMP_NP, kind="np_scalar"),
    _Piece("np.int32(-2147483648)", -2147483648, _IMP_NP, kind="np_scalar"),
    _Piece("np.int64(-(2**63))", -(2**63), _IMP_NP, kind="np_scalar"),
    _Piece("np.uint8(255)", 255, _IMP_NP, kind="np_scalar"),
    _Piece("np.uint16(65535)", 65535, _IMP_NP, kind="np_scalar"),
    _Piece("np.uint32(2**32 - 1)", 2**32 - 1, _IMP_NP, kind="np_scalar"),
    _Piece("np.uint64(2**64 - 1)", 2**64 - 1, _IMP_NP, kind="np_scalar"),
    _Piece("np.float16(1.5)", 1.5, _IMP_NP, kind="np_scalar"),
    _Piece("np.float16('nan')", None, _IMP_NP, kind="nonfinite"),
    _Piece("np.float32(1.5)", 1.5, _IMP_NP, kind="np_scalar"),
    _Piece("np.float64(2.25)", 2.25, _IMP_NP, kind="np_scalar"),
    _Piece("np.float64('inf')", None, _IMP_NP, kind="nonfinite"),
    _Piece("np.bool_(True)", True, _IMP_NP, kind="np_scalar"),
    _Piece("np.bool_(False)", False, _IMP_NP, kind="np_scalar"),
    _Piece("np.complex64(1 + 2j)", "(1+2j)", _IMP_NP, kind="np_scalar"),
    _Piece("np.complex128(1 - 2j)", "(1-2j)", _IMP_NP, kind="np_scalar"),
    _Piece("np.str_('café')", "café", _IMP_NP, kind="np_scalar"),
    _Piece("np.bytes_(b'ab')", "b'ab'", _IMP_NP, kind="np_scalar"),
    _Piece("np.datetime64('2026-01-02')", "2026-01-02T00:00:00", _IMP_NP, kind="np_scalar"),
    _Piece("np.datetime64('NaT')", None, _IMP_NP, kind="np_scalar"),
    _Piece("np.timedelta64(36, 'h')", 1.5, _IMP_NP, kind="np_scalar"),
    _Piece("np.timedelta64('NaT')", None, _IMP_NP, kind="np_scalar"),
)

_NUMPY_ARRAY_LEAVES: tuple[_Piece, ...] = (
    _Piece("np.array(7, dtype=np.int64)", 7, _IMP_NP, kind="np_array"),
    _Piece("np.array(np.float64('nan'))", None, _IMP_NP, kind="np_array"),
    _Piece("np.array(np.float64('nan'), dtype='O')", None, _IMP_NP, kind="np_array"),
    _Piece("np.array([], dtype=np.float64)", [], _IMP_NP, kind="np_array"),
    _Piece("np.array([1.0, np.nan, np.inf, -np.inf])", [1.0, None, None, None], _IMP_NP, kind="np_array"),
    _Piece("np.array(['a', 'é', '=1+1'])", ["a", "é", "=1+1"], _IMP_NP, kind="np_array"),
    _Piece("np.array([[True, False], [False, True]])", [[True, False], [False, True]], _IMP_NP, kind="np_array"),
    _Piece("np.array([0, 2**63, 2**64 - 1], dtype=np.uint64)", [0, 2**63, 2**64 - 1], _IMP_NP, kind="np_array"),
    _Piece("np.arange(3000)", list(range(3000)), _IMP_NP, kind="np_array_big", nestable=False),
    _Piece("np.zeros((0, 3), dtype=np.float64)", [], _IMP_NP, kind="np_array"),
    _Piece(
        "np.arange(3000).reshape(60, 50)",
        [list(range(r * 50, (r + 1) * 50)) for r in range(60)],
        _IMP_NP,
        kind="np_array_big",
        nestable=False,
    ),
    _Piece("np.arange(12).reshape(2, 2, 3)", [[[0, 1, 2], [3, 4, 5]], [[6, 7, 8], [9, 10, 11]]], _IMP_NP, kind="np_array"),
    _Piece("np.zeros((0, 2, 2), dtype=np.int64)", [], _IMP_NP, kind="np_array"),
    _Piece("np.array([], dtype='O')", [], _IMP_NP, kind="np_array"),
    _Piece("np.array([1, None, float('nan'), 'a'], dtype='O')", [1, None, None, "a"], _IMP_NP, kind="np_array"),
    _Piece("np.array([[1, 'x'], [None, True]], dtype='O')", [[1, "x"], [None, True]], _IMP_NP, kind="np_array"),
    _Piece("np.ma.array(5, mask=True)", None, _IMP_NP, kind="np_masked"),
    _Piece("np.ma.array([1.0, 2.0, 3.0], mask=[False, True, False])", [1.0, None, 3.0], _IMP_NP, kind="np_masked"),
    _Piece("np.ma.array([1, 2, 3], mask=[False, True, False])", [1, None, 3], _IMP_NP, kind="np_masked"),
    _Piece(
        "np.ma.array([[1, 2], [3, 4]], mask=[[True, False], [False, True]])",
        [[None, 2], [3, None]],
        _IMP_NP,
        kind="np_masked",
    ),
)

_PANDAS_LEAVES: tuple[_Piece, ...] = (
    _Piece(
        "pd.DataFrame({'t': ['a', None, '=1+1'], 'n': [1.0, float('nan'), 3.0]})",
        [["t", "n"], ["a", 1.0], [None, None], ["=1+1", 3.0]],
        _IMP_PD,
        kind="df",
    ),
    _Piece(
        "pd.DataFrame({'x': pd.array([1, pd.NA, 3], dtype='Int64')})",
        [["x"], [1.0], [None], [3.0]],
        _IMP_PD,
        kind="df",
    ),
    _Piece(
        "pd.DataFrame({'a': pd.array([1, pd.NA], dtype='Int64'), 'b': ['x', None], 'c': pd.Categorical(['p', 'q'])})",
        [["a", "b", "c"], [1, "x", "p"], [None, None, "q"]],
        _IMP_PD,
        kind="df",
    ),
    _Piece(
        "pd.DataFrame({'c': pd.Categorical(['a', 'b', 'a'])})",
        [["c"], ["a"], ["b"], ["a"]],
        _IMP_PD,
        kind="df",
    ),
    _Piece(
        "pd.DataFrame({'d': pd.to_datetime(['2026-01-01', None])})",
        [["d"], ["2026-01-01T00:00:00"], [None]],
        _IMP_PD,
        kind="df",
    ),
    _Piece(
        "pd.DataFrame({'t': pd.to_datetime(['2026-01-01 12:30:00Z']).tz_convert('US/Eastern')})",
        [["t"], ["2026-01-01T07:30:00"]],
        _IMP_PD,
        kind="df",
    ),
    _Piece(
        "pd.DataFrame([[1, 2]], columns=['a', 'a'])",
        [["a", "a_1"], [1, 2]],
        _IMP_PD,
        kind="df",
    ),
    _Piece(
        "pd.DataFrame({'a': pd.Series([], dtype='int64'), 'b': pd.Series([], dtype='str')})",
        [["a", "b"]],
        _IMP_PD,
        kind="df",
    ),
    _Piece(
        "pd.DataFrame({'k': list(range(2000)), 'v': [i * 0.5 for i in range(2000)]})",
        # to_numpy() widens the int column to float64 alongside the float column.
        [["k", "v"]] + [[float(i), i * 0.5] for i in range(2000)],
        _IMP_PD,
        kind="df_big",
        nestable=False,
    ),
    _Piece(
        "pd.Series([1, None, 3], name='s')",
        [["s"], [1.0], [None], [3.0]],
        _IMP_PD,
        kind="series",
    ),
    _Piece(
        "pd.Series([1, None, 3])",
        [1.0, None, 3.0],
        _IMP_PD,
        kind="series",
    ),
)

_DATE_NUMBER_LEAVES: tuple[_Piece, ...] = (
    _Piece("datetime.date(2026, 1, 2)", "2026-01-02", _IMP_DT, kind="date"),
    _Piece("datetime.datetime(2026, 1, 2, 3, 4, 5)", "2026-01-02T03:04:05", _IMP_DT, kind="datetime"),
    _Piece(
        "datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)",
        "2026-01-02T03:04:05",
        _IMP_DT,
        kind="datetime",
    ),
    _Piece("datetime.time(3, 4, 5)", "03:04:05", _IMP_DT, kind="time"),
    _Piece("datetime.timedelta(days=1, hours=12)", 1.5, _IMP_DT, kind="timedelta"),
    _Piece("pd.Timestamp('2026-01-02 03:04:05+00:00')", "2026-01-02T03:04:05", _IMP_PD, kind="timestamp"),
    _Piece("pd.NaT", None, _IMP_PD, kind="nat"),
    _Piece("Decimal('1.25')", 1.25, _IMP_DEC, kind="decimal"),
    _Piece("Decimal('1e400')", None, _IMP_DEC, kind="decimal"),
    _Piece("Decimal('NaN')", None, _IMP_DEC, kind="decimal"),
    _Piece("Fraction(1, 4)", 0.25, _IMP_FRAC, kind="fraction"),
    _Piece("Fraction(10**400, 1)", None, _IMP_FRAC, kind="fraction"),
)

_MPL_PIECE = _Piece("_wa_fig()", None, _IMP_MPL, images=("png",), helpers=(_MPL_HELPER,), kind="picture")
_PIL_PIECE = _Piece("Image.new('RGB', (4, 4), 'red')", None, _IMP_PIL, images=("png",), kind="picture")
_PICTURE_LEAVES: tuple[_Piece, ...] = (_MPL_PIECE, _PIL_PIECE)

_ALL_LEAVES: tuple[_Piece, ...] = (
    _PLAIN_LEAVES + _NUMPY_SCALAR_LEAVES + _NUMPY_ARRAY_LEAVES + _PANDAS_LEAVES + _DATE_NUMBER_LEAVES + _PICTURE_LEAVES
)
_NESTABLE_LEAVES: tuple[_Piece, ...] = tuple(p for p in _ALL_LEAVES if p.nestable)
# Keep object-array children free of matplotlib/PIL so image extraction order matches plain nested lists/dicts,
# and free of ndarrays, masked arrays, DataFrames, and Series because np.array([x], dtype='O') flattens axes and strips masks/headers.
_OBJ_ARRAY_LEAVES: tuple[_Piece, ...] = tuple(
    p for p in _NESTABLE_LEAVES if not p.images and p.kind not in ("np_array", "np_masked", "df", "series")
)


def _reject_json_constant(token: str) -> None:
    raise AssertionError(f"Non-strict JSON constant emitted: {token}")


def _strict_json_loads(raw: bytes | bytearray) -> dict[str, Any]:
    parsed = json.loads(bytes(raw).decode("utf-8"), parse_constant=_reject_json_constant)
    assert isinstance(parsed, dict), f"Expected JSON object, got {type(parsed).__name__}"
    return parsed


def _values_equal(got: Any, want: Any) -> bool:
    if type(got) is not type(want):
        return False
    if isinstance(got, float):
        if math.isnan(got) or math.isinf(got):
            return False
        if got == 0.0 and want == 0.0:
            return math.copysign(1.0, got) == math.copysign(1.0, want)
        return got == want
    if isinstance(got, list):
        return len(got) == len(want) and all(_values_equal(a, b) for a, b in zip(got, want))
    if isinstance(got, dict):
        return got.keys() == want.keys() and all(_values_equal(got[k], want[k]) for k in got)
    return got == want


def _check_images(out: dict[str, Any], want_formats: tuple[str, ...], *, label: str) -> None:
    if not want_formats:
        assert "images" not in out, f"{label}: unexpected images {out.get('images')!r}"
        return
    imgs = out.get("images")
    assert isinstance(imgs, list) and len(imgs) == len(want_formats), f"{label}: expected {len(want_formats)} image(s), got {imgs!r}"
    for idx, (img, fmt) in enumerate(zip(imgs, want_formats)):
        assert isinstance(img, dict), f"{label}: image[{idx}] is not a dict"
        assert img.get("format") == fmt, f"{label}: image[{idx}] format {img.get('format')!r} != {fmt!r}"
        raw_b64 = img.get("data_b64")
        assert isinstance(raw_b64, str) and raw_b64, f"{label}: image[{idx}] empty data_b64"
        blob = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        assert blob.startswith(_PNG_SIGNATURE), f"{label}: image[{idx}] invalid PNG header"


def _render_piece(piece: _Piece) -> str:
    parts: list[str] = []
    if piece.imports:
        parts.append("\n".join(piece.imports))
    if piece.helpers:
        parts.append("\n".join(piece.helpers))
    parts.append(f"result = {piece.expr}")
    return "\n".join(parts)


def _merge_meta(children: list[_Piece], extra_imports: tuple[str, ...] = ()) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    imports = tuple(dict.fromkeys((*extra_imports, *(imp for c in children for imp in c.imports))))
    helpers = tuple(dict.fromkeys(h for c in children for h in c.helpers))
    images = tuple(fmt for c in children for fmt in c.images)
    return imports, helpers, images


def _build_piece(rng: random.Random, depth: int, *, for_obj_array: bool = False) -> _Piece:
    if depth >= _MAX_DEPTH or (depth > 0 and rng.random() < 0.55):
        pool = _OBJ_ARRAY_LEAVES if for_obj_array else _NESTABLE_LEAVES
        return rng.choice(pool)

    # At depth 0 allow any container; never nest object arrays inside object arrays.
    kinds = ("list", "tuple", "dict") if for_obj_array else ("list", "tuple", "dict", "obj_array")
    container = rng.choice(kinds)
    if container == "obj_array":
        size = rng.randint(1, 3)
        children = [_build_piece(rng, depth + 1, for_obj_array=True) for _idx in range(size)]
        imports, helpers, images = _merge_meta(children, extra_imports=_IMP_NP)
        elems = ", ".join(c.expr for c in children)
        return _Piece(f"np.array([{elems}], dtype='O')", [c.expected for c in children], imports, images, helpers, kind="obj_array")

    size = rng.randint(0, 3)
    if container == "dict":
        keys = rng.sample(_DICT_KEYS, size)
        children = [_build_piece(rng, depth + 1, for_obj_array=for_obj_array) for _idx in range(size)]
        imports, helpers, images = _merge_meta(children)
        pairs = ", ".join(f"{k!r}: {c.expr}" for k, c in zip(keys, children))
        return _Piece("{" + pairs + "}", {k: c.expected for k, c in zip(keys, children)}, imports, images, helpers, kind="dict")

    children = [_build_piece(rng, depth + 1, for_obj_array=for_obj_array) for _idx in range(size)]
    imports, helpers, images = _merge_meta(children)
    elems = ", ".join(c.expr for c in children)
    if container == "tuple":
        expr = f"({elems},)" if size == 1 else f"({elems})"
    else:
        expr = f"[{elems}]"
    return _Piece(expr, [c.expected for c in children], imports, images, helpers, kind=container)


def _run_and_verify_piece(piece: _Piece, *, label: str) -> None:
    code = _render_piece(piece)
    env1 = _handle_request({"code": code})
    out1 = _strict_json_loads(env1["result_json"])
    assert out1.get("status") == "ok", f"{label}: first run failed: {out1!r}\ncode:\n{code}"
    assert _values_equal(out1.get("result"), piece.expected), f"{label}: mismatch\n  got:  {out1.get('result')!r}\n  want: {piece.expected!r}\ncode:\n{code}"
    _check_images(out1, piece.images, label=label)

    env2 = _handle_request({"code": code})
    out2 = _strict_json_loads(env2["result_json"])
    assert out2.get("status") == "ok", f"{label}: second run failed: {out2!r}"
    assert _values_equal(out2.get("result"), out1.get("result")), f"{label}: second run differed\n  run1: {out1.get('result')!r}\n  run2: {out2.get('result')!r}"
    assert out2.get("images") == out1.get("images"), f"{label}: second run images differed"


def _run_random_batch(run: OrderRun) -> None:
    rng = random.Random(run.seed)
    pieces: list[_Piece] = []
    # Guarantee every seed hits non-finite floats and a DataFrame so planted faults fire on any seed.
    pieces.append(rng.choice([p for p in _PLAIN_LEAVES if p.kind == "nonfinite"]))
    pieces.append(rng.choice([p for p in _PANDAS_LEAVES if p.kind == "df"]))
    while len(pieces) < _CELLS_PER_ORDER:
        if rng.random() < 0.45:
            pieces.append(rng.choice(_ALL_LEAVES))
        else:
            pieces.append(_build_piece(rng, depth=0))

    for idx, piece in enumerate(pieces):
        label = f"seed={run.seed} cell={idx} kind={piece.kind}"
        run.record(f"{label}: {piece.expr[:120]}")
        _run_and_verify_piece(piece, label=label)


def test_all_leaves() -> None:
    """Every leaf entry in _ALL_LEAVES produces strict JSON, matches its expected value, and repeats identically."""
    for idx, piece in enumerate(_ALL_LEAVES):
        _run_and_verify_piece(piece, label=f"leaf={idx} kind={piece.kind}")


def test_random_results() -> None:
    """Random plain, NumPy, pandas, date/exact, picture, and nested results match strict JSON and repeat identically."""
    run_orders(_run_random_batch, _DEFAULT_ORDERS)


def test_pictures_alone_and_nested() -> None:
    """Matplotlib figures and Pillow images produce null in place and populate images[] alone, in a list, and in a dict."""
    cases: list[tuple[str, _Piece]] = [
        ("mpl_alone", _MPL_PIECE),
        ("mpl_list", _Piece("[1, _wa_fig()]", [1, None], _IMP_MPL, ("png",), (_MPL_HELPER,), kind="picture")),
        ("mpl_dict", _Piece("{'plot': _wa_fig()}", {"plot": None}, _IMP_MPL, ("png",), (_MPL_HELPER,), kind="picture")),
        ("pil_alone", _PIL_PIECE),
        ("pil_list", _Piece("[Image.new('RGB', (4, 4), 'red'), 2]", [None, 2], _IMP_PIL, ("png",), kind="picture")),
        ("pil_dict", _Piece("{'img': Image.new('RGB', (4, 4), 'red')}", {"img": None}, _IMP_PIL, ("png",), kind="picture")),
    ]
    for label, piece in cases:
        _run_and_verify_piece(piece, label=label)


def test_planted_finite_or_none_returns_input() -> None:
    """Planting _finite_or_none to return its input is caught by the random result suite."""
    with planted(json_egress, "_finite_or_none", "        return None", "        return x"):
        with pytest.raises(OrderFailure, match=r"Failed check: AssertionError: seed=\d+ cell=\d+ kind=nonfinite:"):
            run_orders(_run_random_batch, 5, respect_env=False)


def test_planted_dataframe_to_labeled_grid_drops_header() -> None:
    """Planting dataframe_to_labeled_grid to omit the header row is caught by the random result suite."""
    with planted(json_egress, "dataframe_to_labeled_grid", "out = [header] + body", "out = body"):
        with pytest.raises(OrderFailure, match=r"Failed check: AssertionError: seed=\d+ cell=\d+ kind=df:"):
            run_orders(_run_random_batch, 5, respect_env=False)


# ---------------------------------------------------------------------------
# Part 2: HTTP ingress parity across all four ways in
# ---------------------------------------------------------------------------

_BOUNDARY_LINE = "--wa-compute--"
_DATA_SCALAR_CELLS: tuple[Any, ...] = (
    None,
    True,
    False,
    0,
    2**63,
    -12.5,
    "#N/A",
    "0012",
    "--wa-compute",
    _BOUNDARY_LINE,
    "café 😀",
    '=1+1"',
)


def _random_grid_data(rng: random.Random) -> tuple[Any, Any]:
    """Return ``(data, expected)`` for one random grid shape matching CalcRange echoing."""
    shape = rng.choice(["null", "scalar", "one_row", "small_2d", "rows_300", "empty", "multi"])
    if shape == "null":
        return None, None
    if shape == "scalar":
        value = rng.choice(_DATA_SCALAR_CELLS)
        return value, (None if value is None else [[value]])
    if shape == "one_row":
        grid = [[rng.choice(_DATA_SCALAR_CELLS) for _idx in range(rng.randint(1, 5))]]
        return grid, grid
    if shape == "small_2d":
        cols = rng.randint(1, 4)
        rows = rng.randint(2, 5)
        grid = [[rng.choice(_DATA_SCALAR_CELLS) for _c in range(cols)] for _r in range(rows)]
        return grid, grid
    if shape == "rows_300":
        grid = [[r, rng.choice(_DATA_SCALAR_CELLS)] for r in range(300)]
        return grid, grid
    if shape == "empty":
        return [], []
    # Several ranges: Collabora encodes multi-range arguments as a JSON array of scalars/nested grids.
    first = rng.choice([rng.choice(_DATA_SCALAR_CELLS), [[rng.choice(_DATA_SCALAR_CELLS), rng.choice(_DATA_SCALAR_CELLS)]]])
    second = [[rng.choice(_DATA_SCALAR_CELLS) for _c in range(rng.randint(1, 3))] for _r in range(rng.randint(1, 2))]
    first_expected = first if isinstance(first, list) else [[first]]
    return [first, second], [first_expected, second]


def _escape_some_ascii_as_u(text: str) -> str:
    """Replace safe ASCII characters inside JSON strings (keys and values) with \\uXXXX escapes."""
    out: list[str] = []
    in_str = False
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if in_str and ch == "\\":
            if idx + 1 < length and text[idx + 1] == "u":
                out.append(text[idx : idx + 6])
                idx += 6
            else:
                out.append(text[idx : idx + 2])
                idx += 2
            continue
        if ch == '"':
            in_str = not in_str
            out.append(ch)
            idx += 1
            continue
        if in_str and ch in ("a", "A", "c", "w", "N", "0"):
            out.append(f"\\u{ord(ch):04x}")
            idx += 1
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _encode_json_variant(obj: Any, *, spaced: bool, u_escape: bool) -> bytes:
    seps = (", ", ": ") if spaced else (",", ":")
    text = json.dumps(obj, separators=seps, ensure_ascii=u_escape, allow_nan=False)
    if u_escape:
        text = _escape_some_ascii_as_u(text)
    return text.encode("utf-8")


def _post_json(url: str, obj: Any, *, spaced: bool = False, u_escape: bool = False, timeout: float = 30.0) -> RequestResponse:
    raw = _encode_json_variant(obj, spaced=spaced, u_escape=u_escape)
    return execute_request_detail(url, raw, timeout=timeout, content_type="application/json")


def _post_multipart(
    url: str,
    meta: dict[str, Any],
    code: str,
    data_obj: Any,
    *,
    init_script: str | None = None,
    spaced: bool = False,
    u_escape: bool = False,
    timeout: float = 30.0,
) -> RequestResponse:
    data_bytes = None if data_obj is None else _encode_json_variant(data_obj, spaced=spaced, u_escape=u_escape)
    content_type, body = encode_multipart_execute(meta, data_bytes, code=code, init_script=init_script)
    return execute_request_detail(url, body, timeout=timeout, content_type=content_type)


def _sync_and_poll(
    base_url: str,
    session_id: str,
    code: str,
    data_obj: Any,
    *,
    init_script: str | None = None,
    timeout_ms: int | None = None,
    spaced: bool = False,
    u_escape: bool = False,
) -> dict[str, Any]:
    op: dict[str, Any] = {"op": "set", "cell": [0, 0, 0], "code": code, "waits_on": [], "seen": 0}
    if data_obj is not None:
        op["data"] = data_obj
    if timeout_ms is not None:
        op["timeout_ms"] = timeout_ms
    sync_body: dict[str, Any] = {
        "id": f"sync-{session_id}",
        "partial": False,
        "cells": [[0, 0, 0]],
        "ops": [op],
        "init_script": init_script,
        "run": False,
        "reset": True,
    }
    sync_resp = _post_json(f"{base_url}/v1/session/sync?session_id={session_id}", sync_body, spaced=spaced, u_escape=u_escape)
    assert sync_resp.status_code == 200 and sync_resp.data is not None, f"sync failed: {sync_resp}"

    after = 0
    for _idx in range(20):
        poll_resp = _post_json(
            f"{base_url}/v1/session/results?session_id={session_id}",
            {"id": f"poll-{session_id}", "after": after},
            timeout=35.0,
        )
        assert poll_resp.status_code == 200 and poll_resp.data is not None, f"results failed: {poll_resp}"
        results = poll_resp.data.get("results") or []
        for entry in results:
            after = max(after, int(entry.get("seq", after)))
            if entry.get("cell") == [0, 0, 0]:
                return entry
        assert poll_resp.data.get("running") is True, f"session finished without cell result: {poll_resp.data}"
    raise AssertionError(f"timed out polling /v1/session/results for {session_id}")


def _comparable_outcome(payload: dict[str, Any]) -> tuple[str, Any, Any]:
    status = str(payload.get("status"))
    if status == "ok":
        return ("ok", payload.get("result"), payload.get("images"))
    return ("error", payload.get("error"), None)


@pytest.mark.slow
@pytest.mark.integration
@pytest.mark.timeout(180)
def test_real_server_four_ways_in_parity_and_limits() -> None:
    """60 random cells match across JSON, multipart, ?session_id=, and sync/results, plus init errors, calc_settings, and 32.9/34 MiB caps."""
    rng = random.Random(2026)
    with ManagedBenchmarkServer(workers=1) as base_url:
        # Warm the single worker before the parity loop.
        warm = _post_json(f"{base_url}/v1/execute", {"id": "warm", "code": "result = 1"})
        assert warm.status_code == 200 and warm.data is not None and warm.data["result"] == 1

        # 60 random cells across all four ways in.
        for idx in range(60):
            data_obj, expected_data = _random_grid_data(rng)
            spaced = bool(idx & 1)
            u_escape = bool(idx & 2)
            init_script: str | None = "BONUS = 7\n" if idx % 7 == 0 else None
            code = _ECHO_DATA_AND_BONUS_CODE if init_script is not None else _ECHO_DATA_CODE
            expected_result: Any = {"data": expected_data, "bonus": 7} if init_script is not None else expected_data

            json_body: dict[str, Any] = {"id": f"j-{idx}", "code": code, "data": data_obj}
            if init_script is not None:
                json_body["init_script"] = init_script
            r_json = _post_json(f"{base_url}/v1/execute", json_body, spaced=spaced, u_escape=u_escape)
            r_mp = _post_multipart(
                f"{base_url}/v1/execute",
                {"id": f"m-{idx}"},
                code,
                data_obj,
                init_script=init_script,
                spaced=spaced,
                u_escape=u_escape,
            )
            sess_body = dict(json_body, id=f"s-{idx}")
            r_sess = _post_json(f"{base_url}/v1/execute?session_id=parity-{idx}", sess_body, spaced=spaced, u_escape=u_escape)
            sync_entry = _sync_and_poll(
                base_url,
                f"sync-parity-{idx}",
                code,
                data_obj,
                init_script=init_script,
                spaced=spaced,
                u_escape=u_escape,
            )

            for name, resp in (("json", r_json), ("multipart", r_mp), ("session", r_sess)):
                assert resp.status_code == 200 and resp.data is not None, f"cell {idx} ({name}) failed: {resp}"

            outcomes = {
                "json": _comparable_outcome(r_json.data),
                "multipart": _comparable_outcome(r_mp.data),
                "session": _comparable_outcome(r_sess.data),
                "sync": _comparable_outcome(sync_entry),
            }
            want = ("ok", expected_result, None)
            for way, got in outcomes.items():
                assert got[0] == want[0] and _values_equal(got[1], want[1]) and got[2] == want[2], (
                    f"cell {idx} mismatch on {way}: got={got!r} want={want!r} data={data_obj!r}"
                )

        # Init scripts that raise, divide by zero, fail to parse, or never end.
        bad_inits = [
            ("raise", "raise RuntimeError('init boom')", 5000, "RuntimeError: init boom"),
            ("divzero", "x = 1 / 0", 5000, "ZeroDivisionError"),
            ("syntax", "def (", 5000, "SyntaxError"),
            ("loop", "while True:\n    pass\n", 1000, "exceeded the maximum execution time"),
        ]
        for label, bad_init, timeout_ms, err_fragment in bad_inits:
            resp = _post_json(
                f"{base_url}/v1/execute",
                {"id": f"init-{label}", "code": "result = 1", "init_script": bad_init, "timeout_ms": timeout_ms},
                timeout=20.0,
            )
            assert resp.status_code == 200 and resp.data is not None, f"init {label} HTTP failure: {resp}"
            assert resp.data.get("status") == "error", f"init {label} expected cell error: {resp.data}"
            assert err_fragment in str(resp.data.get("error", "")), (
                f"init {label} expected {err_fragment!r} in error: {resp.data!r}"
            )
            after = _post_json(
                f"{base_url}/v1/execute",
                {"id": f"after-{label}", "code": "result = 42"},
                timeout=20.0,
            )
            assert after.status_code == 200 and after.data is not None and after.data.get("result") == 42, (
                f"server failed after init {label}: {after}"
            )

        # calc_settings: object works, anything else is 400 INVALID_REQUEST.
        cs_json = _post_json(
            f"{base_url}/v1/execute",
            {"id": "cs-ok-j", "code": "result = calc.year(0)", "calc_settings": {"null_date": [1904, 1, 1]}},
        )
        assert cs_json.status_code == 200 and cs_json.data is not None and cs_json.data.get("result") == 1904
        cs_mp = _post_multipart(
            f"{base_url}/v1/execute",
            {"id": "cs-ok-m", "calc_settings": {"null_date": [1904, 1, 1]}},
            "result = calc.year(0)",
            None,
        )
        assert cs_mp.status_code == 200 and cs_mp.data is not None and cs_mp.data.get("result") == 1904

        for bad_idx, bad_cs in enumerate(["bad", 123, True, [1, 2]]):
            r_j = _post_json(
                f"{base_url}/v1/execute",
                {"id": f"cs-bad-j-{bad_idx}", "code": "result = 1", "calc_settings": bad_cs},
            )
            assert r_j.status_code == 400 and r_j.data is not None and r_j.data.get("code") == ec.INVALID_REQUEST, r_j
            r_m = _post_multipart(
                f"{base_url}/v1/execute",
                {"id": f"cs-bad-m-{bad_idx}", "calc_settings": bad_cs},
                "result = 1",
                None,
            )
            assert r_m.status_code == 400 and r_m.data is not None and r_m.data.get("code") == ec.INVALID_REQUEST, r_m

        # 32.9 MiB succeeds; 34 MiB gives 413 RESULT_TOO_LARGE; shared session keeps earlier names.
        big_sid = "big-result-session"
        big_ok_len = int(32.9 * 1024 * 1024)
        big_fail_len = 34 * 1024 * 1024

        seed_resp = _post_json(
            f"{base_url}/v1/execute?session_id={big_sid}",
            {"id": "big-seed", "code": "kept_name = 12345\nresult = kept_name"},
        )
        assert seed_resp.status_code == 200 and seed_resp.data is not None and seed_resp.data.get("result") == 12345

        ok_resp = _post_json(
            f"{base_url}/v1/execute?session_id={big_sid}",
            {"id": "big-ok", "code": f"result = 'a' * {big_ok_len}"},
            timeout=60.0,
        )
        assert ok_resp.status_code == 200 and ok_resp.data is not None and ok_resp.data.get("status") == "ok", ok_resp
        assert len(ok_resp.data.get("result", "")) == big_ok_len

        too_big = _post_json(
            f"{base_url}/v1/execute?session_id={big_sid}",
            {"id": "big-fail", "code": f"result = 'b' * {big_fail_len}"},
            timeout=60.0,
        )
        assert too_big.status_code == 413 and too_big.data is not None and too_big.data.get("code") == ec.RESULT_TOO_LARGE, too_big

        kept_resp = _post_json(
            f"{base_url}/v1/execute?session_id={big_sid}",
            {"id": "big-kept", "code": "result = kept_name"},
        )
        assert kept_resp.status_code == 200 and kept_resp.data is not None and kept_resp.data.get("result") == 12345, kept_resp
