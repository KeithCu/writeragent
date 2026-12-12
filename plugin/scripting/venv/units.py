# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Trusted venv units compute — runs in the user venv worker.

A blank RPC magnitude is a parse error. Numeric 0 is a real zero.
``=PY()`` blanks stay empty because ``map_over_range`` skips them first.
"""

from __future__ import annotations

import math
from functools import lru_cache
from typing import Any, Callable

from plugin.scripting.calc_range import ensure_rectangular_2d
from plugin.scripting.helper_registry import helper
from plugin.scripting.venv.map_range import inspect_input, map_over_range
from plugin.scripting.venv.results import error_result, ok_result
from plugin.scripting.venv.trusted_dispatch import (
    is_blank_param,
    missing_package_error,
    run_domain,
)

class _FormatSpecError(Exception):
    """Invalid format specifier passed to format_quantity."""


# The worker handles one request at a time; the cache remembers a failed import.
@lru_cache(maxsize=None)
def _get_pint_state() -> tuple[Any, type[Exception]] | None:
    """Return cached (UnitRegistry, DimensionalityError), or None when pint is missing."""
    try:
        import pint
    except ImportError:
        return None
    return pint.UnitRegistry(), pint.errors.DimensionalityError


def get_ureg() -> Any:
    """Pint registry, or None when pint is not installed."""
    state = _get_pint_state()
    return None if state is None else state[0]


def _require_finite(num: float, message: str) -> float:
    if not math.isfinite(num):
        raise ValueError(message)
    return num


def _format_qty(qty: Any, spec: str = "") -> str:
    """Compact unit text (``m``, ``km/h``). A format spec applies to the magnitude only.

    Dimensionless quantities use an empty unit suffix, so appending ``" {unit}"``
    always would leave a trailing space in Writer. A bad format spec must raise
    ``_FormatSpecError``, not a generic parse error.
    """
    unit = f"{qty.units:~}"
    if spec:
        try:
            mag_str = format(qty.magnitude, spec)
        except ValueError as exc:
            raise _FormatSpecError(str(exc)) from exc
    else:
        mag_str = f"{qty.magnitude:g}"
    if unit:
        return f"{mag_str} {unit}"
    return mag_str


def _quantity_payload(qty: Any, *, helper: str, display_unit: str | None = None, format_spec: str = "") -> dict[str, Any]:
    magnitude = float(qty.magnitude)
    units = str(qty.units)
    # convert_quantity keeps the caller's spelling (``km/h``). Pint would write ``km / h``.
    if display_unit:
        formatted = f"{qty.magnitude:g} {display_unit}"
    else:
        formatted = _format_qty(qty, format_spec)
    payload: dict[str, Any] = {
        "formatted": formatted,
        "text": formatted,
        "writer_cleanup_hints": [],
        "magnitude": magnitude,
    }
    if units:
        payload["units"] = units
    return ok_result(helper, **payload)


def _aliases_agree(left: Any, right: Any) -> bool:
    if isinstance(left, str) and isinstance(right, str):
        return left.strip() == right.strip()
    if type(left) is type(right) and isinstance(left, (list, tuple)):
        if len(left) != len(right):
            return False
        return all(_aliases_agree(l_item, r_item) for l_item, r_item in zip(left, right))
    try:
        same = left == right
        return same is True
    except Exception:
        return False


def _resolve_unit_alias(primary: Any, alias: Any) -> tuple[Any, bool]:
    # Primary and alias unit keys must agree when both are set; shared resolution keeps convert_quantity and _dispatch_convert consistent.
    primary_blank = is_blank_param(primary)
    alias_blank = is_blank_param(alias)
    if primary_blank and alias_blank:
        return "", False
    if primary_blank:
        return alias, False
    if alias_blank:
        return primary, False
    if not _aliases_agree(primary, alias):
        return None, True
    return primary, False


def _resolve_convert_units(
    from_unit: Any,
    from_alias: Any,
    to_unit: Any,
    to_alias: Any,
) -> tuple[Any, Any] | dict[str, Any]:
    """Resolve ``from``/``to`` aliases or return an ``INVALID_SPEC`` error dict."""
    helper = "convert_quantity"
    from_text, from_conflict = _resolve_unit_alias(from_unit, from_alias)
    if from_conflict:
        return error_result("INVALID_SPEC", "from and from_unit disagree", helper=helper)
    to_text, to_conflict = _resolve_unit_alias(to_unit, to_alias)
    if to_conflict:
        return error_result("INVALID_SPEC", "to and to_unit disagree", helper=helper)
    return from_text, to_text


def _finite_magnitude(value: Any, *, empty_message: str) -> float:
    """Float magnitude. A blank is an error, not zero.

    ``float(text or "0")`` would turn an empty magnitude into a successful
    ``0 km/h``. Numeric 0 still converts. Non-finite values are rejected because
    Pint accepts ``nan m`` as a quantity.
    """
    # None and a blank string keep empty_message. float(None) is TypeError and
    # float("") is a different ValueError. float({}) is TypeError and must become
    # ValueError so _guarded reports PARSE_ERROR.
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(empty_message)
    try:
        num = float(value)
    except TypeError as exc:
        raise ValueError(str(exc)) from exc
    return _require_finite(num, "magnitude must be finite")


def _required_unit_text(unit_text: Any) -> str:
    text = "" if unit_text is None else str(unit_text).strip()
    if not text:
        raise ValueError("missing units")
    return text


def _unit_quantity(ureg: Any, magnitude: float, unit_text: Any) -> Any:
    """Build a quantity from a number and a unit. Do not string-format the number.

    ``UndefinedUnitError`` subclasses ``AttributeError``; this helper wraps unit construction as ``ValueError`` so RPC maps unknown units to ``UNITS_ERROR``.
    """
    text = _required_unit_text(unit_text)
    try:
        return ureg.Quantity(magnitude, text)
    except Exception as exc:
        raise ValueError(str(exc)) from exc


def _convert_to(qty: Any, to_text: Any) -> Any:
    text = _required_unit_text(to_text)
    try:
        return qty.to(text)
    except Exception as exc:
        # A dimension mismatch parsed both units. Keep it as UNITS_ERROR.
        # An unknown target unit is a parse error, same as an unknown source.
        state = _get_pint_state()
        if state is not None and isinstance(exc, state[1]):
            raise
        raise ValueError(str(exc)) from exc


def _converted_quantity(val: Any, from_u: Any, to_u: Any) -> Any:
    num = _finite_magnitude(val, empty_message="empty value")
    ureg = get_ureg()
    qty = _convert_to(_unit_quantity(ureg, num, from_u), to_u)
    _require_finite(float(qty.magnitude), "converted magnitude must be finite")
    return qty


def _parse_quantity_value(ureg: Any, text: str) -> Any:
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("empty quantity")
    try:
        return ureg.Quantity(raw)
    except Exception as exc:
        raise ValueError(str(exc)) from exc


def _parse_unit_or_quantity(ureg: Any, text: str) -> Any:
    try:
        return ureg.Quantity(text) if any(ch.isdigit() for ch in text) else ureg.Quantity(f"1 {text}")
    except Exception:
        return _parse_quantity_value(ureg, text)


def convert_quantity(
    value: Any,
    from_unit: Any = "",
    to_unit: Any = "",
    **kwargs: Any,
) -> Any:
    """Convert a numeric value or range between units.

    Direct/``=PY()`` returns a numeric magnitude float or a 1D/2D list of floats.
    ``from`` is a Python keyword, so ``**{"from": ..., "to": ...}`` is the alias.
    """
    helper = "convert_quantity"
    if get_ureg() is None:
        return missing_package_error(helper, "pint")

    resolved = _resolve_convert_units(from_unit, kwargs.get("from"), to_unit, kwargs.get("to"))
    if isinstance(resolved, dict):
        return resolved
    from_text, to_text = resolved

    # A blank string or None is MISSING_PARAM here, while a one-cell range
    # holding a blank becomes "#VALUE!" through map_over_range.
    if is_blank_param(from_text, strip=True) or is_blank_param(to_text, strip=True):
        return error_result("MISSING_PARAM", "from and to units are required", helper=helper)

    # map_over_range turns a ValueError from one cell into "#VALUE!".
    return map_over_range(
        lambda val, from_u, to_u: float(_converted_quantity(val, from_u, to_u).magnitude),
        value,
        from_text,
        to_text,
        handle_blanks=True,
    )


def _scalar_parse(quantity: Any) -> float:
    """Parse one quantity string into its numeric magnitude."""
    ureg = get_ureg()
    qty = _parse_quantity_value(ureg, str(quantity if quantity is not None else ""))
    return _require_finite(float(qty.magnitude), "magnitude must be finite")


def parse_quantity(*, quantity: Any = "", **kwargs: Any) -> Any:
    """Parse a quantity string or a range of quantity strings into magnitudes."""
    del kwargs  # quantity is already keyword-only; extra keys must not TypeError
    helper = "parse_quantity"
    if get_ureg() is None:
        return missing_package_error(helper, "pint")
    if is_blank_param(quantity):
        return error_result("MISSING_PARAM", "quantity is required", helper=helper)
    return map_over_range(
        _scalar_parse,
        quantity=quantity,
        handle_blanks=True,
    )


def _scalar_format(magnitude: Any, units: Any, format_spec: Any = "") -> str:
    """Format one magnitude. A blank magnitude raises; ``map_over_range`` never passes one."""
    num = _finite_magnitude(magnitude, empty_message="empty magnitude")
    ureg = get_ureg()
    qty = _unit_quantity(ureg, num, units)
    spec = str(format_spec or "").strip()
    return _format_qty(qty, spec)


def format_quantity(
    *,
    magnitude: Any = "",
    units: Any = "",
    format_spec: Any = "",
    **kwargs: Any,
) -> Any:
    """Format magnitude and units for a scalar or a range."""
    del kwargs
    helper = "format_quantity"
    if get_ureg() is None:
        return missing_package_error(helper, "pint")
    # A blank string or None is MISSING_PARAM here, while a one-cell range
    # holding a blank becomes "#VALUE!" through map_over_range.
    if is_blank_param(units, strip=True):
        return error_result("MISSING_PARAM", "units is required", helper=helper)
    return map_over_range(
        _scalar_format,
        magnitude=magnitude,
        units=units,
        format_spec=format_spec,
        handle_blanks=True,
    )


def check_dimensionality(
    *,
    quantity_a: str = "",
    quantity_b: str = "",
    unit_a: str = "",
    unit_b: str = "",
) -> dict[str, Any]:
    helper = "check_dimensionality"
    if get_ureg() is None:
        return missing_package_error(helper, "pint")
    left, left_conflict = _resolve_unit_alias(quantity_a, unit_a)
    right, right_conflict = _resolve_unit_alias(quantity_b, unit_b)
    if left_conflict or right_conflict:
        return error_result("INVALID_SPEC", "quantity and unit aliases disagree", helper=helper)
    left_text = str(left or "").strip()
    right_text = str(right or "").strip()
    if not left_text or not right_text:
        return error_result("MISSING_PARAM", "quantity_a/quantity_b or unit_a/unit_b are required", helper=helper)

    def _run() -> dict[str, Any]:
        ureg = get_ureg()
        qty_a = _parse_unit_or_quantity(ureg, left_text)
        qty_b = _parse_unit_or_quantity(ureg, right_text)
        compatible = qty_a.dimensionality == qty_b.dimensionality
        text = "compatible" if compatible else "incompatible"
        return ok_result(
            helper,
            formatted=text,
            text=text,
            writer_cleanup_hints=[],
            compatible=compatible,
            dimensionality_a=str(qty_a.dimensionality),
            dimensionality_b=str(qty_b.dimensionality),
        )

    return _guarded(helper, _run)


def _guarded(helper: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Scalar RPC errors. ValueError is a parse error. Other failures are UNITS_ERROR.

    Do not use this around ``map_over_range``. A broadcast ValueError is a shape
    mismatch, and per-cell failures are already ``#VALUE!`` inside an ok payload.
    """
    try:
        return fn()
    except _FormatSpecError as exc:
        return error_result("INVALID_SPEC", str(exc), helper=helper)
    except ValueError as exc:
        return error_result("PARSE_ERROR", str(exc), helper=helper)
    except Exception as exc:
        return error_result("UNITS_ERROR", str(exc), helper=helper)


def _scalar_cell(value: Any) -> Any:
    inspected = inspect_input(value)
    if inspected.flat_items:
        return inspected.flat_items[0]
    return None


def _vector_result(
    name: str,
    call: Callable[[], Any],
    text: str,
    fields: Callable[[list[Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One compact RPC payload for a range. ``text`` may include ``{n}``.

    ``fields`` sees the flattened cells once, so convert can attach magnitudes
    and the per-cell ``"{mag} {unit}"`` strings without walking the grid twice.
    """
    try:
        res = call()
    except Exception as exc:
        return error_result("UNITS_ERROR", str(exc), helper=name)
    if isinstance(res, dict) and res.get("status") == "error":
        return res
    grid = ensure_rectangular_2d(res)
    flat = [cell for row in grid for cell in row]
    out: dict[str, Any] = {
        "status": "ok",
        "helper": name,
        "values": grid,
        "text": text.format(n=len(flat)),
        "writer_cleanup_hints": [],
    }
    if fields is not None:
        out.update(fields(flat))
    return out


def _target_unit_suffixes(raw_to: Any, n: int) -> list[str]:
    # Unwrap CalcRange/2D inputs per element so str(raw_to) never formats a list repr into cells or units.
    if n == 0:
        return []
    inspected = inspect_input(raw_to)
    if inspected.is_scalar:
        item = inspected.flat_items[0] if inspected.flat_items else ""
        suffix = str("" if item is None else item).strip()
        return [suffix] * n
    if len(inspected.flat_items) == n:
        return [str("" if item is None else item).strip() for item in inspected.flat_items]
    return [""] * n


def _convert_formatted(flat: list[Any], suffixes: list[str]) -> list[Any]:
    out: list[Any] = []
    for cell, suffix in zip(flat, suffixes):
        if isinstance(cell, (int, float)):
            out.append(f"{cell:g} {suffix}" if suffix else f"{cell:g}")
        else:
            out.append(str(cell))
    return out


@helper("units", "convert_quantity")
def _dispatch_convert(params: dict[str, Any]) -> dict[str, Any]:
    name = "convert_quantity"
    resolved = _resolve_convert_units(
        params.get("from_unit"),
        params.get("from"),
        params.get("to_unit"),
        params.get("to"),
    )
    if isinstance(resolved, dict):
        return resolved
    raw_from, raw_to = resolved
    raw_val = params.get("value")
    if inspect_input(raw_val).is_scalar and inspect_input(raw_from).is_scalar and inspect_input(raw_to).is_scalar:
        # A unit unwrapping to blank ("", None, 0 in a one-cell range) is
        # MISSING_PARAM here, because the RPC answers one value.
        from_text = "" if is_blank_param(raw_from) else str(_scalar_cell(raw_from) or "").strip()
        to_text = "" if is_blank_param(raw_to) else str(_scalar_cell(raw_to) or "").strip()
        if not from_text or not to_text:
            return error_result("MISSING_PARAM", "from and to units are required", helper=name)

        def _run() -> dict[str, Any]:
            converted = _converted_quantity(_scalar_cell(raw_val), from_text, to_text)
            return _quantity_payload(converted, helper=name, display_unit=to_text)

        return _guarded(name, _run)

    def _build_fields(flat: list[Any]) -> dict[str, Any]:
        suffixes = _target_unit_suffixes(raw_to, len(flat))
        fields_dict: dict[str, Any] = {
            "magnitudes": flat,
            "formatted": _convert_formatted(flat, suffixes),
        }
        if suffixes:
            first = suffixes[0]
            if all(s == first for s in suffixes):
                if first:
                    fields_dict["units"] = first
            else:
                fields_dict["units"] = suffixes
        return fields_dict

    return _vector_result(
        name,
        lambda: convert_quantity(raw_val, from_unit=raw_from, to_unit=raw_to),
        "{n} quantities converted",
        _build_fields,
    )


@helper("units", "parse_quantity")
def _dispatch_parse(params: dict[str, Any]) -> dict[str, Any]:
    name = "parse_quantity"
    raw_qty = params.get("quantity")
    # Blank quantity returns MISSING_PARAM here to match the direct parse_quantity API; whitespace-only strings still go through parse.
    if is_blank_param(raw_qty):
        return error_result("MISSING_PARAM", "quantity is required", helper=name)
    if inspect_input(raw_qty).is_scalar:
        def _run() -> dict[str, Any]:
            cell = _scalar_cell(raw_qty)
            ureg = get_ureg()
            qty = _parse_quantity_value(ureg, "" if cell is None else str(cell))
            _require_finite(float(qty.magnitude), "magnitude must be finite")
            return _quantity_payload(qty, helper=name)

        return _guarded(name, _run)

    return _vector_result(
        name,
        lambda: parse_quantity(quantity=raw_qty),
        "{n} quantities parsed",
        lambda flat: {"magnitudes": flat},
    )


@helper("units", "format_quantity")
def _dispatch_format(params: dict[str, Any]) -> dict[str, Any]:
    name = "format_quantity"
    raw_mag = params.get("magnitude")
    raw_units = params.get("units")
    raw_spec = str(params.get("format_spec") or "").strip()
    if inspect_input(raw_mag).is_scalar and inspect_input(raw_units).is_scalar:
        # A unit unwrapping to blank ("", None, 0 in a one-cell range) is
        # MISSING_PARAM here, because the RPC answers one value.
        units_text = str(_scalar_cell(raw_units) or "").strip()
        if not units_text:
            return error_result("MISSING_PARAM", "units is required", helper=name)

        def _run() -> dict[str, Any]:
            num = _finite_magnitude(_scalar_cell(raw_mag), empty_message="empty magnitude")
            qty = _unit_quantity(get_ureg(), num, units_text)
            return _quantity_payload(qty, helper=name, format_spec=raw_spec)

        return _guarded(name, _run)

    return _vector_result(
        name,
        lambda: format_quantity(magnitude=raw_mag, units=raw_units, format_spec=raw_spec),
        "{n} quantities formatted",
        lambda flat: {"formatted": flat},
    )


@helper("units", "check_dimensionality")
def _dispatch_check(params: dict[str, Any]) -> dict[str, Any]:
    return check_dimensionality(
        quantity_a=str(params.get("quantity_a") or ""),
        quantity_b=str(params.get("quantity_b") or ""),
        unit_a=str(params.get("unit_a") or ""),
        unit_b=str(params.get("unit_b") or ""),
    )


def run_units(
    spec: dict[str, Any] | str,
    data: Any = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Spec-driven dispatcher for trusted units helpers."""
    del data
    return run_domain("units", spec, context=context)
