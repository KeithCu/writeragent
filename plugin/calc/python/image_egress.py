# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Insert matplotlib image payloads on Calc sheets (=PYTHON / chat tool).

Supports multiple plot shapes per cell via indexed shape slots with reuse.
"""

from __future__ import annotations

from functools import partial
import hashlib
import logging
import os
import re
import struct
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn
import uno
from com.sun.star.awt import Point, Size
from com.sun.star.xml import AttributeData

from plugin.calc.calc_utils import get_cell_geometry, selection_top_left_cell, sheet_is_rtl
from plugin.calc.python.formula_edit import match_py_alias, normalize_formula_string
from plugin.calc.python.formula_locator_cache import FormulaOrigin, locate_formula_cell_in_doc
from plugin.doc.compound_undo import UndoLock, add_undo_action, is_undo_locked
from plugin.framework.errors import best_effort, uno_read
from plugin.framework.i18n import _
from plugin.framework.queue_executor import main
from plugin.framework.uno_context import supports_service, uno_same
from plugin.scripting.payload_codec import write_image_payload_to_temp

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)


# Default chart overlay size for unmerged single cells: 10 cm x 6 cm (10000 x 6000 in 1/100 mm).
# Design decision: When a user merges a block of cells (e.g. B2:H18) as a chart placeholder,
# we fit the shape to that merged area (ResizeWithCell=True). For an ordinary 1x1 cell or a
# thin 1-row merged strip (e.g. A1:H1 banner), setting shape size to cell_size would crush
# the chart to a tiny sliver; instead we use DEFAULT_CHART_SIZE and keep ResizeWithCell=False.
DEFAULT_CHART_SIZE_WIDTH = 10000
DEFAULT_CHART_SIZE_HEIGHT = 6000
MIN_CHART_PLACEHOLDER_WIDTH = 4000
MIN_CHART_PLACEHOLDER_HEIGHT = 3000

# Slot 0 starts this far (1/100 mm) inside the far edge of the cell. Calc
# anchors a moved shape to the cell under its top-left corner (ScDrawView adjustAnchoredPosition,
# drawvie3.cxx); exactly on the edge that is the next column, and smaller insets round onto the
# next column for some widths (2: 89 of 228 LTR; 5: 1 of 160 RTL; 10: none). Anchoring on the
# cell lets the plot follow a cut and pasted formula.
_PLOT_EDGE_INSET = 10

# Only shapes we created for a plot are replaced on the next insert. A user
# image is also a GraphicObjectShape, so matching on the anchor alone would
# overwrite it; the ``WriterAgentPlot`` name prefix is checked too.
_DRAW_GRAPHIC_SERVICE = "com.sun.star.drawing.GraphicObjectShape"
_PLOT_SHAPE_NAME_PREFIX = "WriterAgentPlot"
_IMAGE_ANNOTATION_PREFIX = "WriterAgent image: "

# Each plot shape carries a wa-plot:<oc>,<or>[@<ac>,<ar>][:<sha>][;formula] tag naming its owner
# formula cell, the shape's anchor cell when the tag was written, the SHA-256 digest of its
# image, and whether =PY() placed or refreshed it. `;formula` is absent on a tool or Run
# Python Script plot, so a non-image recalc of the owner cell can delete the formula's
# pictures and leave the tool's. Recording the anchor lets a later recalc distinguish a plot
# that shifted with its formula (row/column insert or delete) from one moved by the user.
# The tag lives in UserDefinedAttributes, which ODF keeps as a namespaced attribute on the
# shape, so the shape's Description (alt text) stays the user's. Because XLSX drops
# UserDefinedAttributes, the tag without the digest (the `;formula` mark stays) is also
# stored at the end of the shape's Name.
_PLOT_TAG_ATTR = "wa:plot"
_PLOT_TAG_NAMESPACE = "urn:writeragent:plot"

# XLSX drops UserDefinedAttributes but keeps shape names, so the tag (without the digest, with
# `;formula` when a formula placed the plot) is also the end of the name. Anything else after
# the slot, such as the " 1" MakeNameUnique gives a pasted copy, is not a slot.
_FORMULA_PLOT_MARK = ";formula"
_PLOT_NAME_RE = re.compile(
    rf"{re.escape(_PLOT_SHAPE_NAME_PREFIX)}(?:_([2-9]|[1-9][0-9]+))?"
    rf"(?: (wa-plot:\d+,\d+(?:@\d+,\d+)?(?:{re.escape(_FORMULA_PLOT_MARK)})?))?"
)


class _PlotTag(NamedTuple):
    owner: tuple[int, int]
    sha: str | None
    anchor: tuple[int, int] | None
    # Read from Name because UserDefinedAttributes is absent (reloaded from XLSX).
    from_name: bool = False
    # True when =PY() placed or refreshed the plot. A tool plot leaves this false.
    by_formula: bool = False


def _plot_slot_name(image_index: int) -> str:
    """Slot name for a plot shape: WriterAgentPlot for 0, WriterAgentPlot_{index+1} for rest."""
    return _PLOT_SHAPE_NAME_PREFIX if image_index == 0 else f"{_PLOT_SHAPE_NAME_PREFIX}_{image_index + 1}"


def _plot_slot_index(name: str) -> int | None:
    """Slot index: 0 for WriterAgentPlot, N-1 for WriterAgentPlot_N (N>=2), with optional wa-plot tag.

    Only WriterAgentPlot or WriterAgentPlot_N (N≥2, no sign/underscore/leading zero), optionally
    followed by a space and a wa-plot tag, are slots; loose int() parsing mis-reads names like
    WriterAgentPlot_1_0 or pasted copies like WriterAgentPlot 1.
    """
    match = _PLOT_NAME_RE.fullmatch(name)
    if match is None:
        return None
    suffix = match.group(1)
    return 0 if suffix is None else int(suffix) - 1


_SVG_UNIT_TO_MM = {
    "px": 25.4 / 96.0,
    "pt": 0.3528,
    "in": 25.4,
    "cm": 10.0,
    "mm": 1.0,
}


def _parse_svg_dimension(val_str: str) -> float | None:
    m = re.match(r"^\s*([0-9]*\.?[0-9]+)\s*(pt|px|in|cm|mm)?\s*$", val_str)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or "px"
    return num * _SVG_UNIT_TO_MM[unit]


def _intrinsic_aspect(data: bytes) -> tuple[int, int] | None:
    """Parse intrinsic width and height from PNG or SVG image bytes."""
    if len(data) >= 24 and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        if w > 0 and h > 0:
            return (w, h)
        return None

    text = data[:8192].decode("utf-8", "ignore")

    svg_match = re.search(r"<svg\b([^>]*)>", text, re.IGNORECASE)
    if svg_match:
        attrs = svg_match.group(1)
        w_match = re.search(r'\bwidth\s*=\s*["\']([^"\']+)["\']', attrs, re.IGNORECASE)
        h_match = re.search(r'\bheight\s*=\s*["\']([^"\']+)["\']', attrs, re.IGNORECASE)
        if w_match and h_match:
            w_val = _parse_svg_dimension(w_match.group(1))
            h_val = _parse_svg_dimension(h_match.group(1))
            if w_val is not None and h_val is not None and w_val > 0 and h_val > 0:
                return (round(w_val * 1000), round(h_val * 1000))
        vb_match = re.search(r'\bviewBox\s*=\s*["\']([^"\']+)["\']', attrs, re.IGNORECASE)
        if vb_match:
            parts = re.split(r"[\s,]+", vb_match.group(1).strip())
            if len(parts) >= 4:
                try:
                    vb_w = float(parts[2])
                    vb_h = float(parts[3])
                    if vb_w > 0 and vb_h > 0:
                        return (round(vb_w * 1000), round(vb_h * 1000))
                except ValueError:
                    pass
    return None


def _aspect_size(aspect: tuple[int, int] | None, long_side: int = DEFAULT_CHART_SIZE_WIDTH) -> Any:
    """Calculate Size maintaining aspect ratio, with the longer side set to long_side."""
    if aspect is None:
        return Size(long_side, round(long_side * DEFAULT_CHART_SIZE_HEIGHT / DEFAULT_CHART_SIZE_WIDTH))
    w, h = aspect
    major = max(w, h)
    minor = min(w, h)
    short_side = max(1000, round(long_side * minor / major))
    if w >= h:
        return Size(long_side, short_side)
    else:
        return Size(short_side, long_side)


def _aspect_ratio_changed(old_w: int, old_h: int, new_w: int, new_h: int) -> bool:
    """True when new aspect ratio differs from old aspect ratio by more than 1%."""
    if old_w <= 0 or old_h <= 0 or new_w <= 0 or new_h <= 0:
        return False
    old_ratio = old_w / old_h
    new_ratio = new_w / new_h
    return abs(old_ratio - new_ratio) > 0.01 * max(old_ratio, new_ratio)


def _format_plot_tag(
    owner: tuple[int, int],
    anchor: tuple[int, int] | None,
    sha: str | None = None,
    *,
    by_formula: bool = False,
) -> str:
    """Format owner cell, optional anchor cell, optional SHA-256 digest, and the formula mark as a wa-plot tag.

    ``;formula`` is written only for a plot ``=PY()`` placed or refreshed. The Name copy omits
    the digest and keeps the mark, so an XLSX reload can still tell a formula plot from a tool plot.
    """
    base = f"wa-plot:{owner[0]},{owner[1]}"
    if anchor is not None:
        base += f"@{anchor[0]},{anchor[1]}"
    if sha:
        base = f"{base}:{sha}"
    if by_formula:
        base += _FORMULA_PLOT_MARK
    return base


def _parse_col_row(text: str) -> tuple[int, int] | None:
    """Parse '<col>,<row>' into (col, row), or None."""
    c_str, sep, r_str = text.partition(",")
    if not sep:
        return None
    try:
        return (int(c_str), int(r_str))
    except ValueError:
        return None


def _parse_plot_tag(desc: Any) -> _PlotTag | None:
    """Parse a wa-plot tag into _PlotTag(owner, sha, anchor, by_formula).

    Accepts ``wa-plot:<oc>,<or>[@<ac>,<ar>][:<sha>][;formula]`` and the 0.9.1
    ``wa-plot:<oc>,<or>[:<sha>]`` format (with ``anchor=None``). ``;formula`` means
    ``=PY()`` placed or refreshed the plot. Returns None if *desc* is not a valid
    wa-plot tag or has an unparsable anchor.
    """
    if not isinstance(desc, str) or not desc.startswith("wa-plot:"):
        return None
    body, mark, extra = desc.partition(_FORMULA_PLOT_MARK)
    if mark and extra:
        return None
    rest = body[len("wa-plot:") :]
    head, colon, sha_part = rest.partition(":")
    sha = sha_part if (colon and sha_part) else None

    owner_part, at, anchor_part = head.partition("@")
    owner = _parse_col_row(owner_part)
    if owner is None:
        return None

    anchor: tuple[int, int] | None = None
    if at:
        anchor = _parse_col_row(anchor_part)
        if anchor is None:
            return None

    return _PlotTag(owner=owner, sha=sha, anchor=anchor, by_formula=bool(mark))


def _read_plot_tag(shape: Any) -> _PlotTag | None:
    """Return the shape's parsed wa-plot tag from UserDefinedAttributes or Name, or None."""
    try:
        attrs = shape.getPropertyValue("UserDefinedAttributes")
        if attrs is not None and attrs.hasByName(_PLOT_TAG_ATTR):
            return _parse_plot_tag(attrs.getByName(_PLOT_TAG_ATTR).Value)
        name = shape.getPropertyValue("Name")
        match = _PLOT_NAME_RE.fullmatch(name)
        tag = _parse_plot_tag(match.group(2)) if match is not None else None
        return tag._replace(from_name=True) if tag is not None else None
    except (AttributeError, TypeError):
        return None


def _record_plot_tag(shape: Any, target_cell: Any, sha: str | None, *, by_formula: bool = False) -> None:
    """Store the owner formula cell, anchor cell at write time, image digest, and formula mark in UserDefinedAttributes, and the tag without digest on Name.

    ``by_formula`` is true when ``=PY()`` placed or refreshed the plot. A tool insert leaves
    it false, so a later non-image recalc of that cell does not delete the tool's picture.
    Recording the anchor cell lets a later recalc tell a formula+plot move apart from a
    user drag (see ``_shape_matches_target_cell``). Edits to the attribute container take
    effect when it is set back on the shape. An unchanged tag skips that write, so a recalc
    with the same image does not mark the document modified.
    """
    _sheet, col, row = _cell_address_key(target_cell)
    owner = (col, row)
    anchor = _anchor_cell(shape)
    tag = _format_plot_tag(owner, anchor, sha, by_formula=by_formula)
    try:
        old_name = shape.getPropertyValue("Name")
        name = f"{old_name.partition(' ')[0]} {_format_plot_tag(owner, anchor, by_formula=by_formula)}"
        if name != old_name:
            shape.setPropertyValue("Name", name)
        attrs = shape.getPropertyValue("UserDefinedAttributes")
        data = AttributeData()
        data.Namespace = _PLOT_TAG_NAMESPACE
        data.Type = "CDATA"
        data.Value = tag
        if not attrs.hasByName(_PLOT_TAG_ATTR):
            attrs.insertByName(_PLOT_TAG_ATTR, data)
        elif attrs.getByName(_PLOT_TAG_ATTR).Value != tag:
            attrs.replaceByName(_PLOT_TAG_ATTR, data)
        else:
            return
        shape.setPropertyValue("UserDefinedAttributes", attrs)
    except (AttributeError, TypeError):
        log.debug("could not record plot tag", exc_info=True)


def _graphic_aspect(shape: Any) -> tuple[tuple[int, int] | None, Any]:
    """The shape's current graphic, and that graphic's logical size.

    The graphic is None when the shape has no picture. The size is None when
    Size100thMM cannot be read. A 0 by 0 size is still a loaded picture.
    """
    graphic = None
    try:
        graphic = shape.getPropertyValue("Graphic")
        if graphic is None:
            return None, None
        size = graphic.getPropertyValue("Size100thMM")
        return (size.Width, size.Height), graphic
    except (AttributeError, TypeError):
        return None, graphic


def _has_graphic(shape: Any) -> bool:
    """True when the shape's Graphic property holds a loaded picture.

    ``GraphicURL`` stores a picture only when ``loadFromURL`` returns one, and
    throws ``IllegalArgumentException`` otherwise
    (``SvxGraphicObject::setPropertyValueImpl``, ``OWN_ATTR_GRAPHIC_URL`` then
    ``if (!bOk)``, ``svx/source/unodraw/unoshap2.cxx``). Callers still check
    after a setter that returned. A refresh can meet a saved empty placeholder
    that has no picture to keep, and a future setter may accept the URL without
    storing a graphic. An empty reference is None. A loaded PNG or SVG can
    still report ``Size100thMM`` of 0 by 0, so a zero size is not a missing
    picture.
    """
    try:
        return shape.getPropertyValue("Graphic") is not None
    except (AttributeError, TypeError):
        return False


def _formula_axis_hidden(sheet: Any, cell: Any) -> bool:
    """True when the formula cell's row or column is hidden.

    Checks IsVisible on the formula cell's row and column. Missing API means visible.
    """
    try:
        addr = cell.getCellAddress()
        row = sheet.getRows().getByIndex(addr.Row)
        col = sheet.getColumns().getByIndex(addr.Column)
        return not row.IsVisible or not col.IsVisible
    except (AttributeError, TypeError, IndexError):
        return False


def _slot_edge(pos: Any, size: Any, rtl: bool) -> int:
    """Calculate the far outer edge coordinate for slot chaining."""
    if rtl:
        return pos.X
    return pos.X + size.Width


def _resolve_slot(slots: list[tuple[Any, int]], index: int) -> Any | None:
    """Resolve an existing plot shape by slot index from the scanned slots."""
    return next((s for s, slot_idx in slots if slot_idx == index), None)


def _slot_cursor(
    cell_pos: Any,
    cell_size: Any,
    image_index: int,
    slots: list[tuple[Any, int]],
    rtl: bool,
) -> tuple[int, int]:
    """Calculate the cursor (x, y) for placing a non-fill shape at image_index.

    Starts just inside the far edge of the cell or merged range (right in LTR, left
    in RTL; matching Collabora Online's ``ScViewFunc::InsertPythonPlotPictures`` in ``viewfun7.cxx``
    for direction) so the plot does not cover the cell. For each slot index < image_index, if
    the slot shape is resolved, advances the cursor to that shape's live outer edge and aligns
    to its top Y. A missing slot is skipped and the cursor follows the last earlier slot that
    exists.

    In RTL sheets (TableLayout == 1), Calc core mirrors visual cell bounds
    (sc/source/core/data/documen3.cxx:2092 ScDocument::GetMMRect via MirrorRectRTL when
    IsNegativePage). UNO X values are then negative (mirrored): Position.X is the left visual
    edge and Position.X + Width is the right visual edge, so slots chain leftwards from the
    left edge.
    """
    # A hidden column has zero width, so clamp the inset so the start stays inside the cell.
    inset = min(_PLOT_EDGE_INSET, cell_size.Width)
    edge = _slot_edge(cell_pos, cell_size, rtl)
    cursor_x = edge + inset if rtl else edge - inset
    cursor_y = cell_pos.Y

    for idx in range(image_index):
        prev_shape = _resolve_slot(slots, idx)
        if prev_shape is None:
            continue
        try:
            pos = prev_shape.getPosition()
            size = prev_shape.getSize()
            cursor_x = _slot_edge(pos, size, rtl)
            cursor_y = pos.Y
        except (AttributeError, TypeError):
            break

    return cursor_x, cursor_y


def _moved_owner(sheet: Any, shape: Any, tag: _PlotTag) -> tuple[int, int] | None:
    """Return the shifted owner (col, row) when *shape*'s anchor moved since the tag was written, else None."""
    if tag.anchor is None:
        return None
    now = _anchor_cell(shape)
    # Each XLSX save and load moves a right-to-left sheet's anchors one column nearer
    # (XclObjAny::WriteFromTo, xcl97rec.cxx, writes a negative colOff there), so only the row says whether the plot moved.
    if now is not None and tag.from_name and sheet_is_rtl(sheet):
        now = (tag.anchor[0], now[1])
    if now is None or now == tag.anchor:
        return None
    return (tag.owner[0] + now[0] - tag.anchor[0], tag.owner[1] + now[1] - tag.anchor[1])


def _holds_py_formula(sheet: Any, cell: tuple[int, int]) -> bool:
    """True when *cell* ``(col, row)`` on *sheet* holds a ``=PY()`` / ``=PYTHON()`` formula."""
    col, row = cell
    if col < 0 or row < 0:
        return False
    formula = uno_read(lambda: sheet.getCellByPosition(col, row).getFormula(), "")
    return match_py_alias(normalize_formula_string(formula), require_equals=True) is not None


def _shape_matches_target_cell(sheet: Any, shape: Any, target_cell: Any) -> bool:
    """True when the plot shape belongs to the formula cell *target_cell*.

    Positioning a cell-anchored shape makes stock Calc move its anchor to the cell under
    the shape's top-left corner (``ScDrawView::adjustAnchoredPosition``, ``drawvie3.cxx:175-224``,
    calling ``ScDrawLayer::SetCellAnchoredFromPosition``). Slots after the first lie beyond
    the formula cell, so they end up anchored to other cells, and LibrePy cannot pin the
    anchor back. The ``wa-plot`` tag (in
    ``UserDefinedAttributes`` or at the end of ``Name``) therefore decides ownership; only a
    shape without a tag is matched by its anchor.

    When a tagged shape's anchor has moved since the tag was written:
    - If the owner shifted by the same delta equals *target_cell*, the formula and plot moved
      together (row/column insertion or deletion above or left of them), so it matches.
    - Otherwise the anchor moved on its own (user drag, or columns inserted between the formula
      and slot k); the recorded owner keeps the plot unless another ``=PY()`` formula moved into
      the shifted owner cell (RTL XLSX reloads are handled in ``_moved_owner``).

    If a plot is dragged so that the shifted owner lands on another ``=PY()`` formula, that
    formula claims it for refresh, and the duplicate sweep removes the claimant's own plot if
    it appears later in draw-page order. A non-image recalc removes the formula-marked plots
    that the cell would refresh, including a plot whose shifted owner is this cell. Clear uses
    that refresh owner rule so that some cell can always remove the plot. A separate
    recorded-owner keep would leave a plot after a row insert that no recalc removes. A plot
    dragged onto another ``=PY()`` cell is therefore removed by that cell's non-image recalc
    and returns when its recorded owner next draws an image.
    """
    tag = _read_plot_tag(shape)
    if tag is None:
        return _shape_anchor_matches_cell(shape, target_cell)
    _sheet, col, row = _cell_address_key(target_cell)
    here = (col, row)
    moved = _moved_owner(sheet, shape, tag)
    if moved is None:
        return tag.owner == here
    if moved == here:
        return True
    return tag.owner == here and not _holds_py_formula(sheet, moved)


def _anchored_plot_slots(sheet: Any, target_cell: Any) -> list[tuple[Any, int]]:
    """Return (shape, slot_index) for all plot shapes belonging to target_cell, in draw-page order."""
    try:
        draw_page = sheet.DrawPage
        slots: list[tuple[Any, int]] = []
        for index in range(draw_page.getCount()):
            shape = draw_page.getByIndex(index)
            if not supports_service(shape, _DRAW_GRAPHIC_SERVICE):
                continue
            slot_idx = _plot_slot_index(shape.getPropertyValue("Name"))
            if slot_idx is None:
                continue
            if not _shape_matches_target_cell(sheet, shape, target_cell):
                continue
            slots.append((shape, slot_idx))
        return slots
    except Exception:
        log.debug("_anchored_plot_slots scan failed", exc_info=True)
        return []


def _drop_extra_plot_slots(draw_page: Any, slots: list[tuple[Any, int]], image_count: int) -> None:
    """Remove target_cell's plot shapes with slot index >= image_count, and duplicates.

    A second shape for a slot that is already taken (a plot pasted from another workbook whose
    name did not collide under ``SdrObject::MakeNameUnique``, or an XLSX file with two pictures
    of one name) is never refreshed, because ``_resolve_slot`` uses the first one, so it is
    removed too, even though a recalc records no undo for it. An in-document paste is renamed
    (e.g. ``WriterAgentPlot wa-plot:1,2@1, 1``) and is never a slot.
    """
    taken: set[int] = set()
    for s, slot_idx in slots:
        if slot_idx >= image_count or slot_idx in taken:
            best_effort(partial(draw_page.remove, s), "_drop_extra_plot_slots: remove shape")
        else:
            taken.add(slot_idx)


def _attach_to_newest_undo(um: Any, on_undone: Callable[[], None]) -> None:
    """Merge *on_undone* into the newest undo entry without changing its title or count."""
    if is_undo_locked(um) or um.isRedoPossible():
        return  # leaving a non-empty context clears the redo stack
    um.enterHiddenUndoContext()  # raises EmptyUndoStackException when there is no entry
    try:
        # Never shown because the merged entry keeps its predecessor's title.
        # A merged group is undone newest-first, so the cell still has its formula here;
        # posting with force_queue=True defers the check until the whole Undo finishes.
        add_undo_action(
            um,
            "Python plot",
            partial(main.post, partial(best_effort, on_undone, "undo callback failed"), force_queue=True),
            lambda: None,
        )
    finally:
        um.leaveUndoContext()


def _workbook_has_image_egress(doc: Any) -> bool:
    """True when some sheet has a ``WriterAgentPlot`` slot or a ``WriterAgent image:`` note.

    A non-image recalc off the UI thread checks this before locating the formula cell.
    A workbook with no plot slot and no ``WriterAgent image:`` note skips that scan.
    """
    sheets = doc.getSheets()
    for sheet_index in range(sheets.getCount()):
        sheet = sheets.getByIndex(sheet_index)
        page = sheet.DrawPage
        for shape_index in range(page.getCount()):
            name = page.getByIndex(shape_index).getPropertyValue("Name")
            if _plot_slot_index(name) is not None:
                return True
        annotations = sheet.getAnnotations()
        for note_index in range(annotations.getCount()):
            text = annotations.getByIndex(note_index).getString()
            if text.startswith(_IMAGE_ANNOTATION_PREFIX):
                return True
    return False


def _drop_cell_egress(doc: Any, sheet: Any, cell: Any, *, formula_only: bool = False) -> None:
    """Remove *cell*'s plot slots and its ``WriterAgent image:`` note, without an undo entry.

    ``formula_only`` removes the formula-marked plots this cell would refresh, including
    a plot whose shifted owner is this cell. Clear uses the refresh owner rule so that
    some cell can always remove the plot. A separate recorded-owner keep would leave a
    plot after a row insert that no recalc removes. A plot dragged onto another ``=PY()``
    cell is therefore removed by that cell's non-image recalc and returns when its
    recorded owner next draws an image. A tool plot stays. Undo of the formula passes
    false and removes every owned plot. An empty slot list skips ``UndoLock`` so a cell
    with no plot does not touch the undo manager. ``SvxDrawPage::remove`` records a
    delete undo entry when undo is unlocked. Callers that must not surface a read
    failure wrap this function: the recalc clear does, and the undo callback already does.
    """
    slots = _anchored_plot_slots(sheet, cell)
    if formula_only:
        formula_slots: list[tuple[Any, int]] = []
        for shape, index in slots:
            tag = _read_plot_tag(shape)
            if tag is not None and tag.by_formula:
                formula_slots.append((shape, index))
        slots = formula_slots
    if slots:
        with UndoLock(doc):
            _drop_extra_plot_slots(sheet.DrawPage, slots, 0)
    _remove_image_note(doc, sheet, cell)


def _drop_egress_of_undone_formula(doc: Any, sheet: Any, cell: Any, draw_page: Any) -> None:
    """Remove *cell*'s plots and image note when Undo took its =PY formula away; runs after the Undo finished."""
    # Proxies on a deleted sheet shift to the neighbouring sheet instead of raising,
    # so check the DrawPage identity before reading the cell or removing shapes.
    if not uno_same(sheet.DrawPage, draw_page):
        return
    addr = cell.getCellAddress()
    if _holds_py_formula(sheet, (addr.Column, addr.Row)):
        return
    _drop_cell_egress(doc, sheet, cell)


def clear_image_results_on_sheet(
    doc: Any | None,
    *,
    origin: FormulaOrigin | None = None,
    code: str | None = None,
) -> None:
    """Remove one formula cell's formula-placed ``WriterAgentPlot`` shapes and its image note.

    Pass *origin* when the caller is already on the UI thread and has located the cell:
    the removal runs now. Pass only *code* to post the removal; the UI thread locates the
    unique formula cell, and skips that locate when no sheet has a plot slot and no
    ``WriterAgent image:`` note. Zero or two matching formulas remove nothing. The removal
    adds no undo entry. A tool plot owned by the cell stays. A non-image recalc removes
    the formula-marked plots that the cell would refresh, including a plot whose shifted
    owner is this cell. A plot dragged onto another ``=PY()`` cell is therefore removed
    by that cell's non-image recalc and returns when its recorded owner next draws an
    image. A failed plot or note read is logged and does not replace the cell value.
    """
    if doc is None:
        return

    def _clear_located(sheet: Any, cell: Any) -> None:
        # A failed plot or note read must not replace the formula result (for example 42).
        best_effort(
            partial(_drop_cell_egress, doc, sheet, cell, formula_only=True),
            "clear formula plots",
        )

    if origin is not None:
        _clear_located(origin.sheet, origin.cell)
        return
    if not code:
        return

    def _run() -> None:
        if not _workbook_has_image_egress(doc):
            return
        located = _located_image_cell(doc, code)
        if located is None:
            return
        sheet, target_cell, _unused = located
        _clear_located(sheet, target_cell)

    best_effort(partial(main.post, _run), "clear_image_results_on_sheet: post failed")


def _read_image_bytes(payload: dict[str, Any], tmp_path: str | None) -> bytes | None:
    # Read the full file rather than an initial chunk because the SHA-256 byte tag covers all bytes.
    if tmp_path:
        try:
            with open(tmp_path, "rb") as f:
                return f.read()
        except OSError:
            pass
    data = payload.get("data")
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    return None


def _located_image_cell(doc: Any, code: str | None) -> tuple[Any, Any, tuple[int, int]] | None:
    if not code or doc is None:
        return None
    return best_effort(lambda: locate_formula_cell_in_doc(doc, code), "locate formula cell", None)


def _remove_image_note(doc: Any, sheet: Any, cell: Any) -> None:
    """Remove *cell*'s note if it is a ``WriterAgent image:`` note, without an undo entry."""
    if not cell.getAnnotation().getString().startswith(_IMAGE_ANNOTATION_PREFIX):
        return
    addr = cell.getCellAddress()
    annotations = sheet.getAnnotations()
    for i in range(annotations.getCount()):
        pos = annotations.getByIndex(i).getPosition()
        if (pos.Column, pos.Row) == (addr.Column, addr.Row):
            with UndoLock(doc):
                annotations.removeByIndex(i)
            return


def _set_image_cell_annotation(doc: Any, code: str | None, error_message: str) -> None:
    """Set error annotation on the located formula cell after off-main egress failure."""
    located = _located_image_cell(doc, code)
    if located is None:
        return
    sheet, cell, _unused = located
    try:
        text = f"{_IMAGE_ANNOTATION_PREFIX}{error_message}"
        ann = cell.getAnnotation()
        # ScCellObj::getAnnotation (cellsuno.cxx) always returns a ScAnnotationObj.
        note = ann.getString()
        if note.startswith(_IMAGE_ANNOTATION_PREFIX):
            ann.setString(text)
            return
        if note:
            # User notes stay: setString only for WriterAgent image: prefix; insertNew only when empty
            # (ReplaceNote would overwrite the cell's sole annotation).
            log.debug("_set_image_cell_annotation: user annotation left in place")
            return
        # The note is written by a recalculation, so it gets no undo entry of its own
        # and leaves redo alone; undoing the formula's entry removes it.
        with UndoLock(doc) as um:
            sheet.getAnnotations().insertNew(cell.getCellAddress(), text)
        if um is not None:
            best_effort(
                partial(_attach_to_newest_undo, um, partial(_drop_egress_of_undone_formula, doc, sheet, cell, sheet.DrawPage)),
                "could not attach image note to the undo step",
            )
    except Exception:
        log.debug("_set_image_cell_annotation failed", exc_info=True)


def _clear_image_cell_annotation(doc: Any, code: str | None) -> None:
    """Remove the located formula cell's WriterAgent image: note."""
    located = _located_image_cell(doc, code)
    if located is None:
        return
    sheet, cell, _unused = located
    best_effort(partial(_remove_image_note, doc, sheet, cell), "_clear_image_cell_annotation failed")


class ImageEgressError(Exception):
    """A Calc plot was not placed on the sheet (missing document, sheet or draw page, or a UNO failure), so callers cannot report a successful insert."""


def _egress_fail(message: str) -> NoReturn:
    """Log *message* and raise so callers cannot report a successful insert."""
    log.debug("insert_image_result_on_sheet: %s", message)
    raise ImageEgressError(message)


def _cell_address_key(cell: Any) -> tuple[int, int, int]:
    """Sheet, column and row of the top-left cell of *cell*, a formula cell or a shape's ``Anchor``.

    A shape's ``Anchor`` is an ``ScCellObj`` or an ``ScTableSheetObj``
    (``ScShapeObj::getPropertyValue``, ``sc/source/ui/unoobj/shapeuno.cxx``); both
    derive from ``ScCellRangeObj`` (``sc/inc/cellsuno.hxx``), so both have
    ``getRangeAddress``.
    """
    addr = cell.getRangeAddress()
    return (addr.Sheet, addr.StartColumn, addr.StartRow)


def _anchor_cell(shape: Any) -> tuple[int, int] | None:
    """Return (col, row) of *shape*'s anchor cell, or None when page-anchored or unreadable."""
    anchor = uno_read(lambda: shape.getPropertyValue("Anchor"), None)
    if anchor is None or supports_service(anchor, "com.sun.star.sheet.Spreadsheet"):
        return None
    _sheet, col, row = _cell_address_key(anchor)
    return (col, row)


def _shape_anchor_matches_cell(shape: Any, target_cell: Any) -> bool:
    """True when the shape is already anchored to the same grid cell (not UNO identity).

    A page-anchored shape's Anchor is the sheet (range 0,0); that must not count as matching a cell.
    """
    _sheet, col, row = _cell_address_key(target_cell)
    return _anchor_cell(shape) == (col, row)


def _unlink_temp_image(path: str) -> None:
    """Best-effort delete of the PNG/SVG written for GraphicURL.

    The GraphicURL setter reads the file before it returns and stores the
    bitmap on the shape (``SvxGraphicObject::setPropertyValueImpl``,
    ``OWN_ATTR_GRAPHIC_URL`` case, ``svx/source/unodraw/unoshap2.cxx``). The path
    is not a live link after that call, so unlink in ``finally`` — including
    when a later anchor step fails — instead of leaking a file per recalc.
    A build that kept only the URL would show a broken picture; that is not
    what the desktop setter does.
    """
    try:
        os.unlink(path)
    except OSError:
        log.debug("insert_image_result_on_sheet: temp image cleanup failed for %s", path, exc_info=True)


def insert_image_result_on_sheet(
    payload: dict[str, Any],
    *,
    code: str | None = None,
    doc: Any | None = None,
    image_index: int = 0,
    image_path: str | None = None,
    image_count: int | None = None,
    notify_cell: bool = False,
) -> None:
    """Write image payload bytes to a temp file and insert as a cell-anchored shape on the target sheet.

    Posts execution asynchronously to the main VCL UI thread if invoked from a background worker thread.
    *doc* is required (=PY() passes its caller argument; tools pass their target
    document). With no doc the insert fails rather than using the front window.
    A new slot 0 stands beside the formula cell, or fills a large merged placeholder.

    Raises:
        ImageEgressError: the synchronous (main-thread) insert could not load the
            picture, or could not anchor a new plot. A refresh that fails to load
            keeps the previous picture, putting it back when the setter clears it.
            Off-main, this function posts and returns; the posted call's exception is
            caught and logged by MainThread.process_queue when notify_cell is false.
            When notify_cell is true, a posted ImageEgressError is written to the formula
            cell's note only if that note is empty or already starts with
            "WriterAgent image: "; any other note is left unchanged. main.post
            can still raise TimeoutError or RuntimeError to this caller.
    """
    # Thread safety invariant: Drawing layer manipulation (DrawPage, GraphicObjectShape, cell geometry)
    # must run on LibreOffice's main VCL thread to prevent internal C++ state corruption and deadlocks.
    # If called from a background recalculation or script worker thread, post asynchronously to the main thread.
    # The main-thread path lets ImageEgressError propagate and the off-main notify_cell path annotates
    # instead, because the formula has already been answered by the time the posted callable runs.
    def _run() -> None:
        # One clear per batch, before slot 0: a later slot that loads must not erase
        # the note an earlier failed slot wrote. Posted calls run in order.
        if notify_cell and image_index == 0:
            _clear_image_cell_annotation(doc, code)
        _insert_image_result_on_sheet_impl(
            payload,
            code=code,
            doc=doc,
            image_index=image_index,
            image_path=image_path,
            image_count=image_count,
        )

    is_ui_thread = main.is_current()
    if not is_ui_thread:
        def _off_main_wrapper() -> None:
            try:
                _run()
            except ImageEgressError as err:
                if notify_cell:
                    _set_image_cell_annotation(doc, code, str(err))
                else:
                    raise

        main.post(_off_main_wrapper)
        return

    _run()


def _position_new_plot(
    sheet: Any,
    shape: Any,
    target_cell: Any,
    aspect_size: Any,
    image_index: int,
    slots: list[tuple[Any, int]],
    rtl: bool,
) -> None:
    """Anchor, size, position, and set initial visibility on a new plot shape."""
    cell_pos, cell_size = get_cell_geometry(sheet, target_cell)
    try:
        is_merged = target_cell.IsMerged
    except (AttributeError, TypeError):
        is_merged = False
    width = cell_size.Width
    height = cell_size.Height
    is_large_placeholder = (
        is_merged
        and width >= MIN_CHART_PLACEHOLDER_WIDTH
        and height >= MIN_CHART_PLACEHOLDER_HEIGHT
    )

    shape.setPropertyValue("Anchor", target_cell)

    # Slot 0 stands beside the cell unless it fills a merged placeholder block. Later slots
    # stand beside the merged block at their intrinsic aspect ratio so they do not stack on
    # top of each other or stretch to the same placeholder.
    if image_index == 0 and is_large_placeholder:
        shape.setPropertyValue("ResizeWithCell", True)
        shape.setSize(cell_size)
        shape.setPosition(Point(cell_pos.X, cell_pos.Y))
    else:
        cursor_x, cursor_y = _slot_cursor(cell_pos, cell_size, image_index, slots, rtl)
        shape.setPropertyValue("ResizeWithCell", False)
        shape.setSize(aspect_size)
        # Each successive plot slot chains horizontally from the outer edge of the
        # last earlier slot that exists. A missing slot is skipped. Reading the live
        # rectangle of each resolved slot keeps the slots flush, without gaps or overlaps.
        place_x = cursor_x - aspect_size.Width if rtl else cursor_x
        shape.setPosition(Point(place_x, cursor_y))

    # A new plot is hidden when the formula cell's row or column is hidden.
    shape.setPropertyValue("Visible", not _formula_axis_hidden(sheet, target_cell))


def _place_new_plot(
    doc: Any,
    sheet: Any,
    draw_page: Any,
    target_cell: Any,
    file_url: str,
    data_sha: str | None,
    aspect_size: Any,
    image_index: int,
    slots: list[tuple[Any, int]],
    rtl: bool,
    *,
    by_formula: bool = False,
) -> Any:
    """Create, load, anchor, and place a new plot shape on the sheet.

    A load that raises, or that leaves the shape with no graphic, removes the
    shape and raises ImageEgressError. No empty placeholder is left on the sheet.
    """
    shape = doc.createInstance(_DRAW_GRAPHIC_SERVICE)
    shape.setSize(aspect_size)
    draw_page.add(shape)
    shape.setPropertyValue("Name", _plot_slot_name(image_index))

    graphic_exc: Exception | None = None
    try:
        # Setter loads the file into the shape's Graphic before returning.
        # _unlink_temp_image runs in finally, after this call.
        shape.setPropertyValue("GraphicURL", file_url)
    except Exception as exc:
        graphic_exc = exc

    # A setter that returns can still leave Graphic empty.
    if graphic_exc is not None or not _has_graphic(shape):
        best_effort(
            lambda: draw_page.remove(shape),
            "insert_image_result_on_sheet: failed to remove shape after a failed image load",
        )
        raise ImageEgressError("could not load image into graphic shape") from graphic_exc

    if target_cell is None:
        return shape

    try:
        _position_new_plot(
            sheet,
            shape,
            target_cell,
            aspect_size,
            image_index,
            slots,
            rtl,
        )
        _record_plot_tag(shape, target_cell, data_sha, by_formula=by_formula)
    except Exception as exc:
        best_effort(
            lambda: draw_page.remove(shape),
            "insert_image_result_on_sheet: failed to remove failed shape",
        )
        raise ImageEgressError("could not anchor plot to the formula cell") from exc
    return shape


def _refit_to_aspect(shape: Any, aspect: tuple[int, int], rtl: bool) -> None:
    """Resize a non-fill plot shape to *aspect*, keeping its long side and anchoring corner."""
    try:
        if shape.getPropertyValue("ResizeWithCell"):
            return
        old_pos = shape.getPosition()
        old_size = shape.getSize()
        old_w = old_size.Width
        old_h = old_size.Height
        # Keep the long side and the corner the slot chains from: top-left in LTR,
        # top-right in RTL. Slots are flush only when created; resizing an earlier slot
        # here can leave a gap or an overlap next to a later slot, which stays put.
        new_size = _aspect_size(aspect, long_side=max(old_w, old_h))
        shape.setSize(new_size)
        if rtl:
            shape.setPosition(Point(old_pos.X + old_w - new_size.Width, old_pos.Y))
    except (AttributeError, TypeError):
        log.debug("could not update existing plot geometry", exc_info=True)


def _refresh_existing_plot(
    shape: Any,
    target_cell: Any,
    file_url: str,
    data_sha: str | None,
    aspect: tuple[int, int] | None,
    rtl: bool,
    draw_page: Any,
    *,
    by_formula: bool = False,
) -> None:
    """Update the graphic on an existing plot shape, keeping the user's rectangle where possible.

    A failed load raises ImageEgressError. The picture that was already on the
    shape is put back when the setter clears it. A shape that had no picture
    is removed.
    """
    # A GraphicObjectShape does not expose the bytes it was loaded from, so the wa-plot
    # tag stores their SHA-256 digest. When the new image has the same digest, the reload
    # is skipped: the user's size, position, and crop stay as they are, and _record_plot_tag
    # writes only when the owner, anchor, or formula mark changed (a 0.9.1 tag gains its
    # anchor here, and a formula recalc stamps ``;formula`` on a plot that lacked it).
    tag = _read_plot_tag(shape)
    if data_sha is not None and tag is not None and tag.sha == data_sha:
        _record_plot_tag(shape, target_cell, data_sha, by_formula=by_formula)
        return

    # Read once before the setter. A read after the throw can miss the picture;
    # that miss must not delete a plot that had one, and a cleared picture is put back.
    old_aspect, previous_graphic = _graphic_aspect(shape)
    had_graphic = previous_graphic is not None
    graphic_exc: Exception | None = None
    try:
        shape.setPropertyValue("GraphicURL", file_url)
    except Exception as exc:
        graphic_exc = exc
    # The tag keeps the old digest, so the next recalc tries this load again.
    # A shape that had no picture is an empty placeholder and is removed.
    # A setter that clears a picture that was there is undone so the plot stays.
    has_graphic = _has_graphic(shape)
    if graphic_exc is None and has_graphic:
        previous_graphic = None
    else:
        if had_graphic and not has_graphic:
            best_effort(
                lambda: shape.setPropertyValue("Graphic", previous_graphic),
                "insert_image_result_on_sheet: failed to restore the previous plot graphic",
            )
            has_graphic = _has_graphic(shape)
        previous_graphic = None
        if not has_graphic and not had_graphic:
            best_effort(
                lambda: draw_page.remove(shape),
                "insert_image_result_on_sheet: failed to remove empty plot after a failed image load",
            )
        raise ImageEgressError("could not load image into graphic shape") from graphic_exc

    # The box changes only when the new graphic's aspect differs from the old graphic's, so
    # a box the user stretched keeps its shape while the plot's proportions stay the same.
    if aspect is not None and old_aspect is not None and _aspect_ratio_changed(*old_aspect, *aspect):
        _refit_to_aspect(shape, aspect, rtl)
    # Record the tag after the RTL refit, because setPosition on RTL can move the anchor.
    _record_plot_tag(shape, target_cell, data_sha, by_formula=by_formula)


def _insert_image_result_on_sheet_impl(
    payload: dict[str, Any],
    code: str | None = None,
    doc: Any | None = None,
    image_index: int = 0,
    *,
    image_path: str | None = None,
    image_count: int | None = None,
) -> None:
    """Main-thread implementation of graphic shape creation and anchoring."""
    # Resolve the target sheet and cell from the formula when the code is
    # known. During a workbook recalc (Ctrl+Shift+F9, or file open) the
    # active sheet can be sheet 0 while the formula is on another sheet, and
    # a one-row merged selection there crushes the chart to about 12.7mm.
    # Fall back to the active sheet and selection, and keep a minimum size
    # when the anchor is a merged range.
    #
    # Raise ImageEgressError when the document, sheet, or draw page is missing,
    # or when UNO throws: a silent return would let =PY(), the venv and
    # plot_data report the picture as inserted.
    created_path: str | None = None
    try:
        # Callers pass the document (=PY() passes its caller argument). Do not
        # fall back to the front window.
        if doc is None:
            _egress_fail("no Calc document for image insertion")

        sheet = None
        target_cell = None

        if code:
            located = _located_image_cell(doc, code)
            if located is None:
                _egress_fail("could not locate formula cell for formula code; image was not inserted")
            sheet, target_cell, _unused = located

        ctrl = doc.getCurrentController()

        if sheet is None:
            if ctrl is not None and ctrl.getActiveSheet():
                sheet = ctrl.getActiveSheet()
            elif doc.getSheets().getCount() > 0:
                sheet = doc.getSheets().getByIndex(0)
            else:
                _egress_fail("could not resolve a sheet for image insertion")

        draw_page = sheet.DrawPage

        if target_cell is None and ctrl is not None:
            target_cell = selection_top_left_cell(ctrl, sheet)

        if image_path:
            tmp_path = image_path
        else:
            created_path = write_image_payload_to_temp(payload)
            tmp_path = created_path
        file_url = uno.systemPathToFileUrl(os.path.abspath(tmp_path))

        data_bytes = _read_image_bytes(payload, tmp_path)
        data_sha = hashlib.sha256(data_bytes).hexdigest() if data_bytes is not None else None
        aspect = _intrinsic_aspect(data_bytes) if data_bytes else None
        aspect_size = _aspect_size(aspect)

        slots = _anchored_plot_slots(sheet, target_cell) if target_cell is not None else []
        shape = _resolve_slot(slots, image_index)
        rtl = sheet_is_rtl(sheet)

        # Only a caller that passes image_count owns the slot family. =PY() and
        # insert_plots_and_report (python_run_script, plot_data) pass it and
        # enumerate image_index from 0, so the sweep runs once on index 0. Stale slots
        # >= image_count and duplicate shapes for one slot are swept even when slot 0
        # raises, so they do not linger. Omitting image_count (the viz domain's
        # insert_viz_result_into_doc: Run Python Script viz results and analyze/forecast
        # auto-plot) must not remove sibling WriterAgentPlot_N shapes.
        sweep_count = image_count if image_index == 0 and target_cell is not None else None
        placed = None
        try:
            # A formula's plots are redrawn from it, so they get no undo entries of their own.
            # SvxDrawPage::add records no undo, but naming the shape does, and undoing that
            # would leave the picture without its slot name; refreshing a dragged plot also
            # rewrites Name with the new anchor (SdrObject::SetName in
            # svx/source/svdraw/svdobj.cxx:753). Place and refresh unrecorded; a plot without
            # a formula then gets its own insert/remove entry after the lock exits.
            with UndoLock(doc) as um:
                try:
                    if shape is None:
                        placed = _place_new_plot(
                            doc, sheet, draw_page, target_cell, file_url, data_sha, aspect_size, image_index, slots, rtl,
                            by_formula=bool(code),
                        )
                    else:
                        _refresh_existing_plot(
                            shape, target_cell, file_url, data_sha, aspect, rtl, draw_page, by_formula=bool(code)
                        )
                finally:
                    if code and sweep_count is not None:
                        _drop_extra_plot_slots(draw_page, slots, sweep_count)
            if um is not None and shape is None:
                if code:
                    best_effort(
                        partial(_attach_to_newest_undo, um, partial(_drop_egress_of_undone_formula, doc, sheet, target_cell, draw_page)),
                        "could not attach plot to the undo step",
                    )
                else:
                    best_effort(
                        partial(
                            add_undo_action,
                            um,
                            _("WriterAgent: Insert plot"),
                            partial(draw_page.remove, placed),
                            partial(draw_page.add, placed),
                        ),
                        "could not record the plot insert for undo",
                    )
        finally:
            # Tool-plot sweep runs unlocked so Undo restores swept slots
            # (SvxDrawPage::remove records a delete entry when undo is enabled).
            if not code and sweep_count is not None:
                _drop_extra_plot_slots(draw_page, slots, sweep_count)
    except ImageEgressError:
        raise
    except Exception as exc:
        log.exception("insert_image_result_on_sheet failed to insert graphic shape")
        raise ImageEgressError("insert_image_result_on_sheet failed to insert graphic shape") from exc
    finally:
        if created_path is not None:
            _unlink_temp_image(created_path)
