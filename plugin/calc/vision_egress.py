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
from plugin.calc.rich_html import insert_cell_html_rich
from plugin.doc.visual_helpers import find_image
from plugin.framework.errors import ToolExecutionError, reraise_if_disposed
from plugin.framework.i18n import _

# An "=" that starts the text of a cell or paragraph. Whitespace and markup with no
# text of its own (<b>, <strong>, <span>, <pre><code>) may stand before it.
_LEADING_EQUALS_RE = re.compile(r"(<(?:td|th|p|h[1-6]|li|pre|code)(?:\s[^>]*)?>(?:\s+|</?[a-z][^<>]*>)*)=", re.IGNORECASE)


def calc_output_anchor_from_graphic(doc: Any, *, image_name: str | None = None, graphic: Any | None = None, columns: int = 1) -> tuple[str, int, int]:
    """Return (sheet_name, start_col, start_row) for output *columns* wide, clear of the graphic and of filled cells.

    Output starts in the graphic's anchor column on its own sheet, at the first row
    wholly below the graphic. When any cell from there down holds content in those
    columns, output starts two rows below the last such cell.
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

    # The anchor cell is at the graphic's top left, so rows right below it hide behind the graphic.
    # Cell Position and shape geometry share 1/100 mm units (SC_WID_UNO_POS, sc/source/ui/unoobj/cellsuno.cxx).
    last_row = int(sheet.getRows().getCount()) - 1
    bottom = obj.getPosition().Y + obj.getSize().Height
    while row < last_row and sheet.getCellByPosition(col, row).Position.Y < bottom:
        row += 1

    # queryContentCells returns several ranges ordered by column, so the lowest cell need not be in the last one
    # (ScCellRangesBase::queryContentCells, sc/source/ui/unoobj/cellsuno.cxx; ScMarkData::FillRangeListWithMarks).
    end_col = min(col + columns - 1, int(sheet.getColumns().getCount()) - 1)
    filled = sheet.getCellRangeByPosition(col, row, end_col, last_row).queryContentCells(CELL_CONTENT_FLAGS).getRangeAddresses()
    if filled:
        row = min(max(int(cells.EndRow) for cells in filled) + 2, last_row)

    return sheet_name, col, row


def insert_vision_html_into_calc(doc: Any, uno_ctx: Any, html: str, *, image_name: str | None = None, graphic: Any | None = None, columns: int = 1) -> None:
    """Paste vision HTML, *columns* wide, into free cells below the graphic."""
    sheet_name, col, row = calc_output_anchor_from_graphic(doc, image_name=image_name, graphic=graphic, columns=columns)
    # The graphic's sheet becomes active because paste targets the active sheet selection.
    bridge = CalcBridge(doc)
    sheet = bridge.get_sheet(sheet_name)
    doc.getCurrentController().setActiveSheet(sheet)
    cell_address = format_address(col, row)
    # Calc parses a leading "=" as a formula (ScColumn::ParseString, sc/source/core/data/column3.cxx).
    # A no-break space in front survives HTML import and keeps the recognized text as text.
    insert_cell_html_rich(doc, uno_ctx, cell_address, _LEADING_EQUALS_RE.sub(r"\1&nbsp;=", html))
