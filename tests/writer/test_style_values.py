# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Tests for plugin.writer.style_values."""

from contextlib import contextmanager
from unittest.mock import patch

import pytest

from plugin.writer import style_values

# --- UNO struct values in update_style's property_updates -------------------
# Regression: ParaLineSpacing={'Mode':0,'Height':100} reached PyUNO as a plain
# dict and failed with "'dict' object has no attribute 'getTypes'", taking the
# whole style update down with it.

class _FakeLineSpacing:
    """Stands in for com.sun.star.style.LineSpacing (fixed field set)."""

    def __init__(self):
        self.Mode = 0
        self.Height = 100


@contextmanager
def _fake_uno_struct_factory():
    """Install a struct factory on the mocked ``uno`` module, then un-install it.

    ``patch()`` would leave ``createUnoStruct`` *materialised* in the MagicMock's
    __dict__, and test_tracking's "Date struct missing" case depends on it being
    absent. Restore the attribute's presence, not just its value.
    """
    uno_mod = style_values.uno
    had = "createUnoStruct" in uno_mod.__dict__
    previous = uno_mod.__dict__.get("createUnoStruct")
    uno_mod.createUnoStruct = lambda _name: _FakeLineSpacing()
    try:
        yield
    finally:
        if had:
            uno_mod.createUnoStruct = previous
        else:
            uno_mod.__dict__.pop("createUnoStruct", None)


def _normalize_with_fake_struct(updates):
    with _fake_uno_struct_factory():
        return style_values.normalize_property_updates(updates)


def test_line_spacing_dict_becomes_a_uno_struct():
    out = _normalize_with_fake_struct({"ParaLineSpacing": {"Mode": 0, "Height": 150}})
    assert not isinstance(out["ParaLineSpacing"], dict)
    assert out["ParaLineSpacing"].Height == 150


def test_line_spacing_mode_accepts_the_word():
    out = _normalize_with_fake_struct({"ParaLineSpacing": {"Mode": "fix", "Height": 500}})
    assert out["ParaLineSpacing"].Mode == 3


@pytest.mark.parametrize(
    "field, val, expected_a, expected_b",
    [
        pytest.param("Mode", "duplo", "prop", "duplo", id="unknown_mode"),
        pytest.param("Altura", 150, "Altura", "Height", id="unknown_field"),
    ],
)
def test_unknown_line_spacing_mode_is_refused_with_the_options(field, val, expected_a, expected_b):
    with pytest.raises(ValueError) as excinfo:
        _normalize_with_fake_struct({"ParaLineSpacing": {field: val}})
    err = str(excinfo.value)
    assert expected_a in err and expected_b in err

def test_struct_property_given_a_scalar_passes_through():
    out = _normalize_with_fake_struct({"ParaLineSpacing": 150})
    # Not a dict -> left for UNO to reject; the normalizer must not crash.
    assert out["ParaLineSpacing"] == 150


def test_simple_properties_pass_through_untouched():
    out = _normalize_with_fake_struct({"CharWeight": 150, "CharColor": "#FF0000"})
    assert out == {"CharWeight": 150, "CharColor": "#FF0000"}


# --- struct values must come back as JSON, and sequences must be typed --------
# Regression: update_style applied ParaLineSpacing and then returned the UNO struct in
# before/after, which is not JSON-serializable -- the change landed but the tool
# reported failure. ParaTabStops failed outright: Writer refuses a plain tuple of
# structs; the property needs a typed []com.sun.star.style.TabStop.

class _FakeStruct:
    def __init__(self, **fields):
        for k, v in fields.items():
            setattr(self, k, v)


def test_line_spacing_reads_back_as_a_json_object_with_the_mode_word():
    import json

    from plugin.writer.style_values import schema_prop_value

    out = schema_prop_value("ParaLineSpacing", _FakeStruct(Mode=0, Height=150))
    assert out == {"Mode": "prop", "Height": 150}
    json.dumps(out)


def test_tab_stops_read_back_as_a_list_of_objects():
    import json

    from plugin.writer.style_values import schema_prop_value

    out = schema_prop_value("ParaTabStops", (_FakeStruct(Position=2000, Alignment="LEFT", DecimalChar=",", FillChar=" "),))
    assert out == [{"Position": 2000, "Alignment": "LEFT", "DecimalChar": ",", "FillChar": " "}]
    json.dumps(out)


def test_simple_values_read_back_unchanged():
    from plugin.writer.style_values import schema_prop_value

    assert schema_prop_value("CharWeight", 150) == 150


def test_coerce_uno_field_builds_enum_and_char_from_strings():
    class _FakeEnum:
        def __init__(self, type_name: str, value: str) -> None:
            if value not in {"LEFT", "CENTER", "RIGHT"}:
                raise ValueError(f"unknown enum member: {value}")
            self.typeName = type_name
            self.value = value

    class _FakeChar:
        def __init__(self, value: str) -> None:
            self.value = value

    class _Struct:
        Alignment = _FakeEnum("com.sun.star.style.TabAlign", "LEFT")
        FillChar = _FakeChar(" ")

    struct = _Struct()
    with patch.object(style_values.uno, "Enum", _FakeEnum), patch.object(style_values.uno, "Char", _FakeChar):
        aligned = style_values._coerce_uno_field(struct, "Alignment", " right ")
        assert isinstance(aligned, _FakeEnum)
        assert aligned.typeName == "com.sun.star.style.TabAlign"
        assert aligned.value == "RIGHT"

        fill = style_values._coerce_uno_field(struct, "FillChar", "..")
        assert isinstance(fill, _FakeChar)
        assert fill.value == "."

        assert style_values._coerce_uno_field(struct, "Alignment", "SIDEWAYS") == "SIDEWAYS"
