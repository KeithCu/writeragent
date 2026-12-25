# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Planted post-edit faults verifying that Impress edit checks catch each bug class."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import patch

from com.sun.star.awt import Point, Size

from plugin.doc.compound_undo import UndoLock
from plugin.draw.bridge import DrawBridge, set_notes_text
from plugin.framework.uno_context import enum_has_more
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import Action, App, CheckName, Failure, check_edits
from tests.edit_checks.impress import (
    ImpressAllowed,
    ImpressSnap,
    PAGE_COMMENT_ADD,
    SHAPE_MOVE,
    SHAPE_RENAME,
    SLIDE_DELETE,
    SLIDE_SET_NOTES,
    TABLE_SET_CELL,
)


@dataclass(frozen=True)
class ImpressPlantedFault:
    """One Impress planted fault paired with its base action and the check(s) that must catch it."""

    name: str
    caught_by: frozenset[CheckName]
    action: Action[ImpressSnap, ImpressAllowed]
    apply: Callable[[Any], None]
    on_save_only: bool = False


def _shape_by_name(page: Any, name: str) -> Any:
    for idx in range(int(page.getCount())):
        shp = page.getByIndex(idx)
        if str(shp.Name or "") == name:
            return shp
    raise AssertionError(f"shape {name!r} not found on page")


def fault_other_slide_shape_moves(doc: Any) -> None:
    """A shape on another slide shifts position."""
    with UndoLock(doc, hide=True):
        s2 = doc.getDrawPages().getByIndex(2)
        pic = _shape_by_name(s2, "SampleImage")
        pos = pic.getPosition()
        pic.setPosition(Point(int(pos.X) + 500, int(pos.Y)))


def fault_other_shape_text_changes(doc: Any) -> None:
    """Another shape on the same slide has its text altered."""
    with UndoLock(doc, hide=True):
        s3 = doc.getDrawPages().getByIndex(3)
        box_b = _shape_by_name(s3, "BoxB")
        box_b.setString("Corrupted sibling text")


def fault_other_shape_fill_changes(doc: Any) -> None:
    """Another shape on the same slide has its fill color altered."""
    with UndoLock(doc, hide=True):
        s3 = doc.getDrawPages().getByIndex(3)
        box_b = _shape_by_name(s3, "BoxB")
        box_b.setPropertyValue("FillColor", 0x112233)


def fault_other_shape_stacking_changes(doc: Any) -> None:
    """Another shape changes its z-order stacking place."""
    with UndoLock(doc, hide=True):
        s3 = doc.getDrawPages().getByIndex(3)
        box_b = _shape_by_name(s3, "BoxB")
        box_b.setPropertyValue("ZOrder", int(s3.getCount()) - 1)


def fault_connector_loses_shape(doc: Any) -> None:
    """A connector loses its glued EndShape after an endpoint moves.

    ``SvxShape::setPropertyValueImpl`` (svx/source/unodraw/unoshape.cxx:2128-2142) rejects a null
    ``XShape`` on ``EndShape``, so replace the connector at its exact z-order with one glued only
    at ``StartShape``.
    """
    with UndoLock(doc, hide=True):
        s3 = doc.getDrawPages().getByIndex(3)
        conn = _shape_by_name(s3, "LinkAB")
        box_a = _shape_by_name(s3, "BoxA")
        z_order = int(conn.getPropertyValue("ZOrder"))
        pos = conn.getPosition()
        size = conn.getSize()
        s3.remove(conn)
        broken = doc.createInstance("com.sun.star.drawing.ConnectorShape")
        s3.add(broken)
        broken.Name = "LinkAB"
        broken.setPosition(pos)
        broken.setSize(size)
        broken.setPropertyValue("StartShape", box_a)
        broken.setPropertyValue("ZOrder", z_order)


def fault_notes_land_on_next_slide(doc: Any) -> None:
    """Speaker notes intended for slide 0 also overwrite slide 1's notes."""
    with UndoLock(doc, hide=True):
        s1 = doc.getDrawPages().getByIndex(1)
        set_notes_text(s1, "Notes leaked onto next slide.")


def fault_comment_stays_behind_on_move(doc: Any) -> None:
    """When a slide moves, a comment from it is left behind on an adjacent slide."""
    with UndoLock(doc, hide=True):
        pages = doc.getDrawPages()
        src = pages.getByIndex(0)
        dst = pages.getByIndex(1)
        aenum = src.createAnnotationEnumeration()
        anns: list[Any] = []
        while enum_has_more(aenum):
            anns.append(aenum.nextElement())
        if not anns:
            raise AssertionError("slide 0 has no comment to leave behind")
        ann = anns[0]
        author = str(ann.Author or "")
        text = str(ann.TextRange.getString() or "")
        src.removeAnnotation(ann)
        stray = dst.createAndInsertAnnotation()
        stray.Author = author
        stray.TextRange.setString(text)


def fault_two_slides_swap(doc: Any) -> None:
    """Two unrelated slides swap positions."""
    with UndoLock(doc, hide=True):
        DrawBridge(doc).move_slide(1, 2)


def fault_hidden_slide_shows(doc: Any) -> None:
    """A hidden slide becomes visible."""
    with UndoLock(doc, hide=True):
        s3 = doc.getDrawPages().getByIndex(3)
        s3.setPropertyValue("Visible", True)


def fault_master_changes(doc: Any) -> None:
    """A stray shape is added to the slide master."""
    with UndoLock(doc, hide=True):
        master = doc.getMasterPages().getByIndex(0)
        mark = doc.createInstance("com.sun.star.drawing.RectangleShape")
        master.add(mark)
        mark.setPosition(Point(500, 500))
        mark.setSize(Size(1500, 1000))
        mark.Name = "StrayMasterMark"


def fault_other_table_cell_changes(doc: Any) -> None:
    """A sibling cell in the edited table is altered."""
    with UndoLock(doc, hide=True):
        s1 = doc.getDrawPages().getByIndex(1)
        tbl = _shape_by_name(s1, "MetricsTable")
        tbl.Model.getCellByPosition(0, 1).setString("CorruptedCell")


def fault_group_loses_member(doc: Any) -> None:
    """A group loses one of its child shapes."""
    with UndoLock(doc, hide=True):
        s3 = doc.getDrawPages().getByIndex(3)
        grp = _shape_by_name(s3, "BadgeGroup")
        grp.remove(grp.getByIndex(int(grp.getCount()) - 1))


def fault_undo_cleared(doc: Any) -> None:
    """The undo stack is cleared after a normal edit."""
    doc.getUndoManager().clear()


def fault_slide_gone_only_in_saved_file(doc: Any) -> None:
    """Drop the last slide strictly while storing; caller undoes this one step right after."""
    pages = doc.getDrawPages()
    pages.remove(pages.getByIndex(int(pages.getCount()) - 1))


def run_with_impress_fault(
    ctx: Any,
    doc: Any,
    app: App[ImpressSnap, ImpressAllowed],
    fault: ImpressPlantedFault,
    *,
    seed: int,
    initial_saved: dict[str, ImpressSnap] | None = None,
) -> list[Failure]:
    """Run ``fault.action`` through :func:`check_edits` with *fault* injected right after the edit."""
    real_exec = TestingFactory.execute_tool
    armed = False
    check_save = "save" in fault.caught_by

    if fault.on_save_only:
        orig_save = app.save_snapshots

        def faulty_save_snapshots(save_ctx: Any, save_doc: Any) -> dict[str, ImpressSnap]:
            if not armed:
                return orig_save(save_ctx, save_doc)
            # Remove one slide (pushes a single 'Delete slides' undo step), save/reload, then undo
            # that temporary removal so the live document and its undo stack remain intact.
            fault.apply(save_doc)
            try:
                return orig_save(save_ctx, save_doc)
            finally:
                save_doc.getUndoManager().undo()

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


IMPRESS_PLANTED_FAULTS: tuple[ImpressPlantedFault, ...] = (
    ImpressPlantedFault("other_slide_shape_moves", frozenset({"neighbours"}), SHAPE_RENAME, fault_other_slide_shape_moves),
    ImpressPlantedFault("other_shape_text_changes", frozenset({"neighbours"}), SHAPE_RENAME, fault_other_shape_text_changes),
    ImpressPlantedFault("other_shape_fill_changes", frozenset({"neighbours"}), SHAPE_RENAME, fault_other_shape_fill_changes),
    ImpressPlantedFault("other_shape_stacking_changes", frozenset({"neighbours"}), SHAPE_RENAME, fault_other_shape_stacking_changes),
    ImpressPlantedFault("connector_loses_shape", frozenset({"neighbours"}), SHAPE_MOVE, fault_connector_loses_shape),
    ImpressPlantedFault("notes_land_on_next_slide", frozenset({"neighbours"}), SLIDE_SET_NOTES, fault_notes_land_on_next_slide),
    ImpressPlantedFault("comment_stays_behind_on_move", frozenset({"neighbours"}), SLIDE_DELETE, fault_comment_stays_behind_on_move),
    ImpressPlantedFault("two_slides_swap", frozenset({"neighbours"}), SHAPE_RENAME, fault_two_slides_swap),
    ImpressPlantedFault("hidden_slide_shows", frozenset({"neighbours"}), PAGE_COMMENT_ADD, fault_hidden_slide_shows),
    ImpressPlantedFault("master_changes", frozenset({"neighbours"}), PAGE_COMMENT_ADD, fault_master_changes),
    ImpressPlantedFault("other_table_cell_changes", frozenset({"neighbours"}), TABLE_SET_CELL, fault_other_table_cell_changes),
    ImpressPlantedFault("group_loses_member", frozenset({"neighbours"}), SHAPE_RENAME, fault_group_loses_member),
    ImpressPlantedFault("undo_cleared", frozenset({"undo"}), PAGE_COMMENT_ADD, fault_undo_cleared),
    ImpressPlantedFault(
        "slide_gone_only_in_saved_file",
        frozenset({"save"}),
        PAGE_COMMENT_ADD,
        fault_slide_gone_only_in_saved_file,
        on_save_only=True,
    ),
)
