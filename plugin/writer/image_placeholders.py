# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Swap and restore image and text-frame placeholders across Writer HTML imports.

When get_content leaves image data out (include_images=false), pictures
come back as frame wrappers (<div ... id="Name"> / <span ... id="Name">) around
empty <img> tags. Text frames, text-bearing drawing shapes, and floating math
formulas come back as similar frame wrappers around their exported HTML. These
helpers swap them for temporary markers before import and keep, restore, or
clean them up afterwards so block writes neither lose nor duplicate them.
An empty src written with single quotes or spaces is refused the same way, never passed through.
"""

from __future__ import annotations

import contextlib
from functools import partial
import html as html_mod
from html.parser import HTMLParser
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, NoReturn

from plugin.doc.compound_undo import add_undo_action
from plugin.doc.text_helpers import (
    KeepViewSelection,
    TrackedDeletions,
    anchored_shapes,
    enumerable_range,
    is_writer_layout_copy,
    iter_elements,
    paragraph_cursor,
)
from plugin.framework.errors import ToolExecutionError, reraise_if_disposed, uno_read
from plugin.framework.i18n import _
from plugin.framework.uno_context import execute_dispatch, supports_service, uno_same
from . import xhtml_style_postprocess as xhtml_post
from .html_import_prep import strip_export_heading_numbers, strip_export_list_labels
from .math.math_mml_export import OBJECT_REPLACEMENT, MathExportBatch, read_starmath
from .range_copy import GRAPHIC_LAYOUT_PROPS, table_is_all_deleted
from .record_changes import is_recording_changes, record_changes, redline_kinds_covering, redline_spans

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

log = logging.getLogger("writeragent.writer")


# --- images that come back without their data ------------------------------------------------
# get_content leaves image data out (include_images=false), so a picture comes back as
# its frame's wrapper -- <div ... id="Name"> for paragraph/character/page anchors, <span ...
# id="Name"> inside a line -- around <img src="">, and a floating frame is followed by a
# clear:both <div>. An AT_PARAGRAPH image with a vertical offset is preceded by an emulation
# <div style="height:...">&nbsp;</div>, and a draw:frame comment with newlines sits before the
# wrapper. Imported as is, the picture would be lost: the edit deletes the original with the
# old text and the import makes nothing (a signature vanishes on "Accept all"), the
# emulation/clear:both <div> becomes an extra empty paragraph that shifts the next
# data-lo-style by one (or adds a \xa0 paragraph per round), and the draw:frame comment's
# newlines add a space mid-word. A picture inside a heading comes back with a <p> between
# the wrapper and the <img> (<span id="Name"><p><img src=""/></p></span>); the optional <p>
# in the pattern catches it, so the edit is not refused as "an image without its data".
# _FRAME_IMAGE_RE shares FRAME_HEAD for header/footer writes (data-less or with data),
# and html_export._FRAME_IMG_AHEAD shares it to match picture frames on export.
# Leading newlines are optional because page-anchored frames and standalone lifted blocks
# (such as a frame starting an exported fragment) appear at offset 0 with no prior newline.
FRAME_HEAD = (
    r"(?:\n?<!--Next 'div' is emulating the top height of a draw:frame\.-->\s*"
    r'(?:<div style="height:[^"]*">(?:\s|&nbsp;|\xa0)*</div>)?)?'
    r"(?:\n?<!--Next '(?:div|span)' is a draw:frame\. -->\n)?"
)
_FRAME_TAIL = r'(?:\s*<div style="clear:both;[^"]*">(?:\s|&nbsp;|\xa0)*</div>)?'
_FRAME_TAIL_RE = re.compile(_FRAME_TAIL, re.IGNORECASE)
# Text frames and text-bearing shapes export as a draw:frame wrapper around LibreOffice's
# draw:text-box marker comment and inner <div> (xhtml/body.xsl:254-284, 973-1129).
_TEXTBOX_OPEN_RE = re.compile(
    FRAME_HEAD
    + r'<(div|span)\b[^>]*\bid="([^"]+)"[^>]*>\s*<!--Next \'div\' was a \'draw:text-box\'\.-->\s*<div\b[^>]*>',
    re.IGNORECASE,
)
# Paragraph-, character-, and page-anchored formulas export as <div id="Name">$...$ </div>
# (as-character formulas use <span>; xhtml/body.xsl:1068-1087).
_FLOATING_MATH_RE = re.compile(
    FRAME_HEAD
    + r'<div\b[^>]*\bid="([^"]+)"[^>]*>\s*'
    + r'(?P<math>\$\$[\s\S]*?\$\$|\$[^$]+\$|\\\[[\s\S]*?\\\]|\\\([\s\S]*?\\\))'
    + r"\s*</div>"
    + _FRAME_TAIL,
    re.IGNORECASE,
)
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_BLOCK_TAG_RE = re.compile(
    r"</?(?:p|div|li|tr|td|th|h[1-6]|br|hr|table|ul|ol|blockquote|pre)\b[^>]*>",
    re.IGNORECASE,
)
_AT_PARA_BOUNDARY_RE = re.compile(
    r'<span\b[^>]*\bclass="odfLiEnd"[^>]*/?>|</?(?:p|div|li|tr|td|th|h[1-6]|hr|table|ul|ol|dl|dt|dd|blockquote|pre)\b[^>]*>',
    re.IGNORECASE,
)
_FIRST_CELL_PARA_RE = re.compile(
    r"<t[dh]\b[^>]*>(?:\s*<(?:p|h[1-6])\b[^>]*>)?",
    re.IGNORECASE,
)


def _frame_image_re(img: str) -> re.Pattern[str]:
    return re.compile(
        FRAME_HEAD
        + r'<(div|span)\b[^>]*\bid="([^"]+)"[^>]*>\s*(?:<p\b[^>]*>\s*)?'
        + img
        + r"\s*(?:</p>\s*)?</\1>"
        + _FRAME_TAIL,
        re.IGNORECASE,
    )


_IMAGE_PLACEHOLDER_RE = _frame_image_re(r'<img\b[^>]*\bsrc=""[^>]*>')
_FRAME_IMAGE_RE = _frame_image_re(r"(?P<img><img\b[^>]*>)")
_IMG_SRC_ATTR_RE = re.compile(r"\ssrc\s*=", re.IGNORECASE)
_EMPTY_IMG_RE = re.compile(r'<img\b[^>]*\bsrc\s*=\s*(["\'])\s*\1', re.IGNORECASE)
_LINK_PROPS = ("HyperLinkURL", "HyperLinkName", "HyperLinkTarget")
_MARKER_PAT = r"wa[0-9a-f]{8}img\d+"
_MARKER_RE = re.compile(_MARKER_PAT)
# An <a href> holding only picture markers is the pictures' own link; one that also holds text is a
# text link the pictures sit in. The frame comment before <a> and the clear:both <div> after </a>
# stay outside when only the wrapper is linked, and are dropped with it.
_LINKED_MARKERS_RE = re.compile(
    FRAME_HEAD
    + rf"(<a\b(?=[^>]*\shref\s*=)[^>]*>)((?:\s*{_MARKER_PAT})+)(\s*)</a>"
    + _FRAME_TAIL,
    re.IGNORECASE,
)
# Same rule for region images after frame wrappers are unwrapped: an <a> holding only images is the pictures' own link.
_LINKED_REGION_IMGS_RE = re.compile(
    rf'<a\b(?=[^>]*\shref\s*=)[^>]*>(?:\s*<img\b[^>]*\bname="{_MARKER_PAT}"[^>]*>)+\s*</a>',
    re.IGNORECASE,
)
_1PX_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

# Frame properties copied onto the restored picture (read with try: not all exist on every frame).
_KEPT_IMAGE_PROPS = GRAPHIC_LAYOUT_PROPS + _LINK_PROPS


class _KeptImage(NamedTuple):
    marker: str
    name: str
    original: Any
    graphic: Any
    anchor: Any
    size: Any
    props: dict[str, Any]
    linked: bool = False
    in_replaced_range: bool = False


FrameKind = Literal["frame", "shape", "embedded"]
KeptKind = Literal["image", "frame", "shape", "embedded"]


class _KeptFrame(NamedTuple):
    marker: str
    name: str
    kind: FrameKind
    original: Any
    anchor: Any
    transferable: Any
    in_replaced_range: bool = False
    position: dict[str, int] | None = None


def _read_shape_position(obj: Any, kind: FrameKind) -> dict[str, int] | None:
    """Capture manual axis offsets (``HoriOrientPosition`` / ``VertOrientPosition``) for a drawing shape.

    ``insertTransferable`` of the view's own transferable takes ``SwTransferable::Paste`` ->
    ``EXCHG_OUT_ACTION_INSERT_PRIVATE`` -> ``PrivatePaste``
    (``sw/source/uibase/dochdl/swdtflvr.cxx:1499-1501``, ``:1845-1848``), copying the frame format
    via ``DocumentLayoutManager::CopyLayoutFormat``
    (``sw/source/core/doc/DocumentLayoutManager.cxx:434-454``) and marking its orientation
    attributes set in ``lcl_InitSelectFlyOrDrawFormat``
    (``sw/source/core/frmedt/fecopy.cxx:805-839``). When the source shape was positioned via
    ``setPosition`` and has not yet run first layout
    (``SwAnchoredDrawObject::SetPositioningAttr``, ``sw/source/core/layout/anchoreddrawobject.cxx:850``),
    those orientation-position attributes are still 0 so the paste lands at 0 along any manual
    (``NONE`` / 0) axis. Recording each manual axis separately preserves one-axis alignment without
    resetting the aligned axis to ``NONE``.
    """
    if kind != "shape":
        return None
    pos = obj.getPosition()
    manual = {
        prop: coord
        for prop, orient, coord in (
            ("HoriOrientPosition", "HoriOrient", pos.X),
            ("VertOrientPosition", "VertOrient", pos.Y),
        )
        if obj.getPropertyValue(orient) == 0
    }
    return manual or None


def _draw_page_shapes(model: Any) -> list[Any]:
    """Return non-``FrameShape`` shapes currently on *model*'s draw page."""
    def _collect() -> list[Any]:
        page = model.getDrawPage()
        if page is None:
            return []
        return [
            shape
            for idx in range(page.getCount())
            if (shape := page.getByIndex(idx)).getShapeType() != "FrameShape"
        ]

    return uno_read(_collect, [])


def _restore_shape_position(model: Any, before: Sequence[Any], position: dict[str, int]) -> None:
    """Apply saved manual axis offsets to the draw-page shape added by the paste; no-op if none was added."""
    for shape in reversed(_draw_page_shapes(model)):
        if not any(uno_same(shape, old) is True for old in before):
            for prop, coord in position.items():
                shape.setPropertyValue(prop, coord)
            return


KeptPlaceholder = _KeptImage | _KeptFrame


class _RegionImage(NamedTuple):
    marker: str
    name: str
    kept: _KeptImage | None
    no_data: bool
    in_region: bool
    linked: bool = False


def _read_picture(obj: Any, marker: str, name: str) -> _KeptImage:
    props: dict[str, Any] = {}
    for prop in _KEPT_IMAGE_PROPS:
        try:
            props[prop] = obj.getPropertyValue(prop)
        except Exception as exc:
            log.debug("read_picture: skip property %s: %s", prop, exc)
    return _KeptImage(
        marker,
        name,
        obj,
        obj.getPropertyValue("Graphic"),
        obj.getPropertyValue("AnchorType"),
        obj.getSize(),
        props,
    )


def _refuse_lost_images(
    model: Any,
    missing: list[str],
    ambiguous: list[tuple[str, list[str]]] | None = None,
) -> NoReturn:
    embedded: list[str] = []
    draw_pics: list[str] = []
    unknown: list[str] = []
    if missing:
        objects = uno_read(lambda: model.getEmbeddedObjects(), None)
        emb_map = (
            xhtml_post.build_xhtml_id_map(uno_read(lambda: list(objects.getElementNames()), []))
            if objects is not None
            else {}
        )
        draw_shapes = _draw_shapes_by_id(model)
        for name in missing:
            emb_matches = emb_map.get(name, [])
            if emb_matches:
                embedded.append(emb_matches[0] if len(emb_matches) == 1 else name)
            elif name in draw_shapes:
                shape_matches = draw_shapes[name]
                draw_pics.append(shape_matches[0][0] if len(shape_matches) == 1 else name)
            else:
                unknown.append(name)
    parts = ['The content has an image without its data (src=""), so it would be lost.']
    if ambiguous:
        for raw_id, names in ambiguous:
            parts.append(
                "Placeholder id %r matches more than one picture (%s), so this write cannot "
                "tell them apart. Rename one of those pictures, or edit around them with target='search'."
                % (raw_id, ", ".join(repr(n) for n in names))
            )
    if embedded:
        parts.append(
            "It names %s, an embedded object (chart, spreadsheet, …) that a write cannot put back. "
            "Edit around it (target='search'), or leave its wrapper out to delete it."
            % ", ".join(repr(n) for n in embedded)
        )
    if draw_pics:
        parts.append(
            "It names %s, a drawing-layer picture (such as a rotated image) that a write cannot put back. "
            "Edit around it (target='search'), or remove it with the shapes tools."
            % ", ".join(repr(n) for n in draw_pics)
        )
    if unknown or (not embedded and not draw_pics and not ambiguous):
        if unknown:
            parts.append("It names %s, which this document does not have." % ", ".join(repr(n) for n in unknown))
        parts.append(
            "Keep the image's wrapper exactly as get_content returned it (<div ... id=\"Name\"> or "
            "<span ... id=\"Name\">) so the tool puts that picture back, leave the image out to "
            "delete it (a floating picture anchored to a paragraph stays on search rewrites; delete "
            "it with image_delete), or read with include_images=true to copy it from another document. "
            "To link the picture, put the <a> around that wrapper."
        )
    code = "OBJECT_IN_REPLACE_RANGE" if embedded or draw_pics else "INVALID_PARAM"
    raise ToolExecutionError(" ".join(parts), code=code)


def _merged_link(source: Any, kept: dict[str, Any]) -> dict[str, str]:
    """Merge imported link properties from *source* with *kept* fallback name and target.

    The imported marker's link wins: it is what the agent wrote, with relative URLs resolved.
    """
    link = {prop: str(source.getPropertyValue(prop) or "") for prop in _LINK_PROPS}
    if not link["HyperLinkURL"]:
        return {prop: "" for prop in _LINK_PROPS}
    # The XHTML export writes only the URL, so a missing name or target means "unchanged".
    return {prop: link[prop] or str(kept.get(prop) or "") for prop in _LINK_PROPS}


def _set_link(picture: Any, link: dict[str, str]) -> None:
    """Write only changed link properties onto *picture*.

    Applied untracked because LibreOffice does not track frame attributes; Undo reverts it
    and Reject All does not.
    """
    for prop, value in link.items():
        if str(picture.getPropertyValue(prop) or "") != value:
            picture.setPropertyValue(prop, value)


def _insert_copy(
    model: Any,
    text: Any,
    where: Any,
    *,
    name: str,
    graphic: Any,
    anchor: Any,
    size: Any,
    props: dict[str, Any],
    absorb: bool,
) -> Any:
    picture = model.createInstance("com.sun.star.text.TextGraphicObject")
    picture.Graphic = graphic
    picture.AnchorType = anchor
    picture.setSize(size)
    text.insertTextContent(where, picture, absorb)
    for prop, value in props.items():
        try:
            picture.setPropertyValue(prop, value)
        except Exception as exc:
            reraise_if_disposed(exc)
            log.debug("kept image %r: could not restore %s", name, prop, exc_info=True)
    try:
        picture.setName(name)  # taken while the original is a pending deletion
    except Exception as exc:
        reraise_if_disposed(exc)
    return picture


def _named_in(container: Any, name: str) -> Any:
    return uno_read(
        lambda: container.getByName(name) if container is not None and container.hasByName(name) else None,
        None,
    )


def _xhtml_id_keys(name: str) -> tuple[str, ...]:
    """Return every filter-emitted XHTML id form for *name* (26.8+, legacy, and exact)."""
    return tuple(
        dict.fromkeys((xhtml_post.encode_xhtml_id(name), xhtml_post.encode_xhtml_id(name, legacy=True), name))
    )


def carried_frame_ids(content: str) -> frozenset[str]:
    """Return unescaped XHTML ``id`` values of ``draw:text-box`` and floating formula wrappers in *content*."""
    if not content or ("draw:frame" not in content and "draw:text-box" not in content):
        return frozenset()
    ids: set[str] = set()
    if "draw:text-box" in content:
        ids.update(html_mod.unescape(m.group(2)) for m in _TEXTBOX_OPEN_RE.finditer(content))
    if "is a draw:frame." in content:
        ids.update(html_mod.unescape(m.group(1)) for m in _FLOATING_MATH_RE.finditer(content))
    return frozenset(ids)


def carries_frame_object(carried_ids: frozenset[str], name: str) -> bool:
    """True when *carried_ids* contains any XHTML id form of *name*."""
    return bool(name) and any(key in carried_ids for key in _xhtml_id_keys(name))


def dispose_rebuilt_frames(
    text_range: Any,
    prepared: str,
    *,
    keep: Sequence[Any] = (),
) -> None:
    """Dispose frames in *text_range* whose wrappers remain in *prepared* so HTML import replaces them.

    ``keep_placeholder_images`` has already swapped uniquely matched unchanged frame wrappers
    for markers in *prepared*, so any wrapper still present in *prepared* was either edited
    or has an id shared by several objects in the range and will be rebuilt by the HTML
    import. Objects in *keep* (live originals already swapped for markers by
    ``keep_placeholder_images``) are skipped even when another wrapper in *prepared* shares
    their id, so a kept shape is not disposed and renamed on paste. Disposing the matching
    live object first keeps an edited text box or floating formula from landing beside the
    original on ranges where LibreOffice's delete leaves the anchor intact
    (``IsSelectFrameAnchoredAtPara`` and ``IsDestroyFrameAnchoredAtChar``,
    ``sw/source/core/undo/undobj.cxx``). Call only when Track Changes is off: ``dispose()`` is
    not a tracked deletion, so Reject All would drop the rebuilt frame with the inserted text
    and leave no original behind.
    """
    rebuilt = carried_frame_ids(prepared)
    if not rebuilt:
        return
    for obj in [
        obj
        for obj in anchored_shapes(enumerable_range(text_range))
        if carries_frame_object(rebuilt, uno_read(obj.getName, "").strip())
        and not any(uno_same(obj, orig) is True for orig in keep)
    ]:
        obj.dispose()


def carried_image_names(content: str, model: Any = None) -> frozenset[str]:
    """Return unescaped picture names carried as frame wrappers in *content*.

    When *model* is provided, wrapper ``id`` values are resolved through ``_graphic_id_map``
    so filter-encoded names (such as ``Picture_1`` for ``Picture 1``) match live objects,
    while ambiguous collisions stay unresolved.
    """
    if not content or "<img" not in content.lower():
        return frozenset()
    # StarWriter inserts nothing for an <img> with no src/data (sw/source/filter/html/htmlgrin.cxx:465),
    # so such a wrapper does not carry the picture; \s in _IMG_SRC_ATTR_RE keeps data-src out.
    raw_ids = [
        html_mod.unescape(m.group(2))
        for m in _FRAME_IMAGE_RE.finditer(content)
        if _IMG_SRC_ATTR_RE.search(m.group("img"))
    ]
    if not raw_ids or model is None:
        return frozenset(raw_ids)
    id_map = _graphic_id_map(uno_read(lambda: model.getGraphicObjects(), None))
    resolved: set[str] = set()
    for raw_id in raw_ids:
        matches = id_map.get(raw_id, [])
        if len(matches) == 1:
            resolved.add(matches[0])
        elif not matches:
            resolved.add(raw_id)
    return frozenset(resolved)


def _graphic_id_map(graphics: Any) -> dict[str, list[str]]:
    if graphics is None:
        return {}
    names: list[str] = uno_read(lambda: list(graphics.getElementNames()), [])
    return xhtml_post.build_xhtml_id_map(names)


def _resolve_graphic(
    graphics: Any,
    id_map: dict[str, list[str]],
    raw_id: str,
) -> tuple[str | None, Any, list[str]]:
    """Resolve a wrapper ``id`` through the filter name map to ``(real_name, obj, ambiguous)``."""
    matches = id_map.get(raw_id, [])
    if len(matches) > 1:
        return None, None, matches
    if len(matches) == 1:
        real_name = matches[0]
        return real_name, _named_in(graphics, real_name), []
    return None, None, []


def _container_id_map(container: Any) -> dict[str, list[tuple[str, Any]]]:
    """Return ``{xhtml_id: [(real_name, obj), ...]}`` for a named UNO container."""
    if container is None:
        return {}

    def _collect() -> dict[str, list[tuple[str, Any]]]:
        out: dict[str, list[tuple[str, Any]]] = {}
        for real_name in container.getElementNames():
            if not real_name:
                continue
            obj = container.getByName(real_name)
            for key in _xhtml_id_keys(real_name):
                out.setdefault(key, []).append((real_name, obj))
        return out

    return uno_read(_collect, {})


def _draw_shapes_by_id(model: Any) -> dict[str, list[tuple[str, Any]]]:
    """Return ``{xhtml_id: [(real_name, shape), ...]}`` for non-``FrameShape`` shapes on *model*'s draw page.

    Skips Writer per-page ``SwDrawVirtObj`` layout copies so a shape in a header, footer, or
    repeated table heading row is listed once at its real master slot.
    """
    def _collect() -> dict[str, list[tuple[str, Any]]]:
        page = model.getDrawPage()
        if page is None:
            return {}
        masters_cache: list[tuple[Any, list[Any]]] = []
        out: dict[str, list[tuple[str, Any]]] = {}
        for idx in range(page.getCount()):
            shape = page.getByIndex(idx)
            if shape.getShapeType() == "FrameShape":
                continue
            real_name = shape.getName()
            if not real_name:
                continue
            if is_writer_layout_copy(shape, masters_cache):
                continue
            for key in _xhtml_id_keys(real_name):
                out.setdefault(key, []).append((real_name, shape))
        return out

    return uno_read(_collect, {})


def _obj_in_range_paragraphs(obj: Any, target_range: Any) -> bool:
    """True when *obj*'s anchor lies inside the paragraph(s) spanned by *target_range*."""
    if target_range is None:
        return False

    def _check() -> bool:
        anchor = obj.getAnchor()
        if anchor is None:
            return False
        a_text = anchor.getText()
        r_text = target_range.getText()
        if uno_same(a_text, r_text) is not True:
            return False
        r_start = r_text.createTextCursorByRange(target_range.getStart())
        r_end = r_text.createTextCursorByRange(target_range.getEnd())
        r_start.gotoStartOfParagraph(False)
        r_end.gotoEndOfParagraph(False)
        a_pos = anchor.getStart()
        return bool(
            r_text.compareRegionStarts(r_start, a_pos) >= 0
            and r_text.compareRegionStarts(a_pos, r_end) >= 0
        )

    return uno_read(_check, False) is True


def _resolve_unique_id(
    raw_id: str,
    id_map: dict[str, list[tuple[str, Any]]],
    *,
    container: Any = None,
    target_range: Any = None,
    kind_label: str = "frame",
) -> tuple[str, Any] | None:
    """Resolve exported XHTML *raw_id* to ``(real_name, obj)``, or None if missing or ambiguous.

    Word documents often contain repeated shape names (LibreOffice keeps SdrObject names
    non-unique on import). When several objects map to *raw_id*, disambiguate by *target_range*
    if exactly one candidate is anchored there; otherwise log and return None so the wrapper is
    left unswapped rather than refusing a plain edit.
    """
    matches = id_map.get(raw_id)
    if matches:
        if len(matches) == 1:
            return matches[0]
        if target_range is not None:
            in_range = [item for item in matches if _obj_in_range_paragraphs(item[1], target_range)]
            if len(in_range) == 1:
                return in_range[0]
        names = ", ".join(repr(n) for n, _obj in matches)
        log.warning(
            "image_placeholders: skipping ambiguous %s id %r (%s); leaving wrapper unswapped",
            kind_label,
            raw_id,
            names,
        )
        return None
    if container is not None:
        obj = _named_in(container, raw_id)
        if obj is not None:
            return raw_id, obj
    return None


def _normalize_plain_text(text: str) -> str:
    return " ".join(text.replace(OBJECT_REPLACEMENT, "").split())


def _html_plain_text(inner_html: str) -> str:
    """Extract normalized plain text from a frame wrapper's inner HTML."""
    text = _HTML_COMMENT_RE.sub("", inner_html)
    text = strip_export_list_labels(text)
    text = _BLOCK_TAG_RE.sub(" ", text)
    return _normalize_plain_text(xhtml_post.visible_html_text(text))


_SKELETON_TAG_ALIASES = {"strong": "b", "em": "i", "del": "s", "strike": "s"}
_SKELETON_VOID_TAGS = frozenset({"br", "hr", "img", "col", "wbr"})
_SKELETON_SEMANTIC_ATTRS = frozenset(
    {"data-lo-style", "data-lo-para", "data-lo-list", "data-lo-list-restart", "href", "colspan", "rowspan"}
)
_SKELETON_INLINE_STYLE_TAGS = frozenset(
    {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "span", "b", "i", "u", "s", "sup", "sub", "a"}
)


def _normalize_inline_css(css: str) -> str:
    parts: list[str] = []
    for decl in css.split(";"):
        if ":" in decl:
            prop, val = decl.split(":", 1)
            prop_s = prop.strip().lower()
            val_s = " ".join(val.split())
            if prop_s and val_s:
                parts.append(f"{prop_s}:{val_s}")
    return ";".join(parts)


class _MarkupSkeletonParser(HTMLParser):
    """Collect a normalized tag-and-semantic-attribute skeleton with text runs kept in order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tokens: list[tuple[str, tuple[tuple[str, str], ...]]] = []
        self._text_buf: list[str] = []
        self._wrapper_id: str = ""

    def _flush_text(self) -> None:
        if not self._text_buf:
            return
        run = _normalize_plain_text("".join(self._text_buf))
        self._text_buf.clear()
        if run:
            self.tokens.append(("#text", (("text", run),)))

    def _norm_attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> tuple[tuple[str, str], ...]:
        kept: list[tuple[str, str]] = []
        for k, v in attrs:
            key = k.lower()
            raw = "" if v is None else v
            if key in _SKELETON_SEMANTIC_ATTRS:
                kept.append((key, " ".join(raw.split())))
            elif key == "src" and tag == "img":
                kept.append((key, raw.strip()))
            elif key == "style" and tag in _SKELETON_INLINE_STYLE_TAGS:
                norm_css = _normalize_inline_css(raw)
                if norm_css:
                    kept.append((key, norm_css))
        if tag in ("div", "span"):
            self._wrapper_id = dict(attrs).get("id") or ""
        elif tag == "img":
            kept.append(("id", self._wrapper_id))
        kept.sort()
        return tuple(kept)

    def handle_data(self, data: str) -> None:
        self._text_buf.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._flush_text()
        t = _SKELETON_TAG_ALIASES.get(tag.lower(), tag.lower())
        self.tokens.append((t, self._norm_attrs(t, attrs)))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._flush_text()
        t = _SKELETON_TAG_ALIASES.get(tag.lower(), tag.lower())
        self.tokens.append((t, self._norm_attrs(t, attrs)))
        if t not in _SKELETON_VOID_TAGS:
            self.tokens.append((f"/{t}", ()))

    def handle_endtag(self, tag: str) -> None:
        self._flush_text()
        t = _SKELETON_TAG_ALIASES.get(tag.lower(), tag.lower())
        if t not in _SKELETON_VOID_TAGS:
            self.tokens.append((f"/{t}", ()))


def _markup_skeleton(inner_html: str) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """Return a formatting/style tag and text-run skeleton for *inner_html* with layout classes removed."""
    cleaned = strip_export_list_labels(
        strip_export_heading_numbers(_HTML_COMMENT_RE.sub("", inner_html))
    )
    parser = _MarkupSkeletonParser()
    parser.feed(cleaned)
    parser.close()
    parser._flush_text()
    return tuple(parser.tokens)


def _same_markup(written: str, live: str) -> bool:
    """True when *written* has the same skeleton as *live*; a blank written ``src`` stands for the picture its wrapper id names."""
    written_tokens = _markup_skeleton(written)
    live_tokens = _markup_skeleton(live)
    return len(written_tokens) == len(live_tokens) and all(
        w == v or (v[0] == "img" and w == ("img", tuple((k, "" if k == "src" else a) for k, a in v[1])))
        for w, v in zip(written_tokens, live_tokens)
    )


def _exported_frame_inners(model: Any, ctx: Any) -> dict[str, str]:
    """Export *model* once and return ``{xhtml_id: inner_html}`` for unambiguous draw:text-box wrappers."""
    from .html_export import document_to_content  # cycle: html_export -> image_placeholders

    try:
        # Request image data so content read with or without include_images can be compared against one export.
        exported = document_to_content(model, ctx, scope="full", include_images=True)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("image_placeholders: could not export frame skeletons")
        return {}
    by_id: dict[str, str] = {}
    dup_ids: set[str] = set()
    for match in _TEXTBOX_OPEN_RE.finditer(exported):
        raw_id = html_mod.unescape(match.group(2))
        inner_self_closing = match.group(0).rstrip().endswith("/>")
        tag_end = _text_box_end(exported, match)
        if tag_end is None:
            continue
        inner = "" if inner_self_closing else exported[match.end():tag_end]
        if raw_id in by_id or raw_id in dup_ids:
            by_id.pop(raw_id, None)
            dup_ids.add(raw_id)
        else:
            by_id[raw_id] = inner
    return by_id


def _xtext_plain_text(xtext: Any) -> str:
    """Return normalized plain text of *xtext*, descending into tables and nested frames."""
    blocks: list[str] = []

    def _walk(container_text: Any) -> None:
        enum = uno_read(lambda: container_text.createEnumeration(), None)
        yielded = False
        if enum is not None:
            for el in iter_elements(enum):
                yielded = True
                if supports_service(el, "com.sun.star.text.TextTable"):
                    cell_names: tuple[str, ...] = uno_read(lambda: el.getCellNames(), ())
                    for cell_name in cell_names:
                        cell = uno_read(lambda: el.getCellByName(cell_name), None)
                        if cell is not None:
                            _walk(cell)
                    continue
                p_enum = uno_read(lambda: el.createEnumeration(), None)
                saw_portion = False
                para_chunks: list[str] = []
                if p_enum is not None:
                    for portion in iter_elements(p_enum):
                        saw_portion = True
                        ptype = uno_read(lambda: portion.getPropertyValue("TextPortionType"), "")
                        if ptype == "Frame":
                            if para_chunks:
                                blocks.append("".join(para_chunks))
                                para_chunks = []
                            f_enum = uno_read(
                                lambda: portion.createContentEnumeration("com.sun.star.text.TextContent"),
                                None,
                            )
                            for content_obj in iter_elements(f_enum):
                                if supports_service(content_obj, "com.sun.star.text.TextFrame"):
                                    child_text = uno_read(lambda: content_obj.getText(), None)
                                    if child_text is not None:
                                        _walk(child_text)
                        else:
                            chunk = uno_read(lambda: portion.getString(), "")
                            if chunk:
                                para_chunks.append(chunk)
                if para_chunks:
                    blocks.append("".join(para_chunks))
                elif not saw_portion:
                    chunk = uno_read(lambda: el.getString(), "")
                    if chunk:
                        blocks.append(chunk)
        if not yielded:
            raw = uno_read(lambda: container_text.getString(), "")
            if raw:
                blocks.append(raw)

    _walk(xtext)
    return _normalize_plain_text(" ".join(blocks))


def _frame_inner_unchanged(
    obj: Any,
    kind: FrameKind,
    inner_html: str,
    *,
    get_exported_inner: Callable[[], str | None] | None = None,
) -> bool:
    """True when a text frame or text shape's written inner HTML matches its live content.

    When *get_exported_inner* returns the fresh document export of the same frame (with image
    data), ``_same_markup`` decides alone: it compares the formatting/style tag skeleton along
    with ordered text runs and ``img`` wrapper ids and ``src`` values (treating a blank written
    ``src`` as matching the live picture for that wrapper id) so formatting-only edits (such as
    moved bold or changing ``data-lo-style`` / lists) and picture edits are not discarded.
    UNO plain text can differ from that export even when the wrapper was not edited (content
    controls, recalculated caption or page numbers), so plain text is compared against UNO
    only when there is no export.
    """
    xtext = None
    if kind == "shape" and uno_read(lambda: obj.getPropertyValue("TextBox"), False) is True:
        tb = uno_read(lambda: obj.getPropertyValue("TextBoxContent"), None)
        if tb is not None:
            xtext = uno_read(lambda: tb.getText(), None)
    if xtext is None:
        xtext = uno_read(lambda: obj.getText(), None)
    if xtext is None:
        return False
    exported_inner = get_exported_inner() if get_exported_inner is not None else None
    if exported_inner is not None:
        return _same_markup(inner_html, exported_inner)
    return _html_plain_text(inner_html) == _xtext_plain_text(xtext)


def _strip_math_delimiters(tex: str) -> str:
    raw = html_mod.unescape(tex).strip()
    for open_d, close_d in (("$$", "$$"), (r"\[", r"\]"), (r"\(", r"\)"), ("$", "$")):
        if raw.startswith(open_d) and raw.endswith(close_d) and len(raw) >= len(open_d) + len(close_d):
            raw = raw[len(open_d):-len(close_d)]
            break
    return " ".join(raw.split())


def _floating_math_unchanged(
    obj: Any,
    raw_math_html: str,
    get_batch: Callable[[], MathExportBatch | None],
) -> bool:
    """True when a floating math wrapper's TeX still matches the embedded object's formula."""
    written = _strip_math_delimiters(raw_math_html)
    starmath = read_starmath(obj)
    if not starmath:
        return False
    if written == " ".join(starmath.split()):
        return True
    batch = get_batch()
    if batch is None:
        return False
    res = batch.convert_starmath_to_latex(starmath)
    return bool(res.ok and res.latex is not None and written == " ".join(res.latex.split()))


_FRAME_SERVICES: dict[Literal["frame", "embedded"], str] = {
    "frame": "com.sun.star.text.TextFrame",
    "embedded": "com.sun.star.text.TextEmbeddedObject",
}


def _selection_is_target(controller: Any, target: Any, *, name: str, kind: FrameKind) -> bool:
    """True when *controller*'s live selection actually moved to *target*.

    SwXTextView::select returns True even when GotoFly fails (such as a frame in hidden text
    or a hidden tracked deletion; sw/source/uibase/uno/unotxvw.cxx:175-183).
    SwXTextView::getSelection returns a single-item ShapeCollection for drawing shapes, and
    returns a SwXTextFrame / SwXTextEmbeddedObject wrapper whose identity can differ from
    the caller's proxy (unotxvw.cxx:256-335), so fly and OLE selections also match by their
    unique Writer container name.
    """
    sel = uno_read(lambda: controller.getSelection(), None)
    if sel is None:
        return False
    if uno_read(lambda: uno_same(sel, target), False) is True:
        return True
    if kind == "shape":
        return (
            supports_service(sel, "com.sun.star.drawing.ShapeCollection")
            and uno_read(lambda: sel.getCount(), 0) == 1
            and uno_read(lambda: uno_same(sel.getByIndex(0), target), False) is True
        )
    return (
        supports_service(sel, _FRAME_SERVICES[kind])
        and uno_read(lambda: sel.getName(), None) == name
    )


def _text_box_end(html: str, match: re.Match[str]) -> int | None:
    """End offset of the wrapper a ``_TEXTBOX_OPEN_RE`` *match* opens, or None when it is unclosed."""
    tag = match.group(1).lower()
    inner_self_closing = match.group(0).rstrip().endswith("/>")
    depth = (1 if inner_self_closing else 2) if tag == "div" else 1
    return xhtml_post.matching_tag_end(html, tag, match.end(), depth)


def strip_text_box_frames(html: str) -> str:
    """Remove ``draw:text-box`` frame wrappers and the text inside them from exported *html*.

    A text frame's or text-bearing shape's text is its own ``XText``, not text of the
    paragraph it is anchored in (``filter/source/xslt/odf2xhtml/export/xhtml/body.xsl``
    lines 254-284 and 973-1129).
    """
    if "draw:text-box" not in html:
        return html
    chunks: list[str] = []
    pos = 0
    for match in _TEXTBOX_OPEN_RE.finditer(html):
        if match.start() < pos:
            continue
        end = _text_box_end(html, match)
        if end is None:
            continue
        tail = _FRAME_TAIL_RE.match(html, end)
        if tail is not None:
            end = tail.end()
        chunks.append(html[pos : match.start()])
        pos = end
    chunks.append(html[pos:])
    return "".join(chunks)


def _move_at_paragraph_markers(html: str, markers: Sequence[str]) -> str:
    """Move AT_PARAGRAPH frame markers past their paragraph text to the block end.

    XHTML exports floating frames at the start of their host paragraph. Deleting a
    marker at offset 0 of a newly inserted paragraph splits LibreOffice's Insert
    redline across the preceding paragraph break, so Reject All joins the emptied
    paragraph into its predecessor and moves the pasted frame instead of deleting
    it. Placing the marker at the paragraph end keeps the Insert redline unbroken.
    ``SwFormatAnchor::SetAnchor`` (``sw/source/core/layout/atrfrm.cxx:1701-1702``)
    clears the content offset for ``FLY_AT_PARA``, so the frame anchors identically
    whether Track Changes is on or off.
    """
    for marker in markers:
        idx = html.find(marker)
        if idx < 0:
            continue
        after = idx + len(marker)
        match = _AT_PARA_BOUNDARY_RE.search(html, after)
        stop = match.start() if match is not None else len(html)
        between = html[after:stop]
        if between.strip():
            html = html[:idx] + between + marker + html[stop:]
    return html


def _leave_shape_selection(ctx: Any, controller: Any) -> None:
    """Exit Writer's draw shell after capturing a drawing shape.

    SwXTextView::select calls EnterStdMode rather than AssureStdMode
    (sw/source/uibase/uno/unotxvw.cxx:164, wrtsh/select.cxx:572), so a text
    selection cannot leave the draw shell that selecting a shape opens.
    FN_ESCAPE clears the draw selection and calls AttrChangedNotify
    (sw/source/uibase/uiview/view2.cxx:1242-1252). Pasting does not need this
    because SwXTextView::insertTransferable calls EnterSelFrameMode when a
    pasted object is selected (unotxvw.cxx:1728-1729), which EnterStdMode leaves.
    """
    # Public callers such as keep_placeholder_images default ctx to None.
    if ctx is None:
        return
    sel = uno_read(controller.getSelection, None)
    if sel is not None and supports_service(sel, "com.sun.star.drawing.ShapeCollection"):
        execute_dispatch(ctx, controller, ".uno:Escape")


def _frame_transferables(
    model: Any,
    targets: Sequence[tuple[Any, str, FrameKind]],
    *,
    ctx: Any,
) -> list[Any]:
    """Capture a UNO transferable for each ``(obj, name, kind)`` via the document controller.

    Returns ``[None] * len(targets)`` when *model* has no view controller, and ``None`` for any
    object the view cannot select.
    """
    transferables: list[Any] = [None] * len(targets)
    controller = uno_read(lambda: model.getCurrentController(), None)
    if controller is None:
        return transferables
    with KeepViewSelection(controller):
        for idx, (obj, name, kind) in enumerate(targets):
            def _grab(target: Any = obj, target_name: str = name, target_kind: FrameKind = kind) -> Any:
                controller.select(target)
                if not _selection_is_target(controller, target, name=target_name, kind=target_kind):
                    return None
                return controller.getTransferable()

            transferables[idx] = uno_read(_grab, None)
        _leave_shape_selection(ctx, controller)
    return transferables


class _UnshownFrames(NamedTuple):
    """Text frames and drawing shapes a write's content does not carry, captured before the clear."""

    text: Any  # XText holding the replaced range
    first: int  # index of the range's first paragraph among text's top-level elements
    covered: int  # top-level elements the range covered before the write
    total: int  # top-level elements in text before the write
    frames: list[tuple[int, _KeptFrame]]  # (slot among covered elements, kept frame whose marker is filled later)


def _uncarried_frame_targets(
    model: Any,
    kept: Sequence[KeptPlaceholder],
    content: str,
) -> tuple[set[str], frozenset[str], bool]:
    """Return ``(frame_names, carried_ids, has_shapes)`` for uncarried ``TextFrame``s and drawing shapes.

    ``SwXFrameEnumeration`` (``sw/source/core/unocore/unocoll.cxx:1081``, called by
    ``getElementNames``) excludes shape text-box frames via ``SwTextBoxHelper::isTextBox``,
    whereas ``SwXFrames::hasByName`` calls ``SwDoc::FindFlyByName``
    (``sw/source/core/doc/doclay.cxx:1407``) without that check. Checking both real frame names
    and the draw page once skips cursor enumeration when the document has no uncarried frames or
    drawing shapes.
    """
    carried = {k.name for k in kept if isinstance(k, _KeptFrame) and k.kind == "frame"}
    carried_ids = carried_frame_ids(content)
    frame_names = {
        name
        for name in model.getTextFrames().getElementNames()
        if name and name not in carried and not carries_frame_object(carried_ids, name)
    }
    return frame_names, carried_ids, bool(_draw_page_shapes(model))


def _capture_slot_frames(
    model: Any,
    frame_names: set[str],
    slot_paras: Sequence[tuple[int, Any]],
    *,
    carried_ids: frozenset[str],
    kept: Sequence[KeptPlaceholder],
    has_shapes: bool,
    ctx: Any,
) -> list[tuple[int, _KeptFrame]]:
    """Capture ``AT_PARAGRAPH`` text frames and drawing shapes anchored on each ``(slot, paragraph)``."""
    # SwXParagraph::createContentEnumeration lists FLY_AT_PARA objects only
    # (CollectFrameAtNode, sw/source/core/unocore/unoobj2.cxx); its no-layout branch does not
    # filter shape text-box frames, so frame_names excludes them here so restore never mistakes
    # one for a deleted text frame. SwXTextGraphicObject and SwXTextEmbeddedObject do not
    # support com.sun.star.drawing.Shape (SwXFrame::getSupportedServiceNames, unoframe.cxx:1124).
    kept_shapes = [k.original for k in kept if isinstance(k, _KeptFrame) and k.kind == "shape"]
    candidates: list[tuple[int, str, FrameKind, Any]] = []
    for slot, para in slot_paras:
        for obj in iter_elements(para.createContentEnumeration("com.sun.star.text.TextContent")):
            if frame_names and supports_service(obj, "com.sun.star.text.TextFrame"):
                name = obj.getName()
                if name not in frame_names:
                    continue
                candidates.append((slot, name, "frame", obj))
            elif has_shapes and supports_service(obj, "com.sun.star.drawing.Shape"):
                name = obj.getName()
                if carries_frame_object(carried_ids, name) or any(
                    uno_same(obj, orig) is True for orig in kept_shapes
                ):
                    continue
                candidates.append((slot, name, "shape", obj))
    if not candidates:
        return []
    transferables = _frame_transferables(
        model, [(obj, name, kind) for _slot, name, kind, obj in candidates], ctx=ctx
    )
    return [
        (
            slot,
            _KeptFrame(
                "",
                name,
                kind,
                obj,
                obj.getPropertyValue("AnchorType"),
                xfer,
                in_replaced_range=True,
                position=_read_shape_position(obj, kind),
            ),
        )
        for (slot, name, kind, obj), xfer in zip(candidates, transferables)
        if xfer is not None
    ]


def _capture_unshown_frames(
    model: Any,
    target_range: Any,
    kept: Sequence[KeptPlaceholder],
    content: str,
    *,
    ctx: Any,
) -> _UnshownFrames | None:
    """Capture AT_PARAGRAPH text frames and drawing shapes in *target_range* that *content* does not carry.

    Selection and range reads clone pictures into the scratch document (``range_copy.clone_graphics``)
    but never text frames or drawing shapes. Full reads rewrite a named custom shape with text as a
    frame when its encoded id is unique and it is not nested in a text frame; unnamed, repeated-id,
    and nested custom shapes stay out of the read, as do other drawing shapes with no text. Clearing
    a multi-paragraph range deletes any ``FLY_AT_PARA`` object on an interior paragraph, on a first
    paragraph covered from offset 0, or on a fully covered last paragraph, and moves a partly
    covered last paragraph's object onto the first paragraph when the paragraphs join
    (``IsSelectFrameAnchoredAtPara`` in ``sw/source/core/undo/undobj.cxx``). Capturing those
    frames and shapes before the clear lets ``_restore_image_placeholders`` paste back deleted ones
    and re-anchor drifted ones.
    """
    frame_names, carried_ids, has_shapes = _uncarried_frame_targets(model, kept, content)
    if not frame_names and not has_shapes:
        return None
    text = target_range.getText()
    covered = list(iter_elements(enumerable_range(target_range).createEnumeration()))
    if len(covered) < 2:
        return None
    slot_paras = [
        (slot, el)
        for slot, el in enumerate(covered)
        if supports_service(el, "com.sun.star.text.Paragraph")
    ]
    frames = _capture_slot_frames(
        model,
        frame_names,
        slot_paras,
        carried_ids=carried_ids,
        kept=kept,
        has_shapes=has_shapes,
        ctx=ctx,
    )
    if not frames:
        return None
    elements = list(iter_elements(text.createEnumeration()))
    range_start = target_range.getStart()
    first = next(
        (
            idx
            for idx, el in enumerate(elements)
            if supports_service(el, "com.sun.star.text.Paragraph")
            and text.compareRegionStarts(el.getEnd(), range_start) <= 0
        ),
        None,
    )
    if first is None:
        return None
    return _UnshownFrames(text, first, len(covered), len(elements), frames)


def _nearest_insert_offset(offsets: Sequence[int | None], slot: int) -> int | None:
    """Return ``offsets[min(slot, last)]`` when non-None, else the nearest non-None offset."""
    if not offsets:
        return None
    idx = min(slot, len(offsets) - 1)
    if offsets[idx] is not None:
        return offsets[idx]
    for step in range(1, len(offsets)):
        if idx - step >= 0 and offsets[idx - step] is not None:
            return offsets[idx - step]
        if idx + step < len(offsets) and offsets[idx + step] is not None:
            return offsets[idx + step]
    return None


def _capture_recorded_unshown_frames(
    model: Any,
    target_range: Any,
    kept: Sequence[KeptPlaceholder],
    content: str,
    swapped: str,
    *,
    ctx: Any,
) -> tuple[str, list[_KeptFrame]]:
    """Inject write-side markers for uncarried AT_PARAGRAPH frames on recorded whole-covered paragraphs.

    Selection and range reads copy text into a scratch document and never export text frames, so
    a recorded rewrite strikes the host paragraph and Accept All deletes its ``AT_PARAGRAPH``
    frame. Placing a temporary marker at the end of the matching new block lets
    ``_restore_image_placeholders`` paste a copy inside the write's own ``Insert`` redline when
    ``_deleted_by_the_edit`` sees the original will be removed on Accept All. The copy anchors
    on the new paragraph, which ends in this write's pending insertion, so a later recorded
    rewrite of the following paragraph that does not end in a table imports before the struck
    break (``html_block_replace._deletion_shape``) and Reject All keeps the break. A rewrite
    whose content ends in a table still takes ``"following"`` or ``"text"``, and Reject All
    joins the two paragraphs.
    """
    if not swapped.strip():
        return swapped, []
    frame_names, carried_ids, has_shapes = _uncarried_frame_targets(model, kept, content)
    if not frame_names and not has_shapes:
        return swapped, []
    text = target_range.getText()
    covered = list(iter_elements(enumerable_range(target_range).createEnumeration()))
    if not covered:
        return swapped, []
    at_start = bool(text.createTextCursorByRange(target_range.getStart()).isStartOfParagraph())
    at_end = bool(text.createTextCursorByRange(target_range.getEnd()).isEndOfParagraph())
    if len(covered) == 1 and not (at_start and at_end):
        return swapped, []
    # Count paragraph slots only (matching block_slot_insert_offsets, which skips <table>):
    # partial first/last paragraphs still consume a paragraph slot in swapped HTML, but only
    # whole-covered paragraphs lose their AT_PARAGRAPH frame on Accept All.
    last_idx = len(covered) - 1
    para_slot = 0
    slot_paras: list[tuple[int, Any]] = []
    for idx, el in enumerate(covered):
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            continue
        if (idx > 0 or at_start) and (idx < last_idx or at_end):
            slot_paras.append((para_slot, el))
        para_slot += 1
    frames = _capture_slot_frames(
        model,
        frame_names,
        slot_paras,
        carried_ids=carried_ids,
        kept=kept,
        has_shapes=has_shapes,
        ctx=ctx,
    )
    if not frames:
        return swapped, []
    from .html_import_styles import block_slot_insert_offsets  # cycle: html_import_styles -> html_export -> image_placeholders

    offsets, saw_table = block_slot_insert_offsets(swapped)
    had_html_blocks = bool(offsets) or saw_table
    if not offsets:
        if saw_table:
            # Table-only content leaves no paragraph slot, so the marker goes into the first
            # cell's first paragraph, which lies inside the write's Insert redline: Accept All
            # keeps the copy there and Reject All removes it with the table. The offset must
            # sit inside the cell's <p> (or heading) when present, not before it, or the import
            # adds an empty paragraph to the cell.
            cell_match = _FIRST_CELL_PARA_RE.search(swapped)
            if cell_match is not None:
                offsets.append(cell_match.end())
        else:
            # Match html_import_styles.plain_paragraphs: blank lines split plain text into paragraphs,
            # while single newlines become <br> inside the same paragraph.
            pos = 0
            for sep in re.finditer(r"(?:\r?\n){2,}", swapped):
                if swapped[pos : sep.start()].strip():
                    offsets.append(sep.start())
                pos = sep.end()
            if swapped[pos:].strip():
                offsets.append(len(swapped))
    nonce = uuid.uuid4().hex[:8]
    placed: list[tuple[int, _KeptFrame]] = []
    for idx, (slot, frame) in enumerate(frames):
        insert_pos = _nearest_insert_offset(offsets, slot)
        if insert_pos is None:
            continue
        marker = "wa%ssfr%d" % (nonce, idx)
        placed.append((insert_pos, frame._replace(marker=marker)))
    if not placed:
        return swapped, []
    # Insert from highest offset to lowest so earlier offsets stay valid; group equal offsets in order.
    by_pos: dict[int, list[str]] = {}
    for insert_pos, frame in placed:
        by_pos.setdefault(insert_pos, []).append(frame.marker)
    for insert_pos in sorted(by_pos, reverse=True):
        swapped = swapped[:insert_pos] + "".join(by_pos[insert_pos]) + swapped[insert_pos:]
    kept_frames = [frame for _pos, frame in placed]
    if had_html_blocks:
        swapped = _move_at_paragraph_markers(swapped, [frame.marker for frame in kept_frames])
    return swapped, kept_frames


def _mark_unshown_frames(unshown: _UnshownFrames) -> list[_KeptFrame]:
    """Place a temporary marker in each kept frame's paired written paragraph.

    Relies on an unrecorded selection write leaving the element count before and after the
    replaced range unchanged (a partly covered first paragraph keeps its head in the same
    element), so ``count = unshown.covered + len(elements) - unshown.total`` is the exact size
    of the written region starting at ``unshown.first``. Uses the same pairing rule as
    ``host_para_props.restore_host_para_props``: when the write produced as many top-level
    elements as it replaced and slot *k* is a paragraph, frame *k* stays on slot *k*;
    otherwise it goes to the first written paragraph (or the next paragraph after the region
    if the region has none).
    """
    elements = list(iter_elements(unshown.text.createEnumeration()))
    count = unshown.covered + len(elements) - unshown.total
    if count < 0:
        log.debug(
            "mark_unshown_frames: negative written region count=%d (covered=%d, total=%d, now=%d)",
            count,
            unshown.covered,
            unshown.total,
            len(elements),
        )
        count = 0
    region = elements[unshown.first:unshown.first + count]
    paras = (
        [el for el in region if supports_service(el, "com.sun.star.text.Paragraph")]
        or [el for el in elements[unshown.first:] if supports_service(el, "com.sun.star.text.Paragraph")]
    )
    if not paras:
        return []
    nonce = uuid.uuid4().hex[:8]
    marked: list[_KeptFrame] = []
    for idx, (slot, frame) in enumerate(unshown.frames):
        if count == unshown.covered and supports_service(region[slot], "com.sun.star.text.Paragraph"):
            host = region[slot]
        else:
            host = paras[0]
        marker = "wa%sfrm%d" % (nonce, idx)
        unshown.text.insertString(host.getEnd(), marker, False)
        marked.append(frame._replace(marker=marker))
    return marked


def _capture_frame_wrappers(
    model: Any,
    content: str,
    nonce: str,
    *,
    ctx: Any = None,
    target_range: Any = None,
    full_document: bool = False,
) -> tuple[str, list[_KeptFrame]]:
    """Swap unchanged text-frame, text-shape, and floating-math wrappers for markers.

    Runs before image-placeholder swapping so an image inside an unchanged caption frame or
    nested frame travels with its outer frame rather than being treated as a standalone body
    image. Wrappers whose inner text, formatting/style skeleton, or formula was edited are left
    untouched so a native frame edit imports normally instead of being silently discarded.
    An edited CustomShape wrapper in the replaced range (or anywhere, for ``full_document``)
    is refused with ``OBJECT_IN_REPLACE_RANGE``: StarWriter would import that wrapper as a
    plain TextFrame and drop the shape's geometry, fill, border and position. The refusal
    asks the caller to keep the text-box wrapper as it was read, or to edit the box with
    ``shape_upsert``. Page-anchored wrappers with unchanged content are dropped outright
    without a marker so they neither duplicate nor leave a leading empty paragraph.
    """
    pending: list[tuple[str, str, FrameKind, Any, Any, bool]] = []
    swapped = content

    if "draw:text-box" in swapped:
        text_frames = uno_read(lambda: model.getTextFrames(), None)
        frame_ids = _container_id_map(text_frames)
        draw_shapes = _draw_shapes_by_id(model)
        exported_inners: dict[str, str] | None = None

        def _exported_inner_for(xhtml_key: str) -> str | None:
            nonlocal exported_inners
            if ctx is None:
                return None
            if exported_inners is None:
                exported_inners = _exported_frame_inners(model, ctx)
            return exported_inners.get(xhtml_key)

        chunks: list[str] = []
        pos = 0
        for match in _TEXTBOX_OPEN_RE.finditer(swapped):
            if match.start() < pos:
                continue
            raw_id = html_mod.unescape(match.group(2))
            inner_self_closing = match.group(0).rstrip().endswith("/>")
            tag_end = _text_box_end(swapped, match)
            if tag_end is None:
                continue
            inner_html = "" if inner_self_closing else swapped[match.end():tag_end]
            end = tag_end
            tail = _FRAME_TAIL_RE.match(swapped, end)
            if tail is not None:
                end = tail.end()
            # Prefer a non-FrameShape on the draw page so a shape with an attached TextBox
            # is kept as its owning shape rather than its hidden frame.
            kind: FrameKind
            if raw_id in draw_shapes:
                resolved = _resolve_unique_id(
                    raw_id, draw_shapes, target_range=target_range, kind_label="shape",
                )
                if resolved is None:
                    continue
                real_name, obj = resolved
                kind = "shape"
            else:
                resolved = _resolve_unique_id(
                    raw_id, frame_ids, container=text_frames, target_range=target_range, kind_label="frame",
                )
                if resolved is None:
                    continue
                real_name, obj = resolved
                kind = "frame"
            anchor = uno_read(lambda: obj.getPropertyValue("AnchorType"), None)
            if anchor is None:
                continue
            if not _frame_inner_unchanged(
                obj, kind, inner_html, get_exported_inner=partial(_exported_inner_for, raw_id),
            ):
                if (
                    kind == "shape"
                    and uno_read(lambda: obj.getShapeType(), "") == "com.sun.star.drawing.CustomShape"
                    and (full_document or _obj_in_range_paragraphs(obj, target_range))
                ):
                    where = (
                        "the document with target='full_document'"
                        if full_document
                        else "this range"
                    )
                    raise ToolExecutionError(
                        f"Cannot replace {where} because it contains drawing shape {real_name!r} "
                        "(Frame), whose text or formatting the replacement would rebuild as a "
                        "plain frame. Nothing was changed. Keep the text-box wrapper as it was "
                        "read, or edit the box with shape_upsert.",
                        code="OBJECT_IN_REPLACE_RANGE",
                    )
                continue
            chunks.append(swapped[pos:match.start()])
            if anchor.value != "AT_PAGE":
                marker = "wa%sfrm%d" % (nonce, len(pending))
                pending.append(
                    (
                        marker,
                        real_name,
                        kind,
                        obj,
                        anchor,
                        full_document or _obj_in_range_paragraphs(obj, target_range),
                    )
                )
                chunks.append(marker)
            pos = end
        if chunks:
            chunks.append(swapped[pos:])
            swapped = "".join(chunks)

    if "is a draw:frame." in swapped and _FLOATING_MATH_RE.search(swapped):
        embedded = uno_read(lambda: model.getEmbeddedObjects(), None)
        embedded_ids = _container_id_map(embedded)
        with contextlib.ExitStack() as math_stack:
            math_batch: MathExportBatch | None = None

            def _get_math_batch() -> MathExportBatch | None:
                nonlocal math_batch
                if ctx is None:
                    return None
                if math_batch is None:
                    math_batch = math_stack.enter_context(MathExportBatch(ctx))
                return math_batch

            def _swap_math(match: re.Match[str]) -> str:
                raw_id = html_mod.unescape(match.group(1))
                resolved = _resolve_unique_id(
                    raw_id, embedded_ids, container=embedded, target_range=target_range, kind_label="formula",
                )
                if resolved is None:
                    return match.group(0)
                real_name, obj = resolved
                anchor = uno_read(lambda: obj.getPropertyValue("AnchorType"), None)
                if anchor is None or anchor.value == "AS_CHARACTER":
                    return match.group(0)
                if not _floating_math_unchanged(obj, match.group("math"), _get_math_batch):
                    return match.group(0)
                if anchor.value == "AT_PAGE":
                    return ""
                marker = "wa%sfrm%d" % (nonce, len(pending))
                pending.append(
                    (
                        marker,
                        real_name,
                        "embedded",
                        obj,
                        anchor,
                        full_document or _obj_in_range_paragraphs(obj, target_range),
                    )
                )
                return marker

            swapped = _FLOATING_MATH_RE.sub(_swap_math, swapped)

    if not pending:
        return swapped, []

    at_para_markers = [marker for marker, _name, _kind, _obj, anchor, _in_range in pending if anchor.value == "AT_PARAGRAPH"]
    if at_para_markers:
        swapped = _move_at_paragraph_markers(swapped, at_para_markers)

    transferables = _frame_transferables(
        model, [(obj, name, kind) for _marker, name, kind, obj, _anchor, _in_range in pending], ctx=ctx
    )

    kept_frames = [
        _KeptFrame(
            marker,
            name,
            kind,
            obj,
            anchor,
            xfer,
            in_replaced_range=in_range,
            position=_read_shape_position(obj, kind),
        )
        for (marker, name, kind, obj, anchor, in_range), xfer in zip(pending, transferables)
    ]
    return swapped, kept_frames


def capture_placeholder_images(
    model: Any,
    content: str,
    *,
    ctx: Any = None,
    target_range: Any = None,
    full_document: bool = False,
) -> tuple[str, list[KeptPlaceholder]]:
    """Swap data-less image wrappers and unchanged frame wrappers in *content* for text markers.

    Runs BEFORE the edit deletes anything: pictures and frame transferables are captured now,
    while the originals still exist (with review off, deleting their paragraph disposes of them).
    Raises ToolExecutionError -- nothing changed yet -- when an image has no data and names no
    picture here, instead of losing it.
    """
    if not content or (
        not _EMPTY_IMG_RE.search(content)
        and "draw:text-box" not in content
        and "is a draw:frame." not in content
    ):
        return content, []
    nonce = uuid.uuid4().hex[:8]
    swapped, kept_frames = _capture_frame_wrappers(
        model, content, nonce, ctx=ctx, target_range=target_range, full_document=full_document,
    )
    kept: list[KeptPlaceholder] = list(kept_frames)
    if not _EMPTY_IMG_RE.search(swapped):
        return swapped, kept
    graphics = uno_read(lambda: model.getGraphicObjects(), None)
    id_map = _graphic_id_map(graphics)
    kept_imgs: list[_KeptImage] = []
    missing: list[str] = []
    ambiguous: dict[str, list[str]] = {}

    def _swap(match: re.Match[str]) -> str:
        raw_id = html_mod.unescape(match.group(2))
        real_name, obj, amb = _resolve_graphic(graphics, id_map, raw_id)
        if amb:
            ambiguous[raw_id] = amb
            return match.group(0)
        if obj is None or real_name is None:
            missing.append(raw_id)
            return match.group(0)
        marker = "wa%simg%d" % (nonce, len(kept_imgs))
        kept_imgs.append(
            _read_picture(obj, marker, real_name)._replace(
                in_replaced_range=full_document or _obj_in_range_paragraphs(obj, target_range)
            )
        )
        return marker

    swapped = _IMAGE_PLACEHOLDER_RE.sub(_swap, swapped)
    if ambiguous or missing or _EMPTY_IMG_RE.search(swapped):
        _refuse_lost_images(model, missing, list(ambiguous.items()))
    linked: set[str] = set()

    def _note_link(match: re.Match[str]) -> str:
        linked.update(_MARKER_RE.findall(match.group(2)))
        trail = match.group(3)
        return match.group(1) + match.group(2) + "</a>" + ("" if "\n" in trail or "\r" in trail else trail)

    swapped = _LINKED_MARKERS_RE.sub(_note_link, swapped)
    kept.extend(k._replace(linked=k.marker in linked) for k in kept_imgs)
    return swapped, kept


def capture_region_images(model: Any, text_obj: Any, html: str) -> tuple[str, list[_RegionImage]]:
    """Unwrap exported image frames in *html* and tag each ``<img>`` with a unique name.

    Runs BEFORE the region is cleared so data-less placeholders (``src=""``) can
    read their picture from *model* and unknown or colliding data-less images can
    be refused before anything changes.
    """
    if not html or "<img" not in html.lower():
        return html, []
    graphics = uno_read(lambda: model.getGraphicObjects(), None)
    id_map = _graphic_id_map(graphics)
    images: list[_RegionImage] = []
    missing: list[str] = []
    ambiguous: dict[str, list[str]] = {}
    nonce = uuid.uuid4().hex[:8]

    def _swap(match: re.Match[str]) -> str:
        raw_id = html_mod.unescape(match.group(2))
        img = match.group("img")
        no_data = bool(_EMPTY_IMG_RE.search(img))
        real_name, obj, amb = _resolve_graphic(graphics, id_map, raw_id)
        if amb and no_data:
            ambiguous[raw_id] = amb
            return match.group(0)
        if no_data and (obj is None or real_name is None):
            missing.append(raw_id)
            return match.group(0)
        resolved_name = real_name if real_name is not None else raw_id
        marker = "wa%simg%d" % (nonce, len(images))
        if obj is not None:
            pic_obj: Any = obj
            kept = _read_picture(pic_obj, marker, resolved_name)
            in_region = (
                kept.anchor.value != "AT_PAGE"
                and uno_read(lambda: uno_same(pic_obj.getAnchor().getText(), text_obj), False) is True
            )
        else:
            kept = None
            in_region = False
        images.append(_RegionImage(marker, resolved_name, kept, no_data, in_region))
        if no_data:
            # StarWriter creates no graphic for <img src="">, so supply a 1x1 PNG stand-in
            # for the import and swap the original graphic back in restore_region_images.
            img = re.sub(
                r'\bsrc\s*=\s*(["\'])\s*\1',
                f'src="{_1PX_PNG_DATA_URI}"',
                img,
                count=1,
                flags=re.IGNORECASE,
            )
        # StarWriter's HTML import (HtmlOptionId::NAME -> SetFormatName in
        # sw/source/filter/html/htmlgrin.cxx) names the imported graphic from name=,
        # and border="0" stops a hyperlinked image from gaining 53/100 mm padding.
        return '<img name="%s" border="0"' % marker + img[4:]

    swapped = _FRAME_IMAGE_RE.sub(_swap, html)
    if ambiguous or missing or _EMPTY_IMG_RE.search(swapped):
        _refuse_lost_images(model, missing, list(ambiguous.items()))
    linked: set[str] = set()
    for m in _LINKED_REGION_IMGS_RE.finditer(swapped):
        linked.update(_MARKER_RE.findall(m.group(0)))
    return swapped, [img._replace(linked=img.marker in linked) for img in images]


def restore_region_images(model: Any, images: list[_RegionImage]) -> None:
    """Restore each region image's anchor, placement, name, and graphic after HTML import."""
    if not images:
        return
    graphics = uno_read(lambda: model.getGraphicObjects(), None)
    for image in images:
        if graphics is None or not uno_read(lambda: graphics.hasByName(image.marker), False):
            raise ToolExecutionError(f"Image {image.name!r} was lost during region import.")
        imported = graphics.getByName(image.marker)
        kept = image.kept
        if kept is None or kept.anchor.value == "AT_PAGE":
            if image.no_data and kept is not None:
                imported.Graphic = kept.graphic
            try:
                imported.setName(image.name)
            except Exception as exc:
                reraise_if_disposed(exc)
            continue
        # Only a graphic anchored directly in text_obj can survive the clear; a cell
        # original's _deleted_by_the_edit answers False even though Accept removes the table.
        if image.in_region and not _deleted_by_the_edit(model, kept.original, image.name):
            if image.linked or kept.props.get("HyperLinkURL"):
                _set_link(kept.original, _merged_link(imported, kept.props))
            imported.dispose()
            continue
        anchor = imported.getAnchor()
        anchor_text = anchor.getText()
        cursor = anchor_text.createTextCursorByRange(anchor.getStart())
        size = imported.getSize()
        props = dict(kept.props)
        try:
            props["Title"] = imported.getPropertyValue("Title")
        except Exception as exc:
            reraise_if_disposed(exc)
        if image.linked or props.get("HyperLinkURL"):
            props.update(_merged_link(imported, kept.props))
        graphic = kept.graphic if image.no_data else imported.getPropertyValue("Graphic")
        imported.dispose()
        # Insert a new TextGraphicObject instead of setting AnchorType on the imported one:
        # re-anchoring an imported graphic leaves two logos on a single Undo.
        _insert_copy(
            model,
            anchor_text,
            cursor,
            name=image.name,
            graphic=graphic,
            anchor=kept.anchor,
            size=size,
            props=props,
            absorb=False,
        )


_CONTAINER_GETTERS: dict[Literal["image", "frame", "embedded"], Callable[[Any], Any]] = {
    "image": lambda m: m.getGraphicObjects(),
    "frame": lambda m: m.getTextFrames(),
    "embedded": lambda m: m.getEmbeddedObjects(),
}


def _exists_in_model(model: Any, original: Any, name: str, kind: KeptKind) -> bool:
    if kind == "shape":
        return any(uno_same(shape, original) is True for shape in _draw_page_shapes(model))
    return bool(_CONTAINER_GETTERS[kind](model).hasByName(name))


def _deleted_by_the_edit(model: Any, original: Any, name: str, *, kind: KeptKind = "image") -> bool:
    """True when the edit removed *original*: missing from its container or disposed
    (review off), or Accept All would remove it under a pending tracked deletion (review on).
    Also walks outwards through enclosing table cells and ``SwXTextFrame`` boxes so an object
    inside a struck text box (including inside a table in that box) counts as deleted. Anything
    else stays in place and must not be duplicated, e.g. a search replace of the text of the
    paragraph a picture or frame is anchored to.
    """
    # Existence is tested before getAnchor() because a deleted fly can remain in its container
    # with a null anchor that crashes SwXFrame::getSwAnchor.
    try:
        if not _exists_in_model(model, original, name, kind):
            return True
    except Exception as exc:
        reraise_if_disposed(exc)
        log.warning("_deleted_by_the_edit: %s lookup failed for %r: %s", kind, name, exc)
        return True
    try:
        anchor = original.getAnchor()
    except Exception as exc:
        reraise_if_disposed(exc)
        return True
    if not is_recording_changes(model):
        return False
    deletions = TrackedDeletions(model)
    while anchor is not None:
        if deletions.removes_anchored(original):
            return True
        host = anchor.getText()
        # SwXCell::getPropertyValue("ParentText") climbs to the text holding the table
        # (sw/source/core/unocore/unotbl.cxx:1053-1070), handling nested cells inside a box.
        while host is not None and host.getImplementationName() == "SwXCell":
            host = host.getPropertyValue("ParentText")
        if host is None or host.getImplementationName() != "SwXTextFrame":
            break
        original, anchor = host, host.getAnchor()
    if anchor is None or original.getPropertyValue("AnchorType").value != "AT_PARAGRAPH":
        return False
    # A table the edit deletes whole takes its cells' objects; no deletion covers the cell text.
    table = uno_read(
        lambda: anchor.getText().createTextCursorByRange(anchor.getStart()).getPropertyValue("TextTable"),
        None,
    )
    return table is not None and table_is_all_deleted(model, table)


def _same_paragraph(range_a: Any, range_b: Any) -> bool:
    """True when *range_a* and *range_b* start in the same paragraph of the same XText."""
    def _check() -> bool:
        text_a = range_a.getText()
        text_b = range_b.getText()
        if uno_same(text_a, text_b) is not True:
            return False
        cur_a = text_a.createTextCursorByRange(range_a.getStart())
        cur_b = text_b.createTextCursorByRange(range_b.getStart())
        cur_a.gotoStartOfParagraph(False)
        cur_b.gotoStartOfParagraph(False)
        return bool(text_a.compareRegionStarts(cur_a, cur_b) == 0)

    return uno_read(_check, False) is True


def _reattach_if_drifted(model: Any, item: KeptPlaceholder, found: Any) -> None:
    """Snap a surviving AT_CHARACTER or AT_PARAGRAPH fly or AT_PARAGRAPH shape back to its marker.

    Skipped while Track Changes is recording because Writer's anchor move is untracked, so
    Reject All would not return the object to its prior offset (FRAMES-02 therefore remains
    open while recording). Text frames and pictures use ``SwXFrame::attach`` (accepts
    ``AT_PARAGRAPH`` and ``AT_CHARACTER``, rejects ``AS_CHARACTER``;
    ``sw/source/core/unocore/unoframe.cxx:3111-3116``). Drawing shapes move through
    ``TextRange`` because ``SwXShape::attach`` re-adds to the DrawPage (``unodraw.cxx:2080``).
    Restricted to objects that started in the replaced range (which can drift after a
    leftover-paragraph join) or ``AT_CHARACTER`` anchors still in *found*'s paragraph, so
    writing a block elsewhere never steals an object from its original paragraph.
    """
    anchor_val = item.anchor.value
    if anchor_val not in ("AT_CHARACTER", "AT_PARAGRAPH") or is_recording_changes(model):
        return
    is_shape = isinstance(item, _KeptFrame) and item.kind == "shape"
    if is_shape and anchor_val != "AT_PARAGRAPH":
        return
    cur_anchor = uno_read(lambda: item.original.getAnchor(), None)
    if cur_anchor is None:
        return
    same_para = _same_paragraph(cur_anchor, found)
    if anchor_val == "AT_PARAGRAPH":
        if not item.in_replaced_range or same_para:
            return
    else:
        if not (item.in_replaced_range or same_para):
            return
        found_text = found.getText()
        if uno_read(lambda: uno_same(cur_anchor.getText(), found_text), False) is not True:
            return
        if uno_read(lambda: found_text.compareRegionStarts(cur_anchor.getStart(), found.getStart()), 0) == 0:
            return
    if is_shape:
        # SwXShape::setPropertyValue (FN_TEXT_RANGE, sw/source/core/unocore/unodraw.cxx:1126)
        # moves the anchor on the existing shape in place (keeping glued connectors and z-order)
        # without recording its own undo step; LibreOffice's Undo restores the original anchor,
        # while Redo needs this callback.
        shape = item.original
        cursor = found.getText().createTextCursorByRange(found.getStart())

        def _move_shape_anchor() -> None:
            shape.setPropertyValue("TextRange", cursor.getStart())

        _move_shape_anchor()
        add_undo_action(model.getUndoManager(), _("Edit shape"), on_redo=_move_shape_anchor)
        return
    try:
        item.original.attach(found.getStart())
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("reattach %s %r failed: %s", anchor_val, item.name, exc)


def _restore_image_placeholders(model: Any, kept: list[KeptPlaceholder]) -> None:
    """Put a copy of each deleted picture or frame where its marker landed, and remove the marker."""
    search = model.createSearchDescriptor()
    search.SearchCaseSensitive = True

    # Resolve every marker first so a missing marker raises with nothing half-restored;
    # restore only on the normal path (the failure path deliberately does not insert objects,
    # because callers run under an atomic undo).
    plans: list[tuple[KeptPlaceholder, Any, bool]] = []
    for item in kept:
        kind: KeptKind = item.kind if isinstance(item, _KeptFrame) else "image"
        search.SearchString = item.marker
        found = model.findFirst(search)
        insert = (
            item.anchor.value != "AT_PAGE"
            and _deleted_by_the_edit(model, item.original, item.name, kind=kind)
        )
        # A surviving frame whose original anchor lay outside the replaced range (such as copying
        # a box to target='end', position='after', or another paragraph) pastes a copy at the
        # marker while leaving the original untouched.
        if (
            not insert
            and found is not None
            and isinstance(item, _KeptFrame)
            and item.anchor.value != "AT_PAGE"
            and not item.in_replaced_range
        ):
            cur_anchor = uno_read(lambda: item.original.getAnchor(), None)
            if cur_anchor is not None and not _same_paragraph(cur_anchor, found):
                if is_recording_changes(model) and "Insert" not in redline_kinds_covering(
                    redline_spans(model), paragraph_cursor(found.getText(), found)
                ):
                    raise ToolExecutionError(
                        f"Track Changes cannot record copying {kind} {item.name!r} into an existing "
                        f"paragraph, so Reject All would keep the copy. Put the {kind} in its own new "
                        "paragraph, or write with Track Changes off."
                    )
                insert = True
        if found is None:
            if insert:
                raise ToolExecutionError(f"Kept {kind} {item.name!r} marker not found after import")
            log.warning("kept %s %r: marker not found after the import", kind, item.name)
            continue
        if insert and isinstance(item, _KeptFrame) and item.transferable is None:
            raise ToolExecutionError(f"Kept {kind} {item.name!r} could not be captured for restore")
        plans.append((item, found, insert))

    needs_controller = any(
        insert and isinstance(item, _KeptFrame) for item, _found, insert in plans
    )
    controller = uno_read(lambda: model.getCurrentController(), None) if needs_controller else None
    if needs_controller and controller is None:
        raise ToolExecutionError("Document view controller unavailable to restore kept frame")

    selection_guard: Any = KeepViewSelection(controller) if needs_controller else contextlib.nullcontext()
    with selection_guard:
        for item, found, insert in plans:
            if not insert:
                # The original is still where it was (page-anchored, or inside what the edit
                # replaced): snap any drifted anchor back, apply any link change, and drop the
                # marker instead of adding a duplicate.
                _reattach_if_drifted(model, item, found)
                if isinstance(item, _KeptImage) and (item.linked or item.props.get("HyperLinkURL")):
                    _set_link(item.original, _merged_link(found, item.props))
                found.setString("")
                continue
            if isinstance(item, _KeptFrame):
                assert controller is not None
                before_shapes = _draw_page_shapes(model) if item.position is not None else ()
                controller.select(found)
                # Keep the pasted frame's untouched internal text out of Track Changes.
                with record_changes(model, False):
                    controller.insertTransferable(item.transferable)
                    if item.position is not None:
                        _restore_shape_position(model, before_shapes, item.position)
                if found.getString() == item.marker:
                    found.setString("")
                continue
            # Known LibreOffice limit (checked live, recorded or not): with review on, a picture in a
            # cell of a table this edit inserts keeps "Reject all" from removing that table. Accept is
            # right; Reject leaves the new table behind. Without the picture it would be lost instead.
            props = dict(item.props)
            # An unlinked picture inside a text link also has the link on its marker, so without
            # item.linked the marker's URL says nothing about the picture.
            if item.linked or props.get("HyperLinkURL"):
                props.update(_merged_link(found, props))
                if item.linked:
                    # Otherwise the anchor keeps a text link and the next export has <a> inside <a>.
                    with record_changes(model, False):
                        found.setPropertyValue("HyperLinkURL", "")
            _insert_copy(
                model,
                found.getText(),
                found,
                name=item.name,
                graphic=item.graphic,
                anchor=item.anchor,
                size=item.size,
                props=props,
                absorb=True,  # True: the marker text is replaced
            )


class keep_placeholder_images:  # Named like a function: callers write ``with keep_placeholder_images(...):``.
    """Return *content* with data-less images and kept frames swapped for markers; restore after.

    Callers that delete content before entering this context (such as
    ``_edit_full_document`` clearing leading tables) pass *pre_swapped* from
    ``capture_placeholder_images`` so pictures and frames are read before anything is deleted.
    When *unshown_frames_range* (the range the write will clear) is given and Track Changes is off,
    any ``AT_PARAGRAPH`` text frames and drawing shapes anchored in it that *content* does not carry
    are captured before the clear when it spans several paragraphs, and restored or re-anchored
    afterwards. While Track Changes is recording and *unshown_frames_range* or *target_range* is
    given, uncarried ``AT_PARAGRAPH`` text frames and drawing shapes on paragraphs covered whole by
    that range get temporary write-side markers so ``_restore_image_placeholders`` pastes a copy
    when the edit strikes their host paragraph.

    Implemented as a class rather than ``@contextmanager`` so a UNO exception
    from the block reaches the caller unchanged (see
    ``plugin.doc.compound_undo.UndoStepOrRollback``).
    """

    _model: Any
    _content: str
    _ctx: Any
    _target_range: Any
    _full_document: bool
    _pre_swapped: tuple[str, list[KeptPlaceholder]] | None
    _unshown_frames_range: Any
    _kept: list[KeptPlaceholder]
    _unshown: _UnshownFrames | None

    def __init__(
        self,
        model: Any,
        content: str,
        *,
        ctx: Any = None,
        target_range: Any = None,
        full_document: bool = False,
        pre_swapped: tuple[str, list[KeptPlaceholder]] | None = None,
        unshown_frames_range: Any = None,
    ) -> None:
        self._model = model
        self._content = content
        self._ctx = ctx
        self._target_range = target_range
        self._full_document = full_document
        self._pre_swapped = pre_swapped
        self._unshown_frames_range = unshown_frames_range
        self._kept = []
        self._unshown = None

    @property
    def kept_originals(self) -> tuple[Any, ...]:
        """Live UNO objects already swapped for markers so callers do not dispose them as rebuilt."""
        return tuple(item.original for item in self._kept)

    def __enter__(self) -> str:
        swapped, self._kept = (
            self._pre_swapped
            if self._pre_swapped is not None
            else capture_placeholder_images(
                self._model,
                self._content,
                ctx=self._ctx,
                target_range=self._target_range,
                full_document=self._full_document,
            )
        )
        recording = is_recording_changes(self._model)
        if recording:
            rec_range = self._unshown_frames_range if self._unshown_frames_range is not None else self._target_range
            if rec_range is not None:
                swapped, rec_frames = _capture_recorded_unshown_frames(
                    self._model, rec_range, self._kept, self._content, swapped, ctx=self._ctx,
                )
                self._kept.extend(rec_frames)
        elif self._unshown_frames_range is not None:
            self._unshown = _capture_unshown_frames(
                self._model, self._unshown_frames_range, self._kept, self._content, ctx=self._ctx,
            )
        return swapped

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        if exc_type is None:
            if self._unshown is not None:
                self._kept.extend(_mark_unshown_frames(self._unshown))
            if self._kept:
                _restore_image_placeholders(self._model, self._kept)
