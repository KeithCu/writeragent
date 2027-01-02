# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""General utilities for Calc tools."""

from __future__ import annotations

import logging
from typing import Any, Callable, Iterator
import uno
from com.sun.star.awt import Point
from com.sun.star.table.CellContentType import EMPTY, FORMULA, TEXT, VALUE

from plugin.calc.address_utils import format_address, format_range, index_to_column, parse_address
from plugin.calc.array_formula import CellRect
from plugin.calc.bridge import CalcBridge
from plugin.calc.datetime_wire import format_category_from_type
from plugin.calc.formula_dialect import REF_SHEET_3D, REF_SHEET_DELETED, REF_SHEET_RELATIVE, make_formula_parser
from plugin.doc.compound_undo import UndoLock, add_undo_action
from plugin.framework.errors import CalcError, ToolExecutionError, best_effort, is_disposal, uno_read
from plugin.framework.i18n import _
from plugin.framework.uno_context import create_property_value, execute_dispatch, get_ctx, supports_service
from plugin.framework.uno_listeners import query_dispatch_state

log = logging.getLogger(__name__)

CELL_FLAG_DATETIME = 2  # com.sun.star.sheet.CellFlags.DATETIME
CELL_FLAG_FORMULA = 16  # com.sun.star.sheet.CellFlags.FORMULA
CELL_CONTENT_FLAGS = 23  # CellFlags: VALUE=1, DATETIME=2, STRING=4, FORMULA=16
# com.sun.star.sheet.FormulaResult (offapi/com/sun/star/sheet/FormulaResult.idl).
FORMULA_RESULT_VALUE = 1
FORMULA_RESULT_STRING = 2
FORMULA_RESULT_ERROR = 4

# com.sun.star.sheet.ConditionEntryType (offapi/com/sun/star/sheet/ConditionEntryType.idl).
_CF_TYPE_CONDITION = 0
# ConditionEntryType -> (entries property, formula sub-entry type constant, display label).
# Offapi: ColorScaleEntryType.COLORSCALE_FORMULA=5, DataBarEntryType.DATABAR_FORMULA=6,
# IconSetFormatEntry.ICONSET_FORMULA=4.
_CF_FORMULA_SUBENTRY_INFO: dict[int, tuple[str, int, str]] = {
    1: ("ColorScaleEntries", 5, "color scale"),
    2: ("DataBarEntries", 6, "data bar"),
    3: ("IconSetEntries", 4, "icon set"),
}


def range_args(raw: Any, *, exactly_one: bool = False) -> list[Any]:
    """Normalize tool ``range`` kwargs to a list of range strings."""
    if exactly_one:
        if not isinstance(raw, list) or len(raw) != 1 or not isinstance(raw[0], str) or not raw[0].strip():
            raise ToolExecutionError("Pass exactly one range.", code="INVALID_PARAM")
        return [raw[0].strip()]
    if not raw:
        return []
    if isinstance(raw, str):
        return [raw]
    return list(raw)


def query_interface(obj: Any, typename: str) -> Any:
    """PyUNO requires ``uno.getTypeByName`` for ``queryInterface``; imported IDL classes fail."""
    if obj is None or not hasattr(obj, "queryInterface"):
        return None
    return obj.queryInterface(uno.getTypeByName(typename))


def resolve_sheet_and_cell(doc: Any, address: str) -> tuple[Any, int, int] | None:
    """Resolve *address* (e.g. 'A1' or 'Sheet1.B2') to ``(sheet, col, row)`` for an open Calc document.

    This is the "or None" variant of ``CalcBridge.resolve_cell`` for program-built
    A1 addresses (cell links, dependency chain) and does not take a named range.
    """
    text = address.strip()
    if not text or doc is None:
        return None
    split = uno_read(lambda: CalcBridge(doc).split_prefix(text), None)
    if split is None:
        return None
    sheet_name, cell_part = split
    try:
        col, row = parse_address(cell_part)
    except ValueError:
        return None

    sheet = uno_read(lambda: CalcBridge(doc).sheet_or_active(sheet_name), None)
    if sheet is None:
        return None
    return sheet, col, row


def merged_areas(
    sheet: Any, left: int, top: int, right: int, bottom: int
) -> Iterator[tuple[int, int, int, int]]:
    """Yield each merged area that overlaps ``(left, top)..(right, bottom)``.

    ``collapseToMergedArea`` expands a cursor onto the merge that owns the
    range, and ``getIsMerged`` is true when that collapse grew or the range
    contains a merge origin (``ScCellRangeObj::getIsMerged``,
    ``sc/source/ui/unoobj/cellsuno.cxx``). Rows whose full-width collapse is
    unmerged are skipped so a merge at the bottom of a tall range is not
    found by walking every cell above it.
    """

    def area(start_col: int, start_row: int, end_col: int, end_row: int) -> Any:
        cursor = sheet.createCursorByRange(
            sheet.getCellRangeByPosition(start_col, start_row, end_col, end_row)
        )
        cursor.collapseToMergedArea()
        return cursor

    if not area(left, top, right, bottom).getIsMerged():
        return
    seen: list[tuple[int, int, int, int]] = []
    for row in range(top, bottom + 1):
        if not area(left, row, right, row).getIsMerged():
            continue
        for col in range(left, right + 1):
            if any(start_c <= col <= end_c and start_r <= row <= end_r for start_c, start_r, end_c, end_r in seen):
                continue
            addr = area(col, row, col, row).getRangeAddress()
            start_c, start_r = int(addr.StartColumn), int(addr.StartRow)
            end_c, end_r = int(addr.EndColumn), int(addr.EndRow)
            if end_c > start_c or end_r > start_r:
                seen.append((start_c, start_r, end_c, end_r))
                yield seen[-1]


def get_cell_geometry(sheet: Any, cell: Any) -> tuple[Any, Any]:
    """Return (Position, Size) for *cell*, collapsing merged areas to get correct coordinates.

    Standard ``cell.Position`` / ``cell.Size`` return the top-left sub-cell geometry
    when cells are merged, which is wrong for overlay placement.  This helper detects
    the merge and asks for the full merged area's geometry instead.
    """
    if getattr(cell, "IsMerged", False):
        cell = sheet.createCursorByRange(cell)
        cell.collapseToMergedArea()
    return cell.Position, cell.Size


def sheet_is_rtl(sheet: Any) -> bool:
    """True when sheet writing direction is right-to-left (TableLayout == 1)."""
    return sheet.TableLayout == 1


def _calc_view_cursor(controller: Any, sheet: Any) -> tuple[int, int] | None:
    """Return the 0-based ``(column, row)`` cursor on *sheet*, or None.

    UNO has no cursor property. ``getViewData`` is ``ScViewData::WriteUserData``
    (``sc/source/ui/view/viewdata.cxx``): semicolon fields, then one field per
    sheet whose first two numbers are the cursor. The separator is ``/``, or
    ``+`` once a row number is large.
    """

    def _read() -> tuple[int, int]:
        fields = str(controller.getViewData()).split(";")
        field = fields[3 + int(sheet.getRangeAddress().Sheet)]
        parts = field.replace("+", "/").split("/")
        return int(parts[0]), int(parts[1])

    return uno_read(_read, None)


class PreserveCalcView:
    """Restore the controller's active sheet, selection, and cursor when leaving the block.

    Implemented as a class rather than ``@contextmanager`` so pyuno exceptions
    propagating out of the body are never wrapped in ``RuntimeException``.
    When *when* is given, the view is restored only if ``when()`` returns True.
    """

    _doc: Any
    _when: Callable[[], bool] | None
    _controller: Any
    _sheet: Any
    _selection: Any
    _selection_address: Any
    _cursor: tuple[int, int] | None

    def __init__(self, doc: Any, *, when: Callable[[], bool] | None = None) -> None:
        self._doc = doc
        self._when = when
        self._controller = None
        self._sheet = None
        self._selection = None
        self._selection_address = None
        self._cursor = None

    def __enter__(self) -> PreserveCalcView:
        ctrl = uno_read(lambda: self._doc.getCurrentController(), None)
        if ctrl is not None:
            self._controller = ctrl
            # Controllers such as ScPreviewObj (Print Preview, sc/inc/viewuno.hxx) lack
            # getActiveSheet/getSelection; resolve the attributes inside the lambdas.
            self._sheet = uno_read(lambda: ctrl.getActiveSheet(), None)
            self._selection = uno_read(lambda: ctrl.getSelection(), None)
            # A live SheetCellRange (a single cell is one too) moves when an undo
            # inserts or deletes rows or columns; the user's cursor does not.
            # Saving the address lets restore put the selection back on the same
            # cells. SheetCellRanges and shapes stay as the live objects.
            if self._selection is not None and supports_service(
                self._selection, "com.sun.star.sheet.SheetCellRange"
            ):
                self._selection_address = uno_read(lambda: self._selection.getRangeAddress(), None)
            if self._sheet is not None:
                self._cursor = _calc_view_cursor(ctrl, self._sheet)
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        if exc is not None and is_disposal(exc):
            return
        if self._when is not None and not self._when():
            return
        ctrl = self._controller
        if ctrl is None:
            return
        if self._sheet is not None:
            best_effort(lambda: ctrl.setActiveSheet(self._sheet), "restore active sheet")
        if self._selection is not None:
            best_effort(self._restore_selection, "restore selection")

    def _restore_selection(self) -> None:
        ctrl = self._controller
        selection = self._selection
        if self._selection_address is not None:
            a = self._selection_address
            # Rebuild on the saved sheet object. An undo can remove a sheet in
            # front of the user's, and the address's Sheet number would then
            # name a different sheet. A 1x1 ``getCellRangeByPosition`` is
            # ``ScCellRangeObj``, which does not support SheetCell
            # (``sc/source/ui/unoobj/cellsuno.cxx``
            # ``ScCellRangeObj::getSupportedServiceNames``); ``getCellByPosition``
            # returns ``ScCellObj`` so the unmark path below still runs.
            if a.StartColumn == a.EndColumn and a.StartRow == a.EndRow:
                selection = self._sheet.getCellByPosition(a.StartColumn, a.StartRow)
            else:
                selection = self._sheet.getCellRangeByPosition(
                    a.StartColumn, a.StartRow, a.EndColumn, a.EndRow
                )
        ctrl.select(selection)
        # ``ScTabViewObj::select`` marks the range (``sc/source/ui/unoobj/viewuno.cxx``),
        # so a plain cell comes back as a one-cell mark and Enter stays on that cell
        # (``ScTabView::MoveCursorEnter``, ``sc/source/ui/view/tabview3.cxx``). An empty
        # ``SheetCellRanges`` unmarks and leaves the cursor. A range restore puts the
        # cursor on the range start; ``.uno:JumpToMark`` moves it and keeps the mark
        # (``SID_JUMPTOMARK``, ``sc/source/ui/view/tabvwsh3.cxx``). Shape selections
        # stay as ``select`` left them.
        if supports_service(selection, "com.sun.star.sheet.SheetCell"):
            ctrl.select(self._doc.createInstance("com.sun.star.sheet.SheetCellRanges"))
        elif self._cursor is not None and (
            supports_service(selection, "com.sun.star.sheet.SheetCellRange")
            or supports_service(selection, "com.sun.star.sheet.SheetCellRanges")
        ):
            col, row = self._cursor
            # Absolute A1 (`$C$5`). ``lcl_ParseRangeOrAddress`` tries the
            # document's address syntax first (``sc/source/ui/view/tabvwsh3.cxx``);
            # with Excel R1C1, ``C5`` means column 5. R1C1 cannot parse ``$C$5``,
            # so LibreOffice falls through to the A1 parser.
            bookmark = f"${index_to_column(col)}${row + 1}"
            execute_dispatch(
                get_ctx(),
                ctrl,
                ".uno:JumpToMark",
                (create_property_value("Bookmark", bookmark),),
            )


def _calc_command_enabled(uno_ctx: Any, frame: Any, command: str) -> bool:
    """True when *command* is enabled on *frame*."""
    event = query_dispatch_state(uno_ctx, frame, command)
    return event is not None and bool(event.IsEnabled)


def refuse_while_user_types(uno_ctx: Any, doc: Any) -> None:
    """Raise for a step that would end the cell entry the user is typing.

    LibreOffice has no property for an open cell entry. ``.uno:InsertMode``
    (``SID_ATTR_INSERT``) is enabled while ``ScEditShell`` has an edit view on
    the active pane. Pointing into another frozen pane makes that pane active,
    so ``InsertMode`` reads disabled while the formula is still open
    (``ScEditShell::GetState``, ``sc/source/ui/view/editsh.cxx``). In formula
    mode ``GetState`` disables every slot and re-enables ``SID_TOGGLE_REL``,
    and ``SelectAll`` stays off. Typing is ``InsertMode`` on, or
    ``ToggleRelative`` on while ``SelectAll`` is off. No controller or no
    frame means nobody is typing.
    """
    ctrl = uno_read(lambda: doc.getCurrentController(), None)
    if ctrl is None:
        return
    frame = uno_read(lambda: ctrl.getFrame(), None)
    if frame is None:
        return

    typing = _calc_command_enabled(uno_ctx, frame, ".uno:InsertMode") or (
        _calc_command_enabled(uno_ctx, frame, ".uno:ToggleRelative")
        and not _calc_command_enabled(uno_ctx, frame, ".uno:SelectAll")
    )
    if typing:
        raise CalcError(
            _("The user is typing in a cell. Nothing was changed; try again in a moment, or ask the user to press Enter."),
            code="USER_IS_TYPING",
        )


def selection_top_left_cell(controller: Any, sheet: Any) -> Any | None:
    """Return the top-left cell of *controller*'s selection on *sheet*, or None.

    Shape selections (``SvxShapeCollection``) and multi-range selections
    (``ScCellRangesObj``, including filtered selections that split into several
    ranges) have no ``getRangeAddress`` and return None. A closed document
    raises.
    """

    def _read() -> Any | None:
        selection = controller.getSelection()
        if selection is None:
            return None
        addr = selection.getRangeAddress()
        return sheet.getCellByPosition(addr.StartColumn, addr.StartRow)

    return uno_read(_read, None)


def anchor_shape_at_cell(sheet: Any, shape: Any, cell: Any) -> None:
    """Anchor *shape* to *cell* with Excel's "Move but don't size with cells" semantics.

    Sets ``Anchor`` to *cell* and ``ResizeWithCell`` to False, which LibreOffice
    exports as OOXML ``twoCellAnchor editAs="oneCell"`` (``xcl97rec.cxx``
    ``GetEditAs``). Uses ``get_cell_geometry`` so merged blocks resolve to the
    merged area's coordinates, and mirrors horizontally on RTL sheets
    (``ScDocument::GetMMRect`` / ``shapeuno.cxx`` "Anchor") so the shape's right
    edge aligns with the cell's right edge.
    """
    pos, size = get_cell_geometry(sheet, cell)
    shape.setPropertyValue("Anchor", cell)
    shape.setPropertyValue("ResizeWithCell", False)
    x = pos.X
    if sheet_is_rtl(sheet):
        x += size.Width - shape.getSize().Width
    shape.setPosition(Point(x, pos.Y))


def formula_cell_result(cell: Any) -> Any:
    """Return a formula cell's result, keeping numbers as floats.

    Non-zero ``getValue()`` is always numeric. A zero is a number only when
    ``FormulaResultType2`` is ``FormulaResult.VALUE``; text formulas keep
    ``getString()``.
    """
    numeric = cell.getValue()
    if isinstance(numeric, bool) or not isinstance(numeric, (int, float)):
        return cell.getString()
    as_float = float(numeric)
    if as_float != 0.0 or cell.FormulaResultType2 == FORMULA_RESULT_VALUE:
        return as_float
    return cell.getString()


def cell_value_and_type(cell: Any, *, empty_as_none: bool = True, formula_error_as_string: bool = True) -> tuple[Any, str]:
    kind = cell.getType()
    if kind == EMPTY:
        val = None if empty_as_none else cell.getString()
        return val, "empty"
    if kind == VALUE:
        return cell.getValue(), "value"
    if kind == TEXT:
        return cell.getString(), "text"
    if kind == FORMULA:
        if formula_error_as_string and cell.getError() != 0:
            val = cell.getString()
        else:
            val = formula_cell_result(cell)
        return val, "formula"
    return cell.getString(), "unknown"


def classify_array_cell(raw_value: Any, raw_formula: str, is_formula: bool) -> tuple[Any, str, str | None]:
    """(value, type, formula) of one cell from its getDataArray / getFormulaArray entries.

    is_formula must come from the cell type (getType, or a CellFlags.FORMULA query):
    the formula text cannot tell a formula from a text cell typed as '=abc', and
    array-formula cells read '{=...}'. A formula whose result is an error reads None,
    because getDataArray gives void for it (rangeseq.cxx ScRangeToSequence::FillMixedArray);
    detect_errors reports its token.
    """
    if is_formula:
        return raw_value, "formula", raw_formula
    if isinstance(raw_value, float):
        return raw_value, "value", None
    if isinstance(raw_value, str) and raw_value:
        return raw_value, "text", None
    return None, "empty", None


def resolve_document_locale(doc: Any) -> Any:
    """Return document CharLocale, or en-US when Language is empty or unreadable."""
    try:
        locale = doc.getPropertyValue("CharLocale")
        if locale.Language:
            return locale
    except Exception as e:
        if is_disposal(e):
            raise
        log.debug("CharLocale unavailable; using en-US fallback", exc_info=True)
    return uno.createUnoStruct("com.sun.star.lang.Locale", Language="en", Country="US", Variant="")


def elapsed_format_key(formats: Any, locale: Any) -> int:
    """Built-in ``[HH]:MM:SS`` key (formatindex 43), with queryKey/addNew fallback."""
    try:
        return int(formats.getFormatIndex(43, locale))
    except Exception as e:
        if is_disposal(e):
            raise
        log.debug("getFormatIndex(43) failed; falling back to queryKey", exc_info=True)
    key = formats.queryKey("[HH]:MM:SS", locale, False)
    if key == -1:
        key = formats.addNew("[HH]:MM:SS", locale)
    return int(key)


def standard_temporal_format_keys(formats: Any, locale: Any) -> dict[str, int]:
    """Standard date, time, datetime, and duration number-format keys for ``locale``.

    These are the keys a ``=PY()`` spill neighbour gets when its destination has no
    date/time format; the chat write path does not use them because it detects a key
    per value and inherits column templates.
    """
    return {
        "date": int(formats.getStandardFormat(2, locale)),
        "time": int(formats.getStandardFormat(4, locale)),
        "datetime": int(formats.getStandardFormat(6, locale)),
        "duration": elapsed_format_key(formats, locale),
    }


class NumberFormatCategories:
    """The date/time category and FormatString of each number-format key, read once per key.

    One read or write meets the same few NumberFormat keys on many cells; this
    keeps one getByKey per key for the whole operation. A read that raises is
    not remembered, so each caller's own guard decides what a failure means
    (the write path treats it as "no category"; the spill writer and the
    single-cell read let it propagate).
    """

    def __init__(self, formats: Any) -> None:
        self._formats: Any = formats  # the document's XNumberFormats (doc.getNumberFormats())
        self._seen: dict[int, tuple[str | None, str | None]] = {}

    def lookup(self, key: int) -> tuple[str | None, str | None]:
        """(format_category_from_type(Type), FormatString as str or None) for *key*."""
        if key not in self._seen:
            props = self._formats.getByKey(key)
            code = props.getPropertyValue("FormatString")
            self._seen[key] = (format_category_from_type(props.getPropertyValue("Type")), code)
        return self._seen[key]

    def category(self, key: int) -> str | None:
        """Just the date / time / datetime category of *key*, or None."""
        return self.lookup(key)[0]


def source_ref_sheet(ref: Any, src_idx: int) -> int | None:
    """Resolve a ``SingleReference``'s target sheet index on *src_idx*, or None if sheet-deleted."""
    flags = int(ref.Flags)
    if flags & REF_SHEET_DELETED:
        return None
    if flags & REF_SHEET_RELATIVE:
        return src_idx + int(ref.RelativeSheet)
    return int(ref.Sheet)


def has_explicit_self_ref(tokens: Any) -> bool:
    """True when *tokens* contain a 3-D relative reference pointing at the source sheet itself."""
    for tok in tokens:
        data = tok.Data
        if data is None:
            continue
        tname = type(data).__name__
        refs = (
            (data,)
            if tname.endswith("SingleReference")
            else ((data.Reference1, data.Reference2) if tname.endswith("ComplexReference") else ())
        )
        for ref in refs:
            flags = int(ref.Flags)
            if (
                not (flags & REF_SHEET_DELETED)
                and (flags & REF_SHEET_RELATIVE)
                and (flags & REF_SHEET_3D)
                and int(ref.RelativeSheet) == 0
            ):
                return True
    return False


def iter_sheets(doc: Any) -> Iterator[Any]:
    """Yield each sheet of *doc* in index order."""
    sheets = doc.getSheets()
    for i in range(sheets.getCount()):
        yield sheets.getByIndex(i)


def _retarget_single_ref(
    src_ref: Any,
    dst_ref: Any,
    src_idx: int,
    dst_idx: int,
    *,
    keep_self_on_src: bool = False,
    self_abs_to_dst: bool = False,
) -> tuple[Any, bool]:
    """Adjust *dst_ref* so a copied reference keeps reading the same sheet as *src_ref*.

    Unless *keep_self_on_src* is True (multi-sheet 3-D spans), relative self-references
    (``RelativeSheet == 0``) stay pointed at the copy. Cross-sheet relative references
    and displaced absolute references are corrected back to *src_ref*'s target sheet.
    """
    src_flags = int(src_ref.Flags)
    if src_flags & REF_SHEET_DELETED:
        return dst_ref, False
    dst_flags = int(dst_ref.Flags)
    if src_flags & REF_SHEET_RELATIVE:
        if not keep_self_on_src and int(src_ref.RelativeSheet) == 0:
            return dst_ref, False
        desired_rel = (src_idx + int(src_ref.RelativeSheet)) - dst_idx
        if (
            (dst_flags & REF_SHEET_DELETED)
            or not (dst_flags & REF_SHEET_RELATIVE)
            or int(dst_ref.RelativeSheet) != desired_rel
        ):
            dst_ref.Flags = (dst_flags & ~REF_SHEET_DELETED) | REF_SHEET_RELATIVE
            dst_ref.Sheet = 0
            dst_ref.RelativeSheet = desired_rel
            return dst_ref, True
        return dst_ref, False

    src_sheet = int(src_ref.Sheet)
    desired_sheet = dst_idx if (self_abs_to_dst and not keep_self_on_src and src_sheet == src_idx) else src_sheet
    if (dst_flags & REF_SHEET_DELETED) or (dst_flags & REF_SHEET_RELATIVE) or int(dst_ref.Sheet) != desired_sheet:
        dst_ref.Flags = dst_flags & ~(REF_SHEET_DELETED | REF_SHEET_RELATIVE)
        dst_ref.Sheet = desired_sheet
        dst_ref.RelativeSheet = 0
        return dst_ref, True
    return dst_ref, False


def _retarget_pair(
    src: Any,
    dst: Any,
    src_idx: int,
    dst_idx: int,
    **kw: Any,
) -> bool:
    """Retarget both corners of a ComplexReference and write the copies back onto *dst*.

    PyUNO returns nested structs by value, so changes to the corners are lost unless assigned back.
    """
    r1, m1 = _retarget_single_ref(src.Reference1, dst.Reference1, src_idx, dst_idx, **kw)
    r2, m2 = _retarget_single_ref(src.Reference2, dst.Reference2, src_idx, dst_idx, **kw)
    if not (m1 or m2):
        return False
    dst.Reference1 = r1
    dst.Reference2 = r2
    return True


def retarget_copied_tokens(
    src_tokens: Any,
    dst_tokens: Any,
    src_idx: int,
    dst_idx: int,
    *,
    self_abs_to_dst: bool = False,
) -> tuple[Any, ...] | None:
    """Return a corrected copy of *dst_tokens* when any sheet reference shifted, else None.

    When a ``ComplexReference`` spans different sheets in the source (such as
    ``Sales.A1:Costs.A1``), both corners stay on the source's sheets so copying the sheet
    to another position does not expand or shrink the 3-D span.
    """
    if len(src_tokens) != len(dst_tokens):
        return None
    changed = False
    out: list[Any] = []
    for st, dt in zip(src_tokens, dst_tokens):
        sdata, ddata = st.Data, dt.Data
        if sdata is None or ddata is None:
            out.append(dt)
            continue
        tname = type(sdata).__name__
        if tname != type(ddata).__name__:
            out.append(dt)
            continue
        if tname.endswith("SingleReference"):
            new_ref, mod = _retarget_single_ref(sdata, ddata, src_idx, dst_idx, self_abs_to_dst=self_abs_to_dst)
            if mod:
                dt = uno.createUnoStruct("com.sun.star.sheet.FormulaToken", OpCode=dt.OpCode, Data=new_ref)
                changed = True
        elif tname.endswith("ComplexReference"):
            s1 = source_ref_sheet(sdata.Reference1, src_idx)
            s2 = source_ref_sheet(sdata.Reference2, src_idx)
            spans_sheets = s1 is not None and s2 is not None and s1 != s2
            if _retarget_pair(
                sdata,
                ddata,
                src_idx,
                dst_idx,
                keep_self_on_src=spans_sheets,
                self_abs_to_dst=self_abs_to_dst,
            ):
                dt = uno.createUnoStruct("com.sun.star.sheet.FormulaToken", OpCode=dt.OpCode, Data=ddata)
                changed = True
        elif tname.endswith("ExternalReference"):
            sref, dref = sdata.Reference, ddata.Reference
            if (
                sref is not None
                and dref is not None
                and type(sref).__name__.endswith("ComplexReference")
                and type(dref).__name__.endswith("ComplexReference")
            ):
                if _retarget_pair(sref, dref, src_idx, dst_idx, keep_self_on_src=True):
                    ddata.Reference = dref
                    dt = uno.createUnoStruct("com.sun.star.sheet.FormulaToken", OpCode=dt.OpCode, Data=ddata)
                    changed = True
        out.append(dt)
    return tuple(out) if changed else None


def _has_new_formula_error(src_f: str, after: str) -> bool:
    """True when *after* introduced ``#REF!`` or ``#NAME?`` that was absent from *src_f*."""
    return any(err in after and err not in src_f for err in ("#REF!", "#NAME?"))


def restore_copied_named_ranges(doc: Any, src_sheet: Any, dst_sheet: Any, src_idx: int, dst_idx: int) -> list[str]:
    """Fix sheet-local named ranges on *dst_sheet* shifted by ``ScDocument::CopyTab``."""
    unfixed: list[str] = []
    src_nrs = src_sheet.NamedRanges
    dst_nrs = dst_sheet.NamedRanges
    doc_nrs = doc.NamedRanges
    for name in dst_nrs.getElementNames():
        if src_nrs.hasByName(name):
            src_nr = src_nrs.getByName(name)
        elif doc_nrs.hasByName(name):
            # ScDocument::CopyTab copies used global names to local names on the new tab
            # (bGlobalNamesToLocal = true, sc/source/core/data/documen2.cxx:918-923), and
            # ScRangeName::CopyUsedNames (sc/source/core/tool/rangenam.cxx:794) rebases
            # them from *src_idx* to *dst_idx* regardless of the global name's own reference sheet.
            src_nr = doc_nrs.getByName(name)
        else:
            continue
        dst_nr = dst_nrs.getByName(name)
        src_tokens = src_nr.getTokens()
        fixed = retarget_copied_tokens(src_tokens, dst_nr.getTokens(), src_idx, dst_idx, self_abs_to_dst=True)
        if fixed is None:
            continue
        dst_nr.setTokens(fixed)
        # Re-check tokens rather than getContent(): ScNamedRangeObj::getContent prints relative to
        # the copied name's own position (sc/source/ui/unoobj/nameuno.cxx:233-242), so a repaired
        # reference to a later sheet can still display #REF!.
        if retarget_copied_tokens(src_tokens, dst_nr.getTokens(), src_idx, dst_idx, self_abs_to_dst=True) is not None:
            unfixed.append(f"named range '{name}'")
    return unfixed


def restore_copied_formulas(src_sheet: Any, dst_sheet: Any, *, retarget_self: bool = True) -> list[str]:
    """Repair scalar and array formulas on *dst_sheet* shifted by ``ScDocument::CopyTab``.

    Formulas without an explicit relative self-reference (or all differing formulas when
    *retarget_self* is False) get *src_sheet*'s text back directly via ``setFormula`` /
    ``setArrayFormula``, preserving unloaded external links and external-file ranges.
    Formulas with an explicit relative self-reference when *retarget_self* is True go
    through token retargeting so self-references point at *dst_sheet* (``Costs.A1`` ->
    ``Copy.A1``) while cross-sheet and cached external ranges keep their source targets.
    If ``setTokens`` / ``setArrayTokens`` introduces ``#REF!`` or ``#NAME?`` (for example
    an external link to a file never loaded into Calc's cache, ``token.cxx:1231-1262``),
    *src_sheet*'s text is written back so the link is not lost and the cell is reported.
    Returns descriptions of any formulas that could not be repaired.
    """
    src_idx = int(src_sheet.getRangeAddress().Sheet) if retarget_self else 0
    dst_idx = int(dst_sheet.getRangeAddress().Sheet) if retarget_self else 0
    src_name_needle = str(src_sheet.getName()).replace("'", "''").casefold() if retarget_self else ""
    unfixed: list[str] = []
    handled_arrays: set[tuple[int, int, int, int]] = set()
    formula_ranges = src_sheet.queryContentCells(CELL_FLAG_FORMULA)
    for ra in formula_ranges.getRangeAddresses():
        sc, sr, ec, er = int(ra.StartColumn), int(ra.StartRow), int(ra.EndColumn), int(ra.EndRow)
        src_grid = src_sheet.getCellRangeByPosition(sc, sr, ec, er).getFormulaArray()
        dst_grid = dst_sheet.getCellRangeByPosition(sc, sr, ec, er).getFormulaArray()
        for r_off, (src_row, dst_row) in enumerate(zip(src_grid, dst_grid)):
            for c_off, (src_f, dst_f) in enumerate(zip(src_row, dst_row)):
                if not src_f or src_f == dst_f:
                    continue
                col, row = sc + c_off, sr + r_off
                may_have_self = retarget_self and isinstance(src_f, str) and src_name_needle in src_f.casefold()
                if isinstance(src_f, str) and src_f.startswith("{="):
                    cursor = src_sheet.createCursorByRange(src_sheet.getCellByPosition(col, row))
                    cursor.collapseToCurrentArray()
                    arr = cursor.getRangeAddress()
                    box = (int(arr.StartColumn), int(arr.StartRow), int(arr.EndColumn), int(arr.EndRow))
                    if box in handled_arrays:
                        continue
                    handled_arrays.add(box)
                    dst_rng = dst_sheet.getCellRangeByPosition(*box)
                    before = str(dst_rng.getArrayFormula())
                    src_tokens = src_sheet.getCellRangeByPosition(*box).getArrayTokens() if may_have_self else None
                    if src_tokens is not None and has_explicit_self_ref(src_tokens):
                        fixed = retarget_copied_tokens(src_tokens, dst_rng.getArrayTokens(), src_idx, dst_idx)
                        if fixed is not None:
                            dst_rng.setArrayTokens(fixed)
                            after = str(dst_rng.getArrayFormula())
                            if _has_new_formula_error(src_f, after):
                                dst_rng.setArrayFormula(src_f[1:-1])
                                unfixed.append(f"array formula {format_range(*box)}")
                            elif after == before:
                                unfixed.append(f"array formula {format_range(*box)}")
                        elif _has_new_formula_error(src_f, before):
                            dst_rng.setArrayFormula(src_f[1:-1])
                            unfixed.append(f"array formula {format_range(*box)}")
                    else:
                        dst_rng.setArrayFormula(src_f[1:-1])
                        if str(dst_rng.getArrayFormula()) == before:
                            unfixed.append(f"array formula {format_range(*box)}")
                else:
                    dst_cell = dst_sheet.getCellByPosition(col, row)
                    before = str(dst_cell.getFormula())
                    src_tokens = src_sheet.getCellByPosition(col, row).getTokens() if may_have_self else None
                    if src_tokens is not None and has_explicit_self_ref(src_tokens):
                        fixed = retarget_copied_tokens(src_tokens, dst_cell.getTokens(), src_idx, dst_idx)
                        if fixed is not None:
                            dst_cell.setTokens(fixed)
                            after = str(dst_cell.getFormula())
                            if _has_new_formula_error(src_f, after):
                                dst_cell.setFormula(src_f)
                                unfixed.append(f"formula {format_address(col, row)}")
                            elif after == before:
                                unfixed.append(f"formula {format_address(col, row)}")
                        elif _has_new_formula_error(src_f, before):
                            dst_cell.setFormula(src_f)
                            unfixed.append(f"formula {format_address(col, row)}")
                    else:
                        dst_cell.setFormula(src_f)
                        if str(dst_cell.getFormula()) == before:
                            unfixed.append(f"formula {format_address(col, row)}")
    return unfixed


def _has_ambiguous_self_ref(tokens: Any, src_idx: int) -> bool:
    """True when *tokens* has a non-relative self-reference outside a multi-sheet span."""
    for tok in tokens:
        data = tok.Data
        if data is None:
            continue
        tname = type(data).__name__
        if tname.endswith("SingleReference"):
            if not (int(data.Flags) & (REF_SHEET_RELATIVE | REF_SHEET_DELETED)) and int(data.Sheet) == src_idx:
                return True
        elif tname.endswith("ComplexReference"):
            s1 = source_ref_sheet(data.Reference1, src_idx)
            s2 = source_ref_sheet(data.Reference2, src_idx)
            if s1 is not None and s2 is not None and s1 != s2:
                continue
            for ref in (data.Reference1, data.Reference2):
                if not (int(ref.Flags) & (REF_SHEET_RELATIVE | REF_SHEET_DELETED)) and int(ref.Sheet) == src_idx:
                    return True
    return False


def _mark_moved_self_rel(sref: Any, dref: Any, src_idx: int, dst_idx: int) -> bool:
    """Mark an Excel-parsed self-reference relative when *dref* moved to *dst_idx*."""
    if (int(sref.Flags) & (REF_SHEET_RELATIVE | REF_SHEET_DELETED)) or int(sref.Sheet) != src_idx:
        return False
    if (int(dref.Flags) & (REF_SHEET_RELATIVE | REF_SHEET_DELETED)) or int(dref.Sheet) != dst_idx:
        return False
    sref.Flags = int(sref.Flags) | REF_SHEET_RELATIVE
    sref.Sheet = 0
    sref.RelativeSheet = 0
    return True


def _retarget_native_formula_str(
    parser: Any,
    src_formula: str,
    dst_formula: str,
    src_pos: Any,
    dst_pos: Any,
    src_idx: int,
    dst_idx: int,
    *,
    keeps_rel_sheet: bool,
) -> str | None:
    """Retarget *src_formula* in the document's native grammar for a copied conditional format.

    Returns ``None`` when *src_formula* does not round-trip through the native parser or when
    a deleted sheet changed the token count in Excel syntax while *src_formula* holds a
    non-relative self-reference outside a multi-sheet span. Starting from *src_formula* avoids
    keeping ``#REF!`` tokens from *dst_formula* (which Excel A1 and R1C1 may tokenize as raw
    strings or with a different token count on R1C1 ranges and Excel A1 multi-sheet spans).
    In Excel syntax, moved self-references are marked relative before calling
    ``retarget_copied_tokens``; at the source's own index, absolute and relative self-references
    are indistinguishable in Excel syntax and both look like the copy.
    """
    src_toks = parser.parseFormula(src_formula, src_pos)
    if str(parser.printFormula(src_toks, src_pos)) != src_formula:
        return None
    dst_toks = parser.parseFormula(dst_formula, dst_pos)
    counts_match = len(src_toks) == len(dst_toks)
    if not keeps_rel_sheet and not counts_match and _has_ambiguous_self_ref(src_toks, src_idx):
        return None

    # Rebuild only modified reference tokens so whitespace and inline-array tokens pass through intact.
    src_for_retarget: Any = src_toks
    if not keeps_rel_sheet and counts_match:
        marked: list[Any] = []
        changed = False
        for st, dt in zip(src_toks, dst_toks):
            sdata, ddata = st.Data, dt.Data
            if sdata is not None and ddata is not None:
                tname = type(sdata).__name__
                if tname == type(ddata).__name__:
                    if tname.endswith("SingleReference"):
                        if _mark_moved_self_rel(sdata, ddata, src_idx, dst_idx):
                            st = uno.createUnoStruct("com.sun.star.sheet.FormulaToken", OpCode=st.OpCode, Data=sdata)
                            changed = True
                    elif tname.endswith("ComplexReference"):
                        r1, r2 = sdata.Reference1, sdata.Reference2
                        m1 = _mark_moved_self_rel(r1, ddata.Reference1, src_idx, dst_idx)
                        m2 = _mark_moved_self_rel(r2, ddata.Reference2, src_idx, dst_idx)
                        if m1 or m2:
                            sdata.Reference1 = r1
                            sdata.Reference2 = r2
                            st = uno.createUnoStruct("com.sun.star.sheet.FormulaToken", OpCode=st.OpCode, Data=sdata)
                            changed = True
            marked.append(st)
        if changed:
            src_for_retarget = tuple(marked)

    fixed = retarget_copied_tokens(src_for_retarget, src_for_retarget, src_idx, dst_idx)
    out = list(fixed if fixed is not None else src_for_retarget)
    # CopyTab leaves a NameToken's sheet and index stale; re-resolve source-local names by text on dst_pos.
    for idx, st in enumerate(out):
        if st.Data is not None and type(st.Data).__name__.endswith("NameToken") and int(st.Data.Sheet) == src_idx:
            own = parser.parseFormula(str(parser.printFormula((st,), src_pos)), dst_pos)
            if len(own) == 1 and type(own[0].Data).__name__.endswith("NameToken") and int(own[0].Data.Sheet) == dst_idx:
                out[idx] = own[0]
    return str(parser.printFormula(tuple(out), dst_pos))


def _entry_types(cf: Any) -> list[int]:
    return [int(cf.getByIndex(i).getType()) for i in range(int(cf.getCount()))]


def _condition_key(cf: Any, parser: Any, src_idx: int) -> list[Any] | None:
    """Position-independent content of *cf*, or None when an entry is not a plain condition."""
    col, row = min((int(a.StartColumn), int(a.StartRow)) for a in cf.Range.getRangeAddresses())
    at = uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=src_idx, Column=col, Row=row)
    key: list[Any] = []
    for i in range(int(cf.getCount())):
        entry = cf.getByIndex(i)
        if int(entry.getType()) != _CF_TYPE_CONDITION:
            return None
        formulas = [parser.parseFormula(str(entry.getPropertyValue(p)), at) for p in ("Formula1", "Formula2")]
        key.append((entry.getPropertyValue("StyleName"), entry.getPropertyValue("Operator"), formulas))
    return key


def _retarget_plain_conditional_format(
    doc: Any, api_parser: Any, src_rng: Any, dst_rng: Any, count: int, src_idx: int, dst_idx: int
) -> bool:
    """Retarget a non-overlapping, condition-only format through the range's ``ConditionalFormat``.

    That property uses API grammar, which can spell multi-sheet spans and tells ``Costs.A1``
    from ``$Costs.A1``; Excel A1 and R1C1 text cannot. Returns False, writing nothing, when the
    property does not hold the format's *count* entries (equal source formats that overlap).
    """
    s_entries = src_rng.getPropertyValue("ConditionalFormat")
    d_entries = dst_rng.getPropertyValue("ConditionalFormat")
    if int(s_entries.getCount()) != count or int(d_entries.getCount()) != count:
        return False
    for i in range(count):
        se, de = s_entries.getByIndex(i), d_entries.getByIndex(i)
        spos, dpos = se.getSourcePosition(), de.getSourcePosition()
        # LibreOffice can report another sheet here when a shifted reference runs past the last
        # sheet; printing relative sheet references from there gives #REF!.
        dpos.Sheet = dst_idx
        de.setSourcePosition(dpos)
        for formula, setter in ((str(se.getFormula1()), de.setFormula1), (str(se.getFormula2()), de.setFormula2)):
            if formula:
                toks = api_parser.parseFormula(formula, spos)
                fixed = retarget_copied_tokens(toks, toks, src_idx, dst_idx)
                setter(str(api_parser.printFormula(fixed if fixed is not None else toks, dpos)))
    # The setter records an undo step, which would sit on top of the copy's own step on Redo.
    # One write can turn recording back on, so every write takes its own lock.
    with UndoLock(doc):
        dst_rng.setPropertyValue("ConditionalFormat", d_entries)
    return True


def _restore_copied_conditional_formats(
    doc: Any,
    src_sheet: Any,
    dst_sheet: Any,
    src_idx: int,
    dst_idx: int,
) -> tuple[list[str], list[str]]:
    """Fix shifted sheet references in conditional formats on *dst_sheet*.

    Returns ``(unfixed, unchecked)``: *unfixed* names conditional formats with shifted
    references that could not be updated (e.g. protected sheet); *unchecked* names
    color-scale/data-bar/icon-set rules with formula thresholds UNO cannot inspect.
    """
    src_cfs_obj = src_sheet.ConditionalFormats
    if int(src_cfs_obj.getLength()) == 0:
        return [], []
    api_parser = make_formula_parser(doc, english=True)
    native_parser = make_formula_parser(doc, english=False)
    src_cfs = src_cfs_obj.getConditionalFormats()
    dst_cfs = dst_sheet.ConditionalFormats.getConditionalFormats()
    dst_rngs = [cf.Range for cf in dst_cfs]
    dst_addrs_list = [rng.getRangeAddresses() for rng in dst_rngs]
    # LibreOffice merges equal formats during copy (ScTable::CopyConditionalFormat,
    # sc/source/core/data/table2.cxx:693-717), so the copy's list can be shorter; pairing
    # the wrong formats writes one rule's formula onto another or raises on mismatched entries.
    kept: list[Any] = []
    kept_keys: list[Any] = []
    for cf in src_cfs:
        if len(kept) == len(dst_cfs):
            break
        a = cf.Range.getRangeAddresses()[0]
        holds = [
            any(d.StartColumn <= a.StartColumn <= d.EndColumn and d.StartRow <= a.StartRow <= d.EndRow for d in addrs)
            for addrs in dst_addrs_list[: len(kept) + 1]
        ]
        key = _condition_key(cf, native_parser, src_idx) if len(src_cfs) > len(dst_cfs) else None
        if key is not None and any(h and key == k for h, k in zip(holds, kept_keys)):
            continue
        if holds[-1] and _entry_types(cf) == _entry_types(dst_cfs[len(kept)]):
            kept.append(cf)
            kept_keys.append(key)
    keeps_rel_sheet = int(native_parser.FormulaConvention) == 0
    unfixed: list[str] = [f"conditional format on {rng.getRangeAddressesAsString()}" for rng in dst_rngs[len(kept) :]]
    unchecked: list[str] = []

    for cf_idx, (src_cf, dst_cf) in enumerate(zip(kept, dst_cfs)):
        rng_label = str(dst_rngs[cf_idx].getRangeAddressesAsString())
        count = int(src_cf.getCount())
        cond_differs = False

        for i in range(count):
            se = src_cf.getByIndex(i)
            de = dst_cf.getByIndex(i)
            etype = int(se.getType())
            if etype != _CF_TYPE_CONDITION:
                info = _CF_FORMULA_SUBENTRY_INFO.get(etype)
                if info is not None:
                    prop_name, formula_type, label = info
                    # ScColorScaleEntryObj/ScDataBarEntryObj/ScIconSetEntryObj leave FORMULA
                    # getFormula/setFormula unimplemented (sc/source/ui/unoobj/condformatuno.cxx:886,1137,1514).
                    if any(int(sub.getType()) == formula_type for sub in de.getPropertyValue(prop_name)):
                        unchecked.append(f"{label} conditional format on {rng_label}")
            elif not cond_differs:
                if str(se.getPropertyValue("Formula1")) != str(de.getPropertyValue("Formula1")) or str(
                    se.getPropertyValue("Formula2")
                ) != str(de.getPropertyValue("Formula2")):
                    cond_differs = True

        if not cond_differs:
            continue

        # ScConditionEntryObj::setPropertyValue has no protection check
        # (sc/source/ui/unoobj/condformatuno.cxx:693-755); report shifted rules on
        # a protected copy without mutating them.
        if dst_sheet.isProtected():
            unfixed.append(f"conditional format on {rng_label}")
            continue

        overlaps_other = any(
            CellRect.from_address(a).overlaps(CellRect.from_address(b))
            for other_idx, other_addrs in enumerate(dst_addrs_list)
            if other_idx != cf_idx
            for a in dst_addrs_list[cf_idx]
            for b in other_addrs
        )
        if (
            not keeps_rel_sheet
            and not overlaps_other
            and all(t == _CF_TYPE_CONDITION for t in _entry_types(src_cf))
            and _retarget_plain_conditional_format(
                doc, api_parser, src_cf.Range, dst_rngs[cf_idx], count, src_idx, dst_idx
            )
        ):
            continue

        # ScConditionEntryObj reads and compiles formulas in GetDocument().GetGrammar()
        # (ScConditionEntryObj::setPropertyValue, sc/source/ui/unoobj/condformatuno.cxx:718).
        first_addr = dst_addrs_list[cf_idx][0]
        spos = uno.createUnoStruct(
            "com.sun.star.table.CellAddress", Sheet=src_idx, Column=int(first_addr.StartColumn), Row=int(first_addr.StartRow)
        )
        dpos = uno.createUnoStruct(
            "com.sun.star.table.CellAddress", Sheet=dst_idx, Column=int(first_addr.StartColumn), Row=int(first_addr.StartRow)
        )
        cf_unfixed = False
        for i in range(count):
            se, de = src_cf.getByIndex(i), dst_cf.getByIndex(i)
            if int(se.getType()) != _CF_TYPE_CONDITION:
                continue
            for prop in ("Formula1", "Formula2"):
                sf, df = str(se.getPropertyValue(prop)), str(de.getPropertyValue(prop))
                if sf and sf != df:
                    native_f = _retarget_native_formula_str(
                        native_parser, sf, df, spos, dpos, src_idx, dst_idx, keeps_rel_sheet=keeps_rel_sheet
                    )
                    if native_f is None:
                        cf_unfixed = True
                    elif native_f != df:
                        de.setPropertyValue(prop, native_f)
        if cf_unfixed:
            unfixed.append(f"conditional format on {rng_label}")
    return unfixed, unchecked


def _restore_copied_validations(
    dst_sheet: Any,
    src_idx: int,
    dst_idx: int,
    api_parser: Any,
) -> list[str]:
    """Clone validation rules belonging to *src_idx* onto *dst_idx* when they carry sheet references.

    ``CopyTab`` shares ``ScValidationData`` entries in the document-wide ``pValidationList``,
    so their ``SourcePosition`` stays on *src_idx* while evaluation uses the cell's sheet
    (``ScValidationData::GetSelectionFromFormula``, ``sc/source/core/data/validat.cxx:821``).
    A relative sheet reference would therefore evaluate against the shifted sheet on *dst_sheet*.
    """
    unfixed: list[str] = []
    # Full-sheet unique format ranges cover empty validated input cells outside the content used area
    # in O(distinct attribute runs) without scanning individual cells.
    groups = dst_sheet.getUniqueCellFormatRanges()
    for g_idx in range(int(groups.getCount())):
        group = groups.getByIndex(g_idx)
        if int(group.getCount()) == 0:
            continue
        rep = group.getByIndex(0).getCellByPosition(0, 0)
        val = rep.getPropertyValue("Validation")
        vtype = val.getPropertyValue("Type")
        if vtype.value == "ANY":
            continue
        sp = val.getSourcePosition()
        if int(sp.Sheet) != src_idx:
            continue
        f1, f2 = str(val.getFormula1()), str(val.getFormula2())
        if not f1 and not f2:
            continue
        dpos = uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=dst_idx, Column=int(sp.Column), Row=int(sp.Row))
        updated = False
        for formula, setter in ((f1, val.setFormula1), (f2, val.setFormula2)):
            if not formula:
                continue
            toks = api_parser.parseFormula(formula, sp)
            fixed = retarget_copied_tokens(toks, toks, src_idx, dst_idx)
            if fixed is not None or has_explicit_self_ref(toks):
                if not updated:
                    val.setSourcePosition(dpos)
                    updated = True
                setter(str(api_parser.printFormula(fixed if fixed is not None else toks, dpos)))
        if not updated:
            continue
        group.setPropertyValue("Validation", val)
        if int(rep.getPropertyValue("Validation").getSourcePosition().Sheet) != dst_idx:
            unfixed.append(f"validation on {group.getRangeAddressesAsString()}")
    return unfixed


def restore_copied_sheet_refs(
    doc: Any,
    src_sheet: Any,
    dst_sheet: Any,
    *,
    retarget_self: bool = True,
    undo_title: str | None = None,
) -> tuple[list[str], list[str]]:
    """Undo ``ScDocument::CopyTab``'s relative sheet-reference shift on *dst_sheet*.

    ``ScDocument::CopyTab`` (``sc/source/core/data/documen2.cxx:932-937``) runs
    ``UpdateReference(URM_COPY)`` with ``mnTabDelta = nNewPos - nOldPos``, which shifts
    relative cross-sheet references (``Sales.A1``) by the copy distance while keeping
    self-references (``Costs.A1`` -> ``Copy.A1``). Restoring formulas, sheet-local named
    ranges, and validations inside the same undo group keeps every cross-sheet reference
    pointing at the same sheet as *src_sheet*; conditional formats are restored without
    an undo record, and when *undo_title* is given this function adds the redo action
    that repeats the conditional-format restore.
    """
    src_idx = int(src_sheet.getRangeAddress().Sheet)
    dst_idx = int(dst_sheet.getRangeAddress().Sheet)
    if src_idx == dst_idx:
        return [], []
    api_parser = make_formula_parser(doc, english=True)
    unfixed: list[str] = []
    unfixed.extend(restore_copied_named_ranges(doc, src_sheet, dst_sheet, src_idx, dst_idx))
    unfixed.extend(restore_copied_formulas(src_sheet, dst_sheet, retarget_self=retarget_self))
    cf_unfixed, unchecked = _restore_copied_conditional_formats(doc, src_sheet, dst_sheet, src_idx, dst_idx)
    if undo_title is not None:
        sheets = doc.getSheets()
        src_name = str(src_sheet.getName())
        dst_name = str(dst_sheet.getName())

        def redo_cf() -> None:
            src, dst = sheets.getByName(src_name), sheets.getByName(dst_name)
            _restore_copied_conditional_formats(
                doc,
                src,
                dst,
                int(src.getRangeAddress().Sheet),
                int(dst.getRangeAddress().Sheet),
            )

        add_undo_action(doc.getUndoManager(), undo_title, on_redo=redo_cf)
    unfixed.extend(cf_unfixed)
    unfixed.extend(_restore_copied_validations(dst_sheet, src_idx, dst_idx, api_parser))
    return unfixed, unchecked
