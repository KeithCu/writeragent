# WriterAgent - AI Writing Assistant for LibreOffice
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for pure-Python colour parsing and manipulation helpers."""

from __future__ import annotations

import pytest

from plugin.framework import color


def test_parse_color_to_uno_int_hex_and_int() -> None:
    assert color.parse_color_to_uno_int("#FF0000") == 0xFF0000
    assert color.parse_color_to_uno_int("##ff0000") == 0xFF0000
    assert color.parse_color_to_uno_int("00FF00") == 0x00FF00
    assert color.parse_color_to_uno_int("#0f0") == 0x00FF00
    assert color.parse_color_to_uno_int("#000") == 0x000000
    assert color.parse_color_to_uno_int("0x0000FF") == 0x0000FF
    assert color.parse_color_to_uno_int(0x112233) == 0x112233
    assert color.parse_color_to_uno_int(0x1AABBCC) == 0xAABBCC


def test_parse_color_to_uno_int_names_rgb_tuple() -> None:
    assert color.parse_color_to_uno_int("red") == 0xFF0000
    assert color.parse_color_to_uno_int("RED") == 0xFF0000
    assert color.parse_color_to_uno_int("Dark Green") == 0x006400
    assert color.parse_color_to_uno_int("rgb(1, 2, 3)") == 0x010203
    assert color.parse_color_to_uno_int("rgba(10, 20, 30, 0.5)") == 0x0A141E
    assert color.parse_color_to_uno_int((1, 2, 3)) == 0x010203
    assert color.parse_color_to_uno_int([255, 0, 0]) == 0xFF0000


def test_parse_color_to_uno_int_invalid() -> None:
    assert color.parse_color_to_uno_int(None) is None
    assert color.parse_color_to_uno_int("") is None
    assert color.parse_color_to_uno_int("not-a-color") is None
    assert color.parse_color_to_uno_int(True) is None
    assert color.parse_color_to_uno_int(-1) is None
    assert color.parse_color_to_uno_int(0x1AABBCC) == 0xAABBCC
    assert color.parse_color_to_uno_int((1, 2)) is None
    assert color.parse_color_to_uno_int("rgb(300, 0, 0)") is None
    for raw in ("-10000", "#-10000", "+10000", "1_0000", "# 12345", "0x0x1234", "１２３４５６", "１２３"):
        assert color.parse_color_to_uno_int(raw) is None


def test_lerp_and_clamping() -> None:
    assert color.lerp("#000000", "#ffffff", 0.5) == "#808080"
    assert color.lerp("red", (0, 0, 255), -0.5) == "#FF0000"
    assert color.lerp("rgb(255, 0, 0)", "#0000FF", 1.5) == "#0000FF"


def test_ramp() -> None:
    assert color.ramp(["red", "blue"], 3) == ["#FF0000", "#800080", "#0000FF"]
    assert color.ramp(["red", "green", "blue"], 5) == ["#FF0000", "#804000", "#008000", "#004080", "#0000FF"]
    assert color.ramp(["red", "blue"], 1) == ["#FF0000"]
    assert color.ramp(["red", "blue"], 0) == []


def test_shade() -> None:
    assert color.shade("red", -0.5) == "#800000"
    assert color.shade("#000000", 0.5) == "#808080"
    assert color.shade("red", 2.0) == "#FFFFFF"
    assert color.shade("red", -2.0) == "#000000"


def test_hsl() -> None:
    assert color.hsl(120, 1, 0.5) == "#00FF00"
    assert color.hsl(480, 1, 0.5) == "#00FF00"
    assert color.hsl(0, 2.0, 0.5) == "#FF0000"


def test_invalid_color_raises_value_error() -> None:
    with pytest.raises(ValueError):
        color.lerp("not-a-color", "#000000", 0.5)
    with pytest.raises(ValueError):
        color.shade("not-a-color", 0.5)
    with pytest.raises(ValueError):
        color.ramp([], 3)
