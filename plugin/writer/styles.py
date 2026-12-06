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
"""Writer style tools: list and inspect, create, update, clone, import styles, and format text directly.

Property updates use UNO property names; struct-valued properties take a dict of fields.
"""

from __future__ import annotations

from collections import deque
import copy
import logging
import os
from typing import TYPE_CHECKING, Any, Callable, Iterable, Literal, NamedTuple, cast

import uno

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

from plugin.doc.compound_undo import WriterCompoundUndo, commit_or_rollback
from plugin.doc.text_helpers import (
    CLEARABLE_PARA_PROPERTIES,
    PROPERTY_READONLY,
    TrackedDeletions,
    is_text_table,
    iter_elements,
    iter_elements_limited,
    reset_properties_to_default,
    set_paragraph_background,
    visible_portions,
)
from plugin.doc.visual_helpers import color_param
from plugin.framework.i18n import _
from plugin.framework.errors import (
    ToolExecutionError,
    format_error_payload,
    is_disposal,
    make_tool_error,
    name_miss_details,
    reraise_if_disposed,
    similar_names,
    suggest_call,
    uno_read,
)
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE, TEXT_DOCUMENT_SERVICE
from plugin.framework.tool import ToolBase
from plugin.framework.uno_context import create_property_value, get_toolkit
from plugin.writer.edit_review import (
    EditReviewSession,
    edit_is_recorded,
    flag_style_unreviewed,
    flag_tracked,
    format_overlaps_foreign_insertion,
    next_agent_edit_undo_title,
    paragraph_redline_author,
    run_in_review_session,
)
from plugin.writer.record_changes import is_recording_changes
from . import replace_refusals, search_find, search_miss
from . import search_normalize, search_options
from .html_import import EditLock, append_locked_matches_note
from .page import copy_page_style, get_page_style_properties
from .paragraph_style_apply import (
    CAPTURE_PORTION_LIMIT,
    FONT_NAME_PROPERTIES,
    REVERT_PARA_PROPERTIES,
    ParagraphStyleApplyReport,
    apply_paragraph_style_preserving_direct_char,
    expand_to_full_paragraphs,
    flag_foreign_insertion,
    flag_stacked_format_redlines,
    is_text_property,
    paragraph_revert_states,
    record_paragraph_formats,
    touched_paragraphs,
    unrestorable_note,
)
from plugin.writer.table_protection import edit_lock
from plugin.writer.specialized_base import INSERT_TARGETS, ToolWriterStyleBase, enum_param
from .style_values import (
    BORDER_PROPERTIES,
    STRUCT_PROPERTIES,
    convert_direct_properties,
    convert_value,
    normalize_property_updates,
    schema_prop_value,
    set_cursor_properties,
    typed_property_value,
)
from .target_resolver import covering_cursors, cursor_spanning_range, resolve_target_cursor


log = logging.getLogger("writeragent.writer")


def _unsupported_property_error(
    info: Any,
    names: Iterable[str],
) -> dict[str, Any] | None:
    """Validate property names against *info* (XPropertySetInfo) before mutating.

    SwUnoCursorHelper::SetPropertyValues queues unknown and read-only names and
    throws only after applying earlier valid properties, so validate up front.
    """
    unknown: list[str] = []
    readonly: list[str] = []
    for name in names:
        if not info.hasPropertyByName(name):
            unknown.append(name)
            continue
        prop = info.getPropertyByName(name)
        if prop.Attributes & PROPERTY_READONLY:
            readonly.append(name)
    if unknown:
        all_names = [str(p.Name) for p in info.getProperties()]
        hints = []
        for bad in unknown:
            close = _close_style_names(bad, all_names)
            if close and close[0] != bad:
                hints.append("'%s' -> '%s'?" % (bad, close[0]))
        hint_text = (" Did you mean: %s" % ", ".join(hints)) if hints else ""
        return make_tool_error(
            "Unknown property: %s.%s" % (", ".join(unknown), hint_text),
            code="UNKNOWN_PROPERTY",
        )
    if readonly:
        return make_tool_error(
            "Read-only property cannot be modified: %s." % ", ".join(readonly),
            code="READ_ONLY_PROPERTY",
        )
    return None


class _DirectFormatReport(NamedTuple):
    """Per-cursor result of StyleFormatText: cleared names, whether any ParagraphFormat redline
    was recorded, whether every recordable touched paragraph in this cursor was recorded (the
    caller requires at least one cursor to record a paragraph so empty cells do not clear
    ``para_complete``), and any direct paragraph property names that Reject will drop.
    """

    cleared: list[str]
    para_recorded: bool
    para_complete: bool
    unrestorable: frozenset[str]


_STYLE_KEEPALIVE: deque[Any] = deque(maxlen=256)


def keep_style_alive(style: Any) -> None:
    """Hold a reference to *style* so SwXStyle destructor does not race SwXStyleFamily FindStyle.

    The last Python ref sends a oneway URP release. The destructor blocks on
    the SolarMutex at refcount 0. A concurrent or subsequent getByName that
    holds the mutex queryInterfaces that dying listener, and soffice aborts.
    Keeping proxies alive in a bounded deque ensures destruction never overlaps lookup.
    """
    if style is not None:
        _STYLE_KEEPALIVE.append(style)

_CLONE_TEXT_SERVICES = {
    "ParagraphStyles": "com.sun.star.style.ParagraphStyle",
    "CharacterStyles": "com.sun.star.style.CharacterStyle",
}
_TEXT_STYLE_FAMILIES = list(_CLONE_TEXT_SERVICES)

# Families style_list will report and enumerate. PageStyles is listed because the page tools take
# a page-style NAME and a document converted from .docx rarely uses "Standard", so style_list
# is where the page sub-agent learns the real names.
_STYLE_FAMILIES = [*_TEXT_STYLE_FAMILIES, "PageStyles", "CellStyles"]
_WRITER_STYLE_LIST_FAMILIES = [*_TEXT_STYLE_FAMILIES, "PageStyles"]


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


def _close_style_names(wanted: str, names: list[str]) -> list[str]:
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


def _missing_style_error(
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
    close = _close_style_names(style_name, names) if names else []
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


# Paragraph properties whose change Reject undoes. Reject keeps a direct page break, page
# style, or writing direction (lcl_RstAttr in docfmt.cxx), so those changes stay untracked.
_RECORDABLE_PARA_PROPERTIES = frozenset({*REVERT_PARA_PROPERTIES, "NumberingStyleName"} - {"BreakType", "WritingMode"})
# SwUnoCursorHelper::SetCursorPropertyValue (sw/source/core/unocore/unoobj.cxx) writes these straight
# to the text node (SwTextNode::SetAttrListLevel, SetCountedInList) without an undo action, so
# commit_or_rollback's undo group holds nothing that restores them. ParaIsNumberingRestart is not
# listed: it goes through SwDoc::SetNumRuleStart (sw/source/core/doc/docnum.cxx), which appends
# SwUndoNumRuleStart, so the tool's single undo step restores it.
_NOT_UNDOABLE_PARA_PROPERTIES = frozenset({"NumberingLevel", "NumberingIsNumber"})


def _records_char_format(doc: Any, cursors: list[Any]) -> bool:
    """True when a character write on *cursors* is recorded: Writer is recording and there is text
    to record a Format redline on, which a caret does not have."""
    return is_recording_changes(doc) and not all(c.isCollapsed() for c in cursors)


def _has_hyperlink(cursor: Any) -> bool:
    """True when some text in *cursor*'s range already carries a hyperlink.

    A Format redline does not save the old link (lcl_SetRedline clears RES_TXTATR_INETFMT,
    DocumentContentOperationsManager.cxx) and Reject resets the range's attributes, so a
    recorded change of an existing link's target removes the link on Reject.
    """
    for para in iter_elements(cursor.createEnumeration()):
        if not para.supportsService("com.sun.star.text.Paragraph"):
            continue
        for portion in iter_elements_limited(para.createEnumeration(), CAPTURE_PORTION_LIMIT):
            if portion.getPropertyValue("HyperLinkURL"):
                return True
    return False


# Writer rejects setting these to their own default, so a reset of them cannot be recorded.
_UNRECORDABLE_CHAR_RESETS = frozenset({"CharAutoStyleName", "CharInteropGrabBag"})


def _recordable_reset_values(cursor: Any, names: Iterable[str]) -> dict[str, Any]:
    """Values to set before a reset so Track Changes records it.

    SwDoc::ResetAttrs (docfmt.cxx) records nothing. lcl_SetRedline
    (DocumentContentOperationsManager.cxx) stores each portion's old character
    attributes when a value is set. The value itself is irrelevant because the
    reset drops it.
    """
    values: dict[str, Any] = {}
    for name in names:
        if name == "CharStyleName":
            # CharStyleName's property default is "", which SwUnoCursorHelper::SetCharStyle rejects.
            values[name] = _ROOT_CHAR_STYLE
        elif name.startswith("Char") and name not in _UNRECORDABLE_CHAR_RESETS:
            default = cursor.getPropertyDefault(name)
            if default is not None:  # void for property-map entries without a pool item
                values[name] = default
    return values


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
            close = _close_style_names(prop_name, list(_UPDATE_SCHEMA_PROPERTIES))
            if close and close[0] != prop_name:
                hint = " Did you mean '%s'?" % close[0]
            failed[prop_name] = "%s%s" % (e, hint)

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
_ROOT_CHAR_STYLE = "Standard"


def _no_character_style_token_error(family: str, style_name: str) -> dict[str, Any] | None:
    # 'No Character Style' is the apply_style token that clears the character style by writing
    # the root style ('Standard'). Resolving or updating it as a style object would modify that root style.
    if family == "CharacterStyles" and style_name.strip() == "No Character Style":
        return make_tool_error(
            "No Character Style is the apply_style token that clears the character style. "
            "It is not a style you can inspect, update, or clone. "
            "The character style object is named 'Standard'.",
            code="INVALID_PARAM",
        )
    return None


# Metadata, plus read-only diffs that fail or change value when copied.
# FollowStyle is not in the direct-value walk: paragraph clones set it explicitly
# (even when inherited), and a new page style's FollowStyle must stay itself
# (copying the source's would chain the clone into the source's next style).
_CLONE_SKIP_PROPS = frozenset({
    "Name", "DisplayName", "IsPhysical", "IsUserDefined", "Category",
    "ParentStyle", "FollowStyle", "IsInUse", "UserDefinedAttributes",
    "CharDiffHeight", "CharDiffHeightAsian", "CharDiffHeightComplex",
    # Header/footer XText is read-only (PropertyAttribute.READONLY, attrs 17)
    # and must not be assigned onto the clone. Listing the names here keeps
    # that true if a future LibreOffice drops READONLY. Flow is copied by
    # page._copy_page_regions, not by setPropertyValue. No TypeClass.INTERFACE
    # filter: this walk also clones paragraph and character styles.
    "HeaderText", "HeaderTextLeft", "HeaderTextRight", "HeaderTextFirst",
    "FooterText", "FooterTextLeft", "FooterTextRight", "FooterTextFirst",
})


def copy_direct_style_properties(source: Any, dest: Any) -> tuple[list[str], list[str]]:
    """Copy DIRECT_VALUE properties. Inherited defaults stay inherited.

    Returns (copied names, names that were direct but could not be set).
    page.copy_page_style imports this at call time: this module already imports page.
    """
    try:
        props = source.getPropertySetInfo().getProperties()
    except Exception as e:
        reraise_if_disposed(e)
        raise RuntimeError("Could not read style properties: %s" % e) from e
    copied: list[str] = []
    skipped: list[str] = []
    for prop in props:
        name = prop.Name
        if name in _CLONE_SKIP_PROPS or prop.Attributes & PROPERTY_READONLY:
            continue
        try:
            state = source.getPropertyState(name)
        except Exception as exc:
            reraise_if_disposed(exc)
            skipped.append(name)
            continue
        if state.value != "DIRECT_VALUE":
            continue
        try:
            dest.setPropertyValue(name, source.getPropertyValue(name))
        except Exception as exc:
            reraise_if_disposed(exc)
            log.warning("style clone: could not copy property %s", name, exc_info=True)
            skipped.append(name)
            continue
        copied.append(name)
    return copied, skipped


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


def _font_not_installed_warning(ctx: ToolContext, font_name: Any) -> str | None:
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
                core_char_styles = (_ROOT_CHAR_STYLE, "Source Text")
                if name in core_char_styles:
                    show = True

            if not show:
                continue

            entry = {"name": name, "is_user_defined": user_defined, "is_in_use": in_use}
            # Present the root character style as "No Character Style" — the
            # clearer name that matches what the LLM should pass to apply_style.
            if family == "CharacterStyles" and name == _ROOT_CHAR_STYLE:
                entry["name"] = "No Character Style"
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
            return _missing_style_error(self, style_name, family, style_family)

        style = style_family.getByName(style_name)
        info = {"name": style_name, "family": family, "is_user_defined": style.isUserDefined(), "is_in_use": style.isInUse()}

        if family in _FAMILY_PROPS:
            info["ParentStyle"] = style.getParentStyle()
            for prop_name in _FAMILY_PROPS[family]:
                info[prop_name] = schema_prop_value(prop_name, _get_style_prop(style, prop_name))

        return {"status": "ok", **info}


def _crosses_deletion_error(mode: search_normalize.MatchMode | None) -> dict[str, Any]:
    msg = (
        replace_refusals.SELECTION_CROSSES_DELETION_MESSAGE
        if mode is None
        else replace_refusals.CROSSES_DELETION_MESSAGE
    )
    err = make_tool_error(
        msg,
        code="MATCH_CROSSES_DELETION",
        top_level={"applied": False, "matched": True},
    )
    if mode is not None:
        err.update(mode.result_fields())
    return err


_FULLY_STRUCK_MESSAGE = (
    "All of the document's text is in pending tracked deletions, so nothing was formatted. "
    "Do not accept or reject those deletions."
)


def _locked_error(lock: EditLock, mode: search_normalize.MatchMode | None) -> dict[str, Any]:
    """Refusal shape for a locked style target; keeps ``applied``/``matched`` and the search mode fields like ``_crosses_deletion_error``."""
    err = make_tool_error(
        lock.message,
        code=lock.code,
        top_level={"applied": False, "matched": True},
    )
    if mode is not None:
        err.update(mode.result_fields())
    return err


def target_cursors(
    ctx: ToolContext,
    kwargs: dict[str, Any],
    *,
    check_crossing: bool = True,
    leading_tables: bool = False,
) -> tuple[list[Any], dict[str, Any] | None, search_normalize.MatchMode | None, int, list[EditLock]]:
    """Resolve target kwargs into (cursors, error_payload, search_mode, skipped_crossing, locks)."""
    target = kwargs.get("target", "selection")
    if target != "search":
        try:
            cursor = resolve_target_cursor(
                ctx,
                target,
                kwargs.get("old_content"),
                case_sensitive=kwargs.get("case_sensitive"),
            )
            # full_document is exempted because contracts commonly begin or end with a protected TOC.
            if target != "full_document" and (lock := edit_lock(ctx.doc, cursor)) is not None:
                return [], _locked_error(lock, None), None, 0, []
            if (
                target == "selection"
                and check_crossing
                and not cursor.isCollapsed()
                and edit_is_recorded(ctx.doc)
                and TrackedDeletions(ctx.doc).overlaps(cursor)
            ):
                return [], _crosses_deletion_error(None), None, 0, []
            cursors = [cursor]
            if target == "full_document":
                if leading_tables:
                    # The last one spans the body, which cursors[0] already does.
                    cursors += list(covering_cursors(ctx.doc.getText()))[:-1]
                if check_crossing and edit_is_recorded(ctx.doc):
                    # A recorded character format over a foreign Delete stacks on it
                    # (PreAppendFormatRedline -> PreAppendForeignRedline, DocumentRedlineManager.cxx),
                    # and Accept All then keeps the struck text; leaving struck text out keeps
                    # Reject restoring it in its old formatting.
                    deletions = TrackedDeletions(ctx.doc)
                    if deletions:
                        cursors = [live for c in cursors for live in _live_cursors(c, deletions)]
                        if not cursors:
                            return [], make_tool_error(
                                _FULLY_STRUCK_MESSAGE,
                                code="MATCH_CROSSES_DELETION",
                                top_level={"applied": False, "matched": True},
                            ), None, 0, []
            return cursors, None, None, 0, []
        except ValueError as ve:
            return [], make_tool_error(str(ve), code="INVALID_PARAM"), None, 0, []

    # target='search' resolves its own ranges here so a miss returns the structured
    # build_search_not_found_response payload; resolve_target_cursor serves other targets
    # and raises ValueError. Each match gets a cursor in its own text object (cell/frame safe).
    s = search_normalize.prepare_old_content(kwargs.get("old_content"))
    if not s:
        return [], make_tool_error(
            "target='search' requires old_content.",
            code="INVALID_PARAM",
            top_level={"applied": False, "matched": False},
        ), None, 0, []
    cs = search_options.explicit_case_sensitive(kwargs.get("case_sensitive"))
    occ = kwargs.get("occurrence")
    many = bool(kwargs.get("all_matches")) or occ is not None
    ranges, mode = search_find.find_literal_ranges(
        ctx.doc,
        s,
        case_sensitive=cs,
        limit=search_options.MAX_SEARCH_REPLACEMENTS if many else 1,
    )
    if not ranges:
        res = search_miss.build_search_not_found_response(
            ctx.doc, s, case_sensitive=mode.case_sensitive, all_matches=many, refuse_oversized=True
        )
        # build_search_not_found_response takes no top_level kwarg, so its payload is extended here.
        res.update({"target": "search", "applied": False, "matched": False})
        res.update(mode.result_fields())
        return [], res, mode, 0, []
    if occ is not None:
        # Schema type integer (bool fails). validate has no min/max.
        if occ < 0 or occ >= len(ranges):
            err = make_tool_error(
                "occurrence %s out of range (found %d match(es), use 0..%d)."
                % (occ, len(ranges), len(ranges) - 1),
                code="OCCURRENCE_OUT_OF_RANGE",
            )
            err.update(mode.result_fields())
            return [], err, mode, 0, []
        ranges = [ranges[occ]]
    skipped = 0
    if check_crossing and edit_is_recorded(ctx.doc):
        # A recorded character format over a pending Delete (whether target="search" or
        # target="selection") becomes a Format redline, and the struck text is live again.
        deletions = TrackedDeletions(ctx.doc)
        before = len(ranges)
        ranges = [r for r in ranges if not deletions.overlaps(r)]
        skipped = before - len(ranges)
        if not ranges:
            return [], _crosses_deletion_error(mode), mode, 0, []
    editable: list[Any] = []
    locks: list[EditLock] = []
    for r in ranges:
        if (lock := edit_lock(ctx.doc, r)) is not None:
            locks.append(lock)
        else:
            editable.append(r)
    if not editable:
        return [], _locked_error(locks[0], mode), mode, 0, []
    return [cursor_spanning_range(r) for r in editable], None, mode, skipped, locks


def _live_cursors(scope: Any, deletions: TrackedDeletions) -> list[Any]:
    """Cursors covering the text of *scope* that no pending deletion strikes.

    A recorded character format over a foreign Delete stacks on it
    (``PreAppendFormatRedline`` -> ``PreAppendForeignRedline``,
    ``DocumentRedlineManager.cxx``), and Accept All then keeps the struck text.
    Collapsed cursors spanning a lone empty paragraph are kept so paragraph
    properties still reach it.
    """
    if not deletions.overlaps(scope):
        return [scope]
    text = scope.getText()
    cursors: list[Any] = []
    run: list[Any] = []

    def flush(items: list[Any]) -> None:
        if not items:
            return
        cursor = text.createTextCursorByRange(items[0].getStart())
        cursor.gotoRange(items[-1].getEnd(), True)
        items.clear()
        if not cursor.isCollapsed() or (cursor.isStartOfParagraph() and cursor.isEndOfParagraph()):
            cursors.append(cursor)

    for el in iter_elements(scope.createEnumeration()):
        if is_text_table(el):
            flush(run)
            if deletions.state_at(el).in_delete:
                continue
            # Set properties on cursors inside each cell, never the cell XText itself:
            # setting properties on an SwXCell sets cell properties, not character properties.
            for name in el.getCellNames():
                for c in covering_cursors(el.getCellByName(name)):
                    cursors.extend(_live_cursors(c, deletions))
        elif not deletions.overlaps(el):
            run.append(el)
        else:
            flush(run)
            state = deletions.state_at(el)
            gap: list[Any] = []
            for portion, _chunk in visible_portions(el, state=state):
                if state.saw_delete:
                    state.saw_delete = False
                    flush(gap)
                gap.append(portion)
            flush(gap)
    flush(run)
    return cursors


def apply_to_cursors(
    ctx: ToolContext,
    session: EditReviewSession,
    cursors: list[Any],
    apply_one: Callable[[Any], Any],
    label: str,
) -> tuple[list[Any], dict[str, Any] | None]:
    """Apply *apply_one* across *cursors* as one undo step and one reviewable change of *session*.

    The undo group is outermost, so a failure on any cursor rolls back every write and drops the
    change record; ``record_mutation``'s group nests and leaves the rollback to it.
    """
    title = next_agent_edit_undo_title()
    reports: list[Any] = []

    def mutate() -> None:
        for c in cursors:
            reports.append(apply_one(c))

    try:
        outcome = commit_or_rollback(ctx.doc, title, lambda: session.record_mutation(mutate), what=label, session=session)
    # Writing here anyway would add no undo entry, so Ctrl+Z would revert the user's
    # previous edit and leave the style in place
    # (SfxUndoManager::ImplAddUndoAction_NoNotify, svl/source/undo/undo.cxx).
    except ToolExecutionError as exc:
        if exc.code != "UNDO_UNAVAILABLE":
            raise
        return [], format_error_payload(exc)
    if outcome.mutate_error is not None:
        error = outcome.mutate_error
        msg = f"Failed to apply {label}: {error}." if outcome.deferred else f"Nothing was changed: {error}"
        return [], make_tool_error(
            msg,
            # set_cursor_properties raises ValueError for a value Writer rejects.
            code="INVALID_PARAM" if isinstance(error, ValueError) else "TOOL_EXECUTION_ERROR",
        )

    err = outcome.error
    if err is not None:
        if outcome.leak_failure is not None:
            err = {**err, "applied_count": len(reports)}
        return [], err
    return reports, None


def _with_normalized_old_content(kwargs: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    if kwargs.get("target") == "search":
        result.setdefault("normalized_old_content", search_normalize.prepare_old_content(kwargs.get("old_content")))
    return result


_SEARCH_MATCH_PROPERTIES: dict[str, Any] = {
    "case_sensitive": {"type": "boolean", "description": f"For target='search': {search_options.LADDER_CASE_SENSITIVE_DESCRIPTION}"},
    "all_matches": {"type": "boolean", "default": False, "description": "For target='search': apply to EVERY occurrence of old_content (false = first only)."},
    "occurrence": {"type": "integer", "description": "For target='search': apply to this single 0-based occurrence instead of the first."},
}


class ApplyStyle(ToolBase):
    """Apply a paragraph or character style."""

    name: str | None = "apply_style"
    description: str = (
        "Apply a style to a target. Use family='ParagraphStyles' for paragraph "
        "styles (e.g. Heading 1) or family='CharacterStyles' for character "
        "styles (e.g. Source Text). Use 'No Character Style' "
        "with family='CharacterStyles' to remove a character style (hand-set formatting stays). "
        "Use target='selection' (default), 'beginning', 'end', 'full_document', "
        "or 'search' with old_content. "
        "Re-applying a style does not keep a quote indent — LibreOffice drops direct Para*."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": {"type": "string", "description": "Style name (e.g. Heading 1, Source Text)."},
            "family": enum_param(_TEXT_STYLE_FAMILIES, "Style family.", default="ParagraphStyles"),
            "target": enum_param(INSERT_TARGETS, "Where to apply the style."),
            "old_content": {"type": "string", "description": "Text to find and apply style to if target = 'search'."},
            **_SEARCH_MATCH_PROPERTIES,
            "clear_direct": {"type": "string", "enum": ["none", "style_props", "all"], "default": "style_props", "description": (
                "Direct (hand-set) formatting on the target, ParagraphStyles only. "
                "'none' keeps hand-set character formatting (font, size, emphasis); a style change still resets direct paragraph indents and alignment. "
                "'style_props' drops direct font, size, paragraph indents/spacing and alignment so the style shows; bold, italic and colour stay. "
                "'all' drops every direct override, like Ctrl+M; refused with target='full_document'. "
                "To drop hand-set formatting without changing the style, use style_format_text reset.")},
        },
        "required": ["style"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    is_mutation: bool | None = True

    def _apply_one(
        self,
        ctx: ToolContext,
        family: str,
        uno_value: str,
        cursor: Any,
        clear_direct: Literal["none", "style_props", "all"] = "style_props",
        *,
        author: str | None = None,
    ) -> ParagraphStyleApplyReport | None:
        """Apply the style to one cursor. Returns the direct-formatting report (or None)."""
        if family == "ParagraphStyles":
            return apply_paragraph_style_preserving_direct_char(
                ctx.doc, cursor, uno_value, clear_direct, author=author
            )
        cursor.setPropertyValue("CharStyleName", uno_value)
        return None

    @staticmethod
    def _merge_reports(reports: list[Any]) -> dict[str, Any]:
        """Fold per-range reports into the fields echoed on the tool result."""
        out: dict[str, Any] = {}
        for rep in reports:
            if not rep:
                continue
            # One value per property across all ranges (last one wins). This is a signal that
            # direct formatting was in play, not a per-range ledger.
            for key in ("preserved_char_overrides", "removed_char_overrides"):
                if rep.get(key):
                    out.setdefault(key, {}).update(rep[key])
            for key in ("cleared_char_properties", "cleared_paragraph_properties"):
                if rep.get(key):
                    out[key] = rep[key]  # same list for every range; last one wins
            if rep.get("warning"):
                # Keep distinct warnings across ranges without repeating identical ones.
                existing = out.get("warning")
                if not existing:
                    out["warning"] = rep["warning"]
                elif rep["warning"] not in existing:
                    out["warning"] = f"{existing} {rep['warning']}"
            if rep.get("capture_incomplete"):
                out["capture_incomplete"] = True
            if "tracked" in rep:
                out["tracked"] = out.get("tracked", False) or rep["tracked"]
            if rep.get("style_unreviewed"):
                out["style_unreviewed"] = True
        return out

    @staticmethod
    def _resolve_clear_direct(family: str, raw: str) -> str:
        """Paragraph styles default to style_props so the house font shows without a retry.

        Character styles ignore direct-clear flags; schema-default 'style_props'
        treats as 'none'. Explicit 'all' is preserved so execute can reject it.
        """
        return "none" if family == "CharacterStyles" and raw == "style_props" else raw

    def _style_not_found(
        self,
        ctx: ToolContext,
        style_name: str,
        family: str,
        uno_value: str,
        kwargs: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Resolve the style name before any document write so near-miss names return a guided
        tool error with case-insensitive suggestions instead of an opaque UNO
        IllegalArgumentException.
        """
        fam = uno_read(lambda: ctx.doc.getStyleFamilies().getByName(family), None)
        if fam is None or uno_read(lambda: fam.hasByName(uno_value), True):
            return None  # can't enumerate styles (exotic doc): let the apply path report
        args = dict(kwargs)
        old_c = args.get("old_content")
        replay = None if isinstance(old_c, str) and len(old_c) > 100 else args  # no truncated needle
        return _missing_style_error(self, style_name, family, fam, replay=replay)

    def _success(
        self,
        style_name: str,
        family: str,
        target: str,
        reports: list[ParagraphStyleApplyReport | None],
        *,
        char_tracked: bool,
    ) -> dict[str, Any]:
        res: dict[str, Any] = {
            "status": "ok",
            "style_name": style_name,
            "family": family,
            "target": target,
            "applied": True,
        }
        if target == "search":
            res.update({"matched": True, "applied_count": len(reports)})
            res["message"] = "Applied style '%s' (%s) to %d match(es)." % (style_name, family, len(reports))
        else:
            res["message"] = "Applied style '%s' (%s) to %s." % (style_name, family, target)
        res.update(self._merge_reports(reports))
        if char_tracked or res.get("tracked"):
            flag_tracked(res)
            return res
        if "tracked" not in res:
            flag_style_unreviewed(res)
        return res

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return _with_normalized_old_content(kwargs, self._execute(ctx, **kwargs))

    def _execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        style_name = kwargs["style"].strip()
        if not style_name:
            return self._tool_error("style is required.", code="INVALID_PARAM")

        family = kwargs.get("family", "ParagraphStyles")
        target = kwargs.get("target", "selection")

        # The clear token writes the root style; see _ROOT_CHAR_STYLE.
        uno_value = _ROOT_CHAR_STYLE if (family == "CharacterStyles" and style_name == "No Character Style") else style_name

        miss = self._style_not_found(ctx, style_name, family, uno_value, kwargs)
        if miss is not None:
            return miss

        clear_direct = cast("Literal['none', 'style_props', 'all']", self._resolve_clear_direct(family, kwargs.get("clear_direct", "style_props")))
        if clear_direct != "none":
            if family != "ParagraphStyles":
                return self._tool_error(
                    "clear_direct only applies to family='ParagraphStyles'. "
                    "Use style_format_text reset to drop hand-set character formatting.",
                    code="INVALID_PARAM",
                )
            if clear_direct == "all" and target == "full_document":
                # Ctrl+M on the whole document wipes emphasis as well as fonts — force the
                # per-range path. style_props (the default) is allowed: house font/size win
                # and bold/italic/colour stay.
                return self._tool_error(
                    "clear_direct='all' is not allowed with target='full_document': it would "
                    "flatten emphasis across the whole document. Style each range separately "
                    "(target='search') instead, or omit clear_direct to use style_props.",
                    code="INVALID_PARAM")

        # Paragraph/page styles turn recording off during the write and record only a ParagraphFormat redline,
        # so they cannot turn a Delete redline into a Format redline.
        cursors, err, search_mode, skipped, locks = target_cursors(
            ctx, kwargs, check_crossing=(family == "CharacterStyles")
        )
        if err is not None:
            return err

        def write(session: EditReviewSession) -> tuple[list[Any], dict[str, Any] | None, bool, bool]:
            # makeRedline records the paragraph change itself, so the redline author is passed
            # whenever the edit is recorded.
            author = (
                paragraph_redline_author(ctx.ctx)
                if family == "ParagraphStyles" and edit_is_recorded(ctx.doc, review=session.enabled)
                else None
            )
            char_tracked = family == "CharacterStyles" and _records_char_format(ctx.doc, cursors)
            foreign = char_tracked and format_overlaps_foreign_insertion(ctx.doc, ctx.ctx, cursors)
            reports, err = apply_to_cursors(
                ctx,
                session,
                cursors,
                lambda c: self._apply_one(ctx, family, uno_value, c, clear_direct, author=author),
                "style '%s'" % style_name,
            )
            return reports, err, char_tracked, foreign

        (reports, err, char_tracked, foreign), _recording = run_in_review_session(
            ctx.doc, ctx.ctx, write, format_ranges=cursors
        )
        if err is not None:
            return err

        res = self._success(style_name, family, target, reports, char_tracked=char_tracked)
        replace_refusals.append_skipped_crossing_note(res, skipped)
        append_locked_matches_note(res, locks)
        if res.get("tracked"):
            flag_stacked_format_redlines(res, ctx.doc, cursors)
        if foreign:
            flag_foreign_insertion(res, ctx.doc)
        if search_mode is not None:
            res.update(search_mode.result_fields())
        return res


class StyleFormatText(ToolWriterStyleBase):
    """Set or reset direct formatting properties on text without touching other attributes."""

    name: str | None = "style_format_text"
    description: str = (
        "Set or reset direct formatting on text, keeping everything else. "
        "properties uses UNO names and the same value forms as style_update: "
        "CharWeight (150 bold, 100 normal), CharHeight (points), CharPosture (2 italic), "
        "CharFontName/CharFontNameAsian/CharFontNameComplex, CharColor/CharBackColor (hex), "
        "ParaAdjust (left/center/right/justify), ParaLineSpacing object, Para*Margin (1/100 mm); "
        "any property of a Writer text range is accepted. "
        "reset lists names whose hand-set value is dropped so the style shows. "
        "Paragraph-level properties (Para*, NumberingStyleName, PageDescName, BreakType) change every paragraph the target touches. "
        "target='full_document' covers body text and tables (not headers, footers, frames or footnotes)."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "properties": {
                "type": "object",
                "description": "UNO property name to value to set as direct formatting.",
            },
            "reset": {
                "type": "array",
                "items": {"type": "string"},
                "description": "UNO property names whose direct formatting is removed so the style shows.",
            },
            "target": enum_param(["selection", "full_document", "search"], "Text to change.", default="selection"),
            "old_content": {"type": "string", "description": "Text to find and change if target = 'search'."},
            **_SEARCH_MATCH_PROPERTIES,
        },
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return _with_normalized_old_content(kwargs, self._execute(ctx, **kwargs))

    def _execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        raw_props = kwargs.get("properties") or {}
        raw_reset = kwargs.get("reset") or []

        reset_names: list[str] = []
        seen_reset: set[str] = set()
        for item in raw_reset:
            if not isinstance(item, str) or not item.strip():
                return self._tool_error("reset entries must be non-empty property names.", code="INVALID_PARAM")
            name = item.strip()
            if name not in seen_reset:
                seen_reset.add(name)
                reset_names.append(name)

        if not raw_props and not reset_names:
            return self._tool_error("Specify at least one property in properties or reset.", code="INVALID_PARAM")

        overlap = [name for name in raw_props if name in seen_reset]
        if overlap:
            return self._tool_error(
                "Cannot both set and reset the same property: %s." % ", ".join(overlap),
                code="INVALID_PARAM",
            )

        try:
            updates = convert_direct_properties(raw_props)
        except ValueError as exc:
            return self._tool_error(str(exc), code="INVALID_PARAM")

        target = kwargs["target"]
        cursors, err, search_mode, skipped, locks = target_cursors(ctx, kwargs, leading_tables=True)
        if err is not None:
            return err
        if target == "selection" and cursors[0].isCollapsed():
            return self._tool_error(
                "Selection is empty (caret only): select text first, or use target='search'/set_selection.",
                code="INVALID_PARAM",
            )

        all_names = list(updates) + reset_names
        prop_err = _unsupported_property_error(cursors[0].getPropertySetInfo(), all_names)
        if prop_err is not None:
            return prop_err

        reset_values = _recordable_reset_values(cursors[0], reset_names)
        char_tracked = False
        para_author: str | None = None

        # Each cursor covers every table inside its range (nested ones too) because lcl_InsAttr
        # and ResetAttrs walk every node; tables the document starts with have cursors of their own.
        def apply_one(cursor: Any) -> _DirectFormatReport:
            states, incomplete = (
                paragraph_revert_states(expand_to_full_paragraphs(cursor))
                if para_author is not None
                else ([], False)
            )
            pre_updates = {
                k: v
                for k, v in ({**reset_values, **updates} if char_tracked else updates).items()
                if k != "ParaBackColor"
            }
            set_cursor_properties(cursor, pre_updates)
            if "ParaBackColor" in updates:
                for para in touched_paragraphs(cursor):
                    set_paragraph_background(para, updates["ParaBackColor"])
            cleared = reset_properties_to_default(cursor, reset_names)
            # SwXTextCursor::setPropertiesToDefault (sw/source/core/unocore/unoobj.cxx)
            # silently skips properties outside RES_FRMATR_END (except NumberingStartValue),
            # such as ParaStyleName or ListId; those remain DIRECT_VALUE on the cursor.
            actually_cleared: list[str] = []
            for name in cleared:
                try:
                    state = cursor.getPropertyState(name)
                    if state.value == "DIRECT_VALUE":
                        continue
                except Exception as exc:
                    reraise_if_disposed(exc)
                actually_cleared.append(name)
            if para_author is None:
                return _DirectFormatReport(actually_cleared, False, False, frozenset())
            # After the character write: Reject All works backwards, and rejecting a Format redline
            # over a whole paragraph also drops the paragraph's direct formatting (SwDoc::ResetAttrs),
            # so the ParagraphFormat redline must be rejected last. Rejecting it on a list item or a
            # heading resets the list level (DelNumRules in lcl_RejectRedline), so those paragraphs
            # get none: a direct property the user cannot reject costs less than a clause that loses
            # its number. apply_style records them anyway, because there the redline is the only
            # way to reject the style.
            recordable = [s for s in states if s.recorded or not s.numbered]
            recorded, failed, unrestorable = record_paragraph_formats(recordable, para_author)
            complete = not failed and not incomplete and len(recordable) == len(states)
            return _DirectFormatReport(actually_cleared, recorded > 0, complete, frozenset(unrestorable))

        def write(session: EditReviewSession) -> tuple[list[Any], dict[str, Any] | None, bool, bool, bool]:
            nonlocal char_tracked, para_author
            recording = is_recording_changes(ctx.doc)
            char_tracked = _records_char_format(ctx.doc, cursors) and bool(
                reset_values or any(is_text_property(n) for n in updates)
            )
            if recording and any(n in _RECORDABLE_PARA_PROPERTIES for n in all_names):
                para_author = paragraph_redline_author(ctx.ctx)
            relinked = (
                char_tracked
                and any(n.startswith("HyperLink") for n in all_names)
                and any(_has_hyperlink(c) for c in cursors)
            )
            foreign = char_tracked and format_overlaps_foreign_insertion(ctx.doc, ctx.ctx, cursors)
            reports, err = apply_to_cursors(ctx, session, cursors, apply_one, "direct formatting")
            return reports, err, recording, relinked, foreign

        (reports, err, recording, relinked, foreign), _recording = run_in_review_session(
            ctx.doc, ctx.ctx, write, format_ranges=cursors
        )
        if err is not None:
            return err

        tracked = char_tracked or any(r.para_recorded for r in reports)
        para_complete = any(r.para_recorded for r in reports) and all(r.para_complete for r in reports)
        unrestorable = frozenset().union(*(r.unrestorable for r in reports))
        cleared_set = {name for rep in reports for name in rep.cleared}
        reset_done = [name for name in reset_names if name in cleared_set]
        not_reset = [name for name in reset_names if name not in cleared_set]

        applied_props = {name: schema_prop_value(name, val) for name, val in updates.items()}
        after: dict[str, Any] = {}
        for name in all_names:
            try:
                if name == "ParaBackColor":
                    # The cursor reads its own RES_BACKGROUND, not the paragraph fill.
                    raw_after = next(touched_paragraphs(cursors[0])).getPropertyValue(name)
                else:
                    raw_after = cursors[0].getPropertyValue(name)
                after[name] = schema_prop_value(name, raw_after) if raw_after is not None else None
            except Exception as exc:
                reraise_if_disposed(exc)
                after[name] = None

        res: dict[str, Any] = {
            "status": "ok",
            "target": target,
            "applied": bool(applied_props or reset_done),
            "properties": applied_props,
            "reset": reset_done,
            "after": after,
            "tracked": tracked,
        }
        if not_reset:
            res["not_reset"] = not_reset
        if target == "search":
            res.update({"matched": True, "applied_count": len(reports)})
            scope_desc = "%d match(es)" % len(reports)
        else:
            scope_desc = target

        parts = []
        if applied_props:
            parts.append("set %s" % ", ".join(applied_props.keys()))
        if reset_done:
            parts.append("reset %s" % ", ".join(reset_done))
        if parts:
            res["message"] = "Applied direct formatting (%s) on %s." % ("; ".join(parts), scope_desc)
        else:
            res["message"] = "No direct formatting was changed on %s (could not reset: %s)." % (
                scope_desc, ", ".join(not_reset)
            )
        replace_refusals.append_skipped_crossing_note(res, skipped)
        append_locked_matches_note(res, locks)

        warnings: list[str] = []
        for font_prop in FONT_NAME_PROPERTIES:
            if font_prop in updates:
                w = _font_not_installed_warning(ctx, updates[font_prop])
                if w:
                    warnings.append(w)

        def is_untracked(name: str) -> bool:
            if name in _RECORDABLE_PARA_PROPERTIES:
                return not para_complete
            if relinked and name.startswith("HyperLink"):
                return True
            if name in reset_names:
                return not char_tracked or name not in reset_values
            return not char_tracked or not is_text_property(name)

        untracked = [n for n in (*updates, *reset_done) if is_untracked(n)]
        if recording and untracked:
            warnings.append(
                "Not fully recorded as a tracked change (carets, headings, list items and empty paragraphs "
                "are not recorded, nor are page breaks, page styles, writing direction, list levels and "
                "changes to an existing hyperlink, whose Reject removes the link): %s."
                % ", ".join(untracked)
            )
        if unrestorable:
            warnings.append(unrestorable_note(unrestorable))
        not_undoable = [n for n in updates if n in _NOT_UNDOABLE_PARA_PROPERTIES]
        if not_undoable:
            warnings.append(
                "Ctrl+Z cannot undo %s; tell the user to change it back by hand if needed." % ", ".join(not_undoable)
            )
        if not_reset:
            warnings.append(
                "Could not reset as direct formatting: %s." % ", ".join(not_reset)
            )
        if warnings:
            res["warning"] = " ".join(warnings)

        if tracked:
            flag_tracked(res)
            flag_stacked_format_redlines(res, ctx.doc, cursors)
        if untracked or not tracked or unrestorable:
            flag_style_unreviewed(res, ctx.doc)
        if foreign:
            flag_foreign_insertion(res, ctx.doc)
        if search_mode is not None:
            res.update(search_mode.result_fields())
        return res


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
        "BorderLine2 object; ParaTabStops takes a list of TabStop objects. "
        "You can also update the 'parent_style' separately."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": {"type": "string", "description": "Name of the style to modify (e.g., 'Heading 1', 'Source Text')."},
            "family": enum_param(_TEXT_STYLE_FAMILIES, "Style family.", default="ParagraphStyles"),
            "parent_style": {"type": "string", "description": "Name of the style to inherit from."},
            "property_updates": {
                "type": "object",
                "description": "Dictionary of UNO property names to values (keys are listed in the schema).",
                "properties": _UPDATE_SCHEMA_PROPERTIES,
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
            return _missing_style_error(self, style_name, family, style_family)

        if parent_style is not None:
            parent_style = str(parent_style).strip()
            if not parent_style:
                return self._tool_error("parent_style is empty.", code="INVALID_PARAM")
            if not style_family.hasByName(parent_style):
                return _missing_style_error(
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

        if parent_style is not None:
            try:
                style.setParentStyle(parent_style)
                applied["ParentStyle"] = parent_style
            except Exception as e:
                if is_disposal(e):
                    raise
                log.warning("Failed to set ParentStyle on %s: %s", style_name, e, exc_info=True)
                failed["ParentStyle"] = str(e)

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
            warning = _font_not_installed_warning(ctx, applied["CharFontName"])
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
            "family": enum_param(_TEXT_STYLE_FAMILIES, "Style family.", default="ParagraphStyles"),
            "parent_style": {"type": "string", "description": "Name of the style to inherit from (programmatic name, e.g. 'Standard', 'Text body')."},
            "property_updates": {
                "type": "object",
                "description": "Initial properties to set on the style.",
                "properties": _UPDATE_SCHEMA_PROPERTIES,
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
            return _missing_style_error(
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
                log.warning("Failed to set ParaStyleConditions on new style", exc_info=True)
                # A style with rules that did not apply is not what was asked for: remove it and report the failure.
                try:
                    if style_family.hasByName(style_name):
                        style_family.removeByName(style_name)
                except Exception as rb_err:
                    log.warning("Failed to rollback created style '%s' after condition failure: %s", style_name, rb_err)
                return self._tool_error(f"Failed to apply conditional rules to style: {cond_err}", code="TOOL_EXECUTION_ERROR")

        keep_style_alive(new_style)

        result = {"status": "ok", "style_name": style_name, "family": family, "service": service}
        if "CharFontName" in applied:
            warning = _font_not_installed_warning(ctx, applied["CharFontName"])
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
            return _missing_style_error(self, style_name, family, style_family)
        if style_family.hasByName(new_name):
            return self._tool_error("Style '%s' already exists in %s." % (new_name, family), code="INVALID_PARAM")

        with WriterCompoundUndo(doc, _("WriterAgent: Clone style")):
            if family == "PageStyles":
                stats = copy_page_style(doc, style_name, new_name)
            else:
                stats = _clone_text_style(
                    doc, family, style_family.getByName(style_name), new_name, style_family,
                )

        result = {
            "status": "ok",
            "family": family,
            "source_style": style_name,
            "new_style": new_name,
            **stats,
        }
        flag_style_unreviewed(result, doc)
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

        # XStyleLoader is implemented by the style families, not the document
        # (sw/source/core/unocore/unostyle.cxx:SwXStyleFamilies::loadStylesFromURL).
        ctx.doc.getStyleFamilies().loadStylesFromURL(url, opts)

        result = {"status": "ok", "file_path": file_path, "overwrite": overwrite}
        flag_style_unreviewed(result, ctx.doc)
        return result
