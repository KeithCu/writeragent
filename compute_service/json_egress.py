# WriterAgent - Python Compute Service
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Convert sandboxed execution results to kit-safe dumb JSON (no split_grid / ndarray); dataframe envelopes become header-row grids."""

from __future__ import annotations

import base64
import math
from typing import Any

from plugin.scripting.calc_range import dataframe_to_labeled_grid
from plugin.scripting.payload_codec import (
    PAYLOAD_IMAGE,
    find_image_payloads,
    host_unpack_data,
    is_dataframe_payload,
    is_image_payload,
    is_multi_data,
    is_ndarray,
    is_split_grid,
)


def _finite_or_none(x: float) -> float | None:
    if math.isnan(x) or math.isinf(x):
        return None
    return x


def sanitize_for_strict_json(obj: Any) -> Any:
    """Replace NaN/Inf with null; leave other values recursive-ready for json.dumps(allow_nan=False)."""
    if isinstance(obj, float):
        return _finite_or_none(obj)
    if isinstance(obj, dict):
        return {str(k): sanitize_for_strict_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_for_strict_json(x) for x in obj]
    return obj


def _ndarray_to_lists(arr: Any, *, drop_image_ids: set[int] | None) -> Any:
    """Convert ndarray to nested Python lists with NaN/Inf → null."""
    if arr.ndim == 0:
        # A 0-d object array's item() can still be a numpy scalar or an image
        # dict, so the scalar goes through the same conversion as any value.
        return to_dumb_json_value(arr.item(), drop_image_ids=drop_image_ids)
    # object / string arrays: tolist then sanitize
    as_list = arr.tolist()
    return sanitize_for_strict_json(as_list)


def _image_to_json(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data")
    if isinstance(data, bytes):
        data_b64 = base64.b64encode(data).decode("ascii")
    elif isinstance(data, str):
        data_b64 = data
    else:
        data_b64 = ""
    return {"format": str(payload.get("format") or "png"), "data_b64": data_b64}


def _image_tag_has_data(obj: dict[str, Any]) -> bool:
    """Image tag with inline data that failed ``is_image_payload``."""
    if obj.get("__wa_payload__") != PAYLOAD_IMAGE:
        return False
    data = obj.get("data")
    if isinstance(data, str):
        return data != ""
    if isinstance(data, bytes):
        return len(data) != 0
    return False


def to_dumb_json_value(obj: Any, *, drop_image_ids: set[int] | None = None) -> Any:
    """Unpack desktop wire envelopes / ndarrays into plain JSON-friendly trees.

    ``drop_image_ids`` is the ``id()`` set of plots already copied into the
    top-level ``images`` array. Null only those nodes. A bool would drop
    every image, including one past the finder's depth-12 limit that never
    made it into ``images``.
    """
    if obj is None or isinstance(obj, (str, bool, int)):
        return obj
    if isinstance(obj, float):
        return _finite_or_none(obj)
    # Match desktop =PY(), where addin_values.to_calc_compatible falls back to str(val).
    # Image payload dicts are handled below before dict value recursion, so their bytes stay base64.
    if isinstance(obj, (bytes, bytearray, complex)):
        return str(obj)
    if is_ndarray(obj):
        return _ndarray_to_lists(obj, drop_image_ids=drop_image_ids)
    if is_image_payload(obj):
        if drop_image_ids is not None and id(obj) in drop_image_ids:
            return None
        return _image_to_json(obj)
    if is_split_grid(obj):
        return sanitize_for_strict_json(host_unpack_data(obj))
    if is_multi_data(obj):
        items = obj.get("items") or []
        return [to_dumb_json_value(x, drop_image_ids=drop_image_ids) for x in items]
    if is_dataframe_payload(obj):
        # The kit parses a result with comphelper parseJsonToInferredAny (anyjson.cxx
        # jsonResultToAny), which rejects a JSON object, so send the grid desktop spills
        # (calc_range.result_to_calc_grid): the header row, then the body.
        return dataframe_to_labeled_grid(
            obj["columns"],
            to_dumb_json_value(obj["data"], drop_image_ids=drop_image_ids),
        )
    if isinstance(obj, dict):
        # Desktop may still leave nested envelopes. is_image_payload
        # already returned above, so this dict was not in the finder's
        # list. Keep it inline. Nulling every image dict would drop one
        # that never made it into images[].
        if _image_tag_has_data(obj):
            return _image_to_json(obj)
        return {str(k): to_dumb_json_value(v, drop_image_ids=drop_image_ids) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_dumb_json_value(x, drop_image_ids=drop_image_ids) for x in obj]
    # Match desktop =PY() spilling unknown iterables as lists (calc_range.result_to_calc_grid).
    # Sort mutually orderable elements for stable JSON output; keep iteration order for mixed types.
    if isinstance(obj, (set, frozenset)):
        items = [to_dumb_json_value(x, drop_image_ids=drop_image_ids) for x in obj]
        try:
            return sorted(items)
        except TypeError:
            return items
    # numpy scalars that slipped through
    mod = type(obj).__module__
    if mod == "numpy":
        # numpy is already loaded when an ndarray or numpy scalar reaches here; the module imports without it
        import numpy as np

        if isinstance(obj, (np.integer,)):
            return int(obj)
        if isinstance(obj, (np.floating,)):
            return _finite_or_none(float(obj))
        if isinstance(obj, np.bool_):
            return bool(obj)
    return obj


def normalize_execute_response(payload: dict[str, Any]) -> dict[str, Any]:
    """Map venv_sandbox payload → the `/v1/execute` response body (compute_service/README.md) {status, result|error, stdout?, images?, traceback?}."""
    status = payload.get("status")
    if status != "ok":
        err = payload.get("error") or payload.get("message") or "execution failed"
        out_err: dict[str, Any] = {"status": "error", "error": str(err), "stdout": payload.get("stdout") or ""}
        # The sandbox's traceback key holds host paths and is never forwarded.
        if user_tb := payload.get("user_traceback"):
            out_err["traceback"] = user_tb
        return out_err

    result = payload.get("result")
    images: list[dict[str, Any]] = []

    # Promote image payloads to top-level images[]; clear result if it *is* the image.
    if isinstance(result, dict) and (is_image_payload(result) or _image_tag_has_data(result)):
        images.append(_image_to_json(result))
        result_out: Any = None
    else:
        # Collect nested images without requiring them as the sole result.
        # Null only the objects the finder returned; it stops descending past depth 12, so
        # dropping every image would null a deeper plot and omit it from images.
        found = find_image_payloads(result)
        images.extend(_image_to_json(img) for img in found)
        result_out = to_dumb_json_value(result, drop_image_ids={id(img) for img in found})

    out = {"status": "ok", "result": result_out, "stdout": payload.get("stdout") or ""}
    if images:
        out["images"] = images
    return out
