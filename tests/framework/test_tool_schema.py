"""Tests for plugin.framework.tool_schema."""

from __future__ import annotations

import tracemalloc
from typing import Any

import pytest

from plugin.framework.tool_schema import find_lone_surrogate, value_matches_type


def test_find_lone_surrogate_memory_is_linear_in_input() -> None:
    """Scanning many siblings under a long dict key must not allocate O(k * P) path strings."""
    long_key = "k" * 16384
    msg: dict[str, Any] = {"params": {long_key: [0] * 8192 + ["\ud800"]}}
    tracemalloc.start()
    try:
        result = find_lone_surrogate(msg)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert result == (f"params.{long_key}[8192]", 0xD800)
    assert peak < 20_000_000


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"a": {"b": [{"c": "x\ud800"}]}}, ("a.b[0].c", 0xD800)),
        ({"meta": {"\ud83d": "v"}}, ("meta", 0xD83D)),
        ("\udc80", ("", 0xDC80)),
        (({"x": ["ok", "\ud800"]},), ("[0].x[1]", 0xD800)),
        ({"x": "A\U0001f600"}, None),
    ],
)
def test_find_lone_surrogate_paths(value: Any, expected: tuple[str, int] | None) -> None:
    assert find_lone_surrogate(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1.5, True),
        (0, True),
        (True, False),
        (False, False),
        (float("nan"), False),
        (float("inf"), False),
        (float("-inf"), False),
    ],
)
def test_value_matches_type_number_rejects_nonfinite_and_bool(value: Any, expected: bool) -> None:
    assert value_matches_type(value, "number") is expected
