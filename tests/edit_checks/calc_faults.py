# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Planted post-edit Calc faults verifying that each edit check catches its bug class."""

from __future__ import annotations

from typing import Any

from plugin.doc.compound_undo import UndoLock
from tests.edit_checks.calc import (
    INSERT_ROW,
    SHEET_RENAME,
    SORT_RANGE,
    WRITE_BLOCK,
    WRITE_VALUE,
    Allowed,
    CalcSnap,
)
from tests.edit_checks.core import PlantedFault

_SAVE_ONLY_ADDR = ("Costs", 0, 0)  # Costs.A1, left unchanged by WRITE_VALUE on a numeric cell
_SAVE_WRITTEN_ADDR = ("Costs", 1, 1)  # Costs.B2, the cell WRITE_VALUE edits


def _sales(doc: Any) -> Any:
    return doc.getSheets().getByName("Sales")


def fault_other_cell_value(doc: Any) -> None:
    """Another cell's value changes."""
    with UndoLock(doc, hide=True):
        cell = _sales(doc).getCellRangeByName("B3")
        cell.setValue(float(cell.getValue()) + 11)


def fault_other_cell_formula(doc: Any) -> None:
    """Another cell's formula changes."""
    with UndoLock(doc, hide=True):
        _sales(doc).getCellRangeByName("D3").setFormula("=B3+C3")


def fault_other_cell_number_format(doc: Any) -> None:
    """Another cell's number format changes."""
    with UndoLock(doc, hide=True):
        cell = _sales(doc).getCellRangeByName("C3")
        cell.setPropertyValue("NumberFormat", 2)


def fault_other_cell_background(doc: Any) -> None:
    """Another cell's background changes."""
    with UndoLock(doc, hide=True):
        cell = _sales(doc).getCellRangeByName("A3")
        cell.setPropertyValue("CellBackColor", 0x00FF00)
        cell.setPropertyValue("IsCellBackgroundTransparent", False)


def fault_formula_points_off(doc: Any) -> None:
    """A formula points one row off."""
    with UndoLock(doc, hide=True):
        _sales(doc).getCellRangeByName("D4").setFormula("=B3*C4")


def fault_name_points_off(doc: Any) -> None:
    """A named range points one row off."""
    with UndoLock(doc, hide=True):
        doc.NamedRanges.getByName("QtyBlock").setContent("$Sales.$B$3:$B$5")


def fault_column_width(doc: Any) -> None:
    """A column width changes."""
    with UndoLock(doc, hide=True):
        col = _sales(doc).getColumns().getByIndex(1)
        col.Width = int(col.Width) + 400


def fault_hidden_row_shows(doc: Any) -> None:
    """A hidden row shows."""
    with UndoLock(doc, hide=True):
        _sales(doc).getRows().getByIndex(9).IsVisible = True


def fault_comment_moves(doc: Any) -> None:
    """A comment moves to the next cell."""
    with UndoLock(doc, hide=True):
        sheet = _sales(doc)
        anns = sheet.getAnnotations()
        ann = anns.getByIndex(0)
        pos = ann.getPosition()
        text = sheet.getCellByPosition(pos.Column, pos.Row).getAnnotation().getString()
        anns.removeByIndex(0)
        anns.insertNew(sheet.getCellByPosition(pos.Column, pos.Row + 1).getCellAddress(), text)


def fault_merge_split(doc: Any) -> None:
    """A merge is split."""
    with UndoLock(doc, hide=True):
        _sales(doc).getCellRangeByName("F1:G1").merge(False)


def fault_other_sheet_changes(doc: Any) -> None:
    """Another sheet's cell changes."""
    with UndoLock(doc, hide=True):
        doc.getSheets().getByName("Costs").getCellRangeByName("B3").setValue(9.9)


def fault_chart_other_range(doc: Any) -> None:
    """The chart reads another range."""
    with UndoLock(doc, hide=True):
        sheet = _sales(doc)
        chart = sheet.getCharts().getByIndex(0)
        chart.setRanges((sheet.getCellRangeByName("A1:C4").getRangeAddress(),))


def fault_number_written_as_text(doc: Any) -> None:
    """A number is written as text."""
    with UndoLock(doc, hide=True):
        cell = doc.getSheets().getByName("Costs").getCellRangeByName("B2")
        cell.setString(cell.getString())


def fault_partial_block(doc: Any) -> None:
    """Only part of a written block stays written."""
    with UndoLock(doc, hide=True):
        doc.getSheets().getByName("Costs").getCellRangeByName("B3").setValue(0.6)


def fault_undo_cleared(doc: Any) -> None:
    """The undo list is cleared without a tool warning."""
    doc.getUndoManager().clear()


def fault_two_undo_steps(doc: Any) -> None:
    """The edit leaves two undo steps instead of one."""
    um = doc.getUndoManager()
    um.enterUndoContext("Stray extra step")
    try:
        cell = _sales(doc).getCellRangeByName("A5")
        cell.setString(cell.getString() + " ")
        cell.setString(cell.getString().rstrip())
    finally:
        um.leaveUndoContext()


def fault_value_gone_only_in_saved_file(doc: Any) -> None:
    """Clear an untouched value strictly around export so only the saved file differs."""
    with UndoLock(doc):
        sheet_name, col, row = _SAVE_ONLY_ADDR
        doc.getSheets().getByName(sheet_name).getCellByPosition(col, row).setString("")


def _restore_saved_only_value(doc: Any) -> None:
    with UndoLock(doc):
        sheet_name, col, row = _SAVE_ONLY_ADDR
        doc.getSheets().getByName(sheet_name).getCellByPosition(col, row).setString("Item")


def fault_written_value_wrong_in_saved_file(doc: Any) -> None:
    """Write a wrong value into the edited cell strictly around export."""
    with UndoLock(doc):
        sheet_name, col, row = _SAVE_WRITTEN_ADDR
        doc.getSheets().getByName(sheet_name).getCellByPosition(col, row).setValue(999)


def _restore_written_value(doc: Any) -> None:
    with UndoLock(doc):
        sheet_name, col, row = _SAVE_WRITTEN_ADDR
        cell = doc.getSheets().getByName(sheet_name).getCellByPosition(col, row)
        cell.setValue(4.0)


def fault_rename_overwrites_cells(doc: Any) -> None:
    """A rename also overwrites a Sales value and formula and a value on the renamed sheet."""
    sales = _sales(doc)
    sales.getCellRangeByName("B3").setValue(999)
    sales.getCellRangeByName("D3").setFormula("=B3+C3")
    doc.getSheets().getByName("CostsX").getCellRangeByName("B3").setString("lost")


def fault_insert_breaks_followers(doc: Any) -> None:
    """A row insert also points QtyBlock one row off, splits F1:G1's shifted merge, and rewrites D3."""
    doc.NamedRanges.getByName("QtyBlock").setContent("$Sales.$B$4:$B$6")
    sales = _sales(doc)
    sales.getCellRangeByName("F2:G2").merge(False)
    sales.getCellRangeByName("D3").setFormula("=B4*C4")


def fault_sort_leaves_names(doc: Any) -> None:
    """Qty is sorted but the item names stay put."""
    sales = _sales(doc)
    first, second = sales.getCellRangeByName("A2"), sales.getCellRangeByName("A3")
    left, right = first.getString(), second.getString()
    first.setString(right)
    second.setString(left)


def fault_write_wipes_look(doc: Any) -> None:
    """The written cell loses the formatting it had before the write."""
    cell = doc.getSheets().getByName("Costs").getCellRangeByName("B2")
    cell.setPropertyValue("CharWeight", 100.0)
    cell.setPropertyValue("CellBackColor", -1)
    cell.setPropertyValue("IsCellBackgroundTransparent", True)


def fault_sort_freezes_formulas(doc: Any) -> None:
    """A sort replaces the Total formulas with their current values."""
    sales = _sales(doc)
    for addr in ("D2", "D3", "D4"):
        cell = sales.getCellRangeByName(addr)
        cell.setValue(cell.getValue())


def fault_sheet_default_width(doc: Any) -> None:
    """Every column of Costs is resized, including those at the default width."""
    doc.getSheets().getByName("Costs").getColumns().Width = 5000


PLANTED_FAULTS: tuple[PlantedFault[CalcSnap, Allowed], ...] = (
    PlantedFault("other_cell_value", frozenset({"neighbours"}), WRITE_VALUE, fault_other_cell_value),
    PlantedFault("other_cell_formula", frozenset({"neighbours"}), WRITE_VALUE, fault_other_cell_formula),
    PlantedFault("other_cell_number_format", frozenset({"neighbours"}), WRITE_VALUE, fault_other_cell_number_format),
    PlantedFault("other_cell_background", frozenset({"neighbours"}), WRITE_VALUE, fault_other_cell_background),
    PlantedFault("formula_points_off", frozenset({"neighbours"}), WRITE_VALUE, fault_formula_points_off),
    PlantedFault("name_points_off", frozenset({"neighbours"}), WRITE_VALUE, fault_name_points_off),
    PlantedFault("column_width", frozenset({"neighbours"}), WRITE_VALUE, fault_column_width),
    PlantedFault("sheet_default_width", frozenset({"neighbours"}), WRITE_VALUE, fault_sheet_default_width),
    PlantedFault("hidden_row_shows", frozenset({"neighbours"}), WRITE_VALUE, fault_hidden_row_shows),
    PlantedFault("comment_moves", frozenset({"neighbours"}), WRITE_VALUE, fault_comment_moves),
    PlantedFault("merge_split", frozenset({"neighbours"}), WRITE_VALUE, fault_merge_split),
    PlantedFault("other_sheet_changes", frozenset({"neighbours"}), WRITE_VALUE, fault_other_sheet_changes),
    PlantedFault("chart_other_range", frozenset({"neighbours"}), WRITE_VALUE, fault_chart_other_range),
    PlantedFault("number_written_as_text", frozenset({"landed"}), WRITE_VALUE, fault_number_written_as_text),
    PlantedFault("partial_block", frozenset({"landed"}), WRITE_BLOCK, fault_partial_block),
    PlantedFault("undo_cleared", frozenset({"undo"}), WRITE_VALUE, fault_undo_cleared),
    PlantedFault("two_undo_steps", frozenset({"undo"}), WRITE_VALUE, fault_two_undo_steps),
    PlantedFault(
        "saved_file_only",
        frozenset({"save"}),
        WRITE_VALUE,
        fault_value_gone_only_in_saved_file,
        on_save_only=True,
        restore=_restore_saved_only_value,
    ),
    PlantedFault(
        "saved_written_value",
        frozenset({"save"}),
        WRITE_VALUE,
        fault_written_value_wrong_in_saved_file,
        on_save_only=True,
        restore=_restore_written_value,
    ),
    PlantedFault(
        "rename_overwrites_cells",
        frozenset({"neighbours"}),
        SHEET_RENAME,
        fault_rename_overwrites_cells,
        in_undo=True,
    ),
    PlantedFault(
        "insert_breaks_followers",
        frozenset({"neighbours", "landed"}),
        INSERT_ROW,
        fault_insert_breaks_followers,
        in_undo=True,
    ),
    PlantedFault(
        "sort_leaves_names",
        frozenset({"landed", "neighbours"}),
        SORT_RANGE,
        fault_sort_leaves_names,
        in_undo=True,
    ),
    PlantedFault(
        "sort_freezes_formulas",
        frozenset({"landed"}),
        SORT_RANGE,
        fault_sort_freezes_formulas,
        in_undo=True,
    ),
    PlantedFault(
        "write_wipes_look",
        frozenset({"neighbours"}),
        WRITE_VALUE,
        fault_write_wipes_look,
        in_undo=True,
    ),
)


# Not in PLANTED_FAULTS: a PlantedFault runs after the real tool, while these two run in place of
# it, to show that the checks accept a colour write that clears the theme link and catch one that does not.
def clean_calc_char_color_clears_theme(doc: Any, addr: str, rgb: int) -> None:
    """Set ``CharColor`` on *addr* in ``Sales`` and clear ``CharComplexColor`` inside one undo step."""
    sales = _sales(doc)
    with UndoLock(doc, hide=True):
        draw_page = sales.getDrawPage()
        rect = doc.createInstance("com.sun.star.drawing.RectangleShape")
        draw_page.add(rect)
        try:
            rect.setPropertyValue("FillColor", rgb)
            plain_cc = rect.getPropertyValue("FillComplexColor")
        finally:
            draw_page.remove(rect)
    um = doc.getUndoManager()
    um.enterUndoContext("Set font color")
    try:
        cell = sales.getCellRangeByName(addr)
        cell.setPropertyValue("CharColor", rgb)
        cell.setPropertyValue("CharComplexColor", plain_cc)
    finally:
        um.leaveUndoContext()


def fault_calc_char_color_leaves_theme(doc: Any, addr: str, rgb: int) -> None:
    """Planted fault: write ``CharColor`` on a themed Calc cell while leaving ``CharComplexColor`` behind."""
    um = doc.getUndoManager()
    um.enterUndoContext("Set font color")
    try:
        _sales(doc).getCellRangeByName(addr).setPropertyValue("CharColor", rgb)
    finally:
        um.leaveUndoContext()
