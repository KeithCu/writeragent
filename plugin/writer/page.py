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
"""Writer page tools (page domain, specialized tier).

Page styles, margins, headers/footers, columns, and page breaks.
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from typing import TYPE_CHECKING, Any, NamedTuple

from com.sun.star.style.BreakType import PAGE_BEFORE
from com.sun.star.style.PageStyleLayout import ALL, LEFT, MIRRORED, RIGHT
from com.sun.star.text.SizeType import MIN as MIN_SIZE, VARIABLE as VARIABLE_SIZE  # type: ignore
from com.sun.star.text.TextContentAnchorType import AT_CHARACTER
from plugin.doc.compound_undo import UndoStepOrRollback, commit_or_rollback, next_agent_edit_undo_title, undo_titles
from plugin.doc.visual_helpers import color_param
from plugin.doc.text_helpers import (
    DeletionState,
    TrackedDeletions,
    is_text_table,
    iter_elements,
    iter_elements_limited,
    iter_portions,
    iter_xtext_paragraphs,
    keep_style_alive,
    record_walk_cap,
    visible_range_text,
    walk_cap_warning,
)
from plugin.framework.errors import (
    ToolExecutionError,
    WriterAgentException,
    append_warnings,
    best_effort,
    format_error_payload,
    is_disposal,
    make_tool_error,
    resolve_exception_message,
    uno_read,
)
from plugin.framework.i18n import N_, _
from plugin.framework.uno_context import uno_same
from . import review_authors, write_report
from .recorded_edit import flag_style_unreviewed, flag_tracked, record_write, run_in_review_session
from .record_changes import is_recording_changes
from .replace_refusals import UNRECORDED_REFUSAL_MESSAGES, unrecorded_replace_refusals
from .surgical_replace import record_preserve_replace
from .field_restore import raise_if_unrestorable_field_spans, restorable_field_title
from .html_export import PAGE_NUMBER_NUMBERING_TYPE_NAMES, xtext_to_content
from .edit_locks import (
    EditLock,
    append_locked_matches_note,
    blocking_section,
    is_value_or_formula_cell,
    raise_if_pending_changes_untracked,
)
from .table_grid import TableFormulaRefresh, writer_named_cells
from .table_protection import edit_lock
from .table_redlines import refuse_edit_over_pending_insertion
from .html_replace import replace_xtext_with_html
from .write_report import WriteReport, attach_write_report
from .range_copy import copy_flow_into_xtext, is_graphic, iter_nested_texts, region_shapes, shape_name, table_is_struck
from .search_find import occurrence_range_or_error
from .search_normalize import MatchMode, prepare_old_content
from .search_options import (
    LADDER_CASE_SENSITIVE_DESCRIPTION,
    case_ladder,
    explicit_case_sensitive,
    parse_non_negative_int,
)
from .specialized_base import ToolWriterPageBase, enum_param
from .style_copy import copy_direct_style_properties
from .style_values import style_color_to_uno
from .target_resolver import require_selection_range

log = logging.getLogger("writeragent.writer")


def _mm_to_hmm(val: Any) -> int:
    """Convert mm to 1/100 mm integer. Rejects bool, non-numbers, and negative values."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"Expected a non-negative number of mm, got {val!r}")
    if val < 0:
        raise ValueError(f"mm value must be non-negative, got {val!r}")
    # round before int avoids 2.3 * 100 truncating to 229 instead of 230
    return int(round(float(val) * 100))


def _hmm_to_twip(hmm: int) -> int:
    """Match LibreOffice ``o3tl::convert(hmm, mm100, twip)`` (include/o3tl/unit_conversion.hxx:77)."""
    return (hmm * 72 + 63) // 127


def _page_prop_equals(current: Any, val: Any, is_mm: bool) -> bool:
    if current == val:
        return True
    if is_mm and isinstance(current, int) and current >= 0:
        # Writer stores lengths in twips, so 25 mm reads back as 2499; an exact compare would rewrite it and clear undo.
        return _hmm_to_twip(current) == _hmm_to_twip(val)
    return False


_LAYOUT_NAMES = ("ALL", "LEFT", "RIGHT", "MIRRORED")


def _page_style_layout_to_int(raw: Any) -> int:
    """Map PageStyleLayout enum to 0..3."""
    return _LAYOUT_NAMES.index(raw.value)


def _page_style_layout_to_uno(val: Any) -> Any:
    """Validate int 0..3 and return UNO PageStyleLayout enum constant."""
    if val not in (0, 1, 2, 3):
        raise ValueError("page_style_layout must be 0=ALL, 1=LEFT, 2=RIGHT, or 3=MIRRORED.")
    return (ALL, LEFT, RIGHT, MIRRORED)[val]


def _page_color_to_uno(val: Any) -> int:
    """UNO BackColor for a back_color argument.

    Integers pass through unchanged: a partly transparent page fill reads back with its
    transparency in the high byte, and masking it to RGB would make the page opaque.
    Strings must be parsed, because SwXStyle::SetPropertyValue<RES_BACKGROUND>
    (sw/source/core/unocore/unostyle.cxx) ignores one it cannot convert without an error.
    """
    if isinstance(val, int):
        return val

    color = style_color_to_uno(val)
    if color is None:
        raise ToolExecutionError(f"back_color is not a color: {val!r}. Use '#RRGGBB', a color name, or 'transparent'.", code="INVALID_PARAM")
    return color


def mirrored_region_message(region: str) -> str:
    """Skip/refusal message when writing a first/left region would land in the shared one."""
    shared = _region_kind(region)
    is_on = f"{shared}_is_on"
    flag = "first_is_shared" if region.endswith("_first") else f"{shared}_is_shared"
    return (
        f"{region} is off or mirrors the shared {shared}, so the write would land in the shared one. "
        f"Edit region='{shared}', or call page_set_style_properties (page domain) with "
        f"{is_on}=true and {flag}=false together before writing a distinct {region}."
    )


def _mirrored_region_skip(style_name: str, region: str) -> dict[str, Any]:
    return {
        "status": "skipped",
        "style": style_name,
        "style_name": style_name,
        "region": region,
        "mirrored": True,
        "message": mirrored_region_message(region),
    }


def _in_text_table(cursor: Any) -> bool:
    """True when the cursor is positioned inside a table cell."""
    return uno_read(lambda: cursor.getPropertyValue("TextTable") is not None, False)


_PAGE_SET_SPECS = (
    ("is_landscape", "IsLandscape", None),
    ("width_mm", "Width", _mm_to_hmm),
    ("height_mm", "Height", _mm_to_hmm),
    ("left_margin_mm", "LeftMargin", _mm_to_hmm),
    ("right_margin_mm", "RightMargin", _mm_to_hmm),
    ("top_margin_mm", "TopMargin", _mm_to_hmm),
    ("bottom_margin_mm", "BottomMargin", _mm_to_hmm),
    ("gutter_margin_mm", "GutterMargin", _mm_to_hmm),
    ("header_is_on", "HeaderIsOn", None),
    ("footer_is_on", "FooterIsOn", None),
    ("header_is_shared", "HeaderIsShared", None),
    ("footer_is_shared", "FooterIsShared", None),
    ("first_is_shared", "FirstIsShared", None),
    ("header_height_mm", "HeaderHeight", _mm_to_hmm),
    ("footer_height_mm", "FooterHeight", _mm_to_hmm),
    ("header_body_distance_mm", "HeaderBodyDistance", _mm_to_hmm),
    ("footer_body_distance_mm", "FooterBodyDistance", _mm_to_hmm),
    ("back_color", "BackColor", _page_color_to_uno),
    ("back_transparent", "BackTransparent", None),
    ("numbering_type", "NumberingType", None),
    ("footnote_height_mm", "FootnoteHeight", _mm_to_hmm),
    ("register_paragraph_style", "RegisterParagraphStyle", None),
    ("page_style_layout", "PageStyleLayout", _page_style_layout_to_uno),
)

_OPTIONAL_PAGE_PROPS = frozenset({"register_paragraph_style", "first_is_shared", "page_style_layout"})

if TYPE_CHECKING:
    from .edit_review import EditReviewSession
    from plugin.framework.tool import ToolContext

# region name -> (is_on property, text property)
#
# The *_first and *_left variants are separate UNO text objects, not views of the same one: a
# "different first page" letterhead (FirstIsShared=False) lives ONLY in HeaderTextFirst, and with
# HeaderIsShared=False the plain HeaderText covers right-hand pages alone. All six are listed
# because a tool that offers only the shared pair cannot reach those two cases.
# When the corresponding *IsShared* flag is on, the variant mirrors the shared text, so asking for
# it is always safe.
REGION_PROPS = {
    "header": ("HeaderIsOn", "HeaderText"),
    "footer": ("FooterIsOn", "FooterText"),
    "header_first": ("HeaderIsOn", "HeaderTextFirst"),
    "footer_first": ("FooterIsOn", "FooterTextFirst"),
    "header_left": ("HeaderIsOn", "HeaderTextLeft"),
    "footer_left": ("FooterIsOn", "FooterTextLeft"),
}

# Walk caps for _scan_region_content. A header/footer is small; these only bound a runaway.
_SCAN_PARA_LIMIT = 5000
_SCAN_PORTION_LIMIT = 5000


def _region_kind(region: str) -> str:
    """'header' or 'footer' for any region name (the shared one or a first/left variant)."""
    return "header" if region.startswith("header") else "footer"


def _region_is_on(style: Any, prop: str) -> bool:
    """False when the property is missing; a disposed document raises."""
    return uno_read(lambda: style.getPropertyValue(prop) is True, False)


def _region_holds_content(
    doc: Any,
    text_obj: Any | None,
    *,
    include_images: bool = True,
) -> bool:
    """True if the header/footer XText still holds text, fields, images, or tables.

    Turning the region off (``HeaderIsOn`` / ``FooterIsOn`` = false) deletes its
    content: LibreOffice drops the header/footer format with its text section
    (sw/source/core/layout/atrfrm.cxx lcl_DelHFFormat), and turning it back on gives
    an empty region. ``_disable_blocked_by_content`` uses this so ``*_is_on=false``
    does not silently wipe, which is the same idea as LibreOffice's delete-header prompt.
    Clear with ``page_set_header_footer_text(content='')`` first, then turn off.
    ``getString()`` misses logos and can hide tables; ``_scan_region_content``
    (fields, images, tables) covers those. Content pending a tracked deletion counts
    too, because turning the region off would drop it and the user could no longer
    reject the deletion. Every read raises on failure rather than passing
    for "no content", so the guard fails closed.
    """
    if text_obj is None:
        return False
    plain = text_obj.getString()
    if plain.strip():
        return True
    scan = _scan_region_content(doc, text_obj)
    has_images = include_images and bool(scan["images"])
    return bool(scan["fields"] or has_images or scan["has_table"] or scan["has_struck"])


def region_mirrors_shared(style: Any, region: str) -> bool:
    """True when a first/left variant is only a view of the shared region.

    ``FirstIsShared=True`` means HeaderTextFirst / FooterTextFirst mirror
    HeaderText / FooterText; ``HeaderIsShared`` / ``FooterIsShared`` do the
    same for ``*_left``. Windows can still report leftover ``getString()``
    on the mirror after the shared region was cleared, which would make
    the disable guard refuse ``header_first`` even though the first page is
    shared. ``is True`` so unit-test MagicMocks stay conservative
    (treated as independent).
    """
    if region.endswith("_first"):
        flag = "FirstIsShared"
    elif region.endswith("_left"):
        flag = "HeaderIsShared" if region.startswith("header") else "FooterIsShared"
    else:
        return False
    return _region_is_on(style, flag)


def write_lands_in_shared(style: Any, region: str) -> bool:
    """True when writing a first/left variant would land in the shared region.

    Switching a header or footer on resets both ``SID_ATTR_PAGE_SHARED``
    (``HeaderIsShared`` / ``FooterIsShared``) and ``SID_ATTR_PAGE_SHARED_FIRST``
    (``FirstIsShared``) to true in ``SwXPageStyle::SetPropertyValues_Impl``
    (``sw/source/core/unocore/unostyle.cxx:3071-3072``), even if cleared beforehand,
    so a write while the region is off ends up in the shared text object just as
    when ``region_mirrors_shared`` is already True.
    """
    if region in ("header", "footer"):
        return False
    return not _region_is_on(style, REGION_PROPS[region][0]) or region_mirrors_shared(style, region)


# MINFLY, 23 twips (sw/inc/swtypes.hxx:59), in 1/100 mm.
_SMALLEST_FRAME_HEIGHT = 41


class RegionShape(NamedTuple):
    """One shape anchored in a header or footer region."""

    name: str
    is_picture: bool
    # (RelativeWidth, RelativeHeight, width, height). Width and height are 0 for an axis that is
    # relative or follows the other one, because the page margins change its laid-out size.
    # Height is also 0 for a frame with automatic height and no minimum, which is not saved.
    size: tuple[int, int, int, int]


class RegionContent(NamedTuple):
    """What one header or footer region holds, to tell whether a page-style load removed any of it."""

    text: str = ""
    shapes: tuple[RegionShape, ...] = ()
    table_cells: int = 0


def _region_shape(shape: Any) -> RegionShape:
    rel_width, rel_height = shape.RelativeWidth, shape.RelativeHeight
    size = shape.getSize()
    # Drawing shapes have no IsSync properties (aShapeMap_Impl, sw/source/core/unocore/unomap.cxx).
    width = 0 if rel_width or (rel_height and uno_read(lambda: shape.IsSyncWidthToHeight, False)) else size.Width
    height = 0 if rel_height or (rel_width and uno_read(lambda: shape.IsSyncHeightToWidth, False)) else size.Height
    # LibreOffice saves a VARIABLE frame's height as 0 (xmloff/source/text/txtparae.cxx:3050),
    # and the frame reloads as a MIN frame of the smallest height. Drawing shapes have no SizeType.
    size_type = uno_read(lambda: shape.SizeType, None)
    if size_type == VARIABLE_SIZE or (size_type == MIN_SIZE and size.Height <= _SMALLEST_FRAME_HEIGHT):
        height = 0
    return RegionShape(shape_name(shape), is_graphic(shape), (rel_width, rel_height, width, height))


def snapshot_page_header_footer_content(doc: Any) -> dict[tuple[str, str], RegionContent]:
    """Return ``{(page_style_name, region): RegionContent}`` for headers/footers that hold anything.

    Covers enabled regions that are not a mirror of the shared one. The text includes table
    cells, and shapes and tables are read too, because ``getString()`` is empty for a region
    that holds only a logo or a table. Shapes are told apart by name, kind and size, so a swap
    between two that share all three is not seen.
    """
    families = doc.getStyleFamilies()
    if not families.hasByName("PageStyles"):
        return {}
    page_styles = families.getByName("PageStyles")
    snap: dict[tuple[str, str], RegionContent] = {}
    for style_name in page_styles.getElementNames():
        style = page_styles.getByName(style_name)
        for region, (is_on_prop, text_prop) in REGION_PROPS.items():
            if not _region_is_on(style, is_on_prop) or region_mirrors_shared(style, region):
                continue
            text_obj = uno_read(lambda: style.getPropertyValue(text_prop), None)
            if text_obj is None:
                continue
            # The region's own XText, then one per table cell in it (getString leaves cells out).
            texts = uno_read(
                lambda: list(iter_nested_texts(doc, text_obj, TrackedDeletions(doc).state_at(text_obj))),
                [text_obj],
            )
            strings = [uno_read(text.getString, "").strip() for text in texts]
            no_shapes: list[tuple[Any, Any]] = []
            shapes = uno_read(lambda: region_shapes(doc, text_obj)[0], no_shapes)
            content = RegionContent(
                text=" ".join(string for string in strings if string),
                shapes=tuple(_region_shape(shape) for shape, _anchor in shapes),
                table_cells=len(texts) - 1,
            )
            if content != RegionContent():
                snap[(str(style_name), region)] = content
    return snap


def _disable_blocked_by_content(doc: Any, style: Any, kwargs: dict[str, Any]) -> str | None:
    """Error text if ``header_is_on=false`` / ``footer_is_on=false`` would wipe content.

    Turning the region off deletes its content (see ``_region_holds_content``).
    Refuse ``*_is_on=false`` while content remains so we don't silently wipe —
    same idea as LibreOffice's delete-header prompt. Clear with
    ``page_set_header_footer_text(content='')`` first, then turn off.

    ``HeaderIsOn`` / ``FooterIsOn`` are the only toggles (no first/left IsOn props).
    Turning one off drops every variant of that kind, so independent matching
    regions are scanned. Shared-mirror first/left variants are skipped — they
    are the same XText when the matching ``*IsShared`` flag is on. Enabling
    (``true``) is never blocked. No force-off flag. A region that cannot be
    read refuses too: an unreadable region is not an empty one. Disposal raises.
    """
    for kw, kind in (("header_is_on", "header"), ("footer_is_on", "footer")):
        if kw not in kwargs or kwargs[kw]:
            continue
        held: list[str] = []
        for region, (_unused_is_on, text_prop) in REGION_PROPS.items():
            if _region_kind(region) != kind:
                continue
            if region_mirrors_shared(style, region):
                continue
            try:
                text_obj = style.getPropertyValue(text_prop)
                if _region_holds_content(doc, text_obj):
                    held.append(region)
            except Exception as e:
                if is_disposal(e):
                    raise
                log.warning("page: cannot read %s to check it is empty", region, exc_info=True)
                return (
                    "Cannot turn the %s off: reading %s failed (%s), so it may still have "
                    "content that turning it off would delete. Nothing was changed."
                    % (kind, region, resolve_exception_message(e))
                )
        if not held:
            continue
        clears = "; ".join(
            "page_set_header_footer_text(region='%s', content='')" % region for region in held
        )
        return (
            "Cannot turn the %s off while it still has content (%s). "
            "LibreOffice asks before deleting header/footer contents. "
            "Clear first with %s, then page_set_style_properties(%s=false)."
            % (kind, ", ".join(held), clears, kw)
        )
    return None


_HEADER_PROPS = ("header_height_mm", "header_body_distance_mm", "header_is_shared")
_FOOTER_PROPS = ("footer_height_mm", "footer_body_distance_mm", "footer_is_shared")


def _disabled_region_warnings(style: Any, style_name: str, kwargs: dict[str, Any]) -> tuple[set[str], list[str]]:
    """Return ``(skipped_kwargs, warnings)`` for header/footer sub-properties while that region is off.

    ``SwXPageStyle::SetPropertyValues_Impl`` (``sw/source/core/unocore/unostyle.cxx:3018-3048``)
    silently drops those writes when the region's ``SvxSetItem`` is absent while still clearing
    undo; ``lcl_GetHeaderFooterItem`` (line 855) falls back to the other region for ``FirstIsShared``.
    """
    header_on = kwargs.get("header_is_on", _region_is_on(style, "HeaderIsOn"))
    footer_on = kwargs.get("footer_is_on", _region_is_on(style, "FooterIsOn"))
    skipped: set[str] = set()
    warnings: list[str] = []
    for kind, props, is_on in (("header", _HEADER_PROPS, header_on), ("footer", _FOOTER_PROPS, footer_on)):
        bad = [k for k in props if k in kwargs]
        if bad and not is_on:
            skipped.update(bad)
            warnings.append(
                f"Cannot set {', '.join(bad)} on page style '{style_name}' while the {kind} is off. "
                f"Pass {kind}_is_on=true with it, or enable the {kind} first."
            )
    if "first_is_shared" in kwargs and not header_on and not footer_on:
        skipped.add("first_is_shared")
        warnings.append(
            f"Cannot set first_is_shared on page style '{style_name}' while both the header and footer are off. "
            "Pass header_is_on=true or footer_is_on=true with it."
        )
    return skipped, warnings


def _empty_scan() -> dict[str, Any]:
    """Return an empty scan result dictionary.

    A function provides a fresh dictionary per call because callers may mutate
    the nested lists or fields.
    """
    return {
        "fields": [],
        "unrestorable_fields": [],
        "images": [],
        "has_table": False,
        "has_struck": False,
        "paragraph_count": 0,
    }


def _scan_xtext(doc: Any, xtext: Any, state: DeletionState, out: dict[str, Any], notes: list[str]) -> int:
    """Add the live fields of *xtext* and its tables to *out*; return its live element count."""
    para_enum = xtext.createEnumeration()
    seen = live = 0
    # `is True` and the hard cap from `iter_elements_limited` (plugin/doc/text_helpers.py, the capped
    # walk the text helpers share) stop here: a UNO enumeration that misbehaves otherwise spins forever.
    for para in iter_elements_limited(para_enum, _SCAN_PARA_LIMIT):
        seen += 1
        if para.supportsService("com.sun.star.text.TextTable") is True:
            # A TextTable is in the region XText but has no createEnumeration(),
            # so its cells are walked by name.
            if table_is_struck(doc, para, state):
                out["has_struck"] = True
                continue
            live += 1
            out["has_table"] = True
            for name in para.getCellNames():
                _scan_xtext(doc, para.getCellByName(name), DeletionState(), out, notes)
            continue
        # Accepting joins a paragraph that starts inside a deletion to the one before it;
        # the first paragraph has none before it.
        if not state.in_delete or not live:
            live += 1
        portions = para.createEnumeration()
        seen_portions = 0
        for portion, kind in iter_portions(portions, include_metadata_fields=True):
            if seen_portions >= _SCAN_PORTION_LIMIT:
                msg = walk_cap_warning("text portions", seen_portions, _SCAN_PORTION_LIMIT)
                log.warning("%s", msg)
                notes.append(msg)
                # The end marker was not read, and an open state would hide the rest of the region.
                state.in_delete = False
                break
            seen_portions += 1
            if kind is None:
                # Fail closed: an unreadable region must not pass for an empty one.
                raise RuntimeError("Unreadable text portion in region")
            if kind == "Redline":
                state.apply_marker(portion)
                continue
            if kind != "TextField":
                continue
            if state.in_delete:
                out["has_struck"] = True
                continue
            field = portion.getPropertyValue("TextField")
            # Same argument sense as field_list: presentation is what the reader sees
            # ("1"), content is what the field IS ("Page number"). Swapping them would have
            # the two tools describe the same field in opposite terms.
            entry = uno_read(
                lambda: {
                    "presentation": field.getPresentation(False),
                    "content": field.getPresentation(True),
                },
                {"presentation": "", "content": ""},
            )
            out["fields"].append(entry)
            if not restorable_field_title(field):
                out["unrestorable_fields"].append(entry)
    record_walk_cap(para_enum, seen, _SCAN_PARA_LIMIT, "paragraphs", notes)
    return live


def _scan_region_content(doc: Any, text_obj: Any) -> dict[str, Any]:
    """Report live fields and anchored images in a header/footer as get-side extras.

    HTML ``content`` already carries structure; ``fields``, ``images``, and
    ``paragraph_count`` describe the region as Accept All would leave it (cell fields
    included; struck tables, struck fields, and struck logos left out). ``has_struck`` is
    set when something was left out, for the disable guard. ``unrestorable_fields`` is
    internal (omitted from ``page_get_header_footer_text``) and lists live fields outside
    ``HEADER_FIELD_SPECS`` that ``page_set_header_footer_text`` cannot recreate. Returns
    ``{"fields": [...], "unrestorable_fields": [...], "images": [...], "has_table": bool, "has_struck": bool, "paragraph_count": int}``.
    Raises on a read failure; lenient callers wrap the call in ``uno_read`` with ``_empty_scan()``.
    """
    out = _empty_scan()
    notes: list[str] = []
    state = TrackedDeletions(doc).state_at(text_obj)
    out["paragraph_count"] = _scan_xtext(doc, text_obj, state, out, notes)
    if notes:
        out["warning"] = notes[0]
    # Images anchored in the region live on the draw page, whatever their anchor type, so they are
    # found by matching the anchor's text object rather than by walking portions.
    shapes, struck = region_shapes(doc, text_obj)
    for shape, _anchor in shapes:
        out["images"].append(shape_name(shape))
    out["has_struck"] = out["has_struck"] or struck
    return out


def _height_props(region: str) -> tuple[str, str, str]:
    """Return the (dynamic-height, dynamic-spacing, height) property names."""
    prefix = _region_kind(region).title()
    return (prefix + "IsDynamicHeight", prefix + "DynamicSpacing", prefix + "Height")


def header_footer_layout(style: Any, region: str) -> tuple[bool, bool | None]:
    """Return ``(is_on, auto_height)`` for *region* on *style* (``auto_height`` is None when unreadable)."""
    is_on = _region_is_on(style, REGION_PROPS[region][0])
    auto_height = uno_read(lambda: bool(style.getPropertyValue(_height_props(region)[0])), None)
    return is_on, auto_height


# Result warning for a tool that had to write a page-style property, which empties the undo stack.
PAGE_STYLE_UNDO_CLEARED_WARNING = N_(
    "Changing the page style cleared the document's undo history "
    "(LibreOffice does that on every page style change), so Ctrl+Z cannot undo this change "
    "or earlier edits. Tell the user."
)


def page_style_write_cleared_undo(doc: Any, undo_before: tuple[str, ...] | None) -> bool:
    """True when the undo stack held steps before a page-style write and holds none now."""
    return bool(undo_before) and undo_titles(doc) == ()


def flag_page_style_undo_cleared(
    result: dict[str, Any],
    doc: Any,
    undo_before: tuple[str, ...] | None,
    *,
    cleared: bool = False,
) -> dict[str, Any]:
    """Attach ``PAGE_STYLE_UNDO_CLEARED_WARNING`` when a page-style write emptied the undo stack.

    LibreOffice's ``SwXPageStyle::SetPropertyValues_Impl`` calls ``DelAllUndoObj``
    (``sw/source/core/unocore/unostyle.cxx:3176``), clearing earlier undo steps.
    Warns when the undo stack held steps before the call and holds none after it,
    or when *cleared* is True (for tools that write text after toggling a region
    on, pushing a new undo step on top of the wiped stack).
    """
    if cleared or page_style_write_cleared_undo(doc, undo_before):
        result["warning"] = _(PAGE_STYLE_UNDO_CLEARED_WARNING)
    return result


def page_style_error(
    exc: BaseException,
    label: str,
    doc: Any,
    undo_before: tuple[str, ...] | None,
) -> dict[str, Any]:
    """Format a failure from a page-style write, attaching the undo-cleared warning if needed.

    Preserves ``WriterAgentException`` code, message, details, and ``suggested_call``.
    Other failures become ``TOOL_EXECUTION_ERROR`` prefixed with *label* and a non-empty reason.
    """
    err = (
        format_error_payload(exc)
        if isinstance(exc, WriterAgentException)
        else make_tool_error(f"{label}: {resolve_exception_message(exc)}")
    )
    return flag_page_style_undo_cleared(err, doc, undo_before)


def set_header_footer_auto_height(style: Any, region: str, enabled: bool) -> bool:
    """Let the region grow with its content (or pin it to a fixed height); True when a property was written.

    Without this, a header keeps its fixed height and taller content —
    a letterhead logo, say — overlaps the text and spills into the body.
    Only properties that differ are written, because every page-style write empties the
    document's undo stack (``SwXPageStyle::SetPropertyValues_Impl`` calls ``DelAllUndoObj``,
    sw/source/core/unocore/unostyle.cxx, i64460).
    """
    props = _height_props(region)
    wrote = False
    if style.getPropertyValue(props[0]) != enabled:
        style.setPropertyValue(props[0], enabled)
        wrote = True
    spacing = uno_read(lambda: style.getPropertyValue(props[1]), None)
    if spacing is not None and spacing != enabled:

        def set_spacing() -> bool:
            style.setPropertyValue(props[1], enabled)
            return True

        wrote = best_effort(set_spacing, "set_header_footer_auto_height: could not set %s" % props[1], False) or wrote
    return wrote


def resolve_page_style(doc: Any, style_name: str = "Standard") -> Any:
    """Return ``style_object`` for a Writer page style."""
    styles = doc.getStyleFamilies().getByName("PageStyles")
    if not styles.hasByName(style_name):
        available = list(styles.getElementNames())
        raise ValueError("No page style named '%s'. Available: %s" % (style_name, ", ".join(available)))
    return styles.getByName(style_name)


def _page_styles_in_use(doc: Any) -> list[str]:
    """Names of page styles that currently lay out a page of *doc*.

    ``SwXStyle::isInUse`` looks the style up with ``SfxStyleSearchBits::Used``
    (sw/source/core/unocore/unostyle.cxx).
    """
    styles = doc.getStyleFamilies().getByName("PageStyles")
    return [name for name in styles.getElementNames() if styles.getByName(name).isInUse()]


def _other_page_styles_in_use(doc: Any, style_name: str) -> list[str]:
    """Names of the page styles that lay out pages of *doc*, without *style_name*."""
    return [name for name in _page_styles_in_use(doc) if name != style_name]


def _first_page_style_name(doc: Any) -> str:
    """Page style of the document's first page.

    Walk body elements rather than a cursor at the start: ``SwXTextCursor::gotoStart``
    (sw/source/core/unocore/unoobj.cxx) steps over a leading table, and a hidden
    element has no page style. The view cursor is not used, because moving it
    would move the user's caret.
    """
    for element in iter_elements(doc.getText().createEnumeration()):
        holder = element.getCellByName("A1").createTextCursor() if is_text_table(element) else element
        name = holder.getPropertyValue("PageStyleName")
        if name:
            return str(name)
    return "Standard"


def default_page_style_name(doc: Any) -> str:
    """``Standard`` when a page uses it; otherwise the style of the first page.

    Word imports often give each section its own page style, so ``Standard`` can
    exist and still lay out no page.
    """
    styles = doc.getStyleFamilies().getByName("PageStyles")
    if styles.hasByName("Standard") and styles.getByName("Standard").isInUse():
        return "Standard"
    return _first_page_style_name(doc)


def page_style_name_for_tool(doc: Any, style_name: str | None) -> str:
    """Named *style_name* when the caller passed one; otherwise ``default_page_style_name``."""
    return style_name if style_name else default_page_style_name(doc)


def _unused_page_style_note(doc: Any, style_name: str) -> str | None:
    """Note when *style_name* lays out no page, so a header or footer on it does not show."""
    if resolve_page_style(doc, style_name).isInUse():
        return None
    in_use = _page_styles_in_use(doc)
    used = ", ".join("'%s'" % name for name in in_use) if in_use else "none"
    return "No page uses page style '%s', so nothing shows. Page styles in use: %s." % (style_name, used)


def attach_unused_page_style_note(doc: Any, style_name: str, result: dict[str, Any]) -> bool:
    """Put the unused-style note on *result* when no page uses *style_name*. True when it did."""
    unused = uno_read(lambda: _unused_page_style_note(doc, style_name), None)
    if unused:
        result["note"] = unused
        return True
    return False


def _region_graphics_report(doc: Any, src_text: Any, dest_text: Any) -> tuple[int, list[str]]:
    """Report non-graphic shapes skipped and any graphic count shortfall after copy_flow_into_xtext."""
    skipped: list[str] = []
    src_graphics = 0
    src_shapes: list[tuple[Any, Any]] = uno_read(lambda: region_shapes(doc, src_text)[0], [])
    for shape, _anchor in src_shapes:
        if is_graphic(shape):
            src_graphics += 1
        else:
            skipped.append(shape_name(shape))

    dest_shapes: list[tuple[Any, Any]] = uno_read(lambda: region_shapes(doc, dest_text)[0], [])
    copied = sum(1 for shape, _anchor in dest_shapes if is_graphic(shape))
    if copied < src_graphics:
        skipped.append("%d image(s)" % (src_graphics - copied))
    return copied, skipped


def _region_has_live_flow(doc: Any, text_obj: Any) -> bool:
    """True when text, a field or a table remains once pending tracked deletions are left out."""
    scan = _scan_region_content(doc, text_obj)
    return bool(visible_range_text(doc, text_obj).strip() or scan["fields"] or scan["has_table"])


def _copy_page_regions(
    doc: Any,
    source: Any,
    clone: Any,
) -> tuple[int, list[str]]:
    """Copy on, non-mirror header/footer regions onto the clone.

    Caller must have already enabled HeaderIsOn/FooterIsOn and copied direct
    page-style properties (including sharing switches and region dimensions) onto
    *clone* so each first/left variant resolves to its own XText.
    Flow is copied inside the same document.
    """
    shapes_copied = 0
    skipped_shapes: list[str] = []
    for region, (is_on_prop, text_prop) in REGION_PROPS.items():
        # First/left variants that only mirror the shared region would duplicate it.
        if region_mirrors_shared(source, region):
            continue
        if not _region_is_on(source, is_on_prop):
            continue
        src_text = uno_read(lambda: source.getPropertyValue(text_prop), None)
        if src_text is None:
            continue

        dest_text = clone.getPropertyValue(text_prop)
        if dest_text is None:
            raise RuntimeError("Page style clone: no %s text on the new style." % region)
        # An unreadable source region is copied as empty; the clone still succeeds.
        if uno_read(lambda: _region_holds_content(doc, src_text), False):
            # Region text is copied in-document via copy_flow_into_xtext instead of
            # select/clipboard/XHTML export, which can corrupt soffice when headers
            # hold titled draw frames processed through libxslt.
            fields_copied = copy_flow_into_xtext(doc, src_text, dest_text)
            plain = uno_read(dest_text.getString, "")
            if (
                not plain.strip()
                and fields_copied == 0
                and uno_read(lambda: _region_holds_content(doc, src_text, include_images=False), False)
                and not uno_read(lambda: _scan_region_content(doc, dest_text)["has_table"], False)
                and _region_has_live_flow(doc, src_text)
            ):
                raise RuntimeError(
                    "Page style clone: copied %s flow content was empty." % region
                )
        copied, skipped = _region_graphics_report(doc, src_text, dest_text)
        shapes_copied += copied
        skipped_shapes.extend(skipped)
    return shapes_copied, skipped_shapes


def copy_page_style(
    doc: Any,
    source_name: str,
    new_name: str,
) -> dict[str, Any]:
    """Clone a page style: direct properties, header/footer flow, floating graphics.

    FollowStyle is not copied. A new page style's FollowStyle defaults to itself;
    copying the source's would chain the clone into the source's next style.
    Called by style_clone. Not a tool of its own.
    """
    source = resolve_page_style(doc, source_name)
    styles = doc.getStyleFamilies().getByName("PageStyles")
    if styles.hasByName(new_name):
        raise ValueError("Style '%s' already exists in PageStyles." % new_name)
    clone = doc.createInstance("com.sun.star.style.PageStyle")
    if not clone:
        raise RuntimeError("Failed to create a page style instance.")
    parent = uno_read(source.getParentStyle, "")
    if parent:
        clone.setParentStyle(parent)
    # Insert before header/footer copy: those XText objects exist once the style
    # is in the family. Direct props are copied after insert so FollowStyle has
    # already defaulted to the new name and the skip list can leave it there.
    styles.insertByName(new_name, clone)
    keep_style_alive(clone)
    try:
        # Turn enabled header/footer regions on before copying direct properties:
        # SwXPageStyle::SetPropertyValues_Impl (sw/source/core/unocore/unostyle.cxx:3014-3078)
        # drops Header*/Footer*/FirstIsShared writes while the region's SvxSetItem does not
        # exist, and turning a region on resets its sharing flags and size defaults.
        # Because getProperties() visits FirstIsShared and many Header*/Footer* attributes before
        # HeaderIsOn/FooterIsOn, enabling both regions first lets copy_direct_style_properties
        # apply every sharing switch and region attribute before _copy_page_regions copies text.
        for is_on_prop in ("HeaderIsOn", "FooterIsOn"):
            if _region_is_on(source, is_on_prop):
                clone.setPropertyValue(is_on_prop, True)
        copied, skipped = copy_direct_style_properties(source, clone)
        shapes_copied, skipped_shapes = _copy_page_regions(doc, source, clone)
    except Exception:
        try:
            if styles.hasByName(new_name):
                styles.removeByName(new_name)
        except Exception:
            log.warning(
                "page style clone: could not remove half-created '%s'", new_name, exc_info=True,
            )
        raise
    return {
        "properties_copied": len(copied),
        "skipped_properties": skipped,
        "shapes_copied": shapes_copied,
        "skipped_shapes": skipped_shapes,
    }


def get_page_style_properties(doc: Any, style_name: str = "Standard") -> dict[str, Any]:
    """Read dimensions, margins, and header/footer state of a Writer page style.

    Shared by ``page_get_style_properties`` and ``style_get_info(family=PageStyles)``.
    """
    style = _resolve_page_style_target(doc, style_name)
    if isinstance(style, dict):
        return style

    props: dict[str, Any] = {"style_name": style_name}
    for kwarg, uno_prop, converter in _PAGE_SET_SPECS:
        try:
            val = style.getPropertyValue(uno_prop)
        except Exception as exc:
            if kwarg in _OPTIONAL_PAGE_PROPS:
                log.debug("get_page_style_properties: %s unreadable: %s", uno_prop, exc)
                continue
            raise
        if converter is _mm_to_hmm:
            props[kwarg] = None if val is None else val / 100.0
        elif converter is _page_style_layout_to_uno:
            props[kwarg] = _page_style_layout_to_int(val)
        else:
            props[kwarg] = val
    return {"status": "ok", "properties": props}


# Shared omit-style sentence for page tools and header/footer image_insert.
OMITTED_PAGE_STYLE_DESCRIPTION = (
    "Omit to use Standard when a page uses it, otherwise the style of the first page."
)

_STYLE_PROPERTY = {
    "type": "string",
    "description": (
        "The name of the page style (see style_list(family='PageStyles')). "
        + OMITTED_PAGE_STYLE_DESCRIPTION
    ),
}


def _resolve_page_style_target(doc: Any, style_name: str) -> Any | dict[str, Any]:
    try:
        return resolve_page_style(doc, style_name)
    except ValueError as e:
        return make_tool_error(str(e))


def _resolve_text_columns(doc: Any, style_name: str) -> tuple[Any, Any] | dict[str, Any]:
    style = _resolve_page_style_target(doc, style_name)
    if isinstance(style, dict):
        return style
    text_columns = style.getPropertyValue("TextColumns")
    if not text_columns:
        return make_tool_error(f"TextColumns property not found on style '{style_name}'.")
    return style, text_columns


# LibreOffice's Columns dialog keeps per-column widths and gaps in fixed 99-slot
# arrays (sw/source/uibase/inc/column.hxx nMaxCols; SwColumnPage::Init in
# sw/source/ui/frmdlg/column.cxx fills one slot per column of the style). UNO
# accepts far more columns (SwFormatCol::PutValue caps at 0x3fff), so the column
# tools stop at 99 to keep a style the user can still open in that dialog.
MAX_TEXT_COLUMNS = 99


def column_layout_error(column_count: int, spacing_mm: float | None) -> dict[str, Any] | None:
    """INVALID_PARAM tool error when column_count is outside 1..MAX_TEXT_COLUMNS or
    spacing_mm is not None and not a finite number >= 0; None when both are usable."""
    if not (1 <= column_count <= MAX_TEXT_COLUMNS):
        return make_tool_error(
            f"column_count must be between 1 and {MAX_TEXT_COLUMNS}.",
            code="INVALID_PARAM",
            parameter="column_count",
        )
    if spacing_mm is not None and not (math.isfinite(spacing_mm) and spacing_mm >= 0):
        return make_tool_error(
            "spacing_mm must be a finite number >= 0.",
            code="INVALID_PARAM",
            parameter="spacing_mm",
        )
    return None


def resolve_column_spacing(cols: Any, column_count: int, spacing_mm: float | None) -> float | None:
    """Return the column gap in mm to apply, or None when *cols* is already at *column_count* and *spacing_mm* was omitted.

    ``apply_column_layout`` calls ``setColumnCount``, which resets widths to equal
    (``SvxXTextColumns::setColumnCount`` in ``svx/source/unodraw/SvxXTextColumns.cxx``)
    and writes one gap into every gap.
    """
    if spacing_mm is None and column_count == cols.getColumnCount():
        return None
    return column_spacing_mm(cols) if spacing_mm is None else spacing_mm


def column_spacing_mm(cols: Any) -> float:
    """Column gap in mm from *cols*'s inner margins, or AutomaticDistance when single-column."""
    if cols is None:
        return 0.0
    col_list = list(uno_read(lambda: cols.getColumns(), None) or ())
    if len(col_list) > 1:
        return (col_list[0].RightMargin + col_list[1].LeftMargin) / 100
    auto = uno_read(lambda: cols.getPropertyValue("AutomaticDistance"), 0)
    return (auto or 0) / 100


def _column_layout_matches(text_columns: Any, column_count: int, spacing_hmm: int) -> bool:
    """True when *text_columns* already matches the equal-width layout ``apply_column_layout`` writes."""
    current_count = text_columns.getColumnCount()
    if current_count == 0:
        # SwFormatCol::PutValue stores 0 columns for a single-column style (sw/source/core/layout/atrfrm.cxx:1250).
        return column_count == 1
    if current_count != column_count:
        return False
    cols = text_columns.getColumns()
    widths = [col.Width for col in cols]
    # SvxXTextColumns::setColumnCount adds the remainder to the last column (svx/source/unodraw/SvxXTextColumns.cxx).
    if max(widths) - min(widths) > column_count - 1:
        return False
    half_spacing = spacing_hmm // 2
    return all(
        _page_prop_equals(col.LeftMargin, 0 if i == 0 else half_spacing, True)
        and _page_prop_equals(col.RightMargin, 0 if i == column_count - 1 else half_spacing, True)
        for i, col in enumerate(cols)
    )


def apply_column_layout(text_columns: Any, column_count: int, spacing_hmm: int) -> None:
    """Set the column count and split spacing_hmm evenly into the inner margins (1/100 mm)."""
    text_columns.setColumnCount(column_count)
    cols = list(text_columns.getColumns())

    # Divide spacing between adjacent columns
    # Column 1 right margin gets half spacing, Column 2 left margin gets half, etc.
    # Multi-column layouts always rewrite inner margins to half spacing or zero so
    # spacing=0 clears stale gaps instead of leaving the previous column separation.
    if column_count > 1:
        half_spacing = spacing_hmm // 2
        for i in range(column_count - 1):
            cols[i].RightMargin = half_spacing
            cols[i + 1].LeftMargin = half_spacing

    text_columns.setColumns(tuple(cols))


class PageGetStyleProperties(ToolWriterPageBase):
    """Get dimensions, margins, and header/footer states of a page style."""

    name: str | None = "page_get_style_properties"
    description: str = "Get dimensions, margins, and header/footer states of a page style."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"style": _STYLE_PROPERTY}, "required": []}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return get_page_style_properties(ctx.doc, page_style_name_for_tool(ctx.doc, kwargs.get("style")))


class PageSetStyleProperties(ToolWriterPageBase):
    """Modify dimensions, margins, and header/footer toggles of a page style."""

    name: str | None = "page_set_style_properties"
    description: str = (
        "Modify dimensions, margins, and header/footer toggles of a page style. "
        "header_is_on=false / footer_is_on=false refuse if that region still has "
        "text, fields, images, or tables — clear with page_set_header_footer_text "
        "first, then disable. Enabling (true) is always allowed. No force-off. "
        "Header/footer heights, body distances, and sharing flags apply only while "
        "that region is on (first_is_shared while either is on)."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": _STYLE_PROPERTY,
            "width_mm": {"type": "number", "description": "New width in mm."},
            "height_mm": {"type": "number", "description": "New height in mm."},
            "is_landscape": {"type": "boolean", "description": "Sets the IsLandscape flag only. Does not change Width or Height unless width_mm and height_mm are also passed. Landscape A4 is width_mm 297 and height_mm 210."},
            "left_margin_mm": {"type": "number", "description": "Left margin in mm."},
            "right_margin_mm": {"type": "number", "description": "Right margin in mm."},
            "top_margin_mm": {"type": "number", "description": "Top margin in mm."},
            "bottom_margin_mm": {"type": "number", "description": "Bottom margin in mm."},
            "gutter_margin_mm": {"type": "number", "description": "Gutter margin in mm (for binding)."},
            "header_is_on": {
                "type": "boolean",
                "description": (
                    "Enable the header, or disable it when empty. false refuses while "
                    "any header region still holds text, fields, images, or tables — "
                    "clear with page_set_header_footer_text first (LibreOffice asks "
                    "before deleting header contents)."
                ),
            },
            "footer_is_on": {
                "type": "boolean",
                "description": (
                    "Enable the footer, or disable it when empty. false refuses while "
                    "any footer region still holds text, fields, images, or tables — "
                    "clear with page_set_header_footer_text first."
                ),
            },
            "header_is_shared": {"type": "boolean", "description": "Share header between left/right pages."},
            "footer_is_shared": {"type": "boolean", "description": "Share footer between left/right pages."},
            "first_is_shared": {"type": "boolean", "description": (
                "Share the header/footer with the first page. Set false for a 'different first page' "
                "letterhead; its content then lives in the header_first / footer_first regions.")},
            "header_height_mm": {"type": "number", "description": "Absolute header height in mm."},
            "footer_height_mm": {"type": "number", "description": "Absolute footer height in mm."},
            "header_body_distance_mm": {"type": "number", "description": "Spacing from header to body in mm."},
            "footer_body_distance_mm": {"type": "number", "description": "Spacing from footer to body in mm."},
            "back_color": color_param("Page background color (hex: #FF0000 or name: yellow). -1 or 'transparent' for no fill."),
            "back_transparent": {"type": "boolean", "description": "Make background transparent."},
            "numbering_type": {
                "type": "integer",
                "description": f"com.sun.star.style.NumberingType short ({', '.join(f'{k}={PAGE_NUMBER_NUMBERING_TYPE_NAMES[k]}' for k in (0, 1, 2, 3, 4))}).",
            },
            "footnote_height_mm": {"type": "number", "description": "Max footnote area height in mm."},
            "register_paragraph_style": {"type": "string", "description": "Register true reference style."},
            "page_style_layout": {"type": "integer", "description": "0=ALL, 1=LEFT, 2=RIGHT, 3=MIRRORED"},
        },
        "required": [],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        style_name = page_style_name_for_tool(doc, kwargs.get("style"))
        style = _resolve_page_style_target(doc, style_name)
        if isinstance(style, dict):
            return style

        # Turning a header/footer off deletes its content. Refuse while
        # content remains (same idea as LO's delete-header prompt); clear
        # with page_set_header_footer_text(content='') first, then turn off.
        blocked = _disable_blocked_by_content(doc, style, kwargs)
        if blocked:
            return self._tool_error(blocked)

        skipped_disabled, disabled_warnings = _disabled_region_warnings(style, style_name, kwargs)
        if skipped_disabled and skipped_disabled == {kwarg for kwarg, _uno, _conv in _PAGE_SET_SPECS if kwarg in kwargs}:
            return self._tool_error(" ".join(disabled_warnings) + " Nothing was changed.")

        # type/enum checks are done by the tool schema in ToolRegistry
        # Convert before any UNO write. _mm_to_hmm, _page_style_layout_to_uno and
        # _page_color_to_uno still raise on negatives, layouts outside 0..3 and strings that are not colors; execute_safe codes that.
        pending: list[tuple[str, str, Any, bool]] = []
        has_landscape = False
        landscape_val: Any = None

        for kwarg, uno_prop, converter in _PAGE_SET_SPECS:
            if kwarg not in kwargs or kwarg in skipped_disabled:
                continue
            val = kwargs[kwarg]
            converted = converter(val) if converter else val
            if kwarg == "is_landscape":
                has_landscape = True
                landscape_val = converted
            else:
                pending.append((kwarg.removesuffix("_mm"), uno_prop, converted, converter is _mm_to_hmm))

        updated: list[str] = []
        undo_before = undo_titles(doc)

        def fail(label: str, exc: Exception) -> dict[str, Any]:
            prefix = f"Failed to set {label} on page style '{style_name}': {exc}. "
            suffix = "Nothing was changed." if not updated else f"Earlier properties ({', '.join(updated)}) stay applied."
            err = self._tool_error(
                prefix + suffix,
                top_level={"style_name": style_name, "updated": updated, "failed": {label: str(exc)}},
            )
            return flag_page_style_undo_cleared(err, doc, undo_before)

        # is_landscape is applied first. If width/height were not passed, restore
        # the snapshotted dimensions so the setter doesn't swap them silently.
        if has_landscape:
            try:
                if style.getPropertyValue("IsLandscape") != landscape_val:
                    w_snap = style.getPropertyValue("Width")
                    h_snap = style.getPropertyValue("Height")
                    style.setPropertyValue("IsLandscape", landscape_val)
                    if "width_mm" not in kwargs:
                        style.setPropertyValue("Width", w_snap)
                    if "height_mm" not in kwargs:
                        style.setPropertyValue("Height", h_snap)
                    updated.append("is_landscape")
            except Exception as e:
                if is_disposal(e):
                    raise
                return fail("is_landscape", e)

        # Write remaining properties in spec order, stopping at first failure.
        # Skip equal values because every page-style write empties the undo stack
        # (see set_header_footer_auto_height).
        for label, uno_prop, val, is_mm in pending:
            try:
                if _page_prop_equals(style.getPropertyValue(uno_prop), val, is_mm):
                    continue
                style.setPropertyValue(uno_prop, val)
                updated.append(label)
            except Exception as e:
                if is_disposal(e):
                    raise
                return fail(label, e)

        result: dict[str, Any] = {"status": "ok", "style_name": style_name, "updated": updated}
        if disabled_warnings:
            append_warnings(result, disabled_warnings)
        if updated:
            flag_style_unreviewed(result, ctx.doc)
        return flag_page_style_undo_cleared(result, doc, undo_before)


class PageGetHeaderFooterText(ToolWriterPageBase):
    """Get a page-style header or footer as HTML (same export as the body)."""

    name: str | None = "page_get_header_footer_text"
    description: str = (
        "Get this page-style header or footer as HTML so you can edit structure "
        "(fields, tables, logos) and send it back to page_set_header_footer_text. "
        "Uses the same XHTML export as get_content, pointed at the region's "
        "XText. Also lists images, fields, and paragraph_count so structure is visible "
        "without parsing the HTML. Use header_first / footer_first when first_is_shared is false."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": _STYLE_PROPERTY,
            "region": enum_param(
                list(REGION_PROPS),
                (
                    "Which region to read. 'header'/'footer' are the shared ones. Use the "
                    "'_first' variants for a 'different first page' letterhead and the '_left' "
                    "variants when left/right pages differ (see first_is_shared / header_is_shared "
                    "in page_get_style_properties)."
                ),
            ),
            "include_images": {
                "type": "boolean",
                "default": True,
                "description": (
                    "Include embedded logo/image bytes in the HTML. "
                    "Headers are small; omitting images would hide the letterhead the "
                    "caller is about to edit."),
            },
        },
        "required": ["region"],
    }

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        style_name = page_style_name_for_tool(ctx.doc, kwargs.get("style"))
        region = kwargs["region"]
        include_images = kwargs["include_images"]

        style = _resolve_page_style_target(ctx.doc, style_name)
        if isinstance(style, dict):
            return style

        _is_on_prop, text_prop = REGION_PROPS[region]
        is_on, auto_height = header_footer_layout(style, region)
        # While a region is off its text property is None (turning it off
        # deleted the content). Still export if a text object is present.
        text_obj = uno_read(lambda: style.getPropertyValue(text_prop), None)
        content = ""
        if text_obj is not None:
            content = xtext_to_content(
                text_obj, ctx.doc, ctx.ctx,
                include_images=include_images,
            )
        result: dict[str, Any] = {
            "status": "ok",
            "style_name": style_name,
            "region": region,
            "content": content,
            "is_on": is_on,
            "format": "html",
        }
        attach_unused_page_style_note(ctx.doc, style_name, result)
        if text_obj is not None:
            # Extras only; an unreadable walk reports no fields or images rather than failing the read.
            scan = uno_read(lambda: _scan_region_content(ctx.doc, text_obj), _empty_scan())
            result["paragraph_count"] = scan["paragraph_count"]
            if scan["fields"]:
                result["fields"] = scan["fields"]
            if scan["images"]:
                result["images"] = scan["images"]
            if scan.get("warning"):
                result["warning"] = scan["warning"]
        if auto_height is not None:
            result["auto_height"] = auto_height
        height_hmm = uno_read(lambda: style.getPropertyValue(_height_props(region)[2]), None)
        if height_hmm is not None:
            result["height_mm"] = round(height_hmm / 100.0, 1)
        return result


class PageSetHeaderFooterText(ToolWriterPageBase):
    """Replace a page-style header or footer with HTML (same import as the body)."""

    name: str | None = "page_set_header_footer_text"
    description: str = (
        "Replace this page-style header or footer with HTML so logos, tables, and "
        "page-number fields survive — the same StarWriter import as apply_content, "
        "pointed at the region's XText. Call page_get_header_footer_text first and edit "
        "that HTML. Enables a shared header/footer if it is off. Pass auto_height=true so a taller "
        "letterhead grows instead of overlapping the body. data-lo-style and data-lo-para "
        "from the read are applied as in a full_document write; properties that were not "
        "applied come back in warnings. Plain text is wrapped as a "
        "paragraph and still goes through import. A _first or _left region that is off or "
        "mirrors the shared header or footer is skipped; edit header/footer, or call "
        "page_set_style_properties with header_is_on=true (or footer_is_on=true) and its "
        "sharing flag false (first_is_shared, header_is_shared, or footer_is_shared) together. "
        "Watermarks, frames and shapes the HTML does not show stay in place; content='' removes them. "
        "With Track Changes off, a table with the same rows and columns keeps its borders, width and "
        "column widths (new backgrounds, visible borders, relative % widths, table centring, "
        "non-left cell alignments, top/bottom cell valign, and repeating <thead> headers in the HTML "
        "are applied, while border removal, column widths, fixed table widths, align='left', and "
        "valign='middle' in the HTML are not); a different shape or number of formatted tables, or a "
        "table with a nested table or value/formula cells, is refused. "
        "To change one substring and leave fields and floating graphics alone, use "
        "page_replace_header_footer_text."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": _STYLE_PROPERTY,
            "region": enum_param(
                list(REGION_PROPS),
                (
                    "Which region to set. 'header'/'footer' are the shared ones; '_first' targets a "
                    "'different first page' letterhead and '_left' the left-hand pages."
                ),
            ),
            "content": {
                "type": "string",
                "description": (
                    "HTML (or plain text) to put in the region. Prefer the HTML returned by "
                    "page_get_header_footer_text so fields are <span title=\"page-number\"/> "
                    "and images are <img> — those round-trip."),
            },
            "auto_height": {
                "type": "boolean",
                "description": (
                    "Let the region grow with its content so taller content is not clipped "
                    "and does not overlap the body. Left unchanged when omitted."
                ),
            },
        },
        "required": ["region", "content"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        style_name = page_style_name_for_tool(ctx.doc, kwargs.get("style"))
        region = kwargs["region"]
        content = kwargs["content"]

        style = _resolve_page_style_target(ctx.doc, style_name)
        if isinstance(style, dict):
            return style

        # Refuse before touching the page style: enabling turns sharing on, so an off
        # or mirrored first/left region would land in the shared header or footer.
        if write_lands_in_shared(style, region):
            return _mirrored_region_skip(style_name, region)

        is_on_prop, text_prop = REGION_PROPS[region]
        before = header_footer_layout(style, region)
        was_on = before[0]

        auto_height = kwargs.get("auto_height")

        # Clearing a region that is already off would only turn it on and empty undo
        # (set_header_footer_auto_height); leave the page style and undo stack alone.
        if not was_on and not content.strip() and auto_height is None:
            return {
                "status": "ok",
                "style_name": style_name,
                "region": region,
                "updated": False,
                "format": "html",
            }

        # A refused write must not touch the page style first: every page-style write empties the
        # document's undo stack (set_header_footer_auto_height), and the rollback cannot restore it.
        try:
            raise_if_unrestorable_field_spans(content)
        except ToolExecutionError as e:
            return format_error_payload(e)

        undo_before = undo_titles(ctx.doc)
        try:
            # Write only when off: every page-style write empties the undo stack (set_header_footer_auto_height).
            undo_cleared = not was_on
            if undo_cleared:
                style.setPropertyValue(is_on_prop, True)

            text_obj = style.getPropertyValue(text_prop)
            if not text_obj:
                raise RuntimeError(f"Could not retrieve text object for {region} on style '{style_name}'.")
            # Only the field walk is needed here; it fills *scan* in place, so fields found before
            # a read failure still produce the warning below.
            scan = _empty_scan()
            uno_read(
                lambda: _scan_xtext(ctx.doc, text_obj, TrackedDeletions(ctx.doc).state_at(text_obj), scan, []),
                0,
            )
            lost = scan["unrestorable_fields"]

            def write() -> WriteReport:
                raise_if_pending_changes_untracked(
                    ctx.doc,
                    text_obj,
                    rewrite="rewriting the header or footer",
                    advice=(
                        "To change one piece of it, use page_replace_header_footer_text, which leaves tracked changes alone. "
                        "To rewrite all of it, ask the user to turn on Track Changes or the record/wait review mode first, or to resolve those changes."
                    ),
                )
                return replace_xtext_with_html(text_obj, content, model=ctx.doc)

            report, recording = record_write(ctx.doc, ctx.ctx, write)
            # auto_height is written last: a page-style write empties the undo stack, and the
            # content write above can still refuse.
            if auto_height is not None and set_header_footer_auto_height(style, region, auto_height):
                undo_cleared = True
            after = header_footer_layout(style, region)
            result: dict[str, Any] = {
                "status": "ok",
                "style_name": style_name,
                "region": region,
                "updated": True,
                "format": "html",
            }
            if auto_height is not None:
                result["auto_height"] = auto_height
            # Enabling the region or changing auto_height is a page-style layout change;
            # the text rewrite itself is recorded by Writer when recording is active.
            if before != after:
                flag_style_unreviewed(result, ctx.doc)
            flag_page_style_undo_cleared(result, ctx.doc, undo_before, cleared=undo_cleared)
            res = attach_write_report(result, report)
            # Kept non-spec spans were refused above. User and GetReference fields whose shown
            # text survived are restored after import; remaining lost fields are a dropped span
            # or a field XHTML still exports without a span (Input, conditional-text).
            if lost and content.strip() and not recording:
                remaining = Counter(report.restored_flat_fields)
                still: list[dict[str, Any]] = []
                for field in lost:
                    key = (field.get("presentation"), field.get("content"))
                    if remaining[key]:
                        remaining[key] -= 1
                    else:
                        still.append(field)
                lost = still
            if lost and content.strip():
                names = "; ".join(
                    f"'{f['presentation']}' ({f['content'].strip()})"
                    if (f["presentation"] or f["content"].strip())
                    else "an unreadable field"
                    for f in lost
                )
                append_warnings(
                    res,
                    [
                        {
                            "code": "FIELD_NOT_RESTORED",
                            "message": (
                                f"This write cannot recreate {len(lost)} field(s) the {region} held: "
                                f"{names}. They are now plain text where the content kept their text; "
                                "elsewhere they are gone. To change text and keep those fields, use "
                                "page_replace_header_footer_text."
                            ),
                        }
                    ],
                )
            if not attach_unused_page_style_note(ctx.doc, style_name, res):
                others: list[str] = uno_read(lambda: _other_page_styles_in_use(ctx.doc, style_name), [])
                if others:
                    res["note"] = (
                        f"Only page style '{style_name}' was changed. Other page styles in use, not updated: "
                        + ", ".join(f"'{name}'" for name in others)
                        + "."
                    )
            if recording:
                flag_tracked(res)
            return res
        except Exception as e:
            if is_disposal(e):
                raise
            # A failed write turns a region that was off back off.
            if not was_on:
                best_effort(
                    lambda: style.setPropertyValue(is_on_prop, False),
                    "page_set_header_footer_text: rollback %s failed" % is_on_prop,
                )
            return page_style_error(
                e,
                f"Error writing to {region} text on page style '{style_name}'",
                ctx.doc,
                undo_before,
            )


# One \x01 per field and per struck character: a field shows digits the reader sees, and
# struck text must not match. doc.findFirst is the wrong tool here too: it hits the body
# first, and it cannot see a header on a page style no page uses.
_OPAQUE_CURSOR_STEP = "\x01"


def _paragraph_runs(para: Any, state: DeletionState) -> list[tuple[Any, str]] | None:
    """Return ``(portion, text)`` runs for one paragraph, masking fields and struck text. None when unreadable."""
    portions = uno_read(para.createEnumeration, None)
    if portions is None:
        return None
    runs: list[tuple[Any, str]] = []
    seen = 0
    for portion, kind in iter_portions(portions):
        if seen >= _SCAN_PORTION_LIMIT:
            log.warning("%s", walk_cap_warning("text portions", seen, _SCAN_PORTION_LIMIT))
            state.in_delete = False
            return runs
        seen += 1
        if kind == "Redline":
            state.apply_marker(portion)
            continue
        if kind in (None, "TextField"):
            text = _OPAQUE_CURSOR_STEP
        else:
            text = uno_read(portion.getString, "")
        runs.append((portion, _OPAQUE_CURSOR_STEP * len(text) if state.in_delete else text))
    return runs


def _fold(a: str, b: str, case_sensitive: bool) -> tuple[str, str]:
    if case_sensitive or len(a.lower()) != len(a) or len(b.lower()) != len(b):
        return a, b
    return a.lower(), b.lower()


def _match_offsets(hay: str, needle: str, case_sensitive: bool) -> list[int]:
    """Non-overlapping start indexes of *needle* in *hay*.

    Case-insensitive search uses lower() only when that does not change length,
    so the index still matches goRight. A length-changing fold falls back to
    an exact match.
    """
    if not needle:
        return []
    src, pat = _fold(hay, needle, case_sensitive)
    step = len(needle)
    hits: list[int] = []
    start = 0
    while True:
        found = src.find(pat, start)
        if found < 0:
            break
        hits.append(found)
        start = found + step
    return hits


def _find_region_matches(
    doc: Any, text_obj: Any, needle: str, case_sensitive: bool
) -> tuple[list[tuple[Any, int]], list[str]]:
    """Return ``(portion, offset_in_portion)`` hits and any walk-cap notes.

    The offset counts inside the Text portion holding the match's first character. A match may
    span portions (mixed bold). It does not span a paragraph break, and skips struck text.
    ``iter_xtext_paragraphs`` walks table cells in reading order, including nested tables, so
    ``occurrence`` and ``all_matches`` count those matches with the region's own paragraphs.
    """
    hits: list[tuple[Any, int]] = []
    notes: list[str] = []
    state = TrackedDeletions(doc).state_at(text_obj)
    seen = 0
    for para, para_state in iter_xtext_paragraphs(text_obj, state):
        if seen >= _SCAN_PARA_LIMIT:
            msg = walk_cap_warning("paragraphs", seen, _SCAN_PARA_LIMIT)
            log.warning("%s", msg)
            notes.append(msg)
            break
        seen += 1
        runs = _paragraph_runs(para, para_state)
        if runs is None:
            continue
        hay = "".join(text for _p, text in runs)
        for offset in _match_offsets(hay, needle, case_sensitive):
            rem = offset
            for portion, text in runs:
                if rem < len(text):
                    hits.append((portion, rem))
                    break
                rem -= len(text)
    return hits, notes


def _grow_cursor(cursor: Any, offset: int, length: int) -> bool:
    """Advance and expand the cursor. False when either goRight cannot land."""
    # goRight is counted from the portion start, so fields, images and control marks earlier in
    # the paragraph do not shift it. `is False`: a mock goRight() is truthy and must not abort.
    if offset and cursor.goRight(offset, False) is False:
        return False
    if cursor.goRight(length, True) is False:
        return False
    return True


def _cursor_for_match(portion: Any, offset: int, length: int) -> Any | None:
    """Collapsed cursor grown to the match. None when goRight cannot land there."""
    # SwXTextPortion::getText returns the parent XText the portion was built with
    # (sw/source/core/unocore/unoport.cxx:143).
    cursor = uno_read(lambda: portion.getText().createTextCursorByRange(portion.getStart()), None)
    if cursor is None or not uno_read(lambda: _grow_cursor(cursor, offset, length), False):
        return None
    return cursor


def _point_before(text: Any, left: Any, right: Any) -> bool:
    """True when *left* starts before *right* (compareRegionStarts == 1)."""
    return uno_read(lambda: text.compareRegionStarts(left, right) == 1, False)


def _anchor_point_in_match(text: Any, anchor: Any, cursor: Any) -> bool:
    """True when a collapsed anchor's start lies inside [cursor.start, cursor.end)."""
    points = uno_read(lambda: (anchor.getStart(), cursor.getStart(), cursor.getEnd()), None)
    if points is None:
        return False
    a_start, m_start, m_end = points
    return not _point_before(text, a_start, m_start) and _point_before(text, a_start, m_end)


def _character_anchor_in_matches(doc: Any, text_obj: Any, cursors: list[Any]) -> str | None:
    """Name of an AT_CHARACTER shape whose anchor lies inside a match, if any.

    Replacing footer text leaves an AT_PARAGRAPH graphic and its
    HyperLinkURL alone. An AT_CHARACTER anchor sits in the text range, so
    a replace there can drop the image. Refuse before writing. An unreadable
    draw page raises, so the refuse fails closed; nothing has been written yet.
    """
    for shape, anchor in region_shapes(doc, text_obj)[0]:
        if uno_read(lambda: shape.getPropertyValue("AnchorType"), None) != AT_CHARACTER:
            continue
        for cursor in cursors:
            # A cell match lives on the cell's XText. SwXText::ComparePositions
            # (sw/source/core/unocore/unotext.cxx) throws when a range is not in this text.
            if _anchor_point_in_match(cursor.getText(), anchor, cursor):
                return shape_name(shape)
    return None


def _apply_match_cursors(
    session: EditReviewSession,
    doc: Any,
    text_obj: Any,
    cursors: list[Any],
    new_text: str,
    uno_ctx: Any,
) -> tuple[int, int, write_report.FormattingOutcome]:
    """Replace from the last match backward. Returns (fields, shapes, formatting outcome).

    Runs inside *session*, as one undo step. Each match is written by the body's
    ``record_preserve_replace``, which narrows the write to the changed words so unchanged
    words keep their formatting and links, and records its own change.
    An unrecorded replace over another author's pending insertion raises before anything is written.
    While recording, a cell match over another author's pending table or row insertion raises
    ``CELL_IN_PENDING_INSERTION`` before anything is written.
    A cell edit recalculates Writer table formulas that read that cell, including on Undo and Redo.
    A locked undo manager raises ``UNDO_UNAVAILABLE`` before anything is written.
    A failed replace rolls back and raises ToolExecutionError with the replace's own code
    (such as ``OBJECT_IN_REPLACE_RANGE``) or the undo layer's code.
    A failed before-scan raises before anything is written; a failed after-scan
    is a mutate error and rolls back.
    """
    if not is_recording_changes(doc):
        for code in unrecorded_replace_refusals(doc, TrackedDeletions(doc), cursors):
            if code is not None:
                raise ToolExecutionError(UNRECORDED_REFUSAL_MESSAGES[code], code=code)
    elif in_cells := [c for c in cursors if not uno_same(c.getText(), text_obj)]:
        # Another author's deletion stacked on a pending table or row insertion splits that
        # Insert, so Reject All would keep an empty table or row
        # (SwTableLine::UpdateTextChangesOnly, sw/source/core/table/swtable.cxx).
        author = review_authors.office_author(uno_ctx)
        for cursor in in_cells:
            refuse_edit_over_pending_insertion(doc, cursor, author)
    before = _scan_region_content(doc, text_obj)
    after_box: list[dict[str, Any]] = [before]
    report = write_report.WriteReport(formatting=write_report.FORMATTING_UNCHANGED)
    title = next_agent_edit_undo_title()

    def mutate() -> None:
        with TableFormulaRefresh(doc) as refresh:
            for cursor in reversed(cursors):
                # A match never leaves one paragraph, so it cannot span a nested table in the host cell.
                in_cell = not uno_same(cursor.getText(), text_obj)
                report.note_formatting(
                    record_preserve_replace(
                        session,
                        doc,
                        cursor,
                        new_text,
                        session.enabled,
                        allow_host_cell=True,
                        before_write=refresh.before_write if in_cell else None,
                    )
                )
        after = _scan_region_content(doc, text_obj)
        after_box[0] = after
        if len(after["fields"]) < len(before["fields"]) or len(after["images"]) < len(before["images"]):
            raise RuntimeError("the replace removed a field or graphic")

    # session=session: a rollback also drops the review records of the matches already written.
    outcome = commit_or_rollback(doc, title, mutate, what="this header or footer replace", session=session)
    mut_exc = outcome.mutate_error
    if isinstance(mut_exc, ToolExecutionError):
        raise mut_exc
    if mut_exc is not None:
        raise ToolExecutionError(str(mut_exc)) from mut_exc
    outcome.raise_failure()
    after = after_box[0]
    return len(after["fields"]), len(after["images"]), report.formatting


class PageReplaceHeaderFooterText(ToolWriterPageBase):
    """Replace one substring in a header or footer without rewriting the region."""

    name: str | None = "page_replace_header_footer_text"
    description: str = (
        "Replace one substring in this page-style header or footer. Leaves page-number "
        "fields and floating graphics in place. One old_content/content pair per call — "
        "call again for a second change, the same way apply_content search-replace "
        "does. Does not turn the region on and does not rewrite it; use "
        "page_set_header_footer_text for a full HTML replacement. A region that only mirrors "
        "the shared header or footer is skipped. Refuses when an image is anchored to a "
        "character inside the match, or when the edit would delete a bookmark or cut across "
        "a reference mark."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": _STYLE_PROPERTY,
            "region": enum_param(
                list(REGION_PROPS),
                (
                    "Which region to edit. 'header'/'footer' are the shared ones. "
                    "'_first' and '_left' are skipped when they only mirror the shared region."
                ),
            ),
            "old_content": {
                "type": "string",
                "description": "Exact substring to find in the region's text. Does not match inside a field.",
            },
            "content": {
                "type": "string",
                "description": "Text to write in place of old_content. Empty deletes the match.",
            },
            "case_sensitive": {
                "type": "boolean",
                "description": LADDER_CASE_SENSITIVE_DESCRIPTION,
            },
            "occurrence": {
                "type": "integer",
                "minimum": 0,
                "description": "0-based match to replace (default 0). Cannot be combined with all_matches=true.",
            },
            "all_matches": {
                "type": "boolean",
                "default": False,
                "description": "Replace every match. Cannot be combined with occurrence.",
            },
        },
        "required": ["region", "old_content", "content"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        style_name = page_style_name_for_tool(ctx.doc, kwargs.get("style"))
        region = kwargs["region"]
        old_content = kwargs["old_content"]
        new_text = kwargs["content"]
        if old_content == "":
            return self._tool_error("old_content must be a non-empty string.")
        if _OPAQUE_CURSOR_STEP in old_content:
            return self._tool_error("old_content cannot include a field.")
        explicit = explicit_case_sensitive(kwargs.get("case_sensitive"))
        all_matches = kwargs["all_matches"]
        raw_occurrence = kwargs.get("occurrence")
        if all_matches and raw_occurrence is not None:
            return self._tool_error("occurrence cannot be combined with all_matches=true.")
        parsed, err = parse_non_negative_int(raw_occurrence)
        if err:
            return self._tool_error(err)
        occurrence = 0 if parsed is None else parsed

        style = _resolve_page_style_target(ctx.doc, style_name)
        if isinstance(style, dict):
            return style

        # A shared mirror is the same text as header/footer. Editing it would
        # surprise the caller who asked for the first or left page only.
        if region_mirrors_shared(style, region):
            return _mirrored_region_skip(style_name, region)

        is_on_prop, text_prop = REGION_PROPS[region]
        if not _region_is_on(style, is_on_prop):
            region_off = self._tool_error(
                "The %s is off on page style '%s'. Turn it on before replacing text."
                % (region, style_name)
            )
            attach_unused_page_style_note(ctx.doc, style_name, region_off)
            return region_off
        text_obj = uno_read(lambda: style.getPropertyValue(text_prop), None)
        if text_obj is None:
            return self._tool_error(
                "Could not retrieve text object for %s on style '%s'." % (region, style_name)
            )

        cs = False
        hits: list[tuple[Any, int]] = []
        notes: list[str] = []
        for cs in case_ladder(explicit):
            hits, notes = _find_region_matches(ctx.doc, text_obj, old_content, cs)
            if hits:
                break
        res = self._replace_in_region_text(
            ctx, style_name, region, text_obj, old_content, new_text, occurrence, all_matches, cs, hits, notes
        )
        res.update(MatchMode(cs, False).result_fields())
        attach_unused_page_style_note(ctx.doc, style_name, res)
        return res

    def _replace_in_region_text(
        self,
        ctx: ToolContext,
        style_name: str,
        region: str,
        text_obj: Any,
        old_content: str,
        new_text: str,
        occurrence: int,
        all_matches: bool,
        case_sensitive: bool,
        hits: list[tuple[Any, int]],
        notes: list[str],
    ) -> dict[str, Any]:
        doc = ctx.doc
        if not hits:
            message = "'%s' was not found in the %s of page style '%s'." % (old_content, region, style_name)
            if notes:
                message = "%s %s" % (message, notes[0])
            return self._tool_error(message)
        if all_matches:
            chosen = hits
        elif occurrence >= len(hits):
            return self._tool_error(
                "'%s' has %d match(es) in the %s; occurrence %d is past the end. Nothing was changed."
                % (old_content, len(hits), region, occurrence)
            )
        else:
            chosen = [hits[occurrence]]

        cursors: list[Any] = []
        locks: list[EditLock] = []
        for portion, offset in chosen:
            # A header cursor steps past a table, never into a cell (`SwUnoCursor::IsSelOvr`,
            # `sw/source/core/unocore/unocrsr.cxx`), so the match is selected on the portion's own XText.
            cursor = _cursor_for_match(portion, offset, len(old_content))
            if cursor is None:
                return self._tool_error(
                    "Could not select '%s' in the %s. Nothing was changed." % (old_content, region)
                )
            selected = uno_read(cursor.getString, None)
            # Refuse a match crossing a control edge, where goRight also steps over the
            # control's hidden mark characters.
            if not isinstance(selected, str) or (pair := _fold(selected, old_content, case_sensitive))[0] != pair[1]:
                return self._tool_error(
                    "The match for '%s' did not line up with the text (a field or control may sit inside it). "
                    "Nothing was changed." % old_content
                )
            match_text = cursor.getText()
            if not uno_same(match_text, text_obj):
                lock = edit_lock(doc, cursor, replacing=True)
                if lock is None and is_value_or_formula_cell(match_text):
                    # An in-place text replace leaves the stored number or formula, so an .odt
                    # reload would restore the old value. table_set_cell rewrites those cells.
                    cell_name = str(match_text.CellName)
                    table_name = str(cursor.getPropertyValue("TextTable").getName())
                    subject = "%s of table '%s'" % (cell_name, table_name)
                    lock = EditLock(
                        "VALUE_OR_FORMULA_CELL",
                        subject,
                        "Cell %s holds a number or formula, so replacing the displayed text would leave "
                        "the stored value unchanged. Nothing was changed. Use table_set_cell to edit "
                        "number and formula cells. While Track Changes is on, table_set_cell refuses "
                        "these cells too; tell the user." % subject,
                    )
                if lock is not None:
                    locks.append(lock)
                    continue
            cursors.append(cursor)
        if not cursors:
            return self._tool_error(locks[0].message, code=locks[0].code)

        blocked = _character_anchor_in_matches(doc, text_obj, cursors)
        if blocked:
            return self._tool_error(
                "An image (%s) is anchored to a character inside '%s', so replacing it would drop "
                "the image. Nothing was changed." % (blocked, old_content)
            )

        try:
            (fields_preserved, shapes_preserved, formatting), recording = run_in_review_session(
                doc,
                ctx.ctx,
                lambda session: _apply_match_cursors(session, doc, text_obj, cursors, new_text, ctx.ctx),
            )
        except ToolExecutionError as e:
            return self._tool_error(
                "Could not replace '%s' in the %s: %s" % (old_content, region, e), code=e.code
            )
        result: dict[str, Any] = {
            "status": "ok",
            "style": style_name,
            "style_name": style_name,
            "region": region,
            "replaced_count": len(cursors),
            "fields_preserved": fields_preserved,
            "shapes_preserved": shapes_preserved,
        }
        if notes:
            result["warning"] = notes[0]
        if formatting == write_report.FORMATTING_UNCHANGED:
            result.update(replaced_count=0, message=write_report.NO_CHANGE_MESSAGE)
            append_locked_matches_note(result, locks)
            return result
        if locks:
            # append_locked_matches_note only appends; Track Changes off leaves this result without a message.
            result["message"] = "Replaced %d match(es)." % len(cursors)
        write_report.apply_formatting_outcome(result, formatting)
        append_locked_matches_note(result, locks)
        if recording:
            flag_tracked(result)
        return result


class PageGetColumns(ToolWriterPageBase):
    """Get the column layout for a page style."""

    name: str | None = "page_get_columns"
    description: str = "Get the column layout for a page style. Column widths are relative weights, not millimetres. Margins are millimetres."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"style": _STYLE_PROPERTY}, "required": []}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        style_name = page_style_name_for_tool(ctx.doc, kwargs.get("style"))
        target = _resolve_text_columns(ctx.doc, style_name)
        if isinstance(target, dict):
            return target
        _style, text_columns = target

        column_count = text_columns.getColumnCount()
        cols = text_columns.getColumns()

        columns_data = []
        for col in cols:
            columns_data.append({
                "width": col.Width,
                "width_unit": "relative",
                "left_margin_mm": col.LeftMargin / 100.0,
                "right_margin_mm": col.RightMargin / 100.0,
            })

        return {"status": "ok", "style": style_name, "style_name": style_name, "column_count": column_count, "columns": columns_data}


class PageSetColumns(ToolWriterPageBase):
    """Set the number of columns and spacing for a page style."""

    name: str | None = "page_set_columns"
    description: str = "Set the number of columns and spacing for a page style."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "style": _STYLE_PROPERTY,
            "column_count": {"type": "integer", "description": "Number of columns (1-99)."},
            "spacing_mm": {
                "type": "number",
                "description": "Spacing between columns in mm. Omit to keep the current column gap.",
            },
        },
        "required": ["column_count"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        style_name = page_style_name_for_tool(ctx.doc, kwargs.get("style"))
        column_count: int = kwargs["column_count"]
        spacing_mm = kwargs.get("spacing_mm")

        err = column_layout_error(column_count, spacing_mm)
        if err is not None:
            return err

        target = _resolve_text_columns(ctx.doc, style_name)
        if isinstance(target, dict):
            return target
        style, text_columns = target

        effective_spacing_mm = resolve_column_spacing(text_columns, column_count, spacing_mm)
        result: dict[str, Any] = {
            "status": "ok",
            "style_name": style_name,
            "column_count": column_count,
            "spacing_mm": (
                column_spacing_mm(text_columns)
                if effective_spacing_mm is None
                else effective_spacing_mm
            ),
        }
        if effective_spacing_mm is None:
            return result
        spacing_hmm = _mm_to_hmm(effective_spacing_mm)
        # Any page-style write empties the undo stack, so skip it when nothing would change.
        if _column_layout_matches(text_columns, column_count, spacing_hmm):
            return result

        undo_before = undo_titles(ctx.doc)
        apply_column_layout(text_columns, column_count, spacing_hmm)
        style.setPropertyValue("TextColumns", text_columns)

        flag_style_unreviewed(result, ctx.doc)
        return flag_page_style_undo_cleared(result, ctx.doc, undo_before)


def _page_break_style_request(doc: Any, kwargs: dict[str, Any]) -> tuple[str | None, int | None]:
    """Return (resolved page style or None, restart offset or None).

    Does not modify the document. Unknown page_style raises the ValueError
    from resolve_page_style. PageNumberOffset is a short, so values above
    32767 are rejected here, before BreakType is set.
    """
    restart = kwargs.get("restart_page_number")
    style_name = kwargs.get("page_style")

    if restart is not None:
        if not 1 <= restart <= 32767:
            raise ValueError("restart_page_number must be an integer from 1 to 32767.")
        if not style_name:
            raise ValueError("restart_page_number requires page_style.")

    if style_name is None:
        return None, None

    resolve_page_style(doc, style_name)
    return style_name, restart


def _table_behind(doc: Any, text: Any, position: Any) -> Any | None:
    """The first live table behind the paragraph of *text* that holds *position*, else None.

    ``gotoNextParagraph`` steps over a table, so only the enumeration of the text
    shows one there. Tables pending a tracked deletion are skipped: a break on one
    does not show while changes are hidden, and accepting the deletion moves it only
    to a paragraph right behind (LibreOffice ``sw/source/core/docnode/ndtbl.cxx``,
    "Move hard PageBreaks to the succeeding Node"), so a live table there would lose
    it. A paragraph ends the search. *position* must not be inside a table cell.
    """
    elements = iter_elements(text.createEnumeration())
    for element in elements:
        # The first paragraph that ends at or after *position* is the one that holds it.
        if not is_text_table(element) and text.compareRegionEnds(element.getEnd(), position) <= 0:
            deletions = TrackedDeletions(doc)
            for behind in elements:
                if not is_text_table(behind):
                    return None
                if not table_is_struck(doc, behind, deletions.state_at(behind)):
                    return behind
            return None
    return None


def _break_paragraph_lock(doc: Any, cursor: Any) -> EditLock | None:
    """Protection lock for a paragraph that receives a page break, excusing an index's own protection.

    Every index is protected by default (``SwTOXBase``, ``sw/source/core/tox/tox.cxx:554``,
    ``m_bProtected( true )``), so this accepts a paragraph inside an index only when the
    outermost blocking section is the index itself; a protected or linked section around
    the index still blocks the break. LibreOffice keeps the break across updates only on
    the index's first paragraph (``SwTOXBaseSection::Update``,
    ``sw/source/core/doc/doctxm.cxx``, "Task 70995 - save and restore PageDesc and Break
    Attributes").
    """
    outer = blocking_section(cursor)
    if outer is not None and outer.getPropertyValue("DocumentIndex") is not None:
        return None
    return edit_lock(doc, cursor)


def _apply_page_break(doc: Any, para: Any, page_style: str | None, restart: int | None) -> None:
    """On *para*, a paragraph cursor or a text table, set BreakType, then PageDescName, then PageNumberOffset in one undo step.

    PageDescName is how Writer switches page style at a break
    (css.style.ParagraphProperties: setting it also requests a page break
    and names the style). BreakType is set as well, so a break without
    page_style works the same way. PageNumberOffset is a short; 0 means continue
    the current sequence, so this function does not write 0. The offset is
    written after PageDescName. Nothing is read back.
    """
    with UndoStepOrRollback(doc, _("WriterAgent: Insert page break")):
        para.setPropertyValue("BreakType", PAGE_BEFORE)
        if page_style is not None:
            para.setPropertyValue("PageDescName", page_style)
        if restart is not None:
            para.setPropertyValue("PageNumberOffset", restart)


def _page_break_ok(message: str, page_style: str | None, restart: int | None) -> dict[str, Any]:
    result: dict[str, Any] = {"status": "ok", "message": message}
    if page_style is not None:
        result["page_style"] = page_style
    if restart is not None:
        result["restart_page_number"] = restart
    return result


class PageInsertBreak(ToolWriterPageBase):
    """Insert a page break at a text anchor (before_text/after_text) or at the request's selection.

    Optional page_style applies that existing page style from the new page
    (PageDescName). Optional restart_page_number (with page_style) restarts
    numbering there (PageNumberOffset).
    """

    name: str | None = "page_insert_break"
    description: str = (
        "Start a new page. With no anchor, breaks at the user's cursor (arbitrary over MCP). "
        "Pass before_text or after_text to break the page at a specific passage instead, so a "
        "headless client can place it deterministically (e.g. before_text of the signature block). "
        "Pass page_style to apply an existing page style from that new page onward "
        "(often the name returned by style_clone of the current page, for an annex). "
        "Pass restart_page_number (integer >= 1) only together with page_style to restart "
        "page numbering at that value. An unknown page_style is an error and changes nothing."
    )
    parameters: dict[str, Any] | None = {"type": "object", "properties": {
        "before_text": {"type": "string", "description": "Break so this passage starts a new page (page break on the match's paragraph)."},
        "after_text": {"type": "string", "description": "Break the page right after this passage's paragraph."},
        "occurrence": {"type": "integer", "default": 0, "description": "0-based match to use when the anchor text repeats."},
        "case_sensitive": {"type": "boolean", "description": LADDER_CASE_SENSITIVE_DESCRIPTION},
        "page_style": {
            "type": "string",
            "description": (
                "Name of an existing page style to apply from this break onward "
                "(paragraph property PageDescName). Often a style_clone of the current page. "
                "Unknown names error and change nothing. Omit to keep the current page style."
            ),
        },
        "restart_page_number": {
            "type": "integer",
            "description": (
                "Page number to start at on the new page (integer >= 1, paragraph property "
                "PageNumberOffset). Requires page_style. Omit to continue the current sequence. "
                "0 is not a restart."
            ),
        },
    }, "required": []}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        before_text = kwargs.get("before_text")
        after_text = kwargs.get("after_text")
        if before_text and after_text:
            return self._tool_error("Pass only one of before_text / after_text.")

        try:
            page_style, restart = _page_break_style_request(doc, kwargs)
        except ValueError as e:
            return self._tool_error(str(e))

        if before_text or after_text:
            return self._insert_anchored_break(
                doc,
                before_text,
                after_text,
                page_style,
                restart,
                explicit_case_sensitive(kwargs.get("case_sensitive")),
                kwargs["occurrence"],
            )

        return self._insert_selection_break(ctx, page_style, restart)

    def _table_cell_break_error(self) -> dict[str, Any]:
        return self._tool_error("Page breaks are ignored inside a table cell. Nothing was changed.")

    def _break_at_match(
        self,
        doc: Any,
        found: Any,
        before_text: Any,
        page_style: str | None,
        restart: int | None,
    ) -> dict[str, Any]:
        text = found.getText()
        # BreakType belongs to a paragraph or a table. before_text -> the match's own paragraph;
        # after_text -> the paragraph or table that FOLLOWS the match's paragraph.
        cursor = text.createTextCursorByRange(found.getStart() if before_text else found.getEnd())
        if not before_text and not _in_text_table(cursor):
            table = _table_behind(doc, text, cursor)
            if table is not None:
                # Pass no cells=: a break on the table does not edit cell text, so only
                # enclosing sections and host cells should block it. The first cell is the
                # anchor because TextTable has no getStart/getEnd for section_lock.
                if (
                    lock := edit_lock(
                        doc,
                        table.getCellByName(writer_named_cells(table)[0]),
                        table=table,
                    )
                ) is not None:
                    return lock.error()
                _apply_page_break(doc, table, page_style, restart)
                message = "Page break inserted after the anchor; the table that follows it starts the new page."
                return _page_break_ok(message, page_style, restart)
        if not before_text and not cursor.gotoNextParagraph(False):
            # At the LAST paragraph there is nothing after the anchor; silently breaking
            # on the anchor's own paragraph would push the anchor itself to a new page
            # (the opposite of what was asked) while reporting ok.
            return self._tool_error(
                "The anchor is in the document's last paragraph; there is nothing after it "
                "to start a new page with. Use before_text, or append content first."
            )
        if _in_text_table(cursor):
            return self._table_cell_break_error()
        if (lock := _break_paragraph_lock(doc, cursor)) is not None:
            return lock.error()
        _apply_page_break(doc, cursor, page_style, restart)
        success_text = "Page break inserted %s the anchor." % ("before" if before_text else "after")
        return _page_break_ok(success_text, page_style, restart)

    def _insert_anchored_break(
        self,
        doc: Any,
        before_text: Any,
        after_text: Any,
        page_style: str | None,
        restart: int | None,
        case_sensitive: bool | None,
        raw_occurrence: Any,
    ) -> dict[str, Any]:
        anchor = prepare_old_content(before_text or after_text)
        if not anchor:
            return self._tool_error(
                "before_text / after_text is empty after normalization.",
                code="INVALID_PARAM",
            )
        found, err, mode = occurrence_range_or_error(
            doc,
            anchor,
            raw_occurrence,
            case_sensitive=case_sensitive,
            subject="before_text" if before_text else "after_text",
        )
        if found is None:
            assert err is not None
            res = err
        else:
            res = self._break_at_match(doc, found, before_text, page_style, restart)
        mode.apply_result_fields(res)
        return res

    def _insert_selection_break(
        self,
        ctx: ToolContext,
        page_style: str | None,
        restart: int | None,
    ) -> dict[str, Any]:
        rng = require_selection_range(ctx)

        # BreakType is a paragraph property. A collapsed model cursor at the
        # selection start applies it to the paragraph that contains the selection
        # without moving that selection; do not use insertControlCharacter
        # (PARAGRAPH_BREAK), which splits the paragraph and destroys selected text.
        cursor = rng.getText().createTextCursorByRange(rng.getStart())
        if _in_text_table(cursor):
            return self._table_cell_break_error()
        if (lock := _break_paragraph_lock(ctx.doc, cursor)) is not None:
            return lock.error()
        _apply_page_break(ctx.doc, cursor, page_style, restart)
        return _page_break_ok("Page break inserted.", page_style, restart)
