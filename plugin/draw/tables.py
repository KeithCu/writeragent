# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Draw/Impress TableShape helpers (not Writer XTextTable)."""

from __future__ import annotations

from functools import partial
import logging
import re
from typing import TYPE_CHECKING, Any
from com.sun.star.awt import Point, Size

from plugin.doc.compound_undo import UndoLock, WriterCompoundUndo, add_shape_insert_undo
from plugin.draw.bridge import DrawBridge
from plugin.draw.tree import ensure_shape_name
from plugin.draw.undo_helpers import capture_shape_ref, edit_text_with_undo, resolve_live_shape
from plugin.framework.errors import ToolExecutionError, is_disposal
from plugin.framework.i18n import _
from plugin.framework.uno_context import supports_service
from plugin.writer.table_helpers import (
    check_grid,
    edit_table_band,
    fill_table_cells,
    set_cell_string,
    table_dims,
)

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

log = logging.getLogger(__name__)

_A1 = re.compile(r"^([A-Za-z]+)(\d+)$")


def _table_model(shape: Any) -> Any | None:
    if hasattr(shape, "Model"):
        model = shape.Model
        if model is not None:
            return model
    if hasattr(shape, "Table"):
        return shape.Table
    try:
        return shape.getModel()
    except Exception as exc:
        # getModel on a closed document raises disposal. Re-raise that; other errors return None.
        if is_disposal(exc):
            raise
        return None


def _cell_string(cell: Any) -> str:
    try:
        val = cell.getString()
        if val is not None:
            return str(val)
    except Exception as exc:
        if is_disposal(exc):
            raise
    try:
        return str(cell.getText().getString() or "")
    except Exception as exc:
        # Both reads failed. "" is an empty cell (table_get_cells), so a
        # UNO failure must not look like a blank. Disposal propagates.
        if is_disposal(exc):
            raise
        raise ValueError("Could not read Draw table cell: %s" % exc) from exc


def is_table_shape(shape: Any) -> bool:
    # Probing a closed document raises disposal; re-raise instead of falling through to supports_service.
    try:
        st = shape.getShapeType()
        if st and "TableShape" in str(st):
            return True
    except Exception as exc:
        if is_disposal(exc):
            raise
        log.debug("getShapeType failed during table probe", exc_info=True)
    return supports_service(shape, "com.sun.star.drawing.TableShape")


def table_cells_for_shape(shape: Any) -> list[list[str]] | None:
    """Cell strings for a TableShape, or None when not a table or cells could not be read.

    Disposal propagates; any other failure is logged at debug and returns None.
    """
    if not is_table_shape(shape):
        return None
    model = _table_model(shape)
    if model is None:
        return None
    try:
        return get_draw_cells({"model": model})
    except Exception as exc:
        if is_disposal(exc):
            raise
        log.debug("table_cells_for_shape failed", exc_info=True)
        return None


def table_matrix_to_tsv(matrix: list[list[str]]) -> str | None:
    """One TSV block (rows joined by newline) or None when every cell is blank."""
    lines: list[str] = []
    for row in matrix:
        if not any(cell.strip() for cell in row):
            continue
        lines.append("\t".join(cell.strip() for cell in row))
    if not lines:
        return None
    return "\n".join(lines)


def _ensure_table_dims(model: Any, rows: int, columns: int) -> tuple[int, int]:
    """Grow a TableShape model to at least ``rows`` x ``columns``.

    TableShape starts 1x1 after ``page.add``; grow one ``insertByIndex`` call
    per axis and verify. Does not shrink.
    """
    nrows, ncols = table_dims(model)
    if nrows < rows:
        model.getRows().insertByIndex(nrows, rows - nrows)
    if ncols < columns:
        model.getColumns().insertByIndex(ncols, columns - ncols)
    nrows, ncols = table_dims(model)
    if nrows < rows or ncols < columns:
        raise ValueError("TableShape grew to %dx%d, expected at least %dx%d." % (nrows, ncols, rows, columns))
    return nrows, ncols


def iter_table_shapes(doc: Any) -> list[dict[str, Any]]:
    """List TableShapes as dicts: page, index, name, rows, cols, shape, model."""
    out: list[dict[str, Any]] = []
    pages = doc.getDrawPages()
    for page_i in range(pages.getCount()):
        page = pages.getByIndex(page_i)
        for shape_i in range(page.getCount()):
            shape = page.getByIndex(shape_i)
            if not is_table_shape(shape):
                continue
            model = _table_model(shape)
            rows = cols = 0
            if model is not None:
                # Reading dims or Name on a closed document raises disposal; re-raise instead of recording 0 / "".
                try:
                    rows, cols = table_dims(model)
                except Exception as exc:
                    if is_disposal(exc):
                        raise
                    log.debug("table_dims failed", exc_info=True)
            name = ""
            try:
                name = str(shape.Name or "")
            except Exception as exc:
                if is_disposal(exc):
                    raise
                log.debug("table shape Name read failed", exc_info=True)
            out.append({"page": page_i, "index": shape_i, "name": name, "rows": rows, "cols": cols, "shape": shape, "model": model})
    return out


def parse_a1(raw: str) -> tuple[int, int] | None:
    """Spreadsheet A1 → (col, row) 0-based. None if invalid."""
    m = _A1.match((raw or "").strip())
    if not m:
        return None
    letters, num = m.group(1).upper(), int(m.group(2))
    if num < 1:
        return None
    col = 0
    for ch in letters:
        col = col * 26 + (ord(ch) - ord("A") + 1)
    return col - 1, num - 1


def resolve_draw_table(doc: Any, *, name: str = "", page: Any = None, index: Any = None) -> dict[str, Any]:
    tables = iter_table_shapes(doc)
    if not tables:
        raise ValueError("No tables on this Draw/Impress document.")
    name = (name or "").strip()
    if name:
        matches = [t for t in tables if t["name"] == name]
        if page is not None:
            matches = [t for t in matches if t["page"] == int(page)]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            listing = ", ".join("%s(page %s idx %s)" % (t["name"] or "?", t["page"], t["index"]) for t in tables)
            raise ValueError("No table named '%s'. Open tables (call table_list): %s." % (name, listing))
        raise ValueError("Several tables named '%s'; pass page as well." % name)
    if page is not None and index is not None:
        for t in tables:
            if t["page"] == int(page) and t["index"] == int(index):
                return t
        raise ValueError("No table at page %s index %s." % (page, index))
    if len(tables) == 1:
        return tables[0]
    raise ValueError("Pass name or page+index (call table_list).")


def list_draw_tables(doc: Any) -> list[dict[str, Any]]:
    return [
        {"name": t["name"], "rows": t["rows"], "cols": t["cols"], "cell_count": t["rows"] * t["cols"], "page": t["page"], "index": t["index"]}
        for t in iter_table_shapes(doc)
    ]


def _model_or_raise(entry: dict[str, Any]) -> Any:
    model = entry.get("model")
    if model is None:
        raise ValueError("Table cell model is unavailable.")
    return model


def _cell_or_raise(entry: dict[str, Any], cell_raw: str) -> Any:
    model = _model_or_raise(entry)
    parsed = parse_a1(cell_raw)
    if parsed is None:
        raise ValueError("Cell '%s' is not A1-style (e.g. B2)." % cell_raw)
    col, row = parsed
    nrows, ncols = table_dims(model)
    if col >= ncols or row >= nrows:
        raise ValueError("Cell '%s' out of range (%s rows x %s cols)." % (cell_raw, nrows, ncols))
    return model.getCellByPosition(col, row)


def get_draw_cells(entry: dict[str, Any]) -> list[list[str]]:
    model = _model_or_raise(entry)
    rows, cols = table_dims(model)
    matrix = []
    for r in range(rows):
        row = []
        for c in range(cols):
            try:
                row.append(_cell_string(model.getCellByPosition(c, r)))
            except Exception as exc:
                # Read failures must not masquerade as empty cells. Disposal propagates; other errors raise.
                if is_disposal(exc):
                    raise
                raise ValueError("Could not read Draw table cell at row %s col %s: %s" % (r, c, exc)) from exc
        matrix.append(row)
    return matrix


def get_draw_cell(entry: dict[str, Any], cell_raw: str) -> str:
    """One Draw cell by spreadsheet A1 (``parse_a1``). Shared schema with Writer ``cell=``."""
    return _cell_string(_cell_or_raise(entry, cell_raw))


def set_draw_cell(entry: dict[str, Any], cell_raw: str, text: str, *, doc: Any = None) -> tuple[str, str]:
    cell = _cell_or_raise(entry, cell_raw)
    old = _cell_string(cell)
    if doc is None:
        set_cell_string(cell, text)
        return old, text
    parsed = parse_a1(cell_raw)
    assert parsed is not None
    col, row = parsed
    page = doc.getDrawPages().getByIndex(entry["page"])
    shape_ref = capture_shape_ref(page, entry["page"], entry["shape"], entry["index"])

    def _resolve_cell() -> Any | None:
        live_shape = resolve_live_shape(doc, shape_ref)
        if live_shape is None:
            return None
        model = _table_model(live_shape)
        if model is None:
            return None
        nrows, ncols = table_dims(model)
        if col >= ncols or row >= nrows:
            return None
        return model.getCellByPosition(col, row)

    edit_text_with_undo(doc, _("Edit table cell"), _resolve_cell, partial(set_cell_string, cell, text))
    return old, text


def _sync_table_shape_geometry(shape: Any) -> None:
    """Sync a TableShape's logic rect to its laid-out snap rect.

    SdrTableObjImpl::update (svx/source/table/svdotable.cxx:644-647) lays out the
    table into its snap rect (exposed as Transformation by
    SdrTextObj::TRGetBaseGeometry, svx/source/svdraw/svdotext.cxx:1527) without
    updating maLogicRect (returned by SvxShape::getSize). Writing Transformation
    back runs TRSetBaseGeometry -> SetSnapRect -> SdrTableObj::NbcSetLogicRect to
    update maLogicRect. Because TableRow::setFastPropertyValue
    (svx/source/table/tablerow.cxx:290) does not set SdrTableObjImpl::rowSizeChanged,
    the first write breaks the layout cache in SdrTableObjImpl::LayoutTable and a
    second write commits the final rect when it moved.
    """
    for _idx in range(2):
        before = shape.getPropertyValue("Transformation")
        shape.setPropertyValue("Transformation", before)
        if shape.getPropertyValue("Transformation") == before:
            break


def _table_extent(shape: Any, axis_arg: str) -> int:
    trans = shape.getPropertyValue("Transformation")
    return round(trans.Line2.Column2 if axis_arg == "row" else trans.Line1.Column1)


def manage_draw_structure(
    doc: Any,
    entry: dict[str, Any],
    action: str,
    axis_arg: str,
    idx: int,
) -> tuple[int, int]:
    model = _model_or_raise(entry)
    band = model.getRows() if axis_arg == "row" else model.getColumns()
    shape = entry["shape"]
    if action == "insert":
        undo_label = _("WriterAgent: Insert row") if axis_arg == "row" else _("WriterAgent: Insert column")
        # Group insert and Size write so undo does not leave a second unnamed step.
        with WriterCompoundUndo(doc, undo_label):
            before = _table_extent(shape, axis_arg)
            edit_table_band(band, action, idx, axis_arg)
            # Match SvxTableController::onInsert (svx/source/table/tablecontroller.cxx:523,
            # 585-596, 694-700): copy the adjacent band's Size so the new row/column does
            # not stay at 0 (which OOXML export writes as h="0" / w="0"), limited to the
            # room left on the page while keeping at least LibreOffice's unsized minimum.
            minimum = max(0, _table_extent(shape, axis_arg) - before)
            ref_idx = idx - 1 if idx > 0 else 1
            ref_size = band.getByIndex(ref_idx).getPropertyValue("Size")
            page = doc.getDrawPages().getByIndex(entry["page"])
            pos = shape.getPosition()
            edge = page.Height - pos.Y if axis_arg == "row" else page.Width - pos.X
            band.getByIndex(idx).setPropertyValue("Size", max(minimum, min(ref_size, edge - before)))
            _sync_table_shape_geometry(shape)
    else:
        edit_table_band(band, action, idx, axis_arg)
        _sync_table_shape_geometry(shape)
    return table_dims(model)


def coerce_int_or_raise(value: Any, default: int) -> int:
    """Parse a tool arg as int, using ``default`` when missing/null."""
    if value is None:
        return default
    return int(value)


def insert_draw_table(ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
    """Create a TableShape on a Draw/Impress page. Returns a tool-result dict."""
    rows = kwargs["rows"]
    columns = kwargs["columns"]
    # Schema required + type integer already reject null and non-integers. minimum is not checked.
    if rows < 1 or columns < 1:
        raise ToolExecutionError("rows and columns must be at least 1.")

    data = kwargs.get("data")
    if data:
        try:
            check_grid(data, rows, columns, reject_non_list=False)
        except ValueError as exc:
            raise ToolExecutionError(str(exc)) from exc

    page, actual_idx = DrawBridge(ctx.doc).resolve_page(kwargs.get("page"), active_page_index=ctx.active_page_index)

    x = coerce_int_or_raise(kwargs.get("x"), 3000)
    y = coerce_int_or_raise(kwargs.get("y"), 4000)
    width = coerce_int_or_raise(kwargs.get("width"), 20000)
    height = coerce_int_or_raise(kwargs.get("height"), 10000)

    added = False
    shape: Any = None
    shape_name = ""
    written = 0
    stage = "create table"
    result: dict[str, Any] | None = None

    with UndoLock(ctx.doc):
        try:
            shape = ctx.doc.createInstance("com.sun.star.drawing.TableShape")
            page.add(shape)
            added = True
            shape_name = ensure_shape_name(page, shape)
            table = _table_model(shape)
            if table is not None:
                # Grow to the requested grid before sizing. setSize scales the rows and columns
                # that exist when it is called, in proportion to their current sizes (LibreOffice
                # svx/source/table/tablelayouter.cxx, TableLayouter::distribute), so a freshly
                # grown grid is split evenly. If the new 1x1 table were sized first, that one
                # column would keep nearly all the width and the added ones would collapse.
                stage = "size table"
                _ensure_table_dims(table, rows, columns)
                stage = "create table"
            shape.setSize(Size(width, height))
            shape.setPosition(Point(x, y))

            if table is None:
                if data:
                    result = {
                        "status": "ok",
                        "message": "Table inserted but cell model was unavailable; data not filled",
                        "page": actual_idx,
                        "index": page.getCount() - 1,
                        "name": shape_name,
                        "warning": "table_model_unavailable",
                    }
            elif data:
                stage = "fill table cells"
                written = fill_table_cells(table, data)
        except Exception as exc:
            if is_disposal(exc):
                raise
            if added:
                # page.add leaves a half-built table on failure; remove the shape before returning the error.
                # Disposal re-raises unchanged.
                try:
                    page.remove(shape)
                except Exception as remove_exc:
                    if is_disposal(remove_exc):
                        raise
                    log.debug("Failed to remove half-built table shape: %s", remove_exc)
            raise ToolExecutionError(f"Failed to {stage}: {exc}") from exc

    # SvxDrawPage::add records no undo step (svx/source/unodraw/unopage.cxx), and wrapping
    # LibreOffice's internal table-sizing steps collapses the table width on redo; build under
    # UndoLock and add one remove/add action after unlocking.
    add_shape_insert_undo(ctx.doc.getUndoManager(), _("WriterAgent: Insert table"), shape)

    if result is not None:
        return result

    return {
        "status": "ok",
        "message": "Table inserted",
        "page": actual_idx,
        "index": page.getCount() - 1,
        "name": shape_name,
        "rows": rows,
        "columns": columns,
        "cells_written": written,
    }


def delete_draw_table(doc: Any, *, name: str = "", page: Any = None, index: Any = None) -> dict[str, Any]:
    """Remove a TableShape from its Draw/Impress page. Returns a tool-result dict."""
    entry = resolve_draw_table(doc, name=name, page=page, index=index)
    pages = doc.getDrawPages()
    page_obj = pages.getByIndex(entry["page"])
    page_obj.remove(entry["shape"])
    return {"status": "ok", "message": "Table deleted", "table_name": entry["name"] or name, "page": entry["page"], "index": entry["index"]}
