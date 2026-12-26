# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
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
"""Style property values: schema words and dicts to UNO values, and UNO values back to JSON.

Owns ParaAdjust words, style colours (``-1`` and the automatic words), UNO structs built from
dicts (line spacing, borders, drop caps, tab stops) and the read-back form that matches the
write schema. Used by the Writer style tools, HTML ``data-lo-para`` import, page styles and
Draw shape text alignment.
"""

from __future__ import annotations

import logging
from typing import Any, cast

import uno
from com.sun.star.uno import RuntimeException

from plugin.framework.color import parse_color_to_uno_int
from plugin.framework.errors import reraise_if_disposed
from plugin.framework.uno_context import uno_any

log = logging.getLogger("writeragent.writer")


FONT_SLANT_TO_INT: dict[str, int] = {
    "none": 0,
    "oblique": 1,
    "italic": 2,
}


def convert_direct_properties(updates: dict[str, Any]) -> dict[str, Any]:
    """Normalize ParaAdjust/structs and convert colors/CharPosture for direct formatting."""
    normalized = normalize_property_updates(updates)
    return {name: convert_value(name, val) for name, val in normalized.items()}


def set_cursor_properties(cursor: Any, updates: dict[str, Any]) -> None:
    """Apply already-converted UNO properties to *cursor* in a single setPropertyValues batch."""
    if not updates:
        return
    names = tuple(updates.keys())
    raw_values = tuple(updates.values())
    typed_values = tuple(typed_property_value(name, val) for name, val in updates.items())
    use_invoke = any(typed is not raw for typed, raw in zip(typed_values, raw_values))
    try:
        if use_invoke:
            uno.invoke(cursor, "setPropertyValues", cast("Any", (names, typed_values)))
        else:
            cursor.setPropertyValues(names, raw_values)
    except Exception as exc:
        reraise_if_disposed(exc)
        raise ValueError(
            "LibreOffice rejected the values for %s: %s" % (", ".join(names), exc)
        ) from exc


BORDER_PROPERTIES = (
    "LeftBorder",
    "RightBorder",
    "TopBorder",
    "BottomBorder",
    "CharLeftBorder",
    "CharRightBorder",
    "CharTopBorder",
    "CharBottomBorder",
)


# ParaAdjust 0/1/2/3 is hostile (1 is right, 2 is justify, 3 is center), so the
# schema uses the words and these maps hold the UNO integers (ParagraphAdjust).
# START and END exist since LO 26.2; older SvxAdjustItem::PutValue
# (editeng/source/items/paraitem.cxx) silently ignores 5 and 6, so the schema
# does not offer them and para_adjust_to_uno falls back to left/right there.
_PARA_ADJUST_TO_UNO = {"left": 0, "right": 1, "justify": 2, "center": 3, "start": 5, "end": 6}
_PARA_ADJUST_FROM_INT = {
    0: "left", 1: "right", 2: "justify", 3: "center", 4: "justify", 5: "start", 6: "end",
}
_PARA_ADJUST_FROM_ENUM = {
    "LEFT": "left", "RIGHT": "right", "BLOCK": "justify",
    "CENTER": "center", "STRETCH": "justify", "START": "start", "END": "end",
}


def _has_paragraph_adjust(name: str) -> bool:
    """Whether this LibreOffice's ParagraphAdjust enum has *name* (START and END exist since 26.2).

    Asks the type system rather than the version number because Collabora Office
    numbers its releases differently. An unknown member makes pyuno's checkEnum
    (pyuno/source/module/pyuno_module.cxx) raise RuntimeException.
    """
    try:
        uno.Enum("com.sun.star.style.ParagraphAdjust", name)
    except RuntimeException:
        return False
    return True


def para_adjust_to_uno(value: Any) -> int:
    """Schema word → UNO integer. Integers are refused: UNO's order (1 right, 2 justify, 3 center) is easy to get wrong."""
    if isinstance(value, str):
        key = value.strip().lower()
        if key in _PARA_ADJUST_TO_UNO:
            if key in ("start", "end") and not _has_paragraph_adjust(key.upper()):
                # Matches pre-26.2 ODF import (xmloff adjushdl.cxx); RTL paragraphs still get left, as old LO did.
                return _PARA_ADJUST_TO_UNO["left" if key == "start" else "right"]
            return _PARA_ADJUST_TO_UNO[key]
    raise ValueError(
        "ParaAdjust must be one of left, center, right, justify "
        "(not 0/1/2/3 — 1 is right, 2 is justify, 3 is center), got %r" % (value,)
    )


def _para_adjust_from_uno(raw: Any | None) -> str | None:
    """UNO ParaAdjust (int or enum) → schema word, or None if unknown."""
    if raw is None:
        return None
    name = getattr(raw, "value", None)
    if isinstance(name, str):
        return _PARA_ADJUST_FROM_ENUM.get(name)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return _PARA_ADJUST_FROM_INT.get(raw)
    return None


# com.sun.star.style.BreakType (offapi/com/sun/star/style/BreakType.idl).
# SvxFormatBreakItem::PutValue (editeng/source/items/frmitems.cxx) accepts sal_Int32 or the
# BreakType enum, rejects strings, and silently maps unknown integers to NONE.
_BREAK_TYPE_TO_UNO: dict[str, int] = {
    "NONE": 0,
    "COLUMN_BEFORE": 1,
    "COLUMN_AFTER": 2,
    "COLUMN_BOTH": 3,
    "PAGE_BEFORE": 4,
    "PAGE_AFTER": 5,
    "PAGE_BOTH": 6,
}
_BREAK_TYPE_FROM_INT: dict[int, str] = {v: k for k, v in _BREAK_TYPE_TO_UNO.items()}


def break_type_to_uno(value: Any) -> int:
    """BreakType name (any case), integer 0..6, or UNO enum -> UNO integer."""
    if isinstance(value, str):
        key = value.strip().upper()
        if key in _BREAK_TYPE_TO_UNO:
            return _BREAK_TYPE_TO_UNO[key]
    elif isinstance(value, int) and not isinstance(value, bool):
        if value in _BREAK_TYPE_FROM_INT:
            return value
    elif getattr(value, "typeName", None) == "com.sun.star.style.BreakType":
        name = getattr(value, "value", None)
        if isinstance(name, str) and name in _BREAK_TYPE_TO_UNO:
            return _BREAK_TYPE_TO_UNO[name]
    raise ValueError(
        "BreakType must be one of %s (or 0..6), got %r"
        % (", ".join(_BREAK_TYPE_TO_UNO), value)
    )


def _break_type_from_uno(raw: Any) -> str | None:
    """UNO BreakType (int or enum) -> enum name, or None if unknown."""
    if raw is None:
        return None
    name = getattr(raw, "value", None)
    if isinstance(name, str) and name in _BREAK_TYPE_TO_UNO:
        return name
    if isinstance(raw, int) and not isinstance(raw, bool):
        return _BREAK_TYPE_FROM_INT.get(raw)
    return None


_AUTO_COLOR_WORDS = frozenset({"automatic", "auto", "transparent", "none"})


def style_color_to_uno(val: Any) -> int | None:
    # Style properties allow -1 and auto words for automatic or no fill;
    # parse_color_to_uno_int refuses them, so handle them here first.
    if isinstance(val, bool):
        return None
    if val == -1:
        return -1
    if isinstance(val, str):
        stripped = val.strip().lower()
        if stripped in _AUTO_COLOR_WORDS:
            return -1
    return parse_color_to_uno_int(val)


def font_slant_to_int(raw: Any) -> Any:
    # com.sun.star.awt.FontSlant: NONE=0, OBLIQUE=1, ITALIC=2.
    # Return an integer so style_get_info round-trips cleanly through json.dumps.
    if isinstance(raw, int):
        return raw
    val = getattr(raw, "value", raw)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in FONT_SLANT_TO_INT:
            return FONT_SLANT_TO_INT[low]
    return raw


def schema_prop_value(prop_name: str, raw: Any) -> Any:
    """Read-back form that matches the write schema (ParaAdjust/BreakType as names, structs as objects)."""
    if prop_name == "ParaAdjust":
        return _para_adjust_from_uno(raw)
    if prop_name == "BreakType":
        return _break_type_from_uno(raw)
    if prop_name == "CharPosture":
        return font_slant_to_int(raw)
    if prop_name == "ParaTabStops" and isinstance(raw, (list, tuple)):
        return [_struct_to_json(STRUCT_PROPERTIES[prop_name], item) for item in raw]
    if prop_name in STRUCT_PROPERTIES:
        return _struct_to_json(STRUCT_PROPERTIES[prop_name], raw)
    return uno_scalar_to_json(raw)


# Properties whose value is a UNO struct, not a simple type. PyUNO cannot take a
# plain dict for these: setPropertyValue calls getTypes() on whatever it is given,
# so a dict would raise "AttributeError: 'dict' object has no attribute 'getTypes'" and
# fail the whole update. Line spacing is the one users hit — it is the only way
# to set 1.5 lines or an exact leading on a style.
STRUCT_PROPERTIES = {
    "ParaLineSpacing": "com.sun.star.style.LineSpacing",
    "DropCapFormat": "com.sun.star.style.DropCapFormat",
    **{b: "com.sun.star.table.BorderLine2" for b in BORDER_PROPERTIES},
    "ParaTabStops": "com.sun.star.style.TabStop",
}


# com.sun.star.style.LineSpacingMode. Models write the word far more often than
# the number, and the number alone is unreadable in a tool call.
_LINE_SPACING_MODES = {
    "prop": 0, "proportional": 0, "percent": 0,
    "minimum": 1, "min": 1,
    "leading": 2,
    "fix": 3, "exact": 3,
}


# Field lists for reading a struct back as JSON. A UNO struct is not JSON-serializable:
# returning one would make update_style apply the change and then fail to report it.
_STRUCT_FIELDS = {
    "com.sun.star.style.LineSpacing": ("Mode", "Height"),
    "com.sun.star.style.DropCapFormat": ("Lines", "Count", "Distance"),
    "com.sun.star.table.BorderLine2": (
        "Color", "InnerLineWidth", "OuterLineWidth", "LineDistance", "LineStyle", "LineWidth"),
    "com.sun.star.style.TabStop": ("Position", "Alignment", "DecimalChar", "FillChar"),
}
_LINE_SPACING_MODE_WORDS = {0: "prop", 1: "minimum", 2: "leading", 3: "fix"}


def uno_scalar_to_json(value: Any) -> Any:
    """uno.Enum / uno.Char -> their plain value; everything else unchanged."""
    inner = getattr(value, "value", None)
    if inner is not None and type(value).__module__ in ("uno", "pyuno"):
        return inner
    return value


def _struct_to_json(struct_name: str, value: Any) -> Any:
    fields = _STRUCT_FIELDS.get(struct_name)
    if value is None or not fields:
        return value
    out = {}
    for field in fields:
        try:
            out[field] = uno_scalar_to_json(getattr(value, field))
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("style struct field %s unreadable", field, exc_info=True)
    if struct_name == "com.sun.star.style.LineSpacing" and isinstance(out.get("Mode"), int):
        out["Mode"] = _LINE_SPACING_MODE_WORDS.get(out["Mode"], out["Mode"])
    return out


def _coerce_uno_field(struct: Any, field: str, value: Any) -> Any:
    """Strings into UNO enum / char fields, detected from the field's own default.

    TabStop.Alignment is a com.sun.star.style.TabAlign enum and FillChar a UNO char:
    setattr with a plain "LEFT" or "." is refused, which would fail the whole update.
    """
    if not isinstance(value, str):
        return value
    current: Any = getattr(struct, field)
    try:
        if isinstance(current, uno.Enum):
            return uno.Enum(cast("Any", current).typeName, value.strip().upper())
        if isinstance(current, uno.Char):
            return uno.Char(value[:1] or " ")
    except Exception:
        # uno.Enum rejects an unknown member; the caller's setattr then reports the field and value.
        return value
    return value


def _struct_field_value(struct_name: str, field: str, value: Any) -> Any:
    """Translate the handful of fields that read better as words."""
    if field == "Color":
        # BorderLine2.Color accepts hex, integer, or -1 / automatic / transparent.
        col = style_color_to_uno(value)
        if col is None:
            raise ValueError("%s.Color is not a color: %r" % (struct_name, value))
        return col
    if struct_name == "com.sun.star.style.LineSpacing" and field == "Mode" and isinstance(value, str):
        mode = _LINE_SPACING_MODES.get(value.strip().lower())
        if mode is None:
            raise ValueError(
                "ParaLineSpacing Mode must be one of prop, minimum, leading, fix "
                "(or the UNO integer), got %r" % (value,)
            )
        return mode
    return value


def dict_to_uno_struct(prop_name: str, struct_name: str, value: Any) -> Any:
    """Build a UNO struct from a plain dict."""
    if not isinstance(value, dict):
        raise ValueError(
            "%s takes an object of fields, e.g. {\"Mode\": \"prop\", \"Height\": 150}, got %r"
            % (prop_name, value)
        )
    try:
        struct = cast("Any", uno.createUnoStruct(struct_name))
    except Exception as e:
        raise ValueError("Could not build %s for %s: %s" % (struct_name, prop_name, e))
    # A TabStop's FillChar starts as NUL; Writer's own tab stops use a space.
    fields = {"FillChar": " "} if struct_name == "com.sun.star.style.TabStop" else {}
    fields.update(value)
    for field, raw in fields.items():
        if not hasattr(struct, str(field)):
            raise ValueError(
                "%s has no field %r. Fields for %s: %s"
                % (prop_name, field, struct_name,
                   ", ".join(sorted(n for n in dir(struct) if not n.startswith("_"))))
            )
        converted = _struct_field_value(struct_name, str(field), raw)
        converted = _coerce_uno_field(struct, str(field), converted)
        try:
            setattr(struct, str(field), converted)
        except Exception as e:
            raise ValueError("%s.%s rejected %r: %s" % (prop_name, field, raw, e))
    return struct


_COLOR_PROPERTIES = ("CharColor", "CharBackColor", "CharUnderlineColor", "ParaBackColor")


def convert_value(prop_name: str, value: Any) -> Any:
    """Convert color strings and validate CharPosture before passing to UNO."""
    if prop_name in _COLOR_PROPERTIES:
        parsed = style_color_to_uno(value)
        if parsed is None:
            raise ValueError("Invalid color: %r" % (value,))
        return parsed
    if prop_name == "CharPosture":
        # com.sun.star.awt.FontSlant: NONE=0, OBLIQUE=1, ITALIC=2. Must be int in {0, 1, 2} and not bool.
        if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1, 2):
            raise ValueError("CharPosture is com.sun.star.awt.FontSlant: 0=None, 1=Oblique, 2=Italic.")
    return value


def typed_property_value(prop_name: str, value: Any) -> Any:
    """Wrap sequence-of-struct values in uno.Any so PyUNO passes a typed sequence."""
    if prop_name == "ParaTabStops" and isinstance(value, tuple):
        return uno_any("[]com.sun.star.style.TabStop", value)
    if prop_name == "ParaStyleConditions" and isinstance(value, tuple):
        return uno_any("[]com.sun.star.beans.NamedValue", value)
    return value


def normalize_property_updates(property_updates: Any) -> dict[str, Any]:
    """Copy updates and translate ParaAdjust, BreakType and UNO structs."""
    updates = dict(property_updates)
    if "ParaAdjust" in updates:
        updates["ParaAdjust"] = para_adjust_to_uno(updates["ParaAdjust"])
    if "BreakType" in updates:
        updates["BreakType"] = break_type_to_uno(updates["BreakType"])
    for name, struct_name in STRUCT_PROPERTIES.items():
        if name in updates:
            val = updates[name]
            if name == "ParaTabStops":
                if isinstance(val, list):
                    updates[name] = tuple(dict_to_uno_struct(name, struct_name, item) for item in val)
            elif isinstance(val, dict):
                updates[name] = dict_to_uno_struct(name, struct_name, val)
    return updates
