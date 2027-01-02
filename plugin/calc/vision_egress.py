# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Insert trusted vision helper HTML into Calc."""

from __future__ import annotations

import re
from typing import Any

from plugin.calc.address_utils import format_address
from plugin.calc.bridge import CalcBridge
from plugin.calc.calc_utils import CELL_CONTENT_FLAGS
from plugin.calc.rich_html import insert_html_at_measured_anchor
from plugin.doc.visual_helpers import find_image
from plugin.framework.errors import ToolExecutionError, reraise_if_disposed
from plugin.framework.i18n import _

# An "=" that starts the text of a cell or paragraph. Whitespace and markup with no
# text of its own (<b>, <strong>, <span>, <pre><code>) may stand before it.
# \s takes one character per repeat; a nested \s+ would backtrack exponentially on long indents.
_LEADING_EQUALS_RE = re.compile(r"(<(?:td|th|p|h[1-6]|li|pre|code|div|caption|figcaption)(?:\s[^>]*)?>(?:\s|</?[a-z][^<>]*>)*)=", re.IGNORECASE)


def calc_output_anchor_from_graphic(doc: Any, *, image_name: str | None = None, graphic: Any | None = None, columns: int = 1) -> tuple[str, int, int]:
    """Return (sheet_name, start_col, start_row) for output *columns* wide, clear of the graphic and of filled cells.

    Output starts in the graphic's anchor column on its own sheet, at the first row
    wholly below the graphic. When any cell from there down holds content in those
    columns, or in the columns a merge there spans, output starts two rows below the
    last such cell, where a merged cell counts down to its bottom row. Raises
    ToolExecutionError when that row is past the sheet's end.
    """
    # A kept shape or name resolves to that image's own cell anchor; only an empty name with no shape uses the selection.
    obj = find_image(doc, str(image_name or "").strip(), graphic)

    try:
        anchor = obj.getPropertyValue("Anchor")
        addr = anchor.getCellAddress()
        col = int(addr.Column)
        row = int(addr.Row)
        sheet = doc.getSheets().getByIndex(int(addr.Sheet))
        sheet_name = str(sheet.getName())
    except Exception as exc:
        reraise_if_disposed(exc, object_type="calc")
        raise ToolExecutionError(_("Anchor the image to a cell, select it, then Run again."), code="NO_OUTPUT_ANCHOR") from None

    # Rows right below the anchor cell hide behind the graphic. BoundRect is the painted outline after
    # rotation, in the 1/100 mm units of cell Position (OWN_ATTR_BOUNDRECT, SvxShape::getPropertyValueImpl,
    # svx/source/unodraw/unoshape.cxx; SC_WID_UNO_POS, sc/source/ui/unoobj/cellsuno.cxx). Its height counts
    # both end points (tools::Rectangle::GetHeight), so - 1 keeps a row that starts exactly at the bottom edge.
    last_row = int(sheet.getRows().getCount()) - 1
    box = obj.BoundRect
    bottom = box.Y + box.Height - 1
    while row < last_row and sheet.getCellByPosition(col, row).Position.Y < bottom:
        row += 1

    end_col = min(col + columns - 1, int(sheet.getColumns().getCount()) - 1)
    # A merged cell keeps its content in its top-left cell, which can lie left of or above this block.
    # collapseToMergedArea grows the block to hold every merge it touches (ScCellCursorObj::collapseToMergedArea,
    # sc/source/ui/unoobj/cursuno.cxx).
    area = sheet.createCursorByRange(sheet.getCellRangeByPosition(col, row, end_col, last_row))
    area.collapseToMergedArea()
    # queryContentCells returns several ranges ordered by column, so the lowest cell need not be in the last one
    # (ScCellRangesBase::queryContentCells, sc/source/ui/unoobj/cellsuno.cxx; ScMarkData::FillRangeListWithMarks).
    filled = area.queryContentCells(CELL_CONTENT_FLAGS).getRangeAddresses()
    if filled:
        # A merge's content is in its top cell, so output must clear the bottom row of every merge
        # between the graphic and the lowest filled cell. Starting from *row* keeps output below the graphic.
        lowest = max(row, *(int(cells.EndRow) for cells in filled))
        block = sheet.createCursorByRange(sheet.getCellRangeByPosition(col, row, end_col, lowest))
        block.collapseToMergedArea()
        row = int(block.RangeAddress.EndRow) + 2
        if row > last_row:
            raise ToolExecutionError(_("There are no free rows below the image."))

    return sheet_name, col, row


def insert_vision_html_into_calc(doc: Any, uno_ctx: Any, html: str, *, image_name: str | None = None, graphic: Any | None = None, columns: int = 1) -> None:
    """Paste vision HTML, at least *columns* wide, into free cells below the graphic."""
    # Resolve the image before importing HTML so missing or ambiguous images fail
    # without touching a hidden Writer.
    target = find_image(doc, str(image_name or "").strip(), graphic)

    def _resolve_anchor(html_columns: int) -> str:
        sheet_name, col, row = calc_output_anchor_from_graphic(doc, graphic=target, columns=max(columns, html_columns))
        # The graphic's sheet becomes active because paste targets the active sheet selection.
        bridge = CalcBridge(doc)
        sheet = bridge.get_sheet(sheet_name)
        doc.getCurrentController().setActiveSheet(sheet)
        return format_address(col, row)

    # Calc parses a leading "=" as a formula (ScColumn::ParseString, sc/source/core/data/column3.cxx).
    # A no-break space in front survives HTML import and keeps the recognized text as text.
    insert_html_at_measured_anchor(doc, uno_ctx, _LEADING_EQUALS_RE.sub(r"\1&nbsp;=", html), _resolve_anchor)
