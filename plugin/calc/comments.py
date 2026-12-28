# Copyright (c) David Berlioz
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Calc cell annotation (comment) tools."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from plugin.calc.base import CALC_SHEET_PREFIX_NOTE, ToolCalcCommentBase
from plugin.calc.address_utils import format_address
from plugin.calc.bridge import CalcBridge
from plugin.calc.manipulator import check_editable
from plugin.doc.compound_undo import add_undo_action
from plugin.framework.errors import make_tool_ok
from plugin.framework.i18n import _

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext


def _annotation_text(sheet: Any, col: int, row: int) -> tuple[Any, str]:
    """Read a cell note's text, working around lazy captions on .xlsx.

    A workbook loaded from .xlsx has no caption object for its notes until
    something asks for one, and until then every XSheetAnnotation read path
    returns an empty string — while the text is plainly there in
    xl/comments*.xml.

    ``getAnnotationShape()`` resolves it: LibreOffice implements it as
    ``GetOrCreateCaption()`` (sc/source/ui/unoobj/notesuno.cxx), so the
    caption is materialised on demand and the shape's text is readable.
    Unlike forcing ``setIsVisible(True)``, this does not route through
    ShowNote, so it neither changes what the user sees nor pushes an undo
    action.
    """
    cell_ann = sheet.getCellByPosition(col, row).getAnnotation()
    text = cell_ann.getString()
    if text:
        return cell_ann, text
    shape = cell_ann.getAnnotationShape()
    if shape is not None:
        text = shape.getString() or ""
    return cell_ann, text


class ListCellComments(ToolCalcCommentBase):
    """List all cell comments/annotations in a sheet."""

    name: str | None = "cell_comment_list"
    description: str = "List all cell comments (annotations) in a Calc sheet. Returns cell address, author, date, and comment text."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"sheet": {"type": "string", "description": "Sheet name (active sheet if omitted)."}}, "required": []}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        sheet = CalcBridge(doc).sheet_or_active(kwargs.get("sheet"))
        annotations = sheet.getAnnotations()
        positioned = [(ann.getPosition(), ann) for ann in (annotations.getByIndex(i) for i in range(annotations.getCount()))]
        positioned.sort(key=lambda item: (item[0].Row, item[0].Column))
        comments = []
        for pos, ann in positioned:
            # Read text/date through the cell's own CellAnnotation (as the
            # write path does), not the XSheetAnnotations collection item,
            # whose getString()/getDate() come back empty (see _annotation_text).
            cell_ann, text = _annotation_text(sheet, pos.Column, pos.Row)
            date_str = cell_ann.getDate()
            comments.append(
                {
                    "cell": format_address(pos.Column, pos.Row),
                    "author": ann.getAuthor(),
                    # .xlsx has no date field on a comment element, so an
                    # empty date there is the format, not a failure.
                    "date": date_str,
                    "text": text,
                    "is_visible": ann.getIsVisible(),
                }
            )
        return make_tool_ok(comments=comments, count=len(comments), sheet=sheet.getName())


class AddCellComment(ToolCalcCommentBase):
    """Add a comment to a cell."""

    name: str | None = "cell_comment_add"
    description: str = "Add a comment (annotation) to a specific cell in a Calc sheet."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {"cell": {"type": "string", "description": f"One cell (B3) or a named range that refers to one cell. {CALC_SHEET_PREFIX_NOTE}"}, "text": {"type": "string", "description": "Comment text."}, "sheet": {"type": "string", "description": "Sheet name (active sheet if omitted)."}},
        "required": ["cell", "text"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        cell_ref = kwargs["cell"]
        text = kwargs["text"]
        if not cell_ref or not text:
            return self._tool_error("cell and text are required.", code="INVALID_PARAM")

        try:
            sheet, col, row = CalcBridge(ctx.doc).resolve_cell(cell_ref, kwargs.get("sheet"))
        except ValueError as e:
            # parse_address and a prefix/sheet disagreement raise ValueError; the bridge's
            # UnoObjectError (missing sheet) and CalcError (multi-cell name) reach execute_safe.
            return self._tool_error(str(e), code="INVALID_PARAM")

        cell = sheet.getCellByPosition(col, row)
        check_editable(ctx.doc, cell_range=cell)
        cell_ann, existing_text = _annotation_text(sheet, col, row)
        if existing_text:
            # ScAnnotationObj::setString writes through SvxUnoText without recording Calc undo
            # (sc/source/ui/unoobj/notesuno.cxx:126), while ScAnnotationsObj::insertNew calls
            # ReplaceNote with no author (sc/source/ui/unoobj/docuno.cxx:5200), replacing the
            # author, date, box size/position, fill, and font. Keep setString and record the
            # undo step directly; known limit: if only part of the old text was bold or
            # formatted, Undo brings the text back without that partial formatting.
            # The undo and redo callbacks look the cell up by position because a held cell proxy
            # follows a moved cell and does not return when the move is undone.
            cell_ann.setString(text)
            if text != existing_text:
                add_undo_action(
                    ctx.doc.getUndoManager(),
                    _("WriterAgent: Update cell comment"),
                    lambda: sheet.getCellByPosition(col, row).getAnnotation().setString(existing_text),
                    lambda: sheet.getCellByPosition(col, row).getAnnotation().setString(text),
                )
        else:
            # ScDocFunc::ReplaceNote (sc/source/ui/docshell/docfunc.cxx:1389) returns
            # without inserting when ScEditableTester::CreateAndTestBlock finds a matrix
            # fragment, and ScAnnotationsObj::insertNew (sc/source/ui/unoobj/docuno.cxx:5192)
            # ignores that. Read the note back so a silent refusal is an error.
            sheet.getAnnotations().insertNew(cell.getCellAddress(), text)
            if not _annotation_text(sheet, col, row)[1]:
                return self._tool_error(
                    f"{format_address(col, row)} is a cell of an array formula and can't hold a comment.",
                    code="INVALID_PARAM",
                )

        return make_tool_ok(cell=cell_ref, text=text, sheet=sheet.getName())


class DeleteCellComment(ToolCalcCommentBase):
    """Delete a comment from a cell."""

    name: str | None = "cell_comment_delete"
    description: str = "Delete the comment (annotation) from a specific cell."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"cell": {"type": "string", "description": f"One cell (B3) or a named range that refers to one cell. {CALC_SHEET_PREFIX_NOTE}"}, "sheet": {"type": "string", "description": "Sheet name (active sheet if omitted)."}}, "required": ["cell"]}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        cell_ref = kwargs["cell"]
        if not cell_ref:
            return self._tool_error("cell is required.", code="INVALID_PARAM")

        try:
            sheet, col, row = CalcBridge(ctx.doc).resolve_cell(cell_ref, kwargs.get("sheet"))
        except ValueError as e:
            # parse_address and a prefix/sheet disagreement raise ValueError; the bridge's
            # UnoObjectError (missing sheet) and CalcError (multi-cell name) reach execute_safe.
            return self._tool_error(str(e), code="INVALID_PARAM")

        check_editable(ctx.doc, cell_range=sheet.getCellByPosition(col, row))
        annotations = sheet.getAnnotations()
        for i in range(annotations.getCount()):
            ann = annotations.getByIndex(i)
            pos = ann.getPosition()
            if pos.Column == col and pos.Row == row:
                annotations.removeByIndex(i)
                return make_tool_ok(cell=cell_ref, message="Comment deleted.")

        return self._tool_error("No comment found at %s." % cell_ref, code="COMMENT_NOT_FOUND")
