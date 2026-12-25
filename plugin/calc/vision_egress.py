# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Insert trusted vision helper HTML into Calc."""

from __future__ import annotations

from typing import Any

from plugin.calc.address_utils import format_address
from plugin.calc.bridge import CalcBridge
from plugin.calc.manipulator import check_editable
from plugin.calc.rich_html import insert_cell_html_rich
from plugin.doc.visual_helpers import find_image
from plugin.framework.errors import ToolExecutionError, reraise_if_disposed
from plugin.framework.i18n import _


def calc_output_anchor_from_graphic(doc: Any, *, image_name: str | None = None, graphic: Any | None = None) -> tuple[str, int, int]:
    """Return (sheet_name, start_col, start_row) one row below the graphic's anchor cell, on the graphic's sheet."""
    # A kept shape or name resolves to that image's own cell anchor; only an empty name with no shape uses the selection.
    obj = find_image(doc, str(image_name or "").strip(), graphic)

    try:
        anchor = obj.getPropertyValue("Anchor")
        addr = anchor.getCellAddress()
        col = int(addr.Column)
        row = int(addr.Row)
        sheet_name = str(doc.getSheets().getByIndex(int(addr.Sheet)).getName())
    except Exception as exc:
        reraise_if_disposed(exc, object_type="calc")
        raise ToolExecutionError(_("Anchor the image to a cell, select it, then Run again."), code="NO_OUTPUT_ANCHOR") from None

    return sheet_name, col, row + 1


def insert_vision_html_into_calc(doc: Any, uno_ctx: Any, html: str, *, image_name: str | None = None, graphic: Any | None = None) -> None:
    """Paste vision HTML into the cell below the graphic anchor."""
    sheet_name, col, row = calc_output_anchor_from_graphic(doc, image_name=image_name, graphic=graphic)
    bridge = CalcBridge(doc)
    sheet = bridge.get_sheet(sheet_name)
    # Only the anchor cell is checked: LibreOffice decides how far the pasted HTML spreads.
    check_editable(doc, cell_range=sheet.getCellByPosition(col, row))
    # The graphic's sheet becomes active because paste targets the active sheet selection.
    doc.getCurrentController().setActiveSheet(sheet)
    # *row* is already one below the graphic anchor (see calc_output_anchor_from_graphic).
    cell_address = format_address(col, row)
    insert_cell_html_rich(doc, uno_ctx, cell_address, html)
