# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Planted post-edit faults verifying that Impress edit checks catch each bug class."""

from __future__ import annotations

from typing import Any

from com.sun.star.awt import Point, Size

from plugin.doc.compound_undo import UndoLock
from plugin.draw.bridge import DrawBridge, set_notes_text
from plugin.framework.uno_context import enum_has_more, get_ctx
from tests.edit_checks.core import PlantedFault
from tests.edit_checks.impress import (
    ImpressAllowed,
    ImpressSnap,
    SHAPE_MOVE,
    SHAPE_RENAME,
    SHAPE_TEXT,
    SLIDE_DELETE,
    SLIDE_SET_NOTES,
    TABLE_SET_CELL,
    _run_on_vcl_main,
)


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
    """Move slide 0's comment onto slide 1 after a clean slide-deck edit.

    Paired with ``SLIDE_DELETE`` rather than ``SLIDE_MOVE_LATER`` because ``slide_move`` currently
    fails ``neighbours`` on its own, so a fault there would not prove detection. The pure-data test
    ``test_impress_allowances_save_jitter_and_action_guards_uno`` in ``test_impress_uno.py`` directly
    verifies that the ``deck_op="move"`` rule catches a comment stranded on its old slide.
    """

    def _move_comment() -> None:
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

    _run_on_vcl_main(get_ctx(), _move_comment)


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
    """Drop the last slide strictly while storing; restore undoes this one 'Delete slides' step."""
    pages = doc.getDrawPages()
    pages.remove(pages.getByIndex(int(pages.getCount()) - 1))


def _restore_deleted_slide(doc: Any) -> None:
    doc.getUndoManager().undo()


IMPRESS_PLANTED_FAULTS: tuple[PlantedFault[ImpressSnap, ImpressAllowed], ...] = (
    PlantedFault("other_slide_shape_moves", frozenset({"neighbours"}), SHAPE_RENAME, fault_other_slide_shape_moves),
    PlantedFault("other_shape_text_changes", frozenset({"neighbours"}), SHAPE_RENAME, fault_other_shape_text_changes),
    PlantedFault("other_shape_fill_changes", frozenset({"neighbours"}), SHAPE_RENAME, fault_other_shape_fill_changes),
    PlantedFault("other_shape_stacking_changes", frozenset({"neighbours"}), SHAPE_RENAME, fault_other_shape_stacking_changes),
    PlantedFault("connector_loses_shape", frozenset({"neighbours"}), SHAPE_MOVE, fault_connector_loses_shape),
    PlantedFault("notes_land_on_next_slide", frozenset({"neighbours"}), SLIDE_SET_NOTES, fault_notes_land_on_next_slide),
    PlantedFault("comment_stays_behind_on_move", frozenset({"neighbours"}), SLIDE_DELETE, fault_comment_stays_behind_on_move),
    PlantedFault("two_slides_swap", frozenset({"neighbours"}), SHAPE_RENAME, fault_two_slides_swap),
    PlantedFault("hidden_slide_shows", frozenset({"neighbours"}), SHAPE_RENAME, fault_hidden_slide_shows),
    PlantedFault("master_changes", frozenset({"neighbours"}), SHAPE_RENAME, fault_master_changes),
    PlantedFault("other_table_cell_changes", frozenset({"neighbours"}), TABLE_SET_CELL, fault_other_table_cell_changes),
    PlantedFault("group_loses_member", frozenset({"neighbours"}), SHAPE_RENAME, fault_group_loses_member),
    PlantedFault("undo_cleared", frozenset({"undo"}), SHAPE_RENAME, fault_undo_cleared),
    PlantedFault(
        "slide_gone_only_in_saved_file",
        frozenset({"save"}),
        SHAPE_TEXT,
        fault_slide_gone_only_in_saved_file,
        on_save_only=True,
        restore=_restore_deleted_slide,
    ),
)


# Not in IMPRESS_PLANTED_FAULTS: a PlantedFault runs after the real tool, while these two run in place of
# it, to show that the checks accept a colour write that clears the theme link and catch one that does not.
def clean_impress_char_color_clears_theme(doc: Any, slide_idx: int, name: str, rgb: int) -> None:
    """Set ``CharColor`` on *name* and clear ``CharColorTheme``."""
    page = doc.getDrawPages().getByIndex(slide_idx)
    shp = _shape_by_name(page, name)
    shp.setPropertyValue("CharColor", rgb)
    shp.setPropertyValue("CharColorTheme", -1)


def fault_impress_char_color_leaves_theme(doc: Any, slide_idx: int, name: str, rgb: int) -> None:
    """Planted fault: write ``CharColor`` on a themed Impress shape while leaving ``CharColorTheme`` behind."""
    page = doc.getDrawPages().getByIndex(slide_idx)
    _shape_by_name(page, name).setPropertyValue("CharColor", rgb)
