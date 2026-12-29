# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""deal / Hypothesis verification for json_utils.safe_json_loads."""

from __future__ import annotations

import json
import math
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from plugin.framework.json_utils import safe_json_loads

_PLAIN_TOKENS = st.sampled_from(
    [
        "a",
        "e",
        "i",
        "o",
        "u",
        "w",
        "z",
        "an",
        "op",
        "to",
        "in",
        "on",
        "if",
        "or",
        "no",
        "the",
        "and",
        "que",
        "com",
        "nie",
        "sie",
        "total",
        "result",
        "while",
        "data",
        "colle,",
        "<br>",
        "**x**",
        "{}",
        "eq",
        "😀",
    ]
)
_PLAIN_SEP = st.sampled_from([" ", "\n", "\t", "\r\n", "  \n"])


def _json_values_equal(a: Any, b: Any) -> bool:
    """Deep equality that treats NaN == NaN (json.loads allows non-RFC NaN)."""
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_values_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_json_values_equal(a[k], b[k]) for k in a)
    return a == b


@given(
    value=st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-1000, max_value=1000),
        st.floats(allow_nan=False, allow_infinity=False, width=32),
        st.text(max_size=20),
        st.lists(st.integers(min_value=-10, max_value=10), max_size=4),
        st.dictionaries(st.text(min_size=1, max_size=6, alphabet="abc"), st.integers(min_value=-10, max_value=10), max_size=3),
    )
)
@settings(max_examples=80)
def test_hypothesis_valid_json_round_trip(value) -> None:
    encoded = json.dumps(value)
    assert safe_json_loads(encoded, strict=True) == value


@given(garbage=st.text(max_size=30).filter(lambda s: s.strip() != ""))
@settings(max_examples=60)
def test_hypothesis_strict_garbage_returns_default(garbage: str) -> None:
    # Parse failures return default. A successful JSON null is None, not default.
    try:
        parsed = json.loads(garbage)
    except (json.JSONDecodeError, ValueError, TypeError):
        assert safe_json_loads(garbage, default="SENTINEL", strict=True) == "SENTINEL"
        return
    if parsed is None:
        assert safe_json_loads(garbage, default="SENTINEL", strict=True) is None
    else:
        assert _json_values_equal(safe_json_loads(garbage, default="SENTINEL", strict=True), parsed)


def test_strict_rejects_single_quoted() -> None:
    assert safe_json_loads("{'a': 1}", default="d", strict=True) == "d"


@given(tokens=st.lists(_PLAIN_TOKENS, min_size=1, max_size=12), seps=st.lists(_PLAIN_SEP, min_size=1, max_size=12))
@settings(max_examples=80, deadline=None)
def test_hypothesis_plain_line_breaks_match_json_loads(tokens: list[str], seps: list[str]) -> None:
    """Text with line breaks, tabs, short words, punctuation, and letters must survive repair.

    Tokens include a trailing comma, ``<br>``, Markdown bold, ``{}``, ``eq``,
    and an emoji. Separators include a Markdown hard break. The payload has
    no dollar sign or backslash, so a clash rewrite would change a value
    that ``json.loads`` already accepts.
    """
    parts: list[str] = []
    for idx, token in enumerate(tokens):
        parts.append(token)
        if idx < len(tokens) - 1:
            parts.append(seps[idx % len(seps)])
    text = "".join(parts)
    encoded = json.dumps({"x": text})
    assert safe_json_loads(encoded) == json.loads(encoded)
