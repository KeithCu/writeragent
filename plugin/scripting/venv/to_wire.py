# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Single wire serialization walker for the LibreOffice pickle boundary."""
from __future__ import annotations

import collections
import collections.abc
import datetime
import decimal
import fractions
import io
import itertools
import logging
import math
import sys
from typing import Any

from plugin.framework.ipc import DEFAULT_MAX_PAYLOAD_BYTES, HOST_PICKLE_LEAF_TYPES
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.payload_codec import (
    ForceBinary,
    child_pack_result,
    is_numeric_wire_kind,
    pack_dataframe_envelope,
    pack_image_envelope,
    wire_str_key,
)
from plugin.scripting.venv import optional_import
from plugin.scripting.venv.coerce import EmptyCell, dedupe_column_names, flat_label

log = logging.getLogger(__name__)

_MAX_DEPTH = 64
_MAX_ITERATOR_ITEMS = 1_048_576  # One Calc sheet's rows.


def _too_many_items_error() -> UnsupportedResultTypeError:
    return UnsupportedResultTypeError(
        f"Result has too many items to show in a cell (limit is {_MAX_ITERATOR_ITEMS:,})."
    )


def _set_or_list(original: set[Any] | frozenset[Any], elements: list[Any]) -> Any:
    """Rebuild *original*'s set type, or a list when an element is unhashable.

    ``range`` becomes a list and a matplotlib Figure becomes a dict. Either
    is unhashable, and rebuilding the set would raise after the cell already
    succeeded. Hashable elements stay a set. Unhashable ones become a list
    the host unpickler accepts.
    """
    try:
        return type(original)(elements)
    except TypeError:
        return elements


def _dtype_kind(obj: Any) -> str | None:
    dtype = getattr(obj, "dtype", None)
    kind = getattr(dtype, "kind", None)
    return kind if isinstance(kind, str) else None


def _strip_datetime_tz(dt: datetime.datetime) -> datetime.datetime:
    if dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


_TD64_US_PER_COUNT: dict[str, fractions.Fraction] = {
    "ns": fractions.Fraction(1, 1000),
    "us": fractions.Fraction(1, 1),
    "ms": fractions.Fraction(1000, 1),
    "s": fractions.Fraction(10**6, 1),
    "m": fractions.Fraction(60 * 10**6, 1),
    "h": fractions.Fraction(3600 * 10**6, 1),
    "D": fractions.Fraction(86400 * 10**6, 1),
    "W": fractions.Fraction(7 * 86400 * 10**6, 1),
    "ps": fractions.Fraction(1, 10**6),
    "fs": fractions.Fraction(1, 10**9),
    "as": fractions.Fraction(1, 10**12),
    "Y": fractions.Fraction(31556952000000, 1),
    "M": fractions.Fraction(2629746000000, 1),
}


def _timedelta64_to_stdlib(value: Any) -> datetime.timedelta | None:
    """numpy.timedelta64 as datetime.timedelta (None for NaT), through the microsecond table, so wire values are durations and not raw integer counts."""
    item = value.item()
    if str(value) == "NaT" or item is None:
        return None
    if isinstance(item, datetime.timedelta):
        return item

    dtype_name = getattr(value.dtype, "name", "")
    if dtype_name == "timedelta64":
        unit = "ns"
    elif dtype_name.startswith("timedelta64[") and dtype_name.endswith("]"):
        unit = dtype_name[len("timedelta64[") : -1]
    else:
        unit = ""

    scale = _TD64_US_PER_COUNT.get(unit)
    if scale is None or not isinstance(item, int):
        raise ValueError(
            f"numpy.timedelta64 value {value!r} cannot cross the LibreOffice pickle boundary"
        )
    try:
        us = float(item * scale)
        return datetime.timedelta(microseconds=us)
    except OverflowError as err:
        raise ValueError(
            f"numpy.timedelta64 value {value!r} cannot cross the LibreOffice pickle boundary"
        ) from err


def _temporal_cell_to_stdlib(value: Any, pd_mod: Any) -> Any:
    """Convert pandas/numpy temporal values to stdlib types the host can pickle.

    LibreOffice's embedded Python has no pandas/numpy, so Timestamp/datetime64
    must not cross the Pickle5 boundary as native objects.
    """
    try:
        if pd_mod is not None and pd_mod.isna(value):
            return None
    except Exception as exc:
        log.debug("pd.isna check failed for %r: %s", type(value).__name__, exc)
    if isinstance(value, datetime.datetime):
        return _strip_datetime_tz(value).isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return value
    to_pydt = getattr(value, "to_pydatetime", None)
    if callable(to_pydt):
        try:
            dt = to_pydt()
            if isinstance(dt, datetime.datetime):
                return _strip_datetime_tz(dt).isoformat()
            if isinstance(dt, datetime.date):
                return dt.isoformat()
            return dt
        except Exception as exc:
            log.debug("to_pydatetime failed for %r: %s", type(value).__name__, exc)
    to_pytd = getattr(value, "to_pytimedelta", None)
    if callable(to_pytd):
        try:
            return to_pytd()
        except Exception as exc:
            log.debug("to_pytimedelta failed for %r: %s", type(value).__name__, exc)
    kind = _dtype_kind(value)
    if kind == "M":
        try:
            if pd_mod is not None:
                ts = pd_mod.Timestamp(value)
                if pd_mod.isna(ts):
                    return None
                return _strip_datetime_tz(ts.to_pydatetime()).isoformat()
        except Exception as exc:
            log.debug("Timestamp conversion failed for %r: %s", type(value).__name__, exc)
        text = str(value)
        return None if text == "NaT" else text
    if kind == "m":
        return _timedelta64_to_stdlib(value)
    return value


def _temporal_ndarray_to_python(arr: Any, pd_mod: Any) -> Any:
    """datetime64/timedelta64 ndarray → nested Python lists of stdlib values."""
    if arr.ndim == 0:
        # arr[()] keeps the numpy scalar and its dtype. arr.item() on
        # datetime64[ns] / timedelta64[ns] is a Python int, so the cell
        # would become a raw count before _temporal_cell_to_stdlib.
        # Rank 1+ already iterates those scalars.
        return _temporal_cell_to_stdlib(arr[()], pd_mod)
    if arr.ndim > 2:
        # One plane at a time, same as child_pack_result. shape[0] by shape[1]
        # drops every axis after the second. The caller turns timedelta into
        # fractional days.
        return [_temporal_ndarray_to_python(arr[i], pd_mod) for i in range(int(arr.shape[0]))]
    # Iterate datetime64 scalars — .tolist() on datetime64[ns] yields Python ints (ns), not datetimes.
    flat = [_temporal_cell_to_stdlib(v, pd_mod) for v in arr.ravel()]
    if arr.ndim == 1:
        return flat
    nrows, ncols = int(arr.shape[0]), int(arr.shape[1])
    return [flat[i * ncols : (i + 1) * ncols] for i in range(nrows)]


# Collabora's add-in importImage refuses width*height > kMaxImagePixels
# (4096*4096) in engine/scaddins/source/pythoncompute/anyjson.cxx
# (co-21132-img-addin, 13b6f7db2). isAcceptedFormat only checks the format.
_PLOT_RASTER_DPI = 150
_MAX_PLOT_PIXELS = 4096 * 4096


def _matplotlib() -> Any:
    # A Figure on this path means matplotlib is already loaded. A cell that
    # returns no plot does not import it.
    import matplotlib

    return matplotlib


def _tight_padded_inches(fig: Any) -> tuple[float, float]:
    """Inches of the box ``bbox_inches="tight"`` saves.

    ``print_figure`` draws, then pads ``get_tightbbox`` by ``savefig.pad_inches``
    (matplotlib ``backend_bases.py``). A legend drawn outside the axes is in
    that box and outside ``get_size_inches``, so a dpi taken from the figure
    size saves an image ``importImage`` still refuses. Matplotlib picks the
    renderer, so a figure whose canvas has no ``get_renderer`` still works,
    such as a ``Figure()`` built without pyplot or a cell that switched the
    backend (matplotlib ``figure.py`` ``Figure.draw_without_rendering`` /
    ``Figure._get_renderer``).
    """
    pad = _matplotlib().rcParams["savefig.pad_inches"]
    fig.draw_without_rendering()
    bbox = fig.get_tightbbox().padded(pad)
    return float(bbox.width), float(bbox.height)


def _raster_px(inches: float, dpi: float) -> int:
    # FigureCanvasBase.get_width_height truncates, and a size within 1e-8 px
    # of the next integer rounds up (matplotlib backend_bases.py).
    return int(inches * dpi + 1e-8)


def _dpi_for_box(width_in: float, height_in: float) -> float:
    """``min(150, 4096 / sqrt(w_in * h_in))``, under the pixel snap."""
    dpi = min(float(_PLOT_RASTER_DPI), math.sqrt(_MAX_PLOT_PIXELS / (width_in * height_in)))
    w_px = _raster_px(width_in, dpi)
    h_px = _raster_px(height_in, dpi)
    if w_px * h_px <= _MAX_PLOT_PIXELS:
        return dpi
    # The snap crossed the area cap. Sit half a pixel under those sides.
    scale = math.sqrt(_MAX_PLOT_PIXELS / (w_px * h_px))
    return min((w_px * scale - 0.5) / width_in, (h_px * scale - 0.5) / height_in)


def _plot_raster_dpi(fig: Any) -> float:
    """150 dpi, or lower so the saved raster's area fits ``kMaxImagePixels``.

    A wide plot keeps 150 dpi when its tight box fits. The box is the one
    ``bbox_inches="tight"`` writes, not ``get_size_inches()``.
    """
    width_in, height_in = _tight_padded_inches(fig)
    return _dpi_for_box(width_in, height_in)


def figure_to_image_payload(fig: Any, *, fmt: str = "svg", dpi: float = _PLOT_RASTER_DPI) -> dict[str, Any]:
    """Render a matplotlib Figure to an image payload envelope.

    *fmt* ``"svg"`` (default) renders crisply at any zoom in LibreOffice
    Calc/Writer. ``"png"``, ``"jpeg"`` and ``"webp"`` are rasters at *dpi*.
    """
    buf = io.BytesIO()
    if fmt == "svg":
        # matplotlib's SVG writer stamps the render date and salts element ids at random,
        # so the same figure gives different bytes on every run. No date and a fixed salt
        # keep the bytes stable, which lets Calc skip reloading a plot whose image has not
        # changed (the SHA-256 tag in plugin/calc/python/image_egress.py).
        with _matplotlib().rc_context({"svg.hashsalt": "writeragent"}):
            fig.savefig(buf, format="svg", bbox_inches="tight", metadata={"Date": None})
    else:
        fig.savefig(buf, format=fmt, bbox_inches="tight", dpi=dpi)
    return pack_image_envelope(buf.getvalue(), fmt)


# A plot SVG larger than this is re-rendered as a 150-dpi PNG. Sixteen plots of this size fill
# the 16 MiB IPC frame (DEFAULT_MAX_PAYLOAD_BYTES), and coolwsd caps a compute response at the
# same 16 MiB after base64 adds a third. A 100,000-point scatter is about 10 MB as SVG and
# about 25 KB as PNG.
_MAX_PLOT_SVG_BYTES = DEFAULT_MAX_PAYLOAD_BYTES // 16


def plot_image_payload(fig: Any, formats: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Render a cell's figure.

    *formats* ``None`` (LibrePy and classic Calc) is SVG, or a 150-dpi PNG when
    the SVG is over ``_MAX_PLOT_SVG_BYTES`` and the PNG is smaller. A list
    renders its first entry, and keeps that PNG fallback only when ``svg`` is
    first and ``png`` is also listed. A configured raster stays within
    Collabora's pixel-area cap. PIL images are not rendered here.
    """
    fmt = formats[0] if formats else "svg"
    if fmt != "svg":
        return figure_to_image_payload(fig, fmt=fmt, dpi=_plot_raster_dpi(fig))
    payload = figure_to_image_payload(fig)
    if (formats is None or "png" in formats) and len(payload["data"]) > _MAX_PLOT_SVG_BYTES:
        # LibrePy (formats None) keeps a plain 150-dpi raster. A configured
        # list caps that PNG so importImage will accept it.
        dpi = _PLOT_RASTER_DPI if formats is None else _plot_raster_dpi(fig)
        png = figure_to_image_payload(fig, fmt="png", dpi=dpi)
        if len(png["data"]) < len(payload["data"]):
            return png
    return payload


def _pil_image_to_payload(img: Any) -> dict[str, Any]:
    """Convert a PIL Image to an image payload dict."""
    buf = io.BytesIO()
    # Collabora's =PY() add-in refuses PNGs with an iCCP chunk; passing
    # icc_profile=None overrides img.info["icc_profile"] without mutating img.
    # LibreOffice's own PNG reader ignores iCCP, so dropping it changes
    # nothing on the desktop either.
    img.save(buf, format="PNG", icc_profile=None)
    return pack_image_envelope(buf.getvalue(), "png")


# split_grid's float lane calls float(), which parses b"1.5" as 1.5, while a
# short list keeps the bytes and Calc shows them as text
# (addin_values.to_calc_compatible). It also stringifies dict, set, frozenset
# and complex cells. A list holding any of those stays a plain list at any size.
def _tree_blocks_grid_pack(tree: Any) -> bool:
    if isinstance(tree, (dict, bytes, bytearray, set, frozenset, complex)):
        return True
    if isinstance(tree, (list, tuple)):
        return any(_tree_blocks_grid_pack(item) for item in tree)
    return False


class UnsupportedResultTypeError(ValueError):
    """The result holds a value of a type that has no wire form (an instance, a module, a matplotlib artist)."""


def to_wire(
    obj: Any,
    *,
    force: ForceBinary = "auto",
    image_formats: tuple[str, ...] | None = None,
) -> Any:
    """Convert a Python value to wire-safe format for the LibreOffice pickle boundary.

    One recursion, depth-capped at 64, with cycle detection.
    """
    seen: set[int] = set()

    # Resolved once per call; every node of the walk reads these four.
    mpl_fig = sys.modules.get("matplotlib.figure")
    pil_mod = optional_import.optional_module("PIL.Image")
    np_mod = optional_import.optional_module("numpy")
    pd_mod = optional_import.optional_module("pandas")

    def _walk(val: Any, depth: int, is_packing_root: bool) -> Any:
        """Walk a value and convert to wire-safe format.

        *is_packing_root*: when True, a list or tuple at this node (unless
        `_tree_blocks_grid_pack` blocks it) is handed to `child_pack_result` as
        one grid, which becomes split_grid when large enough. It is True for the
        result itself, each dict value, each set element, and a grid rebuilt from
        a CalcRange, DataFrame, Series or temporal array. It is False for the
        items of a list or tuple (rows and cells of the grid the outer list packs)
        and for a list `child_pack_result` already returned.
        """
        if depth > _MAX_DEPTH:
            raise ValueError("Result is too deeply nested to show in a cell.")

        # 1. CalcRange
        if isinstance(val, CalcRange):
            if val.shape == (1, 1):
                return _walk(val.values[0][0], depth + 1, is_packing_root)
            return _walk(val.values, depth, True)

        if isinstance(val, EmptyCell):
            return val.shown

        # 2. Matplotlib Figure
        if mpl_fig is not None and isinstance(val, mpl_fig.Figure):
            return plot_image_payload(val, formats=image_formats)

        # 3. PIL Image
        if pil_mod is not None and isinstance(val, pil_mod.Image):
            return _pil_image_to_payload(val)

        # 4. ndarray
        if np_mod is not None and isinstance(val, np_mod.ndarray):
            if any(d > _MAX_ITERATOR_ITEMS for d in val.shape):
                raise _too_many_items_error()
            kind = _dtype_kind(val)
            if kind in ("M", "m"):
                py_tree = _temporal_ndarray_to_python(val, pd_mod)
                return _walk(py_tree, depth, is_packing_root=True)
            if kind is not None and is_numeric_wire_kind(kind):
                return child_pack_result(val, force=force)
            return _walk(val.tolist(), depth + 1, is_packing_root=True)

        # 5. np.datetime64 / np.timedelta64 before np.integer
        if np_mod is not None:
            if isinstance(val, (np_mod.datetime64, np_mod.timedelta64)):
                converted = _temporal_cell_to_stdlib(val, pd_mod)
                if converted is not val:
                    return _walk(converted, depth, is_packing_root)
            elif isinstance(val, (np_mod.integer, np_mod.floating, np_mod.bool_)):
                return child_pack_result(val, force=force)

        # 6. DataFrame
        if pd_mod is not None and isinstance(val, pd_mod.DataFrame):
            # Default RangeIndex(0..N-1) columns are synthetic labels generated
            # by pandas (e.g. pd.DataFrame(data) on a sheet range). As a header
            # they spill as a junk "0 | 1 | ..." row above the data, so send the
            # body alone, matching how an unnamed Series is handled below.
            # pandas 3 also builds a RangeIndex from dict keys 0..N-1
            # (`pd.DataFrame({0: [...], 1: [...]})`), so such a frame spills
            # without a header too.
            cols = val.columns
            if len(cols) > 0 and isinstance(cols, pd_mod.RangeIndex) and cols.start == 0 and cols.step == 1:
                return [] if len(val) == 0 else _frame_body(val, depth)
            columns = dedupe_column_names([flat_label(c) for c in cols])
            data_part = [] if len(val) == 0 or len(cols) == 0 else _frame_body(val, depth)
            return pack_dataframe_envelope(columns, data_part)

        # 7. Series
        if pd_mod is not None and isinstance(val, pd_mod.Series):
            s_packed = [] if len(val) == 0 else _frame_body(val, depth)
            name = val.name
            return pack_dataframe_envelope([flat_label(name)], s_packed) if name is not None else s_packed

        # 8. Containers
        if isinstance(val, (dict, list, tuple, set, frozenset)):
            oid = id(val)
            if oid in seen:
                raise ValueError("A cell can't show a list or dict that contains itself.")
            seen.add(oid)
            try:
                if isinstance(val, dict):
                    used: set[str] = set()
                    out_dict: dict[str, Any] = {}
                    for key, item in val.items():
                        sk = wire_str_key(key, used)
                        out_dict[sk] = _walk(item, depth + 1, is_packing_root=True)
                    return out_dict
                if isinstance(val, (set, frozenset)):
                    elements = [_walk(item, depth + 1, is_packing_root=True) for item in val]
                    return _set_or_list(val, elements)
                if isinstance(val, list):
                    if len(val) > _MAX_ITERATOR_ITEMS:
                        raise _too_many_items_error()
                    rebuilt_list = [_walk(item, depth + 1, is_packing_root=False) for item in val]
                    if is_packing_root and not _tree_blocks_grid_pack(rebuilt_list):
                        return child_pack_result(rebuilt_list, force=force)
                    return rebuilt_list
                if isinstance(val, tuple):
                    if len(val) > _MAX_ITERATOR_ITEMS:
                        raise _too_many_items_error()
                    rebuilt_tuple = tuple(
                        _walk(item, depth + 1, is_packing_root=False) for item in val
                    )
                    if is_packing_root and not _tree_blocks_grid_pack(rebuilt_tuple):
                        return child_pack_result(rebuilt_tuple, force=force)
                    return rebuilt_tuple
            finally:
                seen.discard(oid)

        # 9. Scalars
        # CalcText and CalcErrorToken pickle by class name, which the host unpickler refuses.
        if isinstance(val, str) and type(val) is not str:
            return str(val)
        # np.bytes_ and np.complex128 subclass the leaf types but pickle as numpy globals;
        # the .item() step below converts them to builtins.
        if isinstance(val, HOST_PICKLE_LEAF_TYPES) and not (np_mod is not None and isinstance(val, np_mod.generic)):
            return val

        # pd.NaT is an instance of datetime and its isoformat() is the text "NaT". It is missing, like pd.NA.
        if pd_mod is not None and val is pd_mod.NaT:
            return None
        if pd_mod is not None and isinstance(val, (pd_mod.Period, pd_mod.Interval)):
            return str(val)

        if isinstance(val, datetime.datetime):
            return _strip_datetime_tz(val).isoformat()
        if isinstance(val, datetime.date):
            return val.isoformat()
        if isinstance(val, datetime.time):
            return val.isoformat()
        if isinstance(val, datetime.timedelta):
            return val.total_seconds() / 86400.0
        if isinstance(val, (decimal.Decimal, fractions.Fraction)):
            try:
                return float(val)
            except OverflowError:
                # float(Decimal("1e400")) already returns ±inf; match that for
                # Fraction (the codec's text lane never sees a Fraction because
                # to_wire floats it first).
                return math.inf if val > 0 else -math.inf
        if (
            isinstance(
                val,
                (
                    range,
                    collections.deque,
                    collections.abc.Iterator,
                    collections.abc.KeysView,
                    collections.abc.ValuesView,
                    collections.abc.ItemsView,
                ),
            )
            and not isinstance(val, (io.IOBase, itertools.groupby))
        ) or (pd_mod is not None and isinstance(val, pd_mod.Index)):
            # An open file is an iterator, and converting it would read the user's file to the end.
            # Reading a groupby to the end empties each of its groups.
            # Bump depth so a self-referential deque or dict view hits the depth cap instead of RecursionError.
            seq: Any = val
            if isinstance(val, collections.abc.Iterator):
                # The script time limit does not interrupt this host-side read, so bound it at one more
                # than a Calc sheet's rows.
                try:
                    items = list(itertools.islice(seq, _MAX_ITERATOR_ITEMS + 1))
                except Exception as exc:
                    raise ValueError(
                        f"Reading the {type(seq).__name__} failed: {type(exc).__name__}: {exc}"
                    ) from exc
                if len(items) > _MAX_ITERATOR_ITEMS:
                    raise UnsupportedResultTypeError(
                        "A cell can't show an endless or very long iterator. "
                        "Use itertools.islice to take part of it."
                    )
                return _walk(items, depth + 1, is_packing_root)
            try:
                too_long = len(seq) > _MAX_ITERATOR_ITEMS
            except OverflowError:
                too_long = True
            if too_long:
                raise _too_many_items_error()
            return _walk(list(seq), depth + 1, is_packing_root)

        converted_scalar = _temporal_cell_to_stdlib(val, pd_mod)
        if converted_scalar is not val:
            return _walk(converted_scalar, depth, is_packing_root)

        if np_mod is not None and isinstance(val, np_mod.generic) and type(val).__name__ != "clongdouble":
            try:
                np_val: Any = val
                plain = np_val.item()
            except Exception:
                plain = val
            if plain is not val and not isinstance(plain, np_mod.generic):
                return _walk(plain, depth, is_packing_root)

        if type(val).__name__ == "clongdouble":
            raise ValueError(
                "numpy.clongdouble cannot cross the LibreOffice pickle boundary: "
                ".item() returns another clongdouble, not a builtin complex"
            )
        top_mod = type(val).__module__.split(".")[0]
        type_name = type(val).__name__
        label = (
            type_name
            if top_mod in ("builtins", "__main__")
            else f"{top_mod.lstrip('_')} {type_name}"
        )
        raise UnsupportedResultTypeError(
            f"A cell can't show a {label}. Return a number, text, list or table."
        )

    def _frame_body(val: Any, depth: int) -> Any:
        """Data of a non-empty DataFrame or Series: packed array when numeric, else an object grid."""
        assert pd_mod is not None
        if any(d > _MAX_ITERATOR_ITEMS for d in val.shape):
            raise _too_many_items_error()
        try:
            arr = val.to_numpy(copy=False)
            kind = _dtype_kind(arr)
            if kind is not None and is_numeric_wire_kind(kind):
                return child_pack_result(arr, force=force)
        except Exception as exc:
            # An extension dtype whose to_numpy or pack fails takes the object grid below.
            log.debug("Fast numeric frame packing failed, falling back to object grid: %s", exc)
        if isinstance(val, pd_mod.DataFrame):
            grid: list[Any] = [
                [_temporal_cell_to_stdlib(c, pd_mod) for c in row]
                for row in val.itertuples(index=False, name=None)
            ]
        else:
            grid = [_temporal_cell_to_stdlib(v, pd_mod) for v in val.tolist()]
        return _walk(grid, depth + 1, is_packing_root=True)

    return _walk(obj, 0, is_packing_root=True)
