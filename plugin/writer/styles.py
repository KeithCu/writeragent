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
"""Writer style tools: list and inspect, create, update, clone and import styles.

Property updates use UNO property names; struct-valued properties take a dict of fields.
"""

from __future__ import annotations

import copy
from functools import partial
import logging
import os
from typing import TYPE_CHECKING, Any, cast

import uno

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

from plugin.doc.compound_undo import UndoLock, UndoStepOrRollback, WriterCompoundUndo, add_undo_action, undo_titles
from plugin.doc.text_helpers import CLEARABLE_PARA_PROPERTIES, keep_style_alive
from plugin.doc.visual_helpers import clear_complex_color, color_param
from plugin.framework.i18n import _
from plugin.framework.errors import (
    ToolExecutionError,
    is_disposal,
    make_tool_error,
    name_miss_details,
    reraise_if_disposed,
    resolve_exception_message,
    similar_names,
    suggest_call,
)
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE, TEXT_DOCUMENT_SERVICE
from plugin.framework.uno_context import create_property_value, get_toolkit
from plugin.writer.recorded_edit import flag_style_unreviewed
from .page import (
    RegionContent,
    copy_page_style,
    flag_page_style_undo_cleared,
    get_page_style_properties,
    page_style_write_cleared_undo,
    snapshot_page_header_footer_content,
)
from plugin.writer.specialized_base import ToolWriterStyleBase, enum_param
from .style_copy import copy_direct_style_properties
from .style_values import (
    BORDER_PROPERTIES,
    STRUCT_PROPERTIES,
    convert_value,
    normalize_property_updates,
    schema_prop_value,
    typed_property_value,
)


log = logging.getLogger("writeragent.writer")


_CLONE_TEXT_SERVICES = {
    "ParagraphStyles": "com.sun.star.style.ParagraphStyle",
    "CharacterStyles": "com.sun.star.style.CharacterStyle",
}
TEXT_STYLE_FAMILIES = list(_CLONE_TEXT_SERVICES)

# Families style_list will report and enumerate. PageStyles is listed because the page tools take
# a page-style NAME and a document converted from .docx rarely uses "Standard", so style_list
# is where the page sub-agent learns the real names.
_STYLE_FAMILIES = [*TEXT_STYLE_FAMILIES, "PageStyles", "CellStyles"]
_WRITER_STYLE_LIST_FAMILIES = [*TEXT_STYLE_FAMILIES, "PageStyles"]


def _style_list_families_for_doc_type(doc_type: str | None) -> list[str]:
    if doc_type == "calc":
        return ["CellStyles"]
    return list(_WRITER_STYLE_LIST_FAMILIES)

_CONDITIONAL_CONTEXTS = [
    "TableHeader", "Table", "Frame", "Section", "Footnote", "Endnote",
    "Header", "Footer",
    *[f"OutlineLevel{i}" for i in range(1, 11)],
    *[f"NumberingLevel{i}" for i in range(1, 11)],
]

_KNOWN_CHARACTER_PROPERTIES = {
    "CharColor": color_param("Main text color (hex string like '#FF0000' or '#0055A4'). Hex, integer, or -1 / automatic / transparent for automatic or no fill."),
    "CharBackColor": color_param("Background/highlight color (hex string). Hex, integer, or -1 / automatic / transparent for automatic or no fill."),
    "CharUnderlineColor": color_param("Underline color (hex string). Hex, integer, or -1 / automatic / transparent for automatic or no fill."),
    "CharWeight": {"type": "number", "description": "Font weight (e.g., 100 for normal, 150 for bold)."},
    "CharHeight": {"type": "number", "description": "Font size in points."},
    "CharFontName": {"type": "string", "description": "Font family name (e.g., 'Arial')."},
    "CharStrikeout": {"type": "integer", "description": "Strikeout type (0=None, 1=Single, 2=Double)."},
    "CharCaseMap": {"type": "integer", "description": "Case mapping (0=None, 1=Uppercase, 2=Lowercase, 3=Title, 4=SmallCaps)."},
    # CharPosture follows com.sun.star.awt.FontSlant (0=None, 1=Oblique, 2=Italic). The schema
    # must match that mapping or italic/oblique requests set the wrong UNO constant.
    "CharPosture": {"type": "integer", "description": "Font slant (com.sun.star.awt.FontSlant: 0=None, 1=Oblique, 2=Italic)."},
    "CharShadowed": {"type": "boolean", "description": "Whether text is shadowed."},
    "CharHidden": {"type": "boolean", "description": "Whether text is hidden."},
    "CharWordMode": {"type": "boolean", "description": "Whether underline/strikeout applies only to words."}
}

# Schema metadata only — names come from CLEARABLE_PARA_PROPERTIES (in plugin.doc.text_helpers) so the
# inspect set and the clear_direct wipe cannot drift.
_PARA_PROPERTY_SCHEMA = {
    "ParaTopMargin": {"type": "integer", "description": "Top margin, 1/100 mm (1 inch = 2540)."},
    "ParaBottomMargin": {"type": "integer", "description": "Bottom margin, 1/100 mm."},
    "ParaLeftMargin": {"type": "integer", "description": "Left margin, 1/100 mm."},
    "ParaRightMargin": {"type": "integer", "description": "Right margin, 1/100 mm."},
    "ParaFirstLineIndent": {"type": "integer", "description": "First line indent, 1/100 mm."},
    "ParaAdjust": enum_param(["left", "center", "right", "justify"], "Paragraph alignment: left, center, right, or justify."),
    "ParaBackColor": color_param("Paragraph background color (hex string). Hex, integer, or -1 / automatic / transparent for automatic or no fill."),
    "ParaKeepTogether": {"type": "boolean", "description": "Keep lines of the paragraph together."},
    "ParaSplit": {"type": "boolean", "description": "Whether the paragraph is allowed to split across pages."}
}
_KNOWN_PARAGRAPH_PROPERTIES = {
    name: _PARA_PROPERTY_SCHEMA[name] for name in CLEARABLE_PARA_PROPERTIES
}

_BORDER_SCHEMA = {"type": "object", "description": "BorderLine2. Color is a hex string or -1. Line widths are 1/100 mm."}
_STRUCT_SCHEMA = {
    "ParaLineSpacing": {"type": "object", "description": "Mode is prop, minimum, leading, or fix. Height is a percent for prop (150 is 1.5 lines) and 1/100 mm otherwise."},
    "DropCapFormat": {"type": "object", "description": "Fields Lines, Count, Distance."},
    **{b: _BORDER_SCHEMA for b in BORDER_PROPERTIES},
    "ParaTabStops": {"type": "array", "description": "List of tab stops. Position is 1/100 mm. Alignment is LEFT, CENTER, RIGHT, or DECIMAL."},
}
_UPDATE_SCHEMA_PROPERTIES = {**_KNOWN_CHARACTER_PROPERTIES, **_KNOWN_PARAGRAPH_PROPERTIES, **_STRUCT_SCHEMA}
# style_create and style_update share these keys, so each nested description would be sent twice.
# The names, types and enums stay (strict providers reject undeclared keys); the value forms are
# stated once, in style_update's description.
_UPDATE_SCHEMA_PROPERTIES_LLM = {
    name: {k: v for k, v in spec.items() if k != "description"} for name, spec in _UPDATE_SCHEMA_PROPERTIES.items()
}


def close_style_names(wanted: str, names: list[str]) -> list[str]:
    """Best hint first: exact case-insensitive, then prefix, then substring.

    Shortest name wins on prefix/substring ('body text' → 'Body Text', not
    'Body Text Indent 2'). Same ranking as apply_style.
    """
    low = wanted.lower()
    exact = [n for n in names if n.lower() == low]
    if exact:
        return exact
    # Empty list is falsy, so `exact or prefix` is not list[str] to ty
    # (truthy arm is list[str] & ~AlwaysFalsy). sorted(generator, key=len)
    # also widens to list[Sized] because len's parameter is Sized.
    prefix = [n for n in names if n.lower().startswith(low)]
    if prefix:
        prefix.sort(key=len)
        return prefix
    contains = [n for n in names if low in n.lower()]
    contains.sort(key=len)
    if contains:
        return contains
    return similar_names(wanted, names)


def missing_style_error(
    tool: Any,
    style_name: str,
    family: str,
    style_family: Any,
    *,
    label: str = "Style",
    replay: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Not-found error with a Did-you-mean hint and a short sample of names.

    *replay* is the caller's own arguments, or None when an old_content search needle
    would be truncated (over 100 characters).
    """
    try:
        names = [str(n) for n in style_family.getElementNames()]
    except Exception as exc:
        reraise_if_disposed(exc)
        names = []
    close = close_style_names(style_name, names) if names else []
    hint = (" Did you mean '%s'?" % close[0]) if close else ""
    sample = (" Available styles include: %s." % ", ".join(sorted(names)[:15])) if names else ""
    miss_details: dict[str, Any] = {"hint": "Call style_list with family=%s." % family}
    if close:
        miss_details["similar"] = close[:5]
    # Only an unambiguous single match is safe to replay (docs/writer/structured-edit-diagnostics-plan.md §3.4).
    suggested = suggest_call(str(tool.name), **{**replay, "style": close[0]}) if replay is not None and len(close) == 1 else None

    msg = (
        "parent_style '%s' is not a %s style." if label == "parent_style" else "Style '%s' not found in %s."
    ) % (style_name, family)
    return make_tool_error(
        "%s%s%s" % (msg, hint, sample),
        code="STYLE_NOT_FOUND",
        suggested_call=suggested,
        **miss_details,
    )


def _get_style_prop(style: Any, prop_name: str, default: Any = None) -> Any:
    try:
        return style.getPropertyValue(prop_name)
    except Exception as exc:
        # A property this style does not have is None. A closed document is not.
        reraise_if_disposed(exc)
        return default


# Properties to read per style family. Paragraph styles inherit character properties.
_FAMILY_PROPS = {
    "ParagraphStyles": (
        ["FollowStyle"]
        + list(_KNOWN_PARAGRAPH_PROPERTIES.keys())
        + list(_KNOWN_CHARACTER_PROPERTIES.keys())
        + list(STRUCT_PROPERTIES.keys())
    ),
    "CharacterStyles": (
        list(_KNOWN_CHARACTER_PROPERTIES.keys())
        + [k for k in STRUCT_PROPERTIES if k.startswith("Char")]
    ),
}


def _set_style_property(style: Any, prop_name: str, value: Any) -> None:
    """setPropertyValue that also handles sequence-of-struct properties.

    PyUNO passes a Python tuple of structs as a generic sequence, which Writer refuses
    with a bare IllegalArgumentException for ``ParaTabStops`` and ``ParaStyleConditions``
    (``SwXStyle::SetPropertyValue<FN_UNO_PARA_STYLE_CONDITIONS>`` at
    ``sw/source/core/unocore/unostyle.cxx:1876`` requires ``Sequence<NamedValue>``).
    Both need a typed sequence via ``uno.invoke`` with ``uno.Any`` (a plain ``uno.Any``
    argument is rejected outside ``uno.invoke``).
    """
    typed = typed_property_value(prop_name, value)
    if typed is not value:
        uno.invoke(style, "setPropertyValue", cast("Any", (prop_name, typed)))
        return
    style.setPropertyValue(prop_name, value)


def _apply_style_updates(
    style: Any,
    updates: dict[str, Any],
    *,
    skip_unchanged_inherited: bool = False,
) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    """Apply style updates with color conversion and font slant checking.

    Returns (applied, failed, skipped_inherited). When *skip_unchanged_inherited* is True
    (StyleUpdate only; StyleCreate passes an uninserted descriptor whose getPropertyState
    throws because m_pBasePool is null, unostyle.cxx:2614-2626), properties whose state is
    not DIRECT_VALUE and whose value already equals the effective value are skipped so
    echoing style_get_info back does not pin inherited properties.
    """
    applied: dict[str, Any] = {}
    failed: dict[str, str] = {}
    skipped: list[str] = []
    for prop_name, prop_val in updates.items():
        try:
            prop_val = convert_value(prop_name, prop_val)
        except ValueError as exc:
            failed[prop_name] = str(exc)
            continue

        if skip_unchanged_inherited:
            try:
                state = style.getPropertyState(prop_name)
                if state is not None and state.value != "DIRECT_VALUE":
                    current = schema_prop_value(prop_name, _get_style_prop(style, prop_name))
                    if schema_prop_value(prop_name, prop_val) == current:
                        skipped.append(prop_name)
                        continue
            except Exception as e:
                if is_disposal(e):
                    raise

        try:
            _set_style_property(style, prop_name, prop_val)
            applied[prop_name] = schema_prop_value(prop_name, prop_val)
        except Exception as e:
            if is_disposal(e):
                raise
            log.warning("Failed to set property %s: %s", prop_name, e, exc_info=True)
            hint = ""
            close = close_style_names(prop_name, list(_UPDATE_SCHEMA_PROPERTIES))
            if close and close[0] != prop_name:
                hint = " Did you mean '%s'?" % close[0]
            failed[prop_name] = "%s%s" % (e, hint)

    # Style tools accept any style property, so an explicit CharColorTheme must win
    # regardless of key order in property_updates.
    if "CharColor" in applied and "CharColorTheme" not in updates:
        clear_complex_color(style, "CharComplexColor")

    return applied, failed, skipped


def _validate_conditional_rules(rules: Any, style_family: Any) -> str | None:
    """Validate conditional rules for ParagraphStyles before creating the style."""
    if not rules:
        return None
    for idx, rule in enumerate(rules):
        if not isinstance(rule, dict):
            return f"conditional_rule {idx} must be an object."
        context = rule.get("context")
        target_style = rule.get("target_style")
        if not isinstance(context, str) or not context.strip():
            return f"conditional_rule {idx} missing context."
        if not isinstance(target_style, str) or not target_style.strip():
            return f"conditional_rule {idx} missing target_style."
        if context not in _CONDITIONAL_CONTEXTS:
            return f"conditional_rule {idx}: unknown context '{context}'."
        if not style_family.hasByName(target_style):
            return f"conditional_rule {idx}: target_style '{target_style}' does not exist in ParagraphStyles."
    return None


# Programmatic name of the root character style; its UI name is localized
# (SwStyleNameMapper::FillUIName). Writing it to CharStyleName clears the character style
# and is recorded; an empty string makes SwUnoCursorHelper::SetCharStyle throw.
ROOT_CHAR_STYLE = "Standard"
# Display token style_list and apply_style use for ROOT_CHAR_STYLE.
NO_CHAR_STYLE_NAME = "No Character Style"


def _no_character_style_token_error(family: str, style_name: str) -> dict[str, Any] | None:
    # 'No Character Style' is the apply_style token that clears the character style by writing
    # the root style ('Standard'). Resolving or updating it as a style object would modify that root style.
    if family == "CharacterStyles" and style_name.strip() == NO_CHAR_STYLE_NAME:
        return make_tool_error(
            "No Character Style is the apply_style token that clears the character style. "
            "It is not a style you can inspect, update, or clone. "
            "The character style object is named 'Standard'.",
            code="INVALID_PARAM",
        )
    return None



def _clone_text_style(
    doc: Any,
    family: str,
    source: Any,
    new_name: str,
    style_family: Any,
) -> dict[str, Any]:
    """Paragraph or character sibling: same parent, direct overrides, paragraph FollowStyle."""
    service = _CLONE_TEXT_SERVICES[family]
    clone = doc.createInstance(service)
    parent = source.getParentStyle()
    if parent:
        clone.setParentStyle(parent)
    if family == "ParagraphStyles":
        # Set even when FollowStyle is only inherited, so the sibling continues
        # into the same next style instead of the new style's own default.
        follow = source.getPropertyValue("FollowStyle")
        if follow:
            clone.setPropertyValue("FollowStyle", follow)
    copied, skipped = copy_direct_style_properties(source, clone)
    style_family.insertByName(new_name, clone)
    keep_style_alive(clone)
    return {
        "properties_copied": len(copied),
        "skipped_properties": skipped,
        "shapes_copied": 0,
        "skipped_shapes": [],
    }


def _validate_style_updates(
    kwargs: dict[str, Any]
) -> tuple[str, Any, Any, dict[str, Any]] | dict[str, Any]:
    style_name = kwargs["style"].strip()
    if not style_name:
        return make_tool_error("style is required.", code="INVALID_PARAM")

    family = kwargs["family"]
    parent_style = kwargs.get("parent_style")

    token_err = _no_character_style_token_error(family, style_name)
    if token_err:
        return token_err

    property_updates = kwargs.get("property_updates", {})

    try:
        updates = normalize_property_updates(property_updates)
    except ValueError as exc:
        return make_tool_error(str(exc), code="INVALID_PARAM")

    return style_name, family, parent_style, updates


_installed_font_names_cache: set[str] | None = None


def _installed_font_names(ctx: ToolContext) -> set[str] | None:
    """Casefolded names LibreOffice can use, or None if the list is unavailable.

    A successful font-name list is cached and reused so CharFontName updates do not
    rebuild a VCL device font walk every time. None is never cached so a headless
    toolkit that appears later can still populate installed fonts.
    """
    global _installed_font_names_cache
    if _installed_font_names_cache is not None:
        return _installed_font_names_cache
    try:
        toolkit = get_toolkit(ctx.ctx)
        if toolkit is None:
            return None
        device = toolkit.createScreenCompatibleDevice(1, 1)
        if device is None:
            return None
        names = {str(f.Name).casefold() for f in device.getFontDescriptors() if f.Name}
        _installed_font_names_cache = names
        return names
    except Exception:
        log.debug("font list unavailable", exc_info=True)
        return None


def font_not_installed_warning(ctx: ToolContext, font_name: Any) -> str | None:
    """Warn when CharFontName was stored but LO will substitute. None if unknown."""
    wanted = str(font_name or "").strip()
    if not wanted:
        return None
    installed = _installed_font_names(ctx)
    if installed is None or wanted.casefold() in installed:
        return None
    return (
        "Font '%s' is not installed here: LibreOffice keeps the "
        "name but displays a substitute." % wanted
    )


def _style_family(tool: Any, doc: Any, family: str) -> Any:
    return tool.get_item(
        doc,
        "getStyleFamilies",
        family,
        not_found_msg="Unknown style family: %s" % family,
        list_tool="style_list",
    )


class StyleList(ToolWriterStyleBase):
    """List available styles in a given family."""

    name: str | None = "style_list"
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE, CALC_DOCUMENT_SERVICE]
    description: str = (
        "List available styles in the document. Omit family to list style family names; "
        "set family to list styles in that family (Writer: paragraph, character, and page styles; "
        "Calc: cell styles only)."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "family": enum_param(
                _STYLE_FAMILIES,
                "Omit to list family names. On Writer: ParagraphStyles, CharacterStyles, or PageStyles. On Calc: CellStyles.",
            )
        },
        "required": [],
    }

    def get_parameters(self, doc_type: str | None = None) -> dict[str, Any] | None:
        params = copy.deepcopy(cast("dict[str, Any]", self.parameters))
        family_prop = cast("dict[str, Any]", params["properties"]["family"])
        family_prop["enum"] = _style_list_families_for_doc_type(doc_type)
        return params

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        family = kwargs.get("family")
        doc = ctx.doc
        families = doc.getStyleFamilies()
        list_families = _style_list_families_for_doc_type(ctx.doc_type)

        if not family:
            if ctx.doc_type == "calc":
                available = ["CellStyles"] if families.hasByName("CellStyles") else []
            else:
                available = [f for f in families.getElementNames() if f in list_families]
            return {"status": "ok", "families": available, "count": len(available)}

        if ctx.doc_type == "calc" and family != "CellStyles":
            available = ["CellStyles"] if families.hasByName("CellStyles") else []
            return self._tool_error(
                "Unknown style family: %s" % family,
                code="UNO_OBJECT_ERROR",
                **name_miss_details(family, available, "style_list"),
            )

        style_family = _style_family(self, doc, family)
        if isinstance(style_family, dict):
            return style_family

        # Show styles that are in use, user-defined, or common built-ins.
        styles = []
        element_names = style_family.getElementNames()

        for name in element_names:
            style = style_family.getByName(name)

            in_use = style.isInUse()
            user_defined = style.isUserDefined()
            custom = in_use or user_defined
            is_physical = bool(_get_style_prop(style, "IsPhysical", True))
            is_hidden = bool(_get_style_prop(style, "Hidden", False))

            if is_hidden:
                continue

            show = custom or is_physical

            if family == "ParagraphStyles":
                try:
                    cat = style.getPropertyValue("Category")
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.debug("style list: Category unreadable for %r", name, exc_info=True)
                else:
                    # com.sun.star.style.ParagraphStyleCategory: TEXT=0, CHAPTER=1, LIST=2, INDEX=3, EXTRA=4, HTML=5
                    if not show and cat == 1:
                        show = True
                    if show:
                        if cat in (2, 3, 4, 5) and not custom:
                            show = False
                        elif name in ("Heading", "Standard", "Default Paragraph Style"):
                            show = False
                        elif cat == 1 and not custom:
                            try:
                                level = int(name[len("Heading ") :])
                                if level > 5:
                                    show = False
                            except ValueError:
                                pass
                        elif cat == 0 and not custom:
                            core_text_styles = ("Text body", "Title", "Subtitle")
                            if name not in core_text_styles:
                                show = False
            elif family == "CharacterStyles" and not show:
                core_char_styles = (ROOT_CHAR_STYLE, "Source Text")
                if name in core_char_styles:
                    show = True

            if not show:
                continue

            entry = {"name": name, "is_user_defined": user_defined, "is_in_use": in_use}
            # Present the root character style as "No Character Style" — the
            # clearer name that matches what the LLM should pass to apply_style.
            if family == "CharacterStyles" and name == ROOT_CHAR_STYLE:
                entry["name"] = NO_CHAR_STYLE_NAME
            entry["parent_style"] = style.getParentStyle()
            styles.append(entry)

        return {"status": "ok", "family": family, "styles": styles, "count": len(styles)}


class StyleGetInfo(ToolWriterStyleBase):
    """Get detailed properties of a named style."""

    name: str | None = "style_get_info"
    description: str = (
        "Get detailed properties of a named style (font, size, paragraph margins). "
        "For family=PageStyles, return the same page-style margins/header/footer "
        "payload as page_get_style_properties so the caller does not need a second tool hop."
    )
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"style": {"type": "string", "description": "Name of the style to inspect."}, "family": {"type": "string", "default": "ParagraphStyles", "description": "Style family. PageStyles returns the same page-style payload as page_get_style_properties."}}, "required": ["style"]}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        style_name = kwargs["style"]
        family = kwargs["family"]

        # In-process dispatch to the same reader page_get_style_properties uses — not an error
        # bounce and not a nested LLM call.
        if family == "PageStyles":
            result = get_page_style_properties(ctx.doc, style_name or "Standard")
            if result.get("status") == "ok":
                result = {**result, "family": "PageStyles"}
            return result

        token_err = _no_character_style_token_error(family, style_name)
        if token_err:
            return token_err

        doc = ctx.doc
        style_family = _style_family(self, doc, family)
        if isinstance(style_family, dict):
            return style_family

        if not style_family.hasByName(style_name):
            return missing_style_error(self, style_name, family, style_family)

        style = style_family.getByName(style_name)
        info = {"name": style_name, "family": family, "is_user_defined": style.isUserDefined(), "is_in_use": style.isInUse()}

        if family in _FAMILY_PROPS:
            info["ParentStyle"] = style.getParentStyle()
            for prop_name in _FAMILY_PROPS[family]:
                info[prop_name] = schema_prop_value(prop_name, _get_style_prop(style, prop_name))

        return {"status": "ok", **info}



class StyleUpdate(ToolWriterStyleBase):
    """Update properties of an existing paragraph or character style."""

    name: str | None = "style_update"
    description: str = (
        "Update the properties of an existing style. "
        "Provide 'family' (ParagraphStyles or CharacterStyles), 'style', and "
        "'property_updates': a dictionary of UNO property names to values "
        "(e.g. {'CharColor': '#FF0000', 'CharWeight': 150, 'ParaAdjust': 'center'}). "
        "ParaAdjust is left/center/right/justify, not 0/1/2/3. "
        "Colors can be provided as hex strings or integers. "
        "Struct properties take an object of fields: ParaLineSpacing "
        "{'Mode': 'prop'|'minimum'|'leading'|'fix', 'Height': N} (Height is a percent "
        "for prop -- 150 is 1.5 lines -- and 1/100 mm for the others); the border "
        "properties (Left/Right/Top/BottomBorder, and the Char* ones) take a "
        "BorderLine2 object (Color is a hex string or -1; line widths are 1/100 mm); "
        "ParaTabStops takes a list of TabStop objects (Position in 1/100 mm; Alignment LEFT, CENTER, RIGHT, or DECIMAL). "
        "Para*Margin and ParaFirstLineIndent are 1/100 mm (1 inch = 2540). "
        "Colors also accept -1 / automatic / transparent for automatic or no fill. "
        "CharWeight: 100 normal, 150 bold. CharHeight is in points. "
        "CharStrikeout: 0=None, 1=Single, 2=Double. CharCaseMap: 0=None, 1=Uppercase, 2=Lowercase, 3=Title, 4=SmallCaps. "
        "CharPosture (com.sun.star.awt.FontSlant): 0=None, 1=Oblique, 2=Italic. "
        "CharWordMode: underline/strikeout applies only to words. DropCapFormat fields: Lines, Count, Distance. "
        "You can also update the 'parent_style' separately. style_create's property_updates takes the same keys and value forms."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": {"type": "string", "description": "Name of the style to modify (e.g., 'Heading 1', 'Source Text')."},
            "family": enum_param(TEXT_STYLE_FAMILIES, "Style family.", default="ParagraphStyles"),
            "parent_style": {"type": "string", "description": "Name of the style to inherit from."},
            "property_updates": {
                "type": "object",
                "description": "Dictionary of UNO property names to values (keys are listed in the schema).",
                "properties": _UPDATE_SCHEMA_PROPERTIES_LLM,
            },
        },
        "required": ["style"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        validated = _validate_style_updates(kwargs)
        if isinstance(validated, dict):
            return validated
        style_name, family, parent_style, updates = validated

        if not updates and parent_style is None:
            return self._tool_error("Nothing to update. Pass property_updates and/or parent_style.", code="INVALID_PARAM")

        doc = ctx.doc
        style_family = _style_family(self, doc, family)
        if isinstance(style_family, dict):
            return style_family

        if not style_family.hasByName(style_name):
            return missing_style_error(self, style_name, family, style_family)

        if parent_style is not None:
            parent_style = str(parent_style).strip()
            if not parent_style:
                return self._tool_error("parent_style is empty.", code="INVALID_PARAM")
            if not style_family.hasByName(parent_style):
                return missing_style_error(
                    self, parent_style, family, style_family, label="parent_style")

        style = style_family.getByName(style_name)

        applied: dict[str, Any] = {}
        failed: dict[str, str] = {}
        snapshot_keys = list(updates)
        if parent_style is not None:
            snapshot_keys = ["ParentStyle"] + snapshot_keys

        def snap() -> dict[str, Any]:
            res: dict[str, Any] = {}
            for key in snapshot_keys:
                if key == "ParentStyle":
                    res[key] = style.getParentStyle()
                else:
                    res[key] = schema_prop_value(key, _get_style_prop(style, key))
            return res

        before = snap()

        with UndoStepOrRollback(doc, _("WriterAgent: Update style")) as group:
            if parent_style is not None:
                try:
                    style.setParentStyle(parent_style)
                    applied["ParentStyle"] = parent_style
                except Exception as e:
                    if is_disposal(e):
                        raise
                    log.warning("Failed to set ParentStyle on %s: %s", style_name, e, exc_info=True)
                    failed["ParentStyle"] = str(e)
                else:
                    # SwDocStyleSheet::SetParent (sw/source/uibase/app/docstyle.cxx:1331)
                    # records no undo, so add a custom action inside the group when the
                    # parent changed. Look the style up by name so callbacks stay valid.
                    old_parent = before["ParentStyle"]
                    if old_parent != parent_style and group.entered:
                        def _set_parent(target: str) -> None:
                            doc.getStyleFamilies().getByName(family).getByName(style_name).setParentStyle(target)

                        add_undo_action(
                            doc.getUndoManager(),
                            _("WriterAgent: Update style parent"),
                            partial(_set_parent, old_parent),
                            partial(_set_parent, parent_style),
                        )

            applied_props, failed_props, skipped_inherited = _apply_style_updates(
                style, updates, skip_unchanged_inherited=True
            )
            applied.update(applied_props)
            failed.update(failed_props)

        after = snap()

        fields: dict[str, Any] = {"style_name": style_name, "family": family}
        if snapshot_keys:
            fields["before"] = before
            fields["after"] = after
        if applied:
            fields["updated_properties"] = applied
        if skipped_inherited:
            fields["unchanged_inherited"] = skipped_inherited
        if failed:
            fields["failed_properties"] = failed

        if failed and not applied:
            result = self._tool_error("Failed to apply any updates.", top_level=fields)
        else:
            result = {"status": "ok", **fields}

        if "CharFontName" in applied:
            warning = font_not_installed_warning(ctx, applied["CharFontName"])
            if warning:
                result["warning"] = warning

        flag_style_unreviewed(result, ctx.doc)
        return result


class StyleCreate(ToolWriterStyleBase):
    """Create a new paragraph or character style."""

    name: str | None = "style_create"
    description: str = (
        "Create a new paragraph or character style with optional inheritance "
        "and property settings. For paragraph styles, you can also define "
        "conditional rules mapping contexts (like Table or Header) to other styles."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": {"type": "string", "description": "Name of the new style."},
            "family": enum_param(TEXT_STYLE_FAMILIES, "Style family.", default="ParagraphStyles"),
            "parent_style": {"type": "string", "description": "Name of the style to inherit from (programmatic name, e.g. 'Standard', 'Text body')."},
            "property_updates": {
                "type": "object",
                "description": "Initial properties to set on the style (same keys and value forms as style_update's property_updates; see style_update's description).",
                "properties": _UPDATE_SCHEMA_PROPERTIES_LLM,
            },
            "conditional_rules": {
                "type": "array",
                "description": "Optional conditional rules (ParagraphStyles only; rewriting such a paragraph with apply_content sets the condition's result style directly).",
                "items": {
                    "type": "object",
                    "properties": {
                        "context": enum_param(_CONDITIONAL_CONTEXTS, "Context where the rule applies."),
                        "target_style": {"type": "string", "description": "Name of the style to apply in this context."},
                    },
                    "required": ["context", "target_style"],
                },
            },
        },
        "required": ["style"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        validated = _validate_style_updates(kwargs)
        if isinstance(validated, dict):
            return validated
        style_name, family, parent_style, updates = validated
        conditional_rules = kwargs.get("conditional_rules")

        doc = ctx.doc
        style_family = _style_family(self, doc, family)
        if isinstance(style_family, dict):
            return style_family
        if style_family.hasByName(style_name):
            return self._tool_error("Style '%s' already exists in %s." % (style_name, family), code="INVALID_PARAM")

        if conditional_rules:
            if family == "CharacterStyles":
                return self._tool_error("conditional_rules are only supported for ParagraphStyles.", code="INVALID_PARAM")
            cond_err = _validate_conditional_rules(conditional_rules, style_family)
            if cond_err:
                return self._tool_error(cond_err, code="INVALID_PARAM")

        service = "com.sun.star.style.ConditionalParagraphStyle" if conditional_rules else _CLONE_TEXT_SERVICES[family]

        actual_parent = str(parent_style).strip() if parent_style is not None else ""
        if not actual_parent and conditional_rules:
            actual_parent = "Standard"
        if actual_parent and not style_family.hasByName(actual_parent):
            return missing_style_error(
                self, actual_parent, family, style_family, label="parent_style")

        new_style = doc.createInstance(service)

        if actual_parent:
            try:
                new_style.setParentStyle(actual_parent)
            except Exception as e:
                if is_disposal(e):
                    raise
                log.warning("Failed to set parent_style '%s' on new style", actual_parent, exc_info=True)
                return self._tool_error(f"Failed to set parent_style '{actual_parent}': {e}", code="TOOL_EXECUTION_ERROR")

        applied, failed, _skipped = _apply_style_updates(new_style, updates)
        if failed:
            return self._tool_error(
                "Style was not created. Failed properties: %s" % (failed,),
                top_level={"failed_properties": failed},
            )

        # SwXStyleFamily::insertByName (sw/source/core/unocore/unostyle.cxx) records both
        # style creation and replaying its property updates as separate undo actions; group
        # them (and any conditional rules) into one Ctrl+Z step that removes the new style.
        cond_failed: Exception | None = None
        try:
            with UndoStepOrRollback(doc, _("WriterAgent: Create style")):
                style_family.insertByName(style_name, new_style)
                if conditional_rules:
                    try:
                        conditions = []
                        for rule in cast("list[dict[str, str]]", conditional_rules):
                            nv = cast("Any", uno.createUnoStruct("com.sun.star.beans.NamedValue"))
                            nv.Name = rule["context"]
                            nv.Value = rule["target_style"]
                            conditions.append(nv)
                        _set_style_property(new_style, "ParaStyleConditions", tuple(conditions))
                    except Exception as cond_err:
                        if is_disposal(cond_err):
                            raise
                        cond_failed = cond_err
                        raise
        except Exception as exc:
            if exc is not cond_failed:
                raise
            log.warning("Failed to set ParaStyleConditions on new style", exc_info=True)
            # A style with rules that did not apply is not what was asked for: remove it if still present (e.g. undo locked).
            try:
                if style_family.hasByName(style_name):
                    style_family.removeByName(style_name)
            except Exception as rb_err:
                log.warning("Failed to rollback created style '%s' after condition failure: %s", style_name, rb_err)
            return self._tool_error(f"Failed to apply conditional rules to style: {cond_failed}", code="TOOL_EXECUTION_ERROR")

        keep_style_alive(new_style)

        result = {"status": "ok", "style_name": style_name, "family": family, "service": service}
        if "CharFontName" in applied:
            warning = font_not_installed_warning(ctx, applied["CharFontName"])
            if warning:
                result["warning"] = warning
        flag_style_unreviewed(result, ctx.doc)
        return result


class StyleClone(ToolWriterStyleBase):
    """Clone a paragraph, character, or page style under a new name."""

    name: str | None = "style_clone"
    description: str = (
        "Clone a paragraph, character, or page style into a new name. "
        "Paragraph and character clones share the source parent and copy direct "
        "property overrides; paragraph clones also copy FollowStyle. "
        "family=PageStyles copies direct page properties, in-flow header/footer "
        "content (including fields), and floating graphics anchored in those "
        "regions. The new style is not assigned to any page."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": {"type": "string", "description": "Name of the style to copy."},
            "new_style": {"type": "string", "description": "Name of the new style. Must not already exist."},
            "family": enum_param(["ParagraphStyles", "PageStyles", "CharacterStyles"], "Style family.", default="ParagraphStyles"),
        },
        "required": ["style", "new_style"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        style_name = kwargs["style"].strip()
        new_name = kwargs["new_style"].strip()
        if not style_name:
            return self._tool_error("style is required.", code="INVALID_PARAM")
        if not new_name:
            return self._tool_error("new_style is required.", code="INVALID_PARAM")
        if style_name == new_name:
            return self._tool_error("new_style must be a different name from style.", code="INVALID_PARAM")

        family = kwargs["family"]

        token_err = _no_character_style_token_error(family, style_name)
        if token_err:
            return token_err

        doc = ctx.doc
        style_family = _style_family(self, doc, family)
        if isinstance(style_family, dict):
            return style_family
        if not style_family.hasByName(style_name):
            return missing_style_error(self, style_name, family, style_family)
        if style_family.hasByName(new_name):
            return self._tool_error("Style '%s' already exists in %s." % (new_name, family), code="INVALID_PARAM")

        undo_before = undo_titles(doc) if family == "PageStyles" else None
        try:
            with WriterCompoundUndo(doc, _("WriterAgent: Clone style")):
                if family == "PageStyles":
                    stats = copy_page_style(doc, style_name, new_name)
                else:
                    stats = _clone_text_style(
                        doc, family, style_family.getByName(style_name), new_name, style_family,
                    )
        except Exception as e:
            if family != "PageStyles" or is_disposal(e):
                raise
            log.exception("style_clone: failed to clone page style '%s' to '%s'", style_name, new_name)
            err_code = e.code if isinstance(e, ToolExecutionError) and e.code else "TOOL_EXECUTION_ERROR"
            err = self._tool_error(
                f"Error cloning page style '{style_name}' to '{new_name}': {resolve_exception_message(e)}",
                code=err_code,
            )
            return flag_page_style_undo_cleared(err, doc, undo_before)

        result = {
            "status": "ok",
            "family": family,
            "source_style": style_name,
            "new_style": new_name,
            **stats,
        }
        flag_style_unreviewed(result, doc)
        if family == "PageStyles":
            flag_page_style_undo_cleared(result, doc, undo_before)
        return result


class StyleImport(ToolWriterStyleBase):
    """Import styles from an external document or template."""

    name: str | None = "style_import"
    description: str = (
        "Import styles from an external document or template (.odt, .ott). "
        "Specify which style types to load (paragraph, page, etc.) and "
        "whether to overwrite existing styles with the same name."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute path to the source document."},
            "overwrite": {"type": "boolean", "default": True, "description": "Overwrite existing styles with same name."},
            "load_paragraph_styles": {"type": "boolean", "default": True, "description": "Import paragraph and character styles."},
            "load_page_styles": {"type": "boolean", "default": False, "description": "Import page styles."},
            "load_frame_styles": {"type": "boolean", "default": False, "description": "Import frame styles."},
            "load_numbering_styles": {"type": "boolean", "default": False, "description": "Import numbering/list styles."},
        },
        "required": ["path"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        file_path: str = kwargs["path"]
        if not file_path.strip():
            return self._tool_error("path is required.", code="INVALID_PARAM")
        file_path = file_path.strip()
        if not os.path.isabs(file_path):
            return self._tool_error("path must be an absolute filesystem path.", code="INVALID_PARAM")
        if not os.path.isfile(file_path):
            return self._tool_error("path does not exist: %s" % file_path, code="INVALID_PARAM")
        # SwDocShell::LoadStylesFromFile (sw/source/uibase/app/docsh2.cxx) silently skips files that
        # are not ODF packages (plain text, binary .doc, flat .fodt) and returns ERRCODE_NONE without throwing.
        if os.path.splitext(file_path)[1].lower() not in (".odt", ".ott"):
            return self._tool_error("style_import only supports .odt and .ott files.", code="INVALID_PARAM")

        overwrite = kwargs["overwrite"]
        load_text = kwargs["load_paragraph_styles"]
        load_page = kwargs["load_page_styles"]
        load_frame = kwargs["load_frame_styles"]
        load_num = kwargs["load_numbering_styles"]

        # Without any Load* flag and OverwriteStyles=True, SwgReaderOption::IsFormatsOnly
        # (sw/inc/shellio.hxx:114) is false so LO imports content.xml into the document;
        # with OverwriteStyles=False the call is a silent no-op.
        if not any((load_text, load_page, load_frame, load_num)):
            return self._tool_error("Choose at least one style type to load.", code="INVALID_PARAM")

        url = uno.systemPathToFileUrl(file_path)

        opts = (
            create_property_value("OverwriteStyles", overwrite),
            create_property_value("LoadTextStyles", load_text),
            create_property_value("LoadPageStyles", load_page),
            create_property_value("LoadFrameStyles", load_frame),
            create_property_value("LoadNumberingStyles", load_num),
        )

        undo_before = undo_titles(ctx.doc) if load_page else None
        hf_before = snapshot_page_header_footer_content(ctx.doc) if (load_page and overwrite) else {}

        # XStyleLoader is implemented by the style families, not the document
        # (sw/source/core/unocore/unostyle.cxx:SwXStyleFamilies::loadStylesFromURL).
        # SwReader::Read (sw/source/filter/basflt/shellio.cxx:146-163) disables undo while
        # importing styles and wraps the no-op in StartUndo/EndUndo(INSDOKUMENT) ("Insert file")
        # unless DoesUndo() is already false. Locking undo suppresses that useless step while
        # keeping prior undo history intact; when load_page is True, SwReader::Read calls
        # DelAllUndoObj() instead, so we let it run unlocked.
        if load_page:
            ctx.doc.getStyleFamilies().loadStylesFromURL(url, opts)
        else:
            with UndoLock(ctx.doc):
                ctx.doc.getStyleFamilies().loadStylesFromURL(url, opts)

        warnings: list[str] = []
        if load_page and page_style_write_cleared_undo(ctx.doc, undo_before):
            warnings.append(
                _("Undo does not revert imported styles, and importing page styles cleared earlier undo history.")
            )
        else:
            warnings.append(_("Undo does not revert imported styles."))

        if hf_before:
            hf_after = snapshot_page_header_footer_content(ctx.doc)
            lost: list[str] = []
            for (style_name, region), old in hf_before.items():
                new = hf_after.get((style_name, region), RegionContent())
                parts: list[str] = []
                if old.text and new.text != old.text:
                    compact = " ".join(old.text.split())
                    preview = compact[:57] + "..." if len(compact) > 60 else compact
                    parts.append(f'"{preview}"')
                parts.extend(
                    f'{"picture" if shape.is_picture else "object"} "{shape.name}"'
                    for shape in old.shapes
                    if shape not in new.shapes
                )
                if new.table_cells < old.table_cells:
                    parts.append("table")
                if parts:
                    lost.append(f"{style_name} ({region}: {', '.join(parts)})")
            if lost:
                warnings.append(
                    _("Overwriting page styles removed header/footer content: %s.") % "; ".join(lost)
                )

        result: dict[str, Any] = {
            "status": "ok",
            "file_path": file_path,
            "overwrite": overwrite,
            "warning": " ".join(warnings),
        }
        flag_style_unreviewed(result, ctx.doc)
        return result
