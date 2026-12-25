# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Planted post-edit Calc faults verifying that each edit check catches its bug class."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import patch

from plugin.doc.compound_undo import UndoLock
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.calc import WRITE_BLOCK, WRITE_VALUE, Allowed, CalcSnap
from tests.edit_checks.core import Action, App, CheckName, Failure, check_edits

_SAVE_ONLY_ADDR = ("Costs", 0, 0)  # Costs.A1, left unchanged by WRITE_VALUE on a numeric cell


@dataclass(frozen=True)
class PlantedFault:
    """One planted fault paired with the action it follows and the check(s) that must catch it."""

    name: str
    caught_by: frozenset[CheckName]
    action: Action[CalcSnap, Allowed]
    apply: Callable[[Any], None]
    on_save_only: bool = False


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
    sheet_name, col, row = _SAVE_ONLY_ADDR
    doc.getSheets().getByName(sheet_name).getCellByPosition(col, row).setString("")


def _restore_saved_only_value(doc: Any) -> None:
    sheet_name, col, row = _SAVE_ONLY_ADDR
    doc.getSheets().getByName(sheet_name).getCellByPosition(col, row).setString("Item")


def run_with_fault(
    ctx: Any,
    doc: Any,
    app: App[CalcSnap, Allowed],
    fault: PlantedFault,
    *,
    seed: int,
    initial_saved: dict[str, CalcSnap] | None = None,
) -> list[Failure]:
    """Run ``fault.action`` through :func:`check_edits` with *fault* injected immediately after the edit."""
    real_exec = TestingFactory.execute_tool
    armed = False
    check_save = "save" in fault.caught_by

    if fault.on_save_only:
        orig_save = app.save_snapshots

        def faulty_save_snapshots(save_ctx: Any, save_doc: Any) -> dict[str, CalcSnap]:
            if not armed:
                return orig_save(save_ctx, save_doc)
            with UndoLock(save_doc):
                fault.apply(save_doc)
            try:
                return orig_save(save_ctx, save_doc)
            finally:
                with UndoLock(save_doc):
                    _restore_saved_only_value(save_doc)

        active_app = replace(app, save_snapshots=faulty_save_snapshots)

        def arm_after_exec(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal armed
            res = real_exec(target_doc, *args, **kwargs)
            armed = True
            return res

        with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=arm_after_exec):
            return check_edits(
                ctx, doc, active_app, [fault.action], seed=seed, initial_saved=initial_saved, check_save=check_save
            )

    def faulty_exec(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        res = real_exec(target_doc, *args, **kwargs)
        fault.apply(target_doc)
        return res

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=faulty_exec):
        return check_edits(
            ctx, doc, app, [fault.action], seed=seed, initial_saved=initial_saved, check_save=check_save
        )


PLANTED_FAULTS: tuple[PlantedFault, ...] = (
    PlantedFault("other_cell_value", frozenset({"neighbours"}), WRITE_VALUE, fault_other_cell_value),
    PlantedFault("other_cell_formula", frozenset({"neighbours"}), WRITE_VALUE, fault_other_cell_formula),
    PlantedFault("other_cell_number_format", frozenset({"neighbours"}), WRITE_VALUE, fault_other_cell_number_format),
    PlantedFault("other_cell_background", frozenset({"neighbours"}), WRITE_VALUE, fault_other_cell_background),
    PlantedFault("formula_points_off", frozenset({"neighbours"}), WRITE_VALUE, fault_formula_points_off),
    PlantedFault("name_points_off", frozenset({"neighbours"}), WRITE_VALUE, fault_name_points_off),
    PlantedFault("column_width", frozenset({"neighbours"}), WRITE_VALUE, fault_column_width),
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
    ),
)
