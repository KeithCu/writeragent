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
"""Cell manipulator — writing data and formatting LibreOffice Calc cells."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from itertools import accumulate, chain
import logging
import math
import re
from typing import TYPE_CHECKING, Any, Callable, Literal, NamedTuple, Sequence, TypeGuard

from com.sun.star.awt import FontWeight
from com.sun.star.awt.FontSlant import ITALIC, NONE
from com.sun.star.document import EmptyUndoStackException, XUndoManagerListener
from com.sun.star.table import BorderLineStyle, TableSortField
from com.sun.star.table.CellHoriJustify import BLOCK, CENTER, LEFT, RIGHT, STANDARD
from com.sun.star.uno import RuntimeException
from com.sun.star.util import MalformedNumberFormatException, NotNumericException

if TYPE_CHECKING:
    from plugin.calc.bridge import CalcBridge
    from plugin.calc.python.diagnostics import DiagnosticEntry
    from plugin.calc.python.formula_edit import PyFormula

import uno
import unohelper

from plugin.calc.address_utils import (
    MAX_COL,
    MAX_ROW,
    column_to_index,
    format_address,
    format_range,
    index_to_column,
    local_a1,
    parse_range_string,
    qualify_a1,
    split_sheet_prefix,
)
from plugin.calc.array_formula import CellRect, MAX_ARRAY_CELLS, nests_py_call, plan_target, returns_array
from plugin.calc.calc_utils import (
    CELL_CONTENT_FLAGS,
    CELL_FLAG_FORMULA,
    REF_SHEET_DELETED,
    NumberFormatCategories,
    PreserveCalcView,
    elapsed_format_key,
    merged_areas,
    resolve_document_locale,
    source_ref_sheet,
)
from plugin.calc.error_detector import formula_error_cells
from plugin.calc.formula_dialect import FormulaDialects, make_cell_address
from plugin.calc.formula_fill import expand_single_formula, repeated_formula_columns
from plugin.calc.inspector import CellInspector, WIRE_TEMPORAL_TYPES, is_array_formula_text, text_needs_write_apostrophe
from plugin.calc.python.addin_values import accepts_returned_any, is_failed_run_text
from plugin.calc.python.diagnostics import diagnostics_workbook_key, get_diagnostics_store
from plugin.calc.python.formula_edit import py_formula_or_none, repair_py_code_newlines
from plugin.calc.python.geometric_recalc_core import arg_overlaps_box
from plugin.calc.datetime_wire import (
    coalesce_temporal_apply_rects,
    duration_serial_from_iso,
    is_compatible_temporal_template,
    match_iso_duration,
    match_iso_temporal,
    should_preserve_temporal_format,
)
from plugin.doc.compound_undo import UndoStepOrRollback, is_undo_locked
from plugin.doc.visual_helpers import clear_complex_color
from plugin.framework.errors import CalcError, Diagnostic, WriterAgentException, best_effort, is_disposal, suggest_call, uno_read
from plugin.framework.i18n import _
from plugin.framework.json_utils import safe_json_loads
from plugin.framework.thread_guard import unwrap_uno
from plugin.framework.uno_context import enum_has_more, get_ctx, uno_any


log = logging.getLogger("writeragent.calc")

MAX_WRITE_CELLS = 250_000
_CELL_FLAG_ANNOTATION = 8  # com.sun.star.sheet.CellFlags.ANNOTATION (offapi/com/sun/star/sheet/CellFlags.idl)
_CELL_FLAG_FORMATTED = 512  # com.sun.star.sheet.CellFlags.FORMATTED (offapi/com/sun/star/sheet/CellFlags.idl:83)
_ARRAY_PREVIEW_ROWS = 5
_ARRAY_PREVIEW_COLS = 10
_MAX_REPORTED_CELLS = 10
# Per-range write-report keys merged by multi-range callers.
WRITE_REPORT_KEYS: tuple[str, ...] = ("error_cells", "text_that_looks_numeric", "apostrophe_removed", "warnings")
_PY_PLACEMENT_SCAN_COLS = 26
_BORDER_LINE_WIDTH = 50  # 1/100 mm
# com.sun.star.util.NumberFormat type constants (offapi/com/sun/star/util/NumberFormat.idl).
_NUMBER_FORMAT_PRESETS: dict[str, int] = {"general": 16, "currency": 8, "percent": 128}
_NUMBER_FORMAT_DEFINED = 1
_NUMBER_FORMAT_NUMBER = 16
_NUMBER_FORMAT_TEXT = 256
_NUMBER_FORMAT_LOGICAL = 1024
# include/svl/zforlist.hxx:39 — each language's formats occupy one block of this size.
_SV_COUNTRY_LANGUAGE_OFFSET = 10000

# Calc declares VertJustify as a long (sc/source/ui/unoobj/cellsuno.cxx,
# SC_UNONAME_CELLVJUS). SvxVerJustifyItem::PutValue
# (editeng/source/items/justifyitem.cxx) reads only a CellVertJustify2 integer;
# any CellVertJustify enum value fails that read and leaves the cell at STANDARD.
_VERT_JUSTIFY: dict[str, int] = {"standard": 0, "top": 1, "center": 2, "bottom": 3}


class _CommitResult(NamedTuple):
    data_array: list[list[Any]]
    dest_categories: dict[tuple[int, int], str | None]
    categories: NumberFormatCategories
    cols_needing: dict[int, str]
    py_warning: str


class MergeOutcome(NamedTuple):
    merged: bool
    hidden_count: int
    hidden_cells: list[str]
    warnings: tuple[Diagnostic, ...] = ()


class _UndoAddedWatch(unohelper.Base, XUndoManagerListener):
    """Note whether LibreOffice recorded an undo action during one UNO call.

    ``getAllUndoActionTitles`` lists only top-level actions, so while
    ``UndoStepOrRollback`` holds a context open the titles stay unchanged even
    after a nested ``Copy`` (``UndoManagerHelper::getAllUndoActionTitles``,
    ``framework/source/fwe/helper/undomanagerhelper.cxx``).
    ``XUndoManagerListener.undoActionAdded`` still fires for that nested action
    (``offapi/com/sun/star/document/XUndoManagerListener.idl``).
    """

    added: bool

    def __init__(self) -> None:
        self.added = False

    def disposing(self, Source: Any) -> None:
        return None

    def undoActionAdded(self, iEvent: Any) -> None:
        self.added = True

    def actionUndone(self, iEvent: Any) -> None:
        return None

    def actionRedone(self, iEvent: Any) -> None:
        return None

    def allActionsCleared(self, iEvent: Any) -> None:
        return None

    def redoActionsCleared(self, iEvent: Any) -> None:
        return None

    def resetAll(self, iEvent: Any) -> None:
        return None

    def enteredContext(self, iEvent: Any) -> None:
        return None

    def enteredHiddenContext(self, iEvent: Any) -> None:
        return None

    def leftContext(self, iEvent: Any) -> None:
        return None

    def leftHiddenContext(self, iEvent: Any) -> None:
        return None

    def cancelledContext(self, iEvent: Any) -> None:
        return None


class _DeleteHeldBack(CalcError):
    """Internal sentinel that rolls back a delete that would break formulas.

    Using a private sentinel ensures that only this refusal becomes
    ``REFS_WOULD_BREAK``, while UNO and disposal errors from ``removeByIndex``
    keep propagating unchanged. Raised inside ``UndoStepOrRollback`` so the guard
    undoes the deletion, and if rollback fails, ``RollbackFailedError`` keeps this
    message and ``details``.
    """

    code: str = "REFS_WOULD_BREAK"


_MAP_GROUP_SPECIAL = 0  # com.sun.star.sheet.FormulaMapGroup.SPECIAL
_SPECIAL_OFFSET_NAME = 4  # com.sun.star.sheet.FormulaMapGroupSpecialOffset.NAME
_SPECIAL_OFFSET_DB_AREA = 10  # com.sun.star.sheet.FormulaMapGroupSpecialOffset.DB_AREA
# com.sun.star.sheet.ReferenceFlags (offapi/com/sun/star/sheet/ReferenceFlags.idl).
_REF_COLUMN_DELETED = 2
_REF_ROW_DELETED = 8
_REF_ANY_DELETED = _REF_COLUMN_DELETED | _REF_ROW_DELETED | REF_SHEET_DELETED


def _special_opcodes(doc: Any) -> tuple[int, int]:
    """Return ``(oc_name, oc_db_area)`` from *doc*'s ``FormulaOpCodeMapper``."""
    mapper = doc.createInstance("com.sun.star.sheet.FormulaOpCodeMapper")
    mappings = mapper.getAvailableMappings(0, _MAP_GROUP_SPECIAL)
    return int(mappings[_SPECIAL_OFFSET_NAME].Token.OpCode), int(mappings[_SPECIAL_OFFSET_DB_AREA].Token.OpCode)


def _named_range_containers(doc: Any, *, skip_sheet_idx: int | None = None) -> list[tuple[str, Any]]:
    """Return ``(scope, container)`` for global and every sheet's named ranges."""
    containers: list[tuple[str, Any]] = [("global", doc.NamedRanges)]
    sheets = doc.getSheets()
    for sheet_idx in range(sheets.getCount()):
        if sheet_idx == skip_sheet_idx:
            continue
        sheet = sheets.getByIndex(sheet_idx)
        containers.append((str(sheet.getName()), sheet.NamedRanges))
    return containers


def _iter_matching_formula_coords(
    doc: Any,
    needles: Sequence[str],
    *,
    skip_sheet_idx: int | None = None,
) -> Any:
    """Yield ``(sheet_idx, sheet_name, col, row, sheet)`` for formula cells matching any needle.

    Reads formula blocks with ``getFormulaArray`` first so cells whose text cannot
    mention the target never pay a per-cell ``getCellByPosition`` / ``getTokens`` call.
    """
    needles_cf = tuple(n.casefold() for n in needles if n)
    if not needles_cf:
        return
    sheets = doc.getSheets()
    for sheet_idx in range(sheets.getCount()):
        if sheet_idx == skip_sheet_idx:
            continue
        sheet = sheets.getByIndex(sheet_idx)
        name = str(sheet.getName())
        formula_ranges = sheet.queryContentCells(CELL_FLAG_FORMULA)
        for ra in formula_ranges.getRangeAddresses():
            sc, sr, ec, er = int(ra.StartColumn), int(ra.StartRow), int(ra.EndColumn), int(ra.EndRow)
            formulas = sheet.getCellRangeByPosition(sc, sr, ec, er).getFormulaArray()
            for r_off, row in enumerate(formulas):
                for c_off, text in enumerate(row):
                    if not isinstance(text, str) or not text:
                        continue
                    folded = text.casefold()
                    if any(needle in folded for needle in needles_cf):
                        yield sheet_idx, name, sc + c_off, sr + r_off, sheet


def _ref_formula_cells(doc: Any) -> set[tuple[str, int, int]]:
    """Return ``(sheet_name, col, row)`` for every formula cell containing ``#REF!`` across all sheets.

    ``getFormulaArray`` formats formulas with the English API grammar
    (``sc/source/ui/unoobj/cellsuno.cxx``, ``lcl_GetInputString``), so ``#REF!``
    is locale-independent.
    """
    return {(name, col, row) for _idx, name, col, row, _sheet in _iter_matching_formula_coords(doc, ("#REF!",))}


def _ref_named_ranges(doc: Any) -> set[tuple[str, str]]:
    """Return ``(scope, name)`` for every named range whose definition contains ``#REF!``.

    *scope* is ``"global"`` for workbook names, or the sheet name for sheet-local names on
    any sheet (including ``_``-prefixed sheets) — the scope values ``named_range_edit``
    accepts (and ``named_range_list`` reports for visible sheets). A row or column delete
    that removes every cell a name points at leaves ``$Sheet1.$A$#REF!`` in its definition.
    Formulas that use the name (``=MYNAME``) then show #REF! even though their own text has
    no ``#REF!``, so the formula-cell scan alone would let such a delete through silently.
    ``XNamedRange.getContent`` formats with the English API grammar
    (``sc/source/ui/unoobj/nameuno.cxx``, ``ScNamedRangeObj::getContent``, ``GRAM_API``),
    so the check does not depend on the UI language.
    """
    return {
        (scope, str(n))
        for scope, nrs in _named_range_containers(doc)
        for n in nrs.getElementNames()
        if "#REF!" in str(nrs.getByName(n).getContent())
    }


def _ref_target_tab(ref: Any, base_tab: int) -> int | None:
    """Resolve a ``SingleReference`` to its 0-based sheet index, or None if any part is already deleted."""
    if int(ref.Flags) & _REF_ANY_DELETED:
        return None
    return source_ref_sheet(ref, base_tab)


def _tokens_reference_sheet(
    tokens: Any,
    base_tab: int,
    target_tab: int,
    *,
    oc_name: int,
    oc_db_area: int,
    db_tokens: set[int] | frozenset[int] = frozenset(),
) -> bool:
    """True when any token in *tokens* would break if sheet *target_tab* were deleted.

    Matches ``ScTokenArray::AdjustReferenceOnDeletedTab``
    (``sc/source/core/tool/token.cxx:4315``) and ``lcl_SingleRefToApi``
    (``sc/source/ui/unoobj/tokenuno.cxx:330``): a single ref or a 2-D range on
    *target_tab* turns into ``#REF!``, whereas a multi-sheet 3-D range shrinks.
    A ``NameToken`` with ``oc_name`` and ``Sheet == target_tab`` references a
    sheet-local name that disappears with the sheet; one with ``oc_db_area`` and
    ``Index`` in *db_tokens* references a database range on *target_tab*.
    """
    for tok in tokens:
        data = tok.Data
        if data is None:
            continue
        type_name = type(data).__name__
        if type_name.endswith("ComplexReference"):
            if (
                _ref_target_tab(data.Reference1, base_tab) == target_tab
                and _ref_target_tab(data.Reference2, base_tab) == target_tab
            ):
                return True
        elif type_name.endswith("SingleReference"):
            if _ref_target_tab(data, base_tab) == target_tab:
                return True
        elif type_name.endswith("NameToken"):
            op = int(tok.OpCode)
            if op == oc_name and int(data.Sheet) == target_tab:
                return True
            if op == oc_db_area and int(data.Index) in db_tokens:
                return True
    return False


def _tokens_use_named_range(tokens: Any, oc_name: int, token_index: int, target_tab: int) -> bool:
    """True when *tokens* contain a defined-name token matching (*token_index*, *target_tab*)."""
    for tok in tokens:
        if int(tok.OpCode) != oc_name:
            continue
        data = tok.Data
        if data is not None and type(data).__name__.endswith("NameToken"):
            if int(data.Index) == token_index and int(data.Sheet) == target_tab:
                return True
    return False


class SheetRefs(NamedTuple):
    """Workbook objects that reference a target about to be deleted."""

    cells: Sequence[tuple[str, int, int]] = ()
    names: Sequence[tuple[str, str]] = ()
    charts: Sequence[tuple[str, str]] = ()
    pivots: Sequence[tuple[str, str]] = ()


def _range_rep_references_sheet(rep: str, target_cf: str) -> bool:
    """True when any range token in a chart2 range representation names *target_cf*.

    ``ScChart2DataSequence::getSourceRangeRepresentation``
    (``sc/source/ui/unoobj/chart2uno.cxx:3059``) joins range tokens with the
    grammar separator (``;`` or ``,``); quoted sheet names may contain both, so
    splitting skips quoted spans while honouring doubled-apostrophe escapes.
    """
    parts: list[str] = []
    start = 0
    in_quote = False
    idx = 0
    n = len(rep)
    while idx < n:
        ch = rep[idx]
        if ch == "'":
            if in_quote and idx + 1 < n and rep[idx + 1] == "'":
                idx += 2
                continue
            in_quote = not in_quote
        elif not in_quote and ch in ";,":
            parts.append(rep[start:idx])
            start = idx + 1
        idx += 1
    parts.append(rep[start:])
    for part in parts:
        for endpoint in part.split(":"):
            prefix = split_sheet_prefix(endpoint)[0]
            if prefix is not None and prefix.casefold() == target_cf:
                return True
    return False


def _chart_references_sheet(chart: Any, target_idx: int, target_cf: str) -> bool:
    """True when *chart* reads any cell range on sheet (*target_idx*, *target_cf*).

    Checks both ``XTableChart.getRanges()`` and the embedded chart2 model's
    ``XDataReceiver.getUsedRangeRepresentations()`` because ``ScChartObj::GetData_Impl``
    (``sc/source/ui/unoobj/chartuno.cxx:439``) collapses data through ``detectArguments``,
    which can omit ranges from separate series.
    """
    for ra in chart.getRanges():
        if int(ra.Sheet) == target_idx:
            return True
    chart_doc = chart.getEmbeddedObject()
    if chart_doc is None or chart_doc.hasInternalDataProvider():
        return False
    return any(_range_rep_references_sheet(str(rep), target_cf) for rep in chart_doc.getUsedRangeRepresentations())


def _pivot_references_sheet(dp: Any, target_idx: int) -> bool:
    """True when DataPilot table *dp* reads its sheet source range from *target_idx*.

    ``ScDataPilotDescriptorBase::getSourceRange`` (``sc/source/ui/unoobj/dapiuno.cxx:607``)
    and ``ScSheetSourceDesc::GetSourceRange`` (``sc/source/core/data/dpshttab.cxx:236``)
    resolve both direct ranges and named-range sources, and return a zero-initialized
    ``CellRangeAddress`` (sheet 0, A1:A1) for non-sheet sources (database import or
    external service) and for pivots whose named source range no longer exists.
    A real pivot source has more than one cell, so excluding ``(0, 0)`` end coordinates
    avoids false positives on sheet 0 for both cases.
    """
    sr = dp.getSourceRange()
    return int(sr.Sheet) == target_idx and (int(sr.EndColumn), int(sr.EndRow)) != (0, 0)


def refs_to_sheet(doc: Any, target_idx: int, sheet_name: str) -> SheetRefs:
    """Return formulas, named ranges, charts, and pivot tables that break if sheet *target_idx* is deleted.

    Scans formula cells and named ranges via ``XFormulaTokens`` before deletion
    because ``ScUndoDeleteTab::Undo`` (``sc/source/ui/undo/undotab.cxx:384``)
    restores the deleted sheet, but formulas on other sheets keep ``#REF!`` when
    another sheet follows the deleted one. Charts (``ScDocument::UpdateChartRef``,
    ``sc/source/core/data/documen5.cxx:394``) and DataPilot tables
    (``ScDPObject::UpdateReference``, ``sc/source/core/data/dpobject.cxx:1062``)
    on other sheets are also scanned because LibreOffice silently shifts their
    source ranges onto the neighbouring sheet. String-based references such as
    ``INDIRECT("Sheet.A1")`` are not parsed or detected.
    """
    sheets = doc.getSheets()
    target_sheet = sheets.getByIndex(target_idx)
    db_tokens: set[int] = set()
    db_names: list[str] = []
    db_ranges = doc.DatabaseRanges
    for db_name in db_ranges.getElementNames():
        dbr = db_ranges.getByName(db_name)
        if int(dbr.getDataArea().Sheet) == target_idx:
            db_tokens.add(int(dbr.getPropertyValue("TokenIndex")))
            db_names.append(str(db_name))
    local_names = [str(n) for n in target_sheet.NamedRanges.getElementNames()]
    needles = [sheet_name, *([sheet_name.replace("'", "''")] if "'" in sheet_name else []), *db_names, *local_names]

    opcodes: tuple[int, int] | None = None

    def _get_opcodes() -> tuple[int, int]:
        nonlocal opcodes
        if opcodes is None:
            opcodes = _special_opcodes(doc)
        return opcodes

    broken_cells: list[tuple[str, int, int]] = []
    for sheet_idx, name, col, row, sheet in _iter_matching_formula_coords(doc, needles, skip_sheet_idx=target_idx):
        oc_name, oc_db_area = _get_opcodes()
        if _tokens_reference_sheet(
            sheet.getCellByPosition(col, row).getTokens(),
            sheet_idx,
            target_idx,
            oc_name=oc_name,
            oc_db_area=oc_db_area,
            db_tokens=db_tokens,
        ):
            broken_cells.append((name, col, row))

    # Named ranges can omit the sheet name (relative to ReferencePosition.Sheet),
    # so always check their tokens rather than pre-filtering by definition text.
    broken_names: list[tuple[str, str]] = []
    for scope, nrs in _named_range_containers(doc, skip_sheet_idx=target_idx):
        for nr_name in nrs.getElementNames():
            nr = nrs.getByName(nr_name)
            oc_name, oc_db_area = _get_opcodes()
            base_tab = int(nr.getReferencePosition().Sheet)
            if _tokens_reference_sheet(
                nr.getTokens(), base_tab, target_idx, oc_name=oc_name, oc_db_area=oc_db_area, db_tokens=db_tokens
            ):
                broken_names.append((scope, str(nr_name)))

    target_cf = sheet_name.casefold()
    broken_charts: list[tuple[str, str]] = []
    broken_pivots: list[tuple[str, str]] = []
    for sheet_idx in range(sheets.getCount()):
        if sheet_idx == target_idx:
            continue
        sheet = sheets.getByIndex(sheet_idx)
        s_name = str(sheet.getName())
        charts = sheet.getCharts()
        for chart_name in charts.getElementNames():
            if _chart_references_sheet(charts.getByName(chart_name), target_idx, target_cf):
                broken_charts.append((s_name, str(chart_name)))
        dp_tables = sheet.getDataPilotTables()
        for pivot_name in dp_tables.getElementNames():
            if _pivot_references_sheet(dp_tables.getByName(pivot_name), target_idx):
                broken_pivots.append((s_name, str(pivot_name)))

    broken_cells.sort(key=lambda t: (t[0], t[2], t[1]))
    broken_names.sort()
    broken_charts.sort()
    broken_pivots.sort()
    return SheetRefs(broken_cells, broken_names, broken_charts, broken_pivots)


def refs_to_named_range(
    doc: Any, nr: Any, target_sheet_idx: int | None, self_scope: str
) -> tuple[list[tuple[str, int, int]], list[tuple[str, str]]]:
    """Return ``(broken_cells, broken_names)`` whose formula tokens use *nr*.

    Inspects compiled tokens rather than evaluated error codes, so uses inside
    ``IFERROR``, ``ISERROR``, or untaken ``IF`` branches, and workbooks with
    manual calculation enabled, are all detected without modifying the workbook.
    """
    nr_name = str(nr.getName())
    nr_cf = nr_name.casefold()
    target_tab = -1 if target_sheet_idx is None else target_sheet_idx

    state: tuple[int, int] | None = None

    def _get_target() -> tuple[int, int]:
        nonlocal state
        if state is None:
            oc_name, _oc_db_area = _special_opcodes(doc)
            state = (oc_name, int(nr.getPropertyValue("TokenIndex")))
        return state

    broken_cells: list[tuple[str, int, int]] = []
    for _sheet_idx, name, col, row, sheet in _iter_matching_formula_coords(doc, (nr_name,)):
        oc_name, token_index = _get_target()
        if _tokens_use_named_range(sheet.getCellByPosition(col, row).getTokens(), oc_name, token_index, target_tab):
            broken_cells.append((name, col, row))

    broken_names: list[tuple[str, str]] = []
    for scope, nrs in _named_range_containers(doc):
        for other_name in nrs.getElementNames():
            if scope == self_scope and str(other_name) == nr_name:
                continue
            other = nrs.getByName(other_name)
            if nr_cf not in str(other.getContent()).casefold():
                continue
            oc_name, token_index = _get_target()
            if _tokens_use_named_range(other.getTokens(), oc_name, token_index, target_tab):
                broken_names.append((scope, str(other_name)))
    broken_cells.sort(key=lambda t: (t[0], t[2], t[1]))
    broken_names.sort()
    return broken_cells, broken_names


def _broken_refs_payload(
    refs: SheetRefs,
    extra_details: dict[str, Any] | None,
) -> tuple[dict[str, Any], str]:
    """Build the ``REFS_WOULD_BREAK`` / ``REFS_BROKEN`` details dict and summary text."""
    sample = [qualify_a1(s, format_address(c, r)) for s, c, r in refs.cells[:_MAX_REPORTED_CELLS]]
    details: dict[str, Any] = dict(extra_details or {})
    details["refs_broken"] = len(refs.cells) + len(refs.names) + len(refs.charts) + len(refs.pivots)
    details["broken_cells"] = sample
    if refs.names:
        details["broken_names"] = [
            {"name": nm, "scope": sc} for sc, nm in refs.names[:_MAX_REPORTED_CELLS]
        ]
    if refs.charts:
        details["broken_charts"] = [
            {"name": nm, "sheet": sh} for sh, nm in refs.charts[:_MAX_REPORTED_CELLS]
        ]
    if refs.pivots:
        details["broken_pivots"] = [
            {"name": nm, "sheet": sh} for sh, nm in refs.pivots[:_MAX_REPORTED_CELLS]
        ]
    return details, _broken_refs_summary(refs, sample)


def _refusal_tail(tool_name: str) -> str:
    return (
        f"Nothing was deleted. Tell the user what would break; "
        f"call {tool_name} again with confirm=true only if they still want it."
    )


def confirm_or_refuse_delete(
    *,
    tool_name: str,
    confirm: bool,
    mutate: Callable[[], dict[str, Any]],
    refs: SheetRefs,
    would_break_msg: Callable[[str], str],
    now_broken_msg: Callable[[str], str],
    extra_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Refuse with ``REFS_WOULD_BREAK`` before calling *mutate* when pre-scanned refs would break, unless *confirm* is true."""
    details: dict[str, Any] | None = None
    what = ""
    if any(refs):
        details, what = _broken_refs_payload(refs, extra_details)
        if not confirm:
            raise CalcError(
                f"{would_break_msg(what)} {_refusal_tail(tool_name)}",
                code="REFS_WOULD_BREAK",
                details=details,
            )
    result = mutate()
    if details is not None:
        result.update(details)
        result["warnings"] = [Diagnostic(code="REFS_BROKEN", message=now_broken_msg(what))]
    return result


def _broken_refs_summary(refs: SheetRefs, cell_sample: Sequence[str]) -> str:
    """Describe broken formula cells, named ranges, charts, and pivot tables for refusal and warning messages."""
    parts: list[str] = []
    if refs.cells:
        parts.append(f"{len(refs.cells)} formula cell(s) ({', '.join(cell_sample)})")
    if refs.names:
        labels = ", ".join(
            nm if sc == "global" else f"{nm} (sheet {sc})"
            for sc, nm in refs.names[:_MAX_REPORTED_CELLS]
        )
        parts.append(f"{len(refs.names)} named range(s) ({labels})")
    if refs.charts:
        labels = ", ".join(f"{nm} (sheet {sh})" for sh, nm in refs.charts[:_MAX_REPORTED_CELLS])
        parts.append(f"{len(refs.charts)} chart(s) ({labels})")
    if refs.pivots:
        labels = ", ".join(f"{nm} (sheet {sh})" for sh, nm in refs.pivots[:_MAX_REPORTED_CELLS])
        parts.append(f"{len(refs.pivots)} pivot table(s) ({labels})")
    if len(parts) > 1:
        return ", ".join(parts[:-1]) + " and " + parts[-1]
    return parts[0] if parts else ""


def _surviving_ref_cells(
    cells: set[tuple[str, int, int]],
    sheet_name: str,
    rows: bool,
    index: int,
    count: int,
) -> set[tuple[str, int, int]]:
    """Map pre-delete ``#REF!`` coordinates to their post-delete positions.

    A ``#REF!`` that existed before the delete moves with its row or column
    and must not be counted as newly broken.
    """
    surviving: set[tuple[str, int, int]] = set()
    end = index + count
    for s_name, col, row in cells:
        if s_name != sheet_name:
            surviving.add((s_name, col, row))
            continue
        pos = row if rows else col
        if index <= pos < end:
            continue
        shifted = pos - count if pos >= end else pos
        surviving.add((s_name, col, shifted) if rows else (s_name, shifted, row))
    return surviving


def _structure_index(structure_type: str, start: Any) -> int:
    """Return the 0-based row or column index for *start*."""
    if structure_type == "rows":
        return int(start) - 1
    return column_to_index(str(start).upper())


class _CellWrite(NamedTuple):
    data: Any
    formula: str
    kind: str
    input_category: str | None
    detected_key: int | None


class WritePlan(NamedTuple):
    """One range's write, decided by ``CellManipulator.plan_write`` before any cell changes.

    ``kind`` is ``"clear"`` (empty values cleared at commit), ``"array"`` (a dynamic-array
    formula measured with ``_probe_array_formula``), or ``"cells"`` (a row-major ``values``
    list ready for ``plan_writes``/``commit``). ``expanded`` is ``True`` when a 2-D array
    targeted a single cell and ``range_str`` / ``end`` grew to match the array's size.
    ``notes`` holds planner ``Diagnostic`` warnings attached to the commit result.
    """

    kind: Literal["clear", "array", "cells"]
    range_str: str
    sheet: Any = None
    start: tuple[int, int] = (0, 0)
    end: tuple[int, int] = (0, 0)
    values: Any = None
    array_size: tuple[int, int] | None = None
    expanded: bool = False
    data_text: bool = False
    notes: tuple[Diagnostic, ...] = ()


def _calc_grammar_in_values(dialects: FormulaDialects, items: list[Any], pos: Any = None) -> list[Any]:
    """Every formula in *items* in Calc's API grammar.

    Excel-style text (commas, Sheet!A1, {1,2;3,4}) is translated by
    ``FormulaDialects``; Calc text is returned as sent.
    """
    return [dialects.to_api(v, pos) if isinstance(v, str) and v.startswith("=") else v for v in items]


def _with_notes(result: dict[str, Any], notes: Sequence[Diagnostic]) -> dict[str, Any]:
    if notes:
        result["warnings"] = [*notes, *result.get("warnings", [])]
    return result


def values_length_mismatch_message(range_name: str, n_vals: int, n_cells: int, rows: int, cols: int) -> str:
    """Loud error so the model can resize the array or the range (no silent zip/pad)."""
    hint = ""
    if cols == 1 and rows > 1:
        hint = " Write one value per row (each formula uses that row's cells)."
    elif rows == 1 and cols > 1:
        hint = " Write one value per column."
    return f"Array has {n_vals} values but range {range_name} has {n_cells} cells ({rows}×{cols}). JSON array must match range size exactly, or pass a single string to fill the whole range.{hint}"


def first_ragged_row(values: Sequence[Any]) -> int | None:
    """Return the 0-based index of the first row that is not a sequence matching row 1's length."""
    width = len(values[0])
    for idx, row in enumerate(values):
        if not isinstance(row, (list, tuple)) or len(row) != width:
            return idx
    return None


def grid_mismatch_message(
    range_name: str,
    values: Sequence[Any],
    rows: int,
    cols: int,
    start: tuple[int, int],
    bad_row: int | None,
) -> str:
    """Explain a ragged or wrong-shaped 2-D write with the range name and the matching shape."""
    r = len(values)
    width = len(values[0])
    if bad_row is not None:
        row = values[bad_row]
        if not isinstance(row, (list, tuple)):
            return f"values row {bad_row + 1} is not a list (row 1 has {width} items); every row needs the same length. Range {range_name} is {rows}×{cols}."
        return f"values row {bad_row + 1} has {len(row)} items but row 1 has {width}; every row needs the same length. Range {range_name} is {rows}×{cols}."
    return f"values is {r}×{width} (rows×columns) but range {range_name} is {rows}×{cols}. Send {rows} rows of {cols} values, or use a {r}×{width} range starting at {format_address(*start)}."


SortKey = tuple[int, bool]  # (0-based column inside the range, ascending)


class SortPlan(NamedTuple):
    """One range's sort, checked by ``CellManipulator.plan_sort`` before any row moves."""

    range_str: str
    cell_range: Any
    height: int
    keys: Sequence[SortKey]


class SortOutcome(NamedTuple):
    """Result of one ``range_sort``: the status line and any formula warnings."""

    message: str
    warnings: list[Diagnostic]


def parse_then_by(then_by: Any) -> list[SortKey] | None:
    """Validate and normalize ``then_by`` tie-break items; shared with the string harness."""
    if not isinstance(then_by, list):
        return None
    parsed: list[SortKey] = []
    for item in then_by:
        if not isinstance(item, dict) or set(item.keys()) != {"column", "ascending"}:
            return None
        col = item["column"]
        if isinstance(col, float) and col.is_integer():
            col = int(col)
        if type(col) is not int or col < 0:
            return None
        asc = item["ascending"]
        if not isinstance(asc, bool):
            return None
        parsed.append((col, asc))
    return parsed


def sort_keys_width_error(range_str: str, keys: Sequence[SortKey], width: int) -> str | None:
    """Return the first out-of-range key error for a range of *width* columns; shared with the string harness."""
    for idx, (col, _unused) in enumerate(keys):
        if not 0 <= col < width:
            label = "sort_column" if idx == 0 else "then_by column"
            return f"{label} must be an integer from 0 to {width - 1} for range {range_str} ({width} columns)."
    return None


def sort_done_message(range_str: str, keys: Sequence[SortKey]) -> str:
    """Return the sort completion message for one or more keys; shared with the string harness."""
    if len(keys) == 1:
        col, asc = keys[0]
        direction = "ascending" if asc else "descending"
        return f"Range {range_str} sorted {direction} by column {col}."
    parts = ", then ".join(f"column {col} {'ascending' if asc else 'descending'}" for col, asc in keys)
    return f"Range {range_str} sorted by {parts}."


def sort_unchanged_message(range_str: str, keys: Sequence[SortKey]) -> str:
    """Return the no-op sort message telling the caller what to check instead of repeating; shared with the string harness."""
    if len(keys) == 1:
        return (
            f"Range {range_str}: key column {keys[0][0]} unchanged by the sort; no rows moved. "
            "Calling it again changes nothing; if rows should move, check range, has_header and sort_column."
        )
    col_list = ", ".join(str(col) for col in dict.fromkeys(col for col, _unused in keys))
    return (
        f"Range {range_str}: key columns {col_list} unchanged by the sort; no rows moved. "
        "Calling it again changes nothing; if rows should move, check range, has_header, sort_column and then_by."
    )


def sort_merged_message(range_str: str, merged_range: str) -> str:
    """Return the no-op sort message when the range has merged cells.

    LibreOffice clips trailing blank rows before its merge check
    (``ScDBDocFunc::Sort``, ``sc/source/ui/docshell/dbdocfun.cxx``), so a merge
    in those rows does not by itself prove the sort was refused. The text
    therefore reports that no rows moved and makes unmerge conditional.
    """
    return (
        f"Range {range_str}: no rows moved. The range has merged cells ({merged_range}), "
        "which can stop LibreOffice from sorting; if the rows are not already in order, "
        "unmerge with merge_cells unmerge=true, then sort again."
    )


def sort_array_message(range_str: str, array_range: str) -> str:
    """Return the no-op sort message when the range has a multi-cell array formula.

    ``ScDBDocFunc::Sort`` refuses a matrix in the block
    (``sc/source/ui/docshell/dbdocfun.cxx``) except a 1x1 array
    (``ScColumn::GetBlockMatrixEdges``, ``sc/source/core/data/column.cxx``).
    The matrix check runs before trailing blank rows are clipped, so an array
    in those rows can still stop the sort. The text therefore reports that no
    rows moved. Sorting a range without the array is only right when the
    array's values need not move with the rows, because those cells stay
    where they are.
    """
    return (
        f"Range {range_str}: no rows moved. The range has an array formula ({array_range}), "
        "which can stop LibreOffice from sorting; if the rows are not already in order, "
        "sort a range without the array formula (its cells stay where they are, so only if "
        "its values need not move with the rows), or clear or move it, then sort again."
    )


def _sheet_pivot_outputs(sheet: Any) -> list[tuple[str, CellRect]]:
    """Return ``(name, output rectangle)`` for each pivot on *sheet*.

    An empty name list skips ``getByName`` so a write or sort on a sheet with no
    pivot table does no further DataPilot work.
    """
    tables = sheet.getDataPilotTables()
    names = tables.getElementNames()
    if not names:
        return []
    out: list[tuple[str, CellRect]] = []
    for name in names:
        ora = tables.getByName(name).getOutputRange()
        out.append(
            (
                str(name),
                CellRect(int(ora.StartColumn), int(ora.StartRow), int(ora.EndColumn), int(ora.EndRow)),
            )
        )
    return out


def _pivot_overlapping_range(
    sheet: Any, start_col: int, start_row: int, end_col: int, end_row: int
) -> tuple[str, str] | None:
    """Return ``(name, A1 block)`` of the first pivot whose output overlaps the rectangle."""
    for name, rect in _sheet_pivot_outputs(sheet):
        if not (
            end_col < rect.left
            or rect.right < start_col
            or end_row < rect.top
            or rect.bottom < start_row
        ):
            return name, format_range(rect.left, rect.top, rect.right, rect.bottom)
    return None


def _pivot_blocking_structure(
    sheet: Any, structure_type: str, index: int, count: int, *, insert: bool
) -> tuple[str, CellRect] | None:
    """Return the pivot a row/column insert or delete would cut, matching LibreOffice.

    ``canInsertCellsByPivot`` / ``canDeleteCellsByPivot``
    (``sc/source/ui/docshell/docfunc.cxx``) refuse a full-row insert when the row
    above the insert sits in a pivot output (so the table's first row still
    inserts and moves it, while the row immediately below is refused), and refuse
    a delete of any row or column that overlaps the output.
    """
    last = index + count - 1
    for name, rect in _sheet_pivot_outputs(sheet):
        if structure_type == "rows":
            blocked = (
                (index > 0 and rect.top <= index - 1 <= rect.bottom)
                if insert
                else not (last < rect.top or index > rect.bottom)
            )
        else:
            blocked = (
                (index > 0 and rect.left <= index - 1 <= rect.right)
                if insert
                else not (last < rect.left or index > rect.right)
            )
        if blocked:
            return name, rect
    return None


def _pivot_structure_message(
    *,
    insert: bool,
    count: int,
    kind: str,
    where: Any,
    sheet_name: str,
    pivot_name: str,
    pivot_rect: CellRect,
) -> str:
    action = "insert" if insert else "delete"
    first, end = (
        (pivot_rect.top, pivot_rect.bottom) if kind == "row" else (pivot_rect.left, pivot_rect.right)
    )
    pivot_range = format_range(pivot_rect.left, pivot_rect.top, pivot_rect.right, pivot_rect.bottom)
    if insert:
        if kind == "row":
            place = (
                f"Insert rows above row {first + 1}, or starting at row {end + 3}, "
                "or delete the pivot table first with pivot_table_delete."
            )
        else:
            place = (
                f"Insert columns left of column {index_to_column(first)}, or starting at "
                f"column {index_to_column(end + 2)}, or delete the pivot table first with pivot_table_delete."
            )
    elif kind == "row":
        # A pivot that starts on row 1 has no row above it to delete.
        if first == 0:
            place = (
                f"Delete rows below row {end + 1}, "
                "or delete the pivot table first with pivot_table_delete."
            )
        else:
            place = (
                f"Delete rows above row {first + 1} or below row {end + 1}, "
                "or delete the pivot table first with pivot_table_delete."
            )
    elif first == 0:
        # A pivot that starts in column A has no column to its left to delete.
        place = (
            f"Delete columns right of column {index_to_column(end)}, "
            "or delete the pivot table first with pivot_table_delete."
        )
    else:
        place = (
            f"Delete columns left of column {index_to_column(first)} or right of "
            f"column {index_to_column(end)}, or delete the pivot table first with pivot_table_delete."
        )
    return (
        f"Cannot {action} {count} {kind}(s) starting at {kind} {where} on sheet {sheet_name}: "
        f"pivot table '{pivot_name}' occupies {pivot_range}. {place}"
    )


def _pivot_write_warning(sheet: Any, start_col: int, start_row: int, end_col: int, end_row: int) -> Diagnostic | None:
    """Warn when a write, merge or unmerge landed in a pivot output.

    A later refresh clears the output with ``InsertDeleteFlags::ALL``, which
    also removes merges (``ScDPObject::Output``, ``sc/source/core/data/dpobject.cxx:897``;
    ``ScDPOutput::Output``, ``sc/source/core/data/dpoutput.cxx:1202``), then
    overwrites those cells.
    """
    hit = _pivot_overlapping_range(sheet, start_col, start_row, end_col, end_row)
    if hit is None:
        return None
    name, block = hit
    return {
        "code": "PIVOT_TABLE_OVERWRITE",
        "message": (
            f"Changed cells in pivot table '{name}' ({block}). "
            "pivot_table_refresh will overwrite those cells."
        ),
    }


def _attach_pivot_write_warning(
    result: dict[str, Any], sheet: Any, start_col: int, start_row: int, end_col: int, end_row: int
) -> dict[str, Any]:
    warning = _pivot_write_warning(sheet, start_col, start_row, end_col, end_row)
    if warning is None:
        return result
    result["warnings"] = [*result.get("warnings", []), warning]
    return result


def _formula_text_for_refs(text: str) -> str | None:
    """Return formula text to parse, or None when *text* is not a formula.

    ``getFormulaArray`` returns only strings
    (``ScCellRangeObj::getFormulaArray``, ``sc/source/ui/unoobj/cellsuno.cxx``)
    and wraps array formulas as ``{=...}``
    (``ScFormulaCell::GetFormula``, ``sc/source/core/data/formulacell.cxx``).
    """
    if text.startswith("="):
        return text
    if text.startswith("{=") and text.endswith("}"):
        return text[1:-1]
    return None


def _formula_row_stamp(row: Sequence[str]) -> tuple[Any, ...]:
    """Non-formula cells of one ``getFormulaArray`` row; formula text changes when the row moves."""
    return tuple(None if _formula_text_for_refs(text) is not None else text for text in row)


def _sorted_row_origins(
    before: Sequence[Sequence[str]],
    after: Sequence[Sequence[str]],
) -> list[int]:
    """Before-row offset for each after-row, matching equal non-formula stamps in order.

    A sort keeps every non-formula cell, so equal stamps always pair every row,
    including rows whose cells are all formulas.
    """
    waiting: dict[tuple[Any, ...], deque[int]] = defaultdict(deque)
    for idx, row in enumerate(before):
        waiting[_formula_row_stamp(row)].append(idx)
    return [waiting[_formula_row_stamp(row)].popleft() for row in after]


def _area_keeps_original_rows(
    old: CellRect,
    new: CellRect,
    origin: Sequence[int],
    settled: Sequence[bool],
    left: int,
    top: int,
    right: int,
    bottom: int,
) -> bool:
    """True when *new* still names the same original rows that *old* named.

    Rows inside the sorted columns and data rows go through *origin*; every
    other cell stayed where it was. LibreOffice shifts every relative row
    reference on the same sheet when a row moves; only references to other
    sheets keep their target (``ScTokenArray::AdjustReferenceOnMovedOriginIfOtherSheet``,
    ``sc/source/core/tool/token.cxx``).
    """
    same_rows = new.top == old.top and new.bottom == old.bottom
    covers_all_data = new.top <= top and new.bottom >= bottom
    outside_columns = new.right < left or new.left > right
    # Share-of-total and RANK ranges that still cover every data row, and
    # absolute areas wholly outside the sorted columns, keep their original
    # rows when the sheet rows themselves did not change.
    if same_rows and (covers_all_data or outside_columns):
        return True
    fully_inside = left <= new.left and new.right <= right
    if not fully_inside:
        if not same_rows:
            return False
        return all(
            origin[sheet_row - top] + top == sheet_row
            for sheet_row in range(max(top, new.top), min(bottom, new.bottom) + 1)
        )
    if new.bottom - new.top != old.bottom - old.top:
        return False
    # If one end of a same-row area that meets the data rows is settled, the
    # area holds the same original rows exactly when the other end is settled
    # too. A cumulative or remaining SUM anchored at the first or last data
    # row is then a lookup instead of a walk of every row in the area.
    if same_rows and new.bottom >= top and new.top <= bottom:
        start = settled[max(new.top, top) - top]
        end = settled[min(new.bottom, bottom) - top + 1]
        if start or end:
            return start and end
    for sheet_row in range(new.top, new.bottom + 1):
        orig = origin[sheet_row - top] + top if top <= sheet_row <= bottom else sheet_row
        if orig < old.top or orig > old.bottom:
            return False
    return True


def sort_cross_row_formula_cells(
    before: Sequence[Sequence[str]],
    after: Sequence[Sequence[str]],
    refs: Callable[[str], Sequence[CellRect]],
    *,
    left: int,
    top: int,
    right: int,
    bottom: int,
) -> list[tuple[int, int]]:
    """Sheet ``(col, row)`` of after-sort formulas that now read different original rows.

    ``references()`` parses at A1, and ``getFormulaArray`` already returns A1 text
    (``lcl_GetInputString``, ``sc/source/ui/unoobj/cellsuno.cxx``), so the areas are
    absolute sheet positions. A different area count catches ``#REF!``. Areas are
    paired in order; the answer for each (old area, new area) pair is cached
    because a RANK column repeats the same range on every row.
    """
    origin = _sorted_row_origins(before, after)
    # settled[p] is true when the first p data rows after the sort are the same
    # rows as the first p before it.
    settled = [True] + [highest == i for i, highest in enumerate(accumulate(origin, max))]
    cache: dict[tuple[CellRect, CellRect], bool] = {}
    found: list[tuple[int, int]] = []
    for r_off, row in enumerate(after):
        before_row = before[origin[r_off]]
        for c_off, text in enumerate(row):
            after_body = _formula_text_for_refs(text)
            if after_body is None:
                continue
            before_body = _formula_text_for_refs(before_row[c_off])
            # Equal stamps hold None only on formula cells, so a formula is
            # always paired with a formula. The assert narrows the type.
            assert before_body is not None
            old_areas = refs(before_body)
            new_areas = refs(after_body)
            if len(old_areas) != len(new_areas):
                found.append((left + c_off, top + r_off))
                continue
            changed = False
            for old_area, new_area in zip(old_areas, new_areas):
                key = (old_area, new_area)
                kept = cache.get(key)
                if kept is None:
                    kept = _area_keeps_original_rows(
                        old_area, new_area, origin, settled, left, top, right, bottom
                    )
                    cache[key] = kept
                if not kept:
                    changed = True
                    break
            if changed:
                found.append((left + c_off, top + r_off))
    return found


def _write_summary(
    range_str: str,
    cell_metas: Sequence[_CellWrite],
    suffix: str,
    overwrite_warning: str | None,
) -> str:
    """The one-line summary the agent gets after a cell write: how many of each kind landed, plus any format or overwrite warning."""
    counts = Counter(
        (m.input_category or "temporal") if m.kind == "temporal"
        else "text" if m.kind in ("text", "forced_text")
        else m.kind
        for m in cell_metas
        if m.kind in ("temporal", "text", "forced_text", "number", "formula")
    )

    parts = []
    for name in ("date", "time", "datetime", "duration", "number", "text", "formula"):
        n = counts[name]
        if n:
            parts.append(f"{n} {name}" + ("s" if n != 1 and name != "text" else ""))
    kept = sum(1 for m in cell_metas if m.kind == "keep")
    if kept:
        parts.append(f"{kept} unchanged")
    detail = f" ({', '.join(parts)})" if parts else ""
    n_vals = len(cell_metas)
    values_word = "value" if n_vals == 1 else "values"
    msg = f"Range {range_str} filled with {n_vals} {values_word}{detail}{suffix}."

    if overwrite_warning:
        msg = f"{msg} ({overwrite_warning})"
    return msg


_WRITE_VALUES_CELL_ERR = (
    "Each cell in values must be string, number, boolean, or null; got {kind}."
)

_NUMBER_LIKE_RE = re.compile(
    r"[+-]?[$€£¥]?\s?(?:\d{1,3}(?:[,.' \u00a0\u202f]\d{3})+(?:[.,]\d+)?|\d+[.,]\d+|\d+)\s?[%€$£¥]?"
)
_DATE_LIKE_RE = re.compile(
    r"(?:\d{1,2}|\d{4})([./-])\d{1,2}\1(?:\d{2}|\d{4})(?:[ T]\d{1,2}:\d{2}(?::\d{2})?(?:\s?[AaPp][Mm])?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\d{1,2}:\d{2}(?::\d{2})?\s?[AaPp][Mm]"
)


def looks_numeric_text(text: str) -> bool:
    """Return True if *text* matches a number-like or date/time-like shape.

    These are shapes only, the same for every locale, and only emit warnings,
    never convert values. Only plain numbers and ISO 8601 become values
    (see ``_classify_write_cell``).
    """
    s = text.strip()
    return bool(_NUMBER_LIKE_RE.fullmatch(s) or _DATE_LIKE_RE.fullmatch(s))


def _apostrophe_only_dropped(rest: str) -> bool:
    """Return True when a leading apostrophe protected nothing and was only stripped.

    Calc strips one leading apostrophe on input (``ScColumn::ParseString`` in
    ``sc/source/core/data/column3.cxx``), so the write does too. This reports
    the cells where the apostrophe was not protecting a formula, doubled
    apostrophe, ISO temporal/duration, numeric-looking text, or float.
    """
    if rest.startswith(("=", "'")) or is_array_formula_text(rest):
        return False
    s = rest.strip()
    if match_iso_temporal(s) or match_iso_duration(s) or looks_numeric_text(s):
        return False
    try:
        float(rest)
        return False
    except ValueError:
        return True


def _text_write_notes(values: Sequence[Any], cell_metas: Sequence[_CellWrite]) -> tuple[list[int], list[int]]:
    """Return flat indexes of text cells that look numeric and cells whose leading apostrophe was only dropped."""
    numeric_idx: list[int] = []
    apostrophe_idx: list[int] = []
    for idx, (value, meta) in enumerate(zip(values, cell_metas)):
        if not isinstance(value, str):
            continue
        if meta.kind == "text" and looks_numeric_text(value):
            numeric_idx.append(idx)
        elif meta.kind == "forced_text" and value.startswith("'") and _apostrophe_only_dropped(value[1:]):
            apostrophe_idx.append(idx)
    return numeric_idx, apostrophe_idx


def _write_report(
    sheet: Any,
    start: tuple[int, int],
    end: tuple[int, int],
    values: Sequence[Any],
    cell_metas: Sequence[_CellWrite],
    *,
    scan_text: bool,
) -> dict[str, Any]:
    """Build optional error/text-note report keys and Diagnostic warnings for a committed write.

    Errors are read after the whole range lands because reading ``cell.Error``
    before later formula cells are set gives false errors on forward references,
    and ``queryFormulaCells`` evaluates dirty cells so no recalc is needed.
    Egress modes pass ``scan_text=False`` because they store text verbatim and
    their callers ignore the result.
    """
    report: dict[str, Any] = {}
    warnings: list[Diagnostic] = []

    if any(
        m.kind == "formula" or (scan_text and isinstance(v, str) and (v.startswith("=") or is_array_formula_text(v)))
        for v, m in zip(values, cell_metas)
    ):
        errors, total = formula_error_cells(
            sheet,
            sheet.getCellRangeByPosition(start[0], start[1], end[0], end[1]),
            limit=_MAX_REPORTED_CELLS,
        )
        if errors:
            report["error_cells"] = [
                {"address": e["address"], "error": e["error"]["code"], "formula": e["formula"]}
                for e in errors
            ]
            warn_msg = (
                f"{total} formula cell(s) show an error after the write "
                f"(error_cells lists {'the first ' + str(len(errors)) if total > len(errors) else 'them'}). "
                "A text label that starts with '=' must be written with a leading apostrophe ('=label). "
                "Use detect_errors on a cell for the cause."
            )
            # Err:539 is unsupported inline array content ({1,2;3,4}), 525 is unresolved Sheet!A1, and
            # 501/508/509 cover bad separators/brackets. FormulaDialects.to_api already translated
            # single-dialect formulas before writing, so a failure still containing ',' or '!' means a mixed formula.
            if any(
                e["error"]["error_code"] in (501, 508, 509, 525, 539)
                and ("," in e["formula"] or "!" in e["formula"])
                for e in errors
            ):
                warn_msg += (
                    " Formulas use Calc syntax: ; between arguments, Sheet.A1 for other sheets,"
                    " and {1;2|3;4} for inline arrays (e.g. =IF(A1>0; 1; 0), Orders.A1)."
                )
            warnings.append({"code": "FORMULA_ERROR", "message": warn_msg})

    if scan_text:
        numeric_idx, apostrophe_idx = _text_write_notes(values, cell_metas)
        if numeric_idx or apostrophe_idx:
            sheet_name = str(sheet.getName())
            num_cols = end[0] - start[0] + 1
            if numeric_idx:
                report["text_that_looks_numeric"] = [
                    {
                        "address": qualify_a1(sheet_name, format_address(start[0] + i % num_cols, start[1] + i // num_cols)),
                        "value": values[i].strip(),
                    }
                    for i in numeric_idx[:_MAX_REPORTED_CELLS]
                ]
                warnings.append({
                    "code": "TEXT_LOOKS_NUMERIC",
                    "message": (
                        f"{len(numeric_idx)} cell(s) look like a number or date but were stored as text "
                        "(text_that_looks_numeric). Only plain numbers (1.5) and ISO dates (2026-08-05) "
                        "become values; resend them that way if they must calculate, or leave them if they are labels."
                    ),
                })
            if apostrophe_idx:
                report["apostrophe_removed"] = [
                    {
                        "address": qualify_a1(sheet_name, format_address(start[0] + i % num_cols, start[1] + i // num_cols)),
                        "value": cell_metas[i].data,
                    }
                    for i in apostrophe_idx[:_MAX_REPORTED_CELLS]
                ]
                warnings.append({
                    "code": "APOSTROPHE_REMOVED",
                    "message": (
                        f"{len(apostrophe_idx)} cell(s) started with an apostrophe, which was removed as the "
                        "force-text marker (apostrophe_removed). To keep a leading apostrophe in the text, "
                        "double it (''90s)."
                    ),
                })

    if warnings:
        report["warnings"] = warnings
    return report


def _write_values_cell_ok(cell: Any) -> bool:
    if cell is None:
        return True
    return isinstance(cell, (str, int, float, bool))


def write_values_grid_cell_error(parsed_vals: list[Any]) -> str | None:
    """Reject nested structures before UNO."""
    if not parsed_vals:
        return None
    if isinstance(parsed_vals[0], (list, tuple)):
        for row in parsed_vals:
            if not isinstance(row, (list, tuple)):
                return _WRITE_VALUES_CELL_ERR.format(kind=type(row).__name__)
        cells: Any = chain.from_iterable(parsed_vals)
    else:
        cells = parsed_vals
    for cell in cells:
        if not _write_values_cell_ok(cell):
            return _WRITE_VALUES_CELL_ERR.format(kind=type(cell).__name__)
    return None


def _check_write_cap(n_cells: int) -> None:
    if n_cells > MAX_WRITE_CELLS:
        raise CalcError(f"The range has {n_cells} cells, over the {MAX_WRITE_CELLS}-cell write limit. Write a smaller range.")


def _requests_array_formula(formula_or_values: Any, array: bool | None) -> TypeGuard[str]:
    if array is True and isinstance(formula_or_values, str) and not formula_or_values.startswith("="):
        if is_array_formula_text(formula_or_values):
            unwrapped = formula_or_values.strip()[1:-1]
            raise CalcError(
                f"array=true needs a formula starting with '=' without '{{...}}' braces (pass {unwrapped!r}).",
                code="INVALID_PARAM",
            )
        raise CalcError("array=true needs a formula starting with '='.", code="INVALID_PARAM")
    return isinstance(formula_or_values, str) and returns_array(formula_or_values, forced=array)


# ── Helper ─────────────────────────────────────────────────────────────


def quiet_probe_cleanup(action: Callable[[], None], what: str) -> None:
    """Best-effort probe teardown that still surfaces a disposed document."""
    try:
        action()
    except Exception as e:
        if is_disposal(e):
            raise
        log.debug("%s failed during array probe cleanup", what, exc_info=True)


def _clear_array_range(rng: Any) -> None:
    rng.setArrayFormula("")
    rng.clearContents(CELL_CONTENT_FLAGS)


def _cell_unchanged(sent: Any, current: dict[str, Any]) -> bool:
    """True when *sent* would leave *current* (an enriched inspector cell) with the same content."""
    current_formula = current.get("formula")
    if current_formula is not None:
        if not isinstance(sent, str):
            return False
        if is_array_formula_text(current_formula):
            return sent == current_formula
        if not (sent.startswith("=") and repair_py_code_newlines(sent) == current_formula):
            return False
        if py_formula_or_none(current_formula) is not None:
            current_value = current.get("value")
            # Retry a =PY cell when it holds a Calc error (void -> None in FillMixedArray,
            # sc/source/core/tool/rangeseq.cxx:269), #SPILL!, or failed-run text.
            if current_value is None or (
                isinstance(current_value, str) and (current_value == "#SPILL!" or is_failed_run_text(current_value))
            ):
                return False
        return True

    cell_type = current.get("type")
    current_value = current.get("value")

    if cell_type == "empty":
        return sent is None or sent == ""

    if cell_type == "value":
        # Reads report TRUE as 1.0, so a number equal to the stored one stays
        # unchanged, while a bool can only be a request for TRUE/FALSE.
        if isinstance(sent, bool):
            return False
        if isinstance(sent, (int, float)):
            return float(sent) == current_value
        if isinstance(sent, str) and not sent.startswith(("=", "'")):
            try:
                num = float(sent)
            except ValueError:
                return False
            return math.isfinite(num) and num == current_value
        return False

    if cell_type in WIRE_TEMPORAL_TYPES:
        return isinstance(sent, str) and sent.strip() == current_value

    if cell_type == "text":
        if not isinstance(sent, str):
            return False
        if sent.startswith("'"):
            return sent[1:] == current_value
        if text_needs_write_apostrophe(sent):
            return False
        return sent == current_value

    return False


def _braced_formula_error(value: str) -> CalcError:
    """Refusal for ``{=...}`` text sent to a cell that does not already hold that array formula."""
    unwrapped = value.strip()[1:-1]
    return CalcError(
        f"Cannot write {value!r} directly: array formulas cannot be entered with '{{=...}}' braces. "
        f"Enter it in a separate write_range call over the array's range with values={unwrapped!r} "
        "(a single formula string, not a list) and array=true, or prefix with ' to store literal text.",
        code="INVALID_PARAM",
    )


def _kept_write(current: dict[str, Any]) -> _CellWrite:
    """Placeholder write entry for an unchanged cell.

    Preserves ``"empty"`` (for S25 empty-cell bridging in ``apply_temporal_formats`` and
    blank-bridged ``setDataArray`` rectangles) and ``"value"`` with its read float (for
    number-bridged ``setDataArray`` rectangles).
    """
    cell_type = current.get("type")
    if cell_type == "empty":
        return _CellWrite("", "", "keep", "empty", None)
    if cell_type == "value" and current.get("formula") is None:
        return _CellWrite(current["value"], "", "keep", "value", None)
    return _CellWrite("", "", "keep", None, None)


def _annotated_cells(cell_range: Any) -> set[tuple[int, int]]:
    """Sheet coordinates of cells with comments in *cell_range*."""
    coords: set[tuple[int, int]] = set()
    for addr in cell_range.queryContentCells(_CELL_FLAG_ANNOTATION).getRangeAddresses():
        for r in range(addr.StartRow, addr.EndRow + 1):
            for c in range(addr.StartColumn, addr.EndColumn + 1):
                coords.add((c, r))
    return coords


def _changed_rects(
    changed_mask: list[list[bool]],
    bridge_mask: list[list[bool]] | None = None,
) -> list[tuple[int, int, int, int]]:
    """Coalesce True cells in *changed_mask* into maximal (r0, r1, c0, c1) rectangles (inclusive, relative).

    Runs are built per column, bridging across True cells in *bridge_mask* (unchanged comment-free
    plain numbers and blanks) and ending at the last changed row of each run, then neighbouring
    columns sharing the same ``(r0, r1)`` span are merged into one rectangle.
    """
    if not changed_mask or not changed_mask[0]:
        return []
    num_rows = len(changed_mask)
    num_cols = len(changed_mask[0])
    spans: dict[tuple[int, int], list[int]] = {}
    for c in range(num_cols):
        start: int | None = None
        last = -1
        for r in range(num_rows + 1):
            if r < num_rows and changed_mask[r][c]:
                if start is None:
                    start = r
                last = r
            elif r == num_rows or bridge_mask is None or not bridge_mask[r][c]:
                if start is not None:
                    spans.setdefault((start, last), []).append(c)
                    start = None
    rects: list[tuple[int, int, int, int]] = []
    for (r0, r1), cols in spans.items():
        c0 = c1 = cols[0]
        for c in cols[1:]:
            if c == c1 + 1:
                c1 = c
            else:
                rects.append((r0, r1, c0, c1))
                c0 = c1 = c
        rects.append((r0, r1, c0, c1))
    return rects


def _write_single_cell(sheet: Any, col: int, row: int, val: Any, kind: str, *, data_text: bool) -> None:
    """Write one constant cell without setDataArray so comments stay intact and empty-cell undo works.

    Formulas and ``data_text`` forced-text cells are skipped here because the later loops in
    ``CellManipulator.commit`` write them via ``setFormula`` and ``setString``.
    """
    if kind == "formula" or (data_text and kind == "forced_text"):
        return
    cell = sheet.getCellByPosition(col, row)
    if isinstance(val, (int, float)):
        cell.setValue(float(val))
    else:
        cell.setString(str(val))


def range_has_locked_cell(cell_range: Any) -> bool:
    """True when any distinct format group in *cell_range* is protected by CellProtection.

    Matches ``ScAttrArray::HasAttrib_Impl`` (``sc/source/core/data/attarray.cxx:1300``),
    which tests ``GetProtection() || GetHideCell()`` (``IsLocked`` or ``IsHidden``)
    and ignores ``IsFormulaHidden``.
    """
    groups = cell_range.getUniqueCellFormatRanges()
    for idx in range(groups.getCount()):
        prot = groups.getByIndex(idx).getPropertyValue("CellProtection")
        if prot.IsLocked or prot.IsHidden:
            return True
    return False


def check_editable(doc: Any, *, cell_range: Any = None, allow_unlocked: bool = True) -> None:
    """Refuse writes to a read-only workbook or protected cells on a protected sheet.

    Calc's ``setDataArray`` raises an empty ``RuntimeException``, cell-by-cell
    ``setString``/``setValue`` overwrites locked cells, and ``clearContents``,
    ``copyRange``, ``replaceAll``, and cell-property sets silently no-op
    (``sc/source/ui/unoobj/cellsuno.cxx``); column/row sizes are the exception
    (``ScDocFunc::SetWidthOrHeight``, ``sc/source/ui/docshell/docfunc.cxx:3731``).
    Unlocked cells on a protected sheet stay writable unless *allow_unlocked* is
    ``False`` (for sheet-level operations such as ``ScDocFunc::ReplaceConditionalFormat``,
    ``sc/source/ui/docshell/docfunc.cxx:5732``, which checks ``IsTabProtected``).

    Two rarer protection sources are not exposed through UNO and are not
    reflected here: Excel "Allow Edit Ranges" without a password
    (``ScTableProtectionImpl::isBlockEditable``,
    ``sc/source/core/data/tabprotection.cxx:442``), which Calc permits but this
    check refuses, and conditional formats whose style overrides cell
    protection (``ScAttrArray::HasAttrib_Impl``,
    ``sc/source/core/data/attarray.cxx:1303-1331``).
    """
    if doc.isReadonly():
        raise CalcError(
            "This workbook is open read-only. Ask the user to choose Edit Document first.",
            code="READ_ONLY",
        )
    if cell_range is not None:
        target_sheet = cell_range.getSpreadsheet()
        if target_sheet.isProtected() and (not allow_unlocked or range_has_locked_cell(cell_range)):
            name = target_sheet.getName()
            detail = f" and the target range {cell_range.AbsoluteName} has locked cells" if allow_unlocked else ""
            raise CalcError(
                f"Sheet '{name}' is protected{detail}. "
                "Ask the user before unprotecting it with sheet_protect.",
                code="CELLS_PROTECTED",
            )


def not_editable_user_text(exc: BaseException) -> str | None:
    """Return dialog text when *exc* is a ``check_editable`` refusal, else None.

    The ``check_editable`` messages are written for the model and name an agent tool.
    Writer table locks also use CELLS_PROTECTED, so the exception type is checked too.
    """
    if not isinstance(exc, CalcError):
        return None
    if exc.code == "READ_ONLY":
        return _("This workbook is open read-only. Choose Edit Document, then try again.")
    if exc.code == "CELLS_PROTECTED":
        return _("The sheet is protected and the target cells are locked. Use unlocked cells, or turn off Tools > Protect Sheet, then try again.")
    return None


def not_editable_reason(doc: Any, *, cell_range: Any = None) -> str | None:
    """Return user-facing refusal text when *doc* or *cell_range* is not editable, else None."""
    try:
        check_editable(doc, cell_range=cell_range)
    except CalcError as exc:
        msg = not_editable_user_text(exc)
        if msg is not None:
            return msg
        raise
    return None


def _number_format_keys(sheet: Any, start: tuple[int, int], end: tuple[int, int]) -> dict[tuple[int, int], int]:
    """Prior NumberFormat key of every cell in the inclusive box, one read per format group.

    getUniqueCellFormatRanges walks the box natively and returns one SheetCellRanges per
    distinct cell pattern, so a uniform column costs three UNO calls instead of two per cell.
    Cells in a group share one pattern, so the group's NumberFormat is each cell's key.
    """
    keys: dict[tuple[int, int], int] = {}
    groups = sheet.getCellRangeByPosition(start[0], start[1], end[0], end[1]).getUniqueCellFormatRanges()
    for idx in range(groups.getCount()):
        group = groups.getByIndex(idx)
        key = int(group.getPropertyValue("NumberFormat"))
        for addr in group.getRangeAddresses():
            for row in range(addr.StartRow, addr.EndRow + 1):
                for col in range(addr.StartColumn, addr.EndColumn + 1):
                    keys[(col, row)] = key
    return keys


def _cached_number_format_type(formats: Any, key: int, cache: dict[int, int]) -> int:
    cached = cache.get(key)
    if cached is None:
        cached = int(formats.getByKey(key).getPropertyValue("Type"))
        cache[key] = cached
    return cached


def format_is_logical(formats: Any, key: int, cache: dict[int, int] | None = None) -> bool:
    """True when *key* is a LOGICAL / BOOLEAN number format."""
    types = cache if cache is not None else {}
    return bool(_cached_number_format_type(formats, int(key), types) & _NUMBER_FORMAT_LOGICAL)


def _format_is_general(formats: Any, key: int, cache: dict[int, int] | None = None) -> bool:
    """True when *key* is Calc's General format.

    General is the NUMBER format whose index is a multiple of
    ``SV_COUNTRY_LANGUAGE_OFFSET`` (``include/svl/zforlist.hxx:39``;
    ``sc/source/ui/view/formatsh.cxx:1869-1871``). The format code ``0``
    is NUMBER too but is not General, so a boolean write leaves it alone.
    """
    key = int(key)
    if key % _SV_COUNTRY_LANGUAGE_OFFSET != 0:
        return False
    types = cache if cache is not None else {}
    fmt_type = _cached_number_format_type(formats, key, types)
    return (fmt_type & ~_NUMBER_FORMAT_DEFINED) == _NUMBER_FORMAT_NUMBER


def _occupied_cells(
    sheet: Any,
    left: int,
    top: int,
    right: int,
    bottom: int,
    *,
    skip: Sequence[tuple[int, int, int, int]] = (),
) -> list[tuple[int, int]]:
    """Return ``(col, row)`` coordinates of non-empty cells in the inclusive box."""
    formulas = sheet.getCellRangeByPosition(left, top, right, bottom).getFormulaArray()
    return [
        (left + c, top + r)
        for r, row in enumerate(formulas)
        for c, text in enumerate(row)
        if text and not any(b[0] <= left + c <= b[2] and b[1] <= top + r <= b[3] for b in skip)
    ]


def refuse_occupied_cells(sheet: Any, left: int, top: int, right: int, bottom: int, *, skip: Sequence[tuple[int, int, int, int]] = ()) -> None:
    """Raise CalcError when a cell in the inclusive box holds a value, text or formula.

    The box is read once with getFormulaArray. Calc builds each entry with the
    same input-string helper as XCell.getFormula (sc/source/ui/unoobj/cellsuno.cxx,
    lcl_GetInputString, shared by ScCellRangeObj::getFormulaArray and
    ScCellObj::GetInputString_Impl), so an entry is "" exactly when the cell is
    empty; a cell with only a comment or a format counts as empty. Cells inside
    a *skip* box (left, top, right, bottom) are not checked: the array formula
    being replaced and the formula's own origin. Nothing has been written when
    this raises, so the caller can refuse cleanly.
    """
    occupied = _occupied_cells(sheet, left, top, right, bottom, skip=skip)
    if occupied:
        needed = format_range(left, top, right, bottom, collapse_single=True)
        first_c, first_r = occupied[0]
        raise CalcError(
            "The result needs %s, but %d cell(s) there are not empty (first: %s). Nothing was written; clear them or start elsewhere."
            % (needed, len(occupied), format_address(first_c, first_r)),
            code="SPILL_BLOCKED",
            details={
                "needed_range": needed,
                "blocking_cells": [format_address(c, r) for c, r in occupied[:_MAX_REPORTED_CELLS]],
                "blocking_count": len(occupied),
            },
        )


# 525 is #NAME? (unknown function). 522 is a circular reference. 533 is FormulaError::NestedArray,
# which an empty FILTER pushes (sc/source/core/tool/interpr1.cxx). Other codes get no hint because
# they are the formula's own errors.
_ARRAY_ERROR_HINTS: dict[int, str] = {
    522: " — circular reference, e.g. the formula reads a cell it would fill",
    525: " — unknown function name (this LibreOffice may lack TAKE/VSTACK etc.)",
    533: " — e.g. FILTER with no matching row gives #CALC!",
}


def _squeeze_clip(text: str, limit: int = 400) -> str:
    """Collapse whitespace and clip *text* for tool messages."""
    return " ".join(text.split())[:limit]


def _latest_py_diagnostic(doc: Any, parts: PyFormula | None) -> DiagnosticEntry | None:
    if parts is None or parts.code_is_ref:
        return None
    return best_effort(
        lambda: get_diagnostics_store().latest_for_code(diagnostics_workbook_key(doc), parts.code),
        "lookup py diagnostics",
    )


def _py_run_detail(doc: Any, parts: PyFormula | None, prior: DiagnosticEntry | None) -> str:
    """Return the =PY run's new error text from diagnostics, or empty string."""
    # The cell itself can only show Err:519 or #SPILL!. The add-in records a
    # new entry in the diagnostics store on every failed run; comparing
    # identity against the entry present before the write ignores older runs
    # without relying on wall-clock timestamps.
    latest = _latest_py_diagnostic(doc, parts)
    if latest is None or latest is prior or not latest.is_error:
        return ""
    return f" ({_squeeze_clip(latest.message)})"


def _raise_if_array_failed(
    doc: Any,
    cell: Any,
    parts: PyFormula | None,
    prior: DiagnosticEntry | None,
) -> None:
    """Raise CalcError when an array cell shows a Calc error or =PY failure text."""
    err = int(cell.Error)
    shown = cell.getString()
    if err:
        detail = _py_run_detail(doc, parts, prior)
        # A =PY cell shows 525 when the Python result is #NAME?, so the function name is not at fault.
        hint = "" if err == 525 and parts is not None else _ARRAY_ERROR_HINTS.get(err, "")
        raise CalcError("The formula returns an error (%s, code %d)%s." % (shown or "error", err, detail or hint))
    if parts is not None and is_failed_run_text(shown):
        raise CalcError(f"=PY returned an error message instead of a result: {_squeeze_clip(shown)}")


def _free_block_right_of(
    sheet: Any,
    sheet_name: str,
    arg: str,
    args: list[str],
    rows: int = 1,
    cols: int = 1,
) -> str | None:
    """Find the first free (rows x cols) block right of *arg* on its top row, or None."""
    if rows * cols > MAX_ARRAY_CELLS:
        return None
    local = local_a1(arg)
    if not local:
        return None
    try:
        (c0, r0), (c1, r1) = parse_range_string(local)
    except (TypeError, ValueError):
        return None
    top = min(r0, r1)
    bottom = max(r0, r1)
    if top + rows - 1 > MAX_ROW:
        return None
    right = max(c0, c1)
    scan_end = min(MAX_COL - cols + 1, right + _PY_PLACEMENT_SCAN_COLS)
    # Check occupancy over the data's full height too because the result usually matches it, leaving room for a spill.
    check_bottom = max(bottom, top + rows - 1)
    # A one-column read of tall data is cheap; only a wide block multiplies the data's height.
    if cols > 1 and cols * (check_bottom - top + 1) > MAX_ARRAY_CELLS:
        return None
    for col in range(right + 1, scan_end + 1):
        box = (col, top, col + cols - 1, top + rows - 1)
        if any(arg_overlaps_box(other, box, sheet_name=sheet_name) for other in args):
            continue
        if not _occupied_cells(sheet, col, top, col + cols - 1, check_bottom):
            return qualify_a1(sheet_name, format_range(*box, collapse_single=True))
    return None


def _refuse_circular_py(
    sheet: Any,
    sheet_name: str,
    formula: str,
    parts: PyFormula,
    start: tuple[int, int],
    end: tuple[int, int],
    *,
    suggest: bool,
    array: bool = False,
) -> None:
    """Refuse writing a =PY formula onto cells covered by its own data argument."""
    args = parts.data_args()
    box = (start[0], start[1], end[0], end[1])
    target = format_range(*box, collapse_single=True)
    rows = end[1] - start[1] + 1
    cols = end[0] - start[0] + 1
    for arg in args:
        if arg_overlaps_box(arg, box, sheet_name=sheet_name):
            dest = _free_block_right_of(sheet, sheet_name, arg, args, rows, cols) if suggest else None
            details: dict[str, Any] = {"data_range": arg}
            if dest:
                details["suggested_call"] = suggest_call(
                    "write_range",
                    range=[dest],
                    values=formula,
                    **({"array": True} if array else {}),
                )
            relation = f"includes {target} itself" if start == end else f"overlaps {target}"
            raise CalcError(
                f"=PY in {target} reads {arg}, which {relation}, "
                "so Calc would show an error and the value there would be lost. "
                f"Nothing was written; put the formula in an empty cell outside the data"
                f"{', e.g. ' + dest if dest else ''}.",
                code="PY_CIRCULAR",
                details=details,
            )


def parse_json_array_string(s: str) -> list[Any] | None:
    """Return the list when *s* is a JSON array string (semicolons outside quotes read as commas), else None.

    A model often sends the array as a JSON string, sometimes with Calc-style
    semicolons (e.g. ``'["Name"; "Category"; "Value"]'``).
    """
    s_strip = s.strip()
    if not s_strip:
        return None

    if s_strip.startswith("["):
        # Replace semicolons NOT inside double quotes with commas.
        normalized_list = []
        in_quotes = False
        escaped = False
        for char in s_strip:
            if char == '"' and not escaped:
                in_quotes = not in_quotes
            if char == ";" and not in_quotes:
                normalized_list.append(",")
            else:
                normalized_list.append(char)
            if char == "\\" and not escaped:
                escaped = True
            else:
                escaped = False

        normalized = "".join(normalized_list)
        data = safe_json_loads(normalized)
        if isinstance(data, list):
            return data

    return None


def delimited_text_message(range_name: str, s: str, *, single_cell: bool) -> str | None:
    """Return the refusal text when a plain string would be ambiguous as one value, else None."""
    # A plain string is one cell value. A model that sends a whole table as one
    # delimited string would otherwise see that text land in one cell, or repeated
    # across the range, with status: ok. The refusal tells it to send the 2-D array.
    # One-line text into one cell stays literal, because commas and semicolons are
    # normal in prose. Strings starting with '=' are exempt (e.g. =PY code with
    # line breaks, or formulas using ';').
    s_strip = s.strip()
    if not s_strip or s_strip.startswith("=") or is_array_formula_text(s_strip):
        return None
    if "\n" in s:
        return (
            f'values for {range_name} is one text string with line breaks, and a string is written as one value. '
            'To write rows, send a 2-D array with one inner array per row, e.g. [["Name", "Age"], ["Ann", 30]]; '
            'the range may be just its top-left cell. To keep line breaks inside one cell, send [["line 1\\nline 2"]].'
        )
    if not single_cell and ("," in s or ";" in s):
        return (
            f'values for {range_name} is one text string containing , or ;, and a string is written as one value, '
            'not split into cells. To write one value per cell, send a 2-D array with one inner array per row, '
            'e.g. [["Name", "Age", "Salary"]] for a 1×3 range. To repeat the same text in every cell, send it once '
            'per cell in the 2-D array.'
        )
    return None


# ── Manipulator ────────────────────────────────────────────────────────


class _WriteErrors:
    """Translate unexpected UNO write failures into ``CalcError`` without masking disposal.

    Implemented as a class rather than ``@contextmanager`` so a UNO exception
    from the block reaches the caller unchanged (see
    ``plugin.doc.compound_undo.UndoStepOrRollback``).
    """

    _manipulator: CellManipulator
    _range_str: str

    def __init__(self, manipulator: CellManipulator, range_str: str) -> None:
        self._manipulator = manipulator
        self._range_str = range_str

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        # A refusal (CalcError) or a bridge error such as a missing sheet
        # (UnoObjectError) keeps its own code and details, and disposal
        # passes through so execute_safe maps it to DOCUMENT_DISPOSED; only
        # unexpected LibreOffice errors get the array probe and CalcError text.
        if exc is None or not isinstance(exc, Exception) or isinstance(exc, WriterAgentException) or is_disposal(exc):
            return None
        try:
            _cell_range, addr, sheet = self._manipulator._resolve_range_sheet(self._range_str)
            self._manipulator.raise_if_intersects_array(
                sheet, addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow, allow_contained=False
            )
        except CalcError:
            raise
        except Exception:
            log.debug("array-formula intersection probe failed for %s", self._range_str, exc_info=True)

        # UNO often yields str(e) == ""; keep a usable message for the agent.
        msg = str(exc) or getattr(exc, "Message", None) or type(exc).__name__
        log.exception("Range formula write failed for %s", self._range_str)
        raise CalcError(msg) from exc


def filtered_copy_note(filtered: int, *, cleared_first_row: bool = False) -> str:
    """Suffix explaining rows omitted by an active filter during ``copyRange``."""
    note = (
        f" {filtered} row(s) left out because a filter hides them; "
        "call sheet_clear_filter on the whole filtered table (header row included) first to copy all rows."
    )
    if cleared_first_row:
        # ScDocument::GetClipArea (sc/source/core/data/document.cxx) returns at
        # least one row, so copyRange blanks the first destination row even when
        # no source rows arrive.
        note += " The first destination row was cleared."
    return note


def count_filtered_rows(source_obj: Any, source_ra: Any) -> int:
    start_row = int(source_ra.StartRow)
    end_row = int(source_ra.EndRow)
    # queryVisibleCells() omits rows hidden by either a filter or manual hide
    # (sc/source/ui/unoobj/cellsuno.cxx:ScCellRangesBase::queryVisibleCells), so
    # check IsFiltered only in the gaps between the unique visible row spans.
    spans = sorted({(int(a.StartRow), int(a.EndRow)) for a in source_obj.queryVisibleCells().getRangeAddresses()})
    sheet_rows: Any = None
    filtered = 0
    next_row = start_row
    for span_start, span_end in [*spans, (end_row + 1, end_row + 1)]:
        if next_row < span_start:
            if sheet_rows is None:
                sheet_rows = source_obj.getSpreadsheet().getRows()
            filtered += sum(1 for row_idx in range(next_row, span_start) if sheet_rows.getByIndex(row_idx).IsFiltered)
        next_row = max(next_row, span_end + 1)
    return filtered


def _edit_char_props(
    *,
    bold: bool | None,
    italic: bool | None,
    font_color: int | None,
    font_size: float | None,
) -> list[tuple[str, Any]]:
    """Character properties ``set_style`` asked for, including Asian and complex-script variants."""
    props: list[tuple[str, Any]] = []
    if bold is not None:
        weight = FontWeight.BOLD if bold else FontWeight.NORMAL
        props.extend((name, weight) for name in ("CharWeight", "CharWeightAsian", "CharWeightComplex"))
    if italic is not None:
        posture = ITALIC if italic else NONE
        props.extend((name, posture) for name in ("CharPosture", "CharPostureAsian", "CharPostureComplex"))
    if font_color is not None:
        props.append(("CharColor", font_color))
    if font_size is not None:
        props.extend((name, font_size) for name in ("CharHeight", "CharHeightAsian", "CharHeightComplex"))
    return props


def _direct_requested_char_names(cell: Any, names: Sequence[str]) -> tuple[str, ...]:
    """Names in *names* that at least one text portion of *cell* holds as DIRECT_VALUE.

    Painting a requested property that no run holds would stamp it onto every
    run, so a later conditional format could no longer change that look.
    """
    found: set[str] = set()
    paragraphs = cell.createEnumeration()
    while enum_has_more(paragraphs):
        portions = paragraphs.nextElement().createEnumeration()
        while enum_has_more(portions):
            portion = portions.nextElement()
            for name, state in zip(names, portion.getPropertyStates(tuple(names))):
                if state.value == "DIRECT_VALUE":
                    found.add(name)
    return tuple(name for name in names if name in found)


class CellManipulator:
    """Manages data writing and style application to cells."""

    bridge: CalcBridge

    def __init__(self, bridge: CalcBridge) -> None:
        self.bridge = bridge
        self._dialects: FormulaDialects | None = None

    @property
    def dialects(self) -> FormulaDialects:
        if self._dialects is None:
            self._dialects = FormulaDialects(self.bridge.doc)
        return self._dialects

    def _resolve_range_sheet(self, range_str: str) -> tuple[Any, Any, Any]:
        cell_range = self.bridge.resolve_range_or_address(range_str)
        # A cell and a range both expose getRangeAddress (ScCellObj derives from
        # ScCellRangeObj, sc/inc/cellsuno.hxx).
        addr = cell_range.getRangeAddress()
        return cell_range, addr, self.bridge.doc.getSheets().getByIndex(addr.Sheet)

    # ── Internal helpers ───────────────────────────────────────────────

    def _intersecting_array(
        self,
        sheet: Any,
        start_col: int,
        start_row: int,
        end_col: int | None,
        end_row: int | None,
        allow_contained: bool = False,
        *,
        changed: set[tuple[int, int]] | None = None,
    ) -> tuple[str, str] | None:
        """Return ``(cell_name, array_range)`` if the range intersects an array formula, else None.

        Passing ``None`` for *end_col* or *end_row* extends that bound to the end of the used area.
        When *allow_contained* is True, an array formula completely inside the range is allowed
        (e.g. clearing or replacing a large block). When *changed* is given, only cells in
        *changed* are probed and an array is allowed only when every cell of the array is in
        *changed* — keeping some cells unchanged while editing others still refuses.
        """
        cursor = sheet.createCursor()
        cursor.gotoEndOfUsedArea(False)
        used = cursor.getRangeAddress()

        c1 = used.EndColumn if end_col is None else min(end_col, used.EndColumn)
        r1 = used.EndRow if end_row is None else min(end_row, used.EndRow)

        if start_col > c1 or start_row > r1:
            return None

        # Only formula cells can belong to an array, so probe just those instead of every cell: a big clear stays cheap.
        formula_ranges = sheet.getCellRangeByPosition(start_col, start_row, c1, r1).queryContentCells(CELL_FLAG_FORMULA)
        covered: set[tuple[int, int]] = set()
        for fa in formula_ranges.getRangeAddresses():
            texts = sheet.getCellRangeByPosition(fa.StartColumn, fa.StartRow, fa.EndColumn, fa.EndRow).getFormulaArray()
            for r in range(fa.StartRow, fa.EndRow + 1):
                row_texts = texts[r - fa.StartRow]
                for c in range(fa.StartColumn, fa.EndColumn + 1):
                    if changed is not None and (c, r) not in changed:
                        continue
                    if (c, r) in covered:
                        continue
                    if not row_texts[c - fa.StartColumn].startswith("{="):
                        continue
                    existing = self._array_block(sheet, c, r)
                    if not existing:
                        continue
                    ec0, er0, ec1, er1 = (
                        existing.StartColumn,
                        existing.StartRow,
                        existing.EndColumn,
                        existing.EndRow,
                    )
                    if changed is not None:
                        allowed = all(
                            (ec, er) in changed
                            for er in range(er0, er1 + 1)
                            for ec in range(ec0, ec1 + 1)
                        )
                    else:
                        allowed = (
                            allow_contained
                            and ec0 >= start_col
                            and ec1 <= c1
                            and er0 >= start_row
                            and er1 <= r1
                        )
                    if allowed:
                        covered.update(
                            (ec, er)
                            for er in range(er0, er1 + 1)
                            for ec in range(ec0, ec1 + 1)
                        )
                        continue

                    return format_address(c, r), format_range(ec0, er0, ec1, er1)
        return None

    def raise_if_intersects_array(
        self,
        sheet: Any,
        start_col: int,
        start_row: int,
        end_col: int,
        end_row: int,
        allow_contained: bool = False,
        *,
        changed: set[tuple[int, int]] | None = None,
    ) -> None:
        """Raise CalcError if the range intersects an array formula."""
        hit = self._intersecting_array(
            sheet, start_col, start_row, end_col, end_row, allow_contained=allow_contained, changed=changed
        )
        if hit is not None:
            cell_name, arr_name = hit
            raise CalcError(f"{cell_name} is part of array {arr_name}; edit or clear the whole array.", code="INVALID_PARAM")

    def _apply_borders(self, obj: Any, mode: str, color: int) -> None:
        """Apply or clear borders on a cell or range using ``TableBorder2``."""
        # Per-side TopBorder2/BottomBorder2/LeftBorder2/RightBorder2 on a range boxes every cell
        # (cellsuno.cxx comment above lcl_GetCellsPropertySet), whereas TableBorder2 separates the
        # outer frame from inner grid lines (ScHelperFunctions::FillBoxItems). Setting Is*LineValid=True
        # with an empty BorderLine2 removes that line, but on LibreOffice 26.8.3 Undo of TableBorder2
        # does not bring back removed lines. Resetting TopBorder2 first calls ClearItems on ATTR_BORDER
        # (sc/source/ui/unoobj/cellsuno.cxx:1814-1843), whose undo restores the prior borders.
        line = uno.createUnoStruct(
            "com.sun.star.table.BorderLine2",
            Color=color,
            OuterLineWidth=_BORDER_LINE_WIDTH,
            LineStyle=BorderLineStyle.SOLID,
        )
        empty = uno.createUnoStruct("com.sun.star.table.BorderLine2")
        outer = line if mode in ("all", "outline") else empty
        inner = line if mode in ("all", "inner") else empty
        tb = uno.createUnoStruct(
            "com.sun.star.table.TableBorder2",
            TopLine=outer,
            BottomLine=outer,
            LeftLine=outer,
            RightLine=outer,
            HorizontalLine=inner,
            VerticalLine=inner,
            IsTopLineValid=True,
            IsBottomLineValid=True,
            IsLeftLineValid=True,
            IsRightLineValid=True,
            IsHorizontalLineValid=True,
            IsVerticalLineValid=True,
        )
        obj.setPropertyToDefault("TopBorder2")
        obj.setPropertyValue("TableBorder2", tb)

    # ── Style operations ───────────────────────────────────────────────

    def set_cell_style(
        self,
        address_or_range: str,
        bold: bool | None = None,
        italic: bool | None = None,
        bg_color: int | None = None,
        font_color: int | None = None,
        font_size: float | None = None,
        h_align: str | None = None,
        v_align: str | None = None,
        wrap_text: bool | None = None,
        border_color: int | None = None,
        border_mode: str | None = None,
        number_format_key: int | None = None,
        column_width: int | None = None,
        row_height: int | None = None,
        autofit: str | None = None,
    ) -> None:
        """Apply style and layout to a cell or range.

        Args:
            address_or_range: Cell address, range, or named range (e.g. "A1", "A1:D10", or "Totals").
            bold: Bold flag.
            italic: Italic flag.
            bg_color: Background colour (RGB int).
            font_color: Font colour (RGB int).
            font_size: Font size (points).
            h_align: Horizontal alignment ("left", "center", "right", "justify").
            v_align: Vertical alignment ("top", "center", "bottom").
            wrap_text: Wrap text flag.
            border_color: Border colour (RGB int).
            border_mode: Border mode ("all", "outline", "inner", "none").
            number_format_key: Resolved Calc NumberFormat key.
            column_width: Column width in 1/100 mm.
            row_height: Row height in 1/100 mm.
            autofit: Autofit mode ("columns", "rows", "both").
        """
        target = self.bridge.resolve_range_or_address(address_or_range)
        # Cell properties do not change hard run attributes
        # (ScDocFunc::ApplyAttributes passes nullptr for ScEditDataArray,
        # sc/source/ui/docshell/docfunc.cxx:1530). Paint those runs first:
        # ScDocFunc::PutData can move the runs' shared look onto the cell
        # (sc/source/ui/docshell/docfunc.cxx:1266-1279), so the requested
        # cell values must be written last.
        self._apply_char_style_to_hard_formatted_text(
            target, bold=bold, italic=italic, font_color=font_color, font_size=font_size
        )
        if bold is not None:
            target.setPropertyValue("CharWeight", FontWeight.BOLD if bold else FontWeight.NORMAL)
        if italic is not None:
            target.setPropertyValue("CharPosture", ITALIC if italic else NONE)
        if bg_color is not None:
            target.setPropertyValue("CellBackColor", bg_color)
            clear_complex_color(target, "CellBackgroundComplexColor", doc=self.bridge.doc)
        if font_color is not None:
            target.setPropertyValue("CharColor", font_color)
            clear_complex_color(target, "CharComplexColor", doc=self.bridge.doc)
        if font_size is not None:
            target.setPropertyValue("CharHeight", font_size)
        if h_align is not None:
            align_map: dict[str, Any] = {"left": LEFT, "center": CENTER, "right": RIGHT, "justify": BLOCK, "standard": STANDARD}
            if h_align.lower() in align_map:
                target.setPropertyValue("HoriJustify", align_map[h_align.lower()])
        if v_align is not None:
            vert = _VERT_JUSTIFY.get(v_align.lower())
            if vert is not None:
                target.setPropertyValue("VertJustify", vert)
        if wrap_text is not None:
            target.setPropertyValue("IsTextWrapped", wrap_text)
        if border_mode is not None:
            self._apply_borders(target, border_mode, 0 if border_color is None else border_color)
        if number_format_key is not None:
            target.setPropertyValue("NumberFormat", number_format_key)
        # Apply layout last so autofit measures the final font, wrap, and number format.
        # Setting Width/Height or OptimalWidth/OptimalHeight on the column/row collection
        # records an undo step; OptimalWidth=False has no effect (docuno.cxx
        # ScTableColumnsObj::setPropertyValue).
        if column_width is not None:
            target.getColumns().setPropertyValue("Width", column_width)
        elif autofit in ("columns", "both"):
            target.getColumns().setPropertyValue("OptimalWidth", True)
        if row_height is not None:
            target.getRows().setPropertyValue("Height", row_height)
        elif autofit in ("rows", "both"):
            target.getRows().setPropertyValue("OptimalHeight", True)
        log.info("%s style updated.", address_or_range.upper())

    def _apply_char_style_to_hard_formatted_text(
        self,
        target: Any,
        *,
        bold: bool | None,
        italic: bool | None,
        font_color: int | None,
        font_size: float | None,
    ) -> None:
        """Write requested character properties onto text parts that have their own formatting.

        ``insert_html`` stamps direct colour, size, weight and posture on every
        run, so those runs keep the old look after the cell properties change.
        A cursor over the whole cell text updates every part and leaves
        unmentioned attributes (a bold word stays bold when only colour is set).
        """
        cursor_props = _edit_char_props(bold=bold, italic=italic, font_color=font_color, font_size=font_size)
        if not cursor_props:
            return
        requested = dict(cursor_props)
        names = tuple(requested)
        sheets = self.bridge.doc.getSheets()
        # FORMATTED (512) matches CELLTYPE_EDIT only: cells with hard-formatted
        # runs or more than one paragraph. STRING (4) also returns every plain
        # text cell (ScCellRangesBase::queryContentCells,
        # sc/source/ui/unoobj/cellsuno.cxx:3409-3411).
        for addr in target.queryContentCells(_CELL_FLAG_FORMATTED).getRangeAddresses():
            sheet = sheets.getByIndex(int(addr.Sheet))
            for row in range(int(addr.StartRow), int(addr.EndRow) + 1):
                for col in range(int(addr.StartColumn), int(addr.EndColumn) + 1):
                    cell = sheet.getCellByPosition(col, row)
                    direct = _direct_requested_char_names(cell, names)
                    if not direct:
                        continue
                    cursor = cell.createTextCursor()
                    cursor.gotoStart(False)
                    cursor.gotoEnd(True)
                    for name in direct:
                        cursor.setPropertyValue(name, requested[name])
                    if "CharColor" in direct:
                        clear_complex_color(cursor, "CharComplexColor", doc=self.bridge.doc)

    def number_format_key(self, format_str: str) -> int:
        """Resolve a preset name or en-US format code to a document NumberFormat key."""
        doc = self.bridge.doc
        formats = doc.getNumberFormats()
        locale = resolve_document_locale(doc)
        preset = _NUMBER_FORMAT_PRESETS.get(format_str.strip().lower())
        if preset is not None:
            # Presets match LibreOffice's toolbar buttons (viewfunc.cxx ScViewFunc::SetNumberFormat);
            # getFormatIndex currency indices return legacy DM/F codes. "general" is a preset
            # because addNewConverted("General") throws when General is key 0 (numfmuno.cxx).
            return int(formats.getStandardFormat(preset, locale))
        en_us = uno.createUnoStruct("com.sun.star.lang.Locale", Language="en", Country="US", Variant="")
        try:
            # Format codes are parsed as en-US and converted to the document locale (matching oox
            # numberformatsbuffer.cxx lclCreateFormat) so "#,##0.00" is not garbled in e.g. de-DE.
            return int(formats.addNewConverted(format_str, en_us, locale))
        except MalformedNumberFormatException:
            raise CalcError(
                f"Invalid number_format {format_str!r}: use currency, percent, general, or an en-US code such as '#,##0.00'.",
                code="INVALID_PARAM",
            ) from None

    # ── Range operations ───────────────────────────────────────────────

    def clear_range(self, range_str: str) -> tuple[Any, Any]:
        """Clear all content in a cell range.

        Args:
            range_str: Cell range (e.g. "A1:D10").

        Returns:
            The sheet and range address of the cleared cells.
        """
        cell_range, addr, sheet = self._resolve_range_sheet(range_str)
        # clearContents on part of an array formula silently does nothing, so
        # refuse with a clear message unless the range covers the whole array.
        self.raise_if_intersects_array(sheet, addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow, allow_contained=True)
        cell_range.clearContents(CELL_CONTENT_FLAGS)
        log.info("Range %s cleared.", range_str.upper())
        return sheet, addr

    def merge_cells(self, range_str: str, center: bool = True, *, unmerge: bool = False) -> MergeOutcome:
        """Merge or unmerge a cell range.

        Args:
            range_str: Cell range to merge (e.g. "A1:D1").
            center: Centre content after merging.
            unmerge: When true, split the range instead of merging (center is skipped).
        """
        cell_range = self.bridge.resolve_range_or_address(range_str)
        addr = cell_range.getRangeAddress()
        sc, sr, ec, er = int(addr.StartColumn), int(addr.StartRow), int(addr.EndColumn), int(addr.EndRow)
        sheet = cell_range.getSpreadsheet()
        warning = _pivot_write_warning(sheet, sc, sr, ec, er)
        warnings = (warning,) if warning is not None else ()
        if unmerge:
            # merge(False) splits the range, so unmerge=True passes False.
            cell_range.merge(False)
            log.info("Range %s unmerged.", range_str.upper())
            return MergeOutcome(True, 0, [], warnings)

        if sc == ec and sr == er:
            raise CalcError(
                f"Cannot merge {range_str}: a merge needs at least two cells.",
                code="INVALID_PARAM",
            )
        occupied = _occupied_cells(sheet, sc, sr, ec, er, skip=[(sc, sr, sc, sr)])

        # ScCellRangeObj::merge (sc/source/ui/unoobj/cellsuno.cxx) passes bContents=false
        # to ScDocFunc::MergeCells (sc/source/ui/docshell/docfunc.cxx), so non-top-left
        # cells keep their content (hidden, still counted by formulas).
        cell_range.merge(True)

        # ScCellRangeObj::merge ignores the bool returned by ScDocFunc::MergeCells when
        # the range overlaps an existing merge or is protected, so check the resulting
        # merged area on the top-left cell. getIsMerged() is not used because it returns
        # True when the range merely contains a smaller merge.
        cur = sheet.createCursorByRange(sheet.getCellRangeByPosition(sc, sr, sc, sr))
        cur.collapseToMergedArea()
        merged_addr = cur.getRangeAddress()
        if (
            int(merged_addr.StartColumn),
            int(merged_addr.StartRow),
            int(merged_addr.EndColumn),
            int(merged_addr.EndRow),
        ) != (sc, sr, ec, er):
            return MergeOutcome(False, 0, [])

        log.info("Range %s merged.", range_str.upper())
        if center:
            cell_range.setPropertyValue("HoriJustify", CENTER)
            cell_range.setPropertyValue("VertJustify", _VERT_JUSTIFY["center"])

        sheet_name = str(sheet.getName())
        hidden_cells = [qualify_a1(sheet_name, format_address(c, r)) for c, r in occupied[:_MAX_REPORTED_CELLS]]
        return MergeOutcome(True, len(occupied), hidden_cells, warnings)

    def _sort_blocking_array(
        self,
        sheet: Any,
        formulas: Sequence[Sequence[str]],
        start_col: int,
        start_row: int,
    ) -> str | None:
        """A1 range of the first multi-cell array formula in *formulas*, or None.

        *formulas* is ``getFormulaArray`` of the sort data block, which already
        skips the header. A 1x1 array does not stop LibreOffice from sorting
        (``ScColumn::GetBlockMatrixEdges``, ``sc/source/core/data/column.cxx``).
        """
        for r_off, row in enumerate(formulas):
            for c_off, text in enumerate(row):
                if not text.startswith("{="):
                    continue
                block = self._array_block(sheet, start_col + c_off, start_row + r_off)
                if not block:
                    continue
                box = (
                    int(block.StartColumn),
                    int(block.StartRow),
                    int(block.EndColumn),
                    int(block.EndRow),
                )
                if box[0] == box[2] and box[1] == box[3]:
                    continue
                return format_range(*box)
        return None

    def plan_sort(self, range_str: str, keys: Sequence[SortKey]) -> SortPlan:
        """Resolve *range_str* and validate *keys* against its width before any sort runs."""
        cell_range = self.bridge.resolve_range_or_address(range_str)
        addr = cell_range.getRangeAddress()
        width = int(addr.EndColumn) - int(addr.StartColumn) + 1
        height = int(addr.EndRow) - int(addr.StartRow) + 1
        # The schema's minimum is not enforced and the tool cannot know the width, so both
        # bounds for every key are checked here before any undo group exists (a refusal must
        # not sort an earlier range or clear Redo).
        width_error = sort_keys_width_error(range_str, keys, width)
        if width_error is not None:
            raise CalcError(width_error, code="INVALID_PARAM")
        return SortPlan(range_str, cell_range, height, keys)

    def range_sort(self, plan: SortPlan, has_header: bool) -> SortOutcome:
        """Execute a ``SortPlan`` produced by ``plan_sort`` and report whether any row moved."""
        range_str, cell_range, height, keys = plan
        first_data_row = 1 if has_header else 0
        key_cols = list(dict.fromkeys(col for col, _unused in keys))
        addr = cell_range.getRangeAddress()
        sc, sr = int(addr.StartColumn), int(addr.StartRow)
        ec, er = int(addr.EndColumn), int(addr.EndRow)
        sheet_idx = int(addr.Sheet)
        sheet = cell_range.getSpreadsheet()
        data_top = sr + first_data_row
        data_rows = height - first_data_row

        def key_columns() -> tuple[tuple[Any, ...], ...]:
            # Only the key columns, data rows only. With fewer than two data rows
            # nothing can move, and getCellRangeByPosition raises when top > bottom.
            if data_rows < 2:
                return ()
            return tuple(
                tuple(cell_range.getCellRangeByPosition(col, first_data_row, col, height - 1).getDataArray())
                for col in key_cols
            )

        # Formulas are recorded before the sort: afterwards a total can become
        # #REF! and references() would no longer see the original area.
        before_formulas: Sequence[Sequence[str]] = ()
        has_formulas = False
        if data_rows >= 2:
            before_formulas = sheet.getCellRangeByPosition(sc, data_top, ec, er).getFormulaArray()
            has_formulas = any(
                _formula_text_for_refs(text) is not None for row in before_formulas for text in row
            )

        fields = []
        for col, asc in keys:
            sort_field = TableSortField()
            sort_field.Field = col
            sort_field.IsAscending = asc
            sort_field.IsCaseSensitive = False
            fields.append(sort_field)

        # Calc reads SortFields only as a typed []TableSortField sequence. PyUNO
        # turns a bare tuple into a []any, and Calc's extraction (cppu
        # _assignData, assign.hxx; ScSortDescriptor::FillSortParam, datauno.cxx)
        # rejects that without raising, so the sort would run with no key and
        # leave every row where it was while still returning success. Calc
        # accepts more than three keys because ScSortDescriptor::FillSortParam
        # (datauno.cxx) resizes maKeyState (tdf#105301), and it clears keys left
        # from an earlier sort on the sheet's DB range.
        sort_desc = list(cell_range.createSortDescriptor())
        for p in sort_desc:
            if p.Name == "SortFields":
                p.Value = uno_any("[]com.sun.star.table.TableSortField", tuple(fields))
            elif p.Name == "ContainsHeader":
                p.Value = has_header

        before = key_columns()
        # ScDBDocFunc::Sort (sc/source/ui/docshell/dbdocfun.cxx) refuses merged or
        # overlapped cells when mbCellFormats is true (the default in ScSortParam,
        # sc/source/core/data/sortparam.cxx). ScCellRangeObj::sort
        # (sc/source/ui/unoobj/cellsuno.cxx) passes bApi=true, so UNO sees no error.
        cell_range.sort(tuple(sort_desc))
        if key_columns() == before:
            # ScDBDocFunc::Sort (dbdocfun.cxx) starts the merged-cell check at
            # nStartRow, which skips the header row when bHasHeader is set.
            merge_top = data_top if data_rows >= 1 else sr
            merged = next(merged_areas(sheet, sc, merge_top, ec, er), None)
            if merged is not None:
                merged_a1 = format_range(*merged)
                log.info("Range %s: no rows moved; range has merged cells in %s.", range_str.upper(), merged_a1)
                return SortOutcome(
                    sort_merged_message(range_str, qualify_a1(str(sheet.getName()), merged_a1)),
                    [],
                )
            array_a1 = self._sort_blocking_array(sheet, before_formulas, sc, data_top)
            if array_a1 is not None:
                log.info("Range %s: no rows moved; range has array formula %s.", range_str.upper(), array_a1)
                return SortOutcome(
                    sort_array_message(range_str, qualify_a1(str(sheet.getName()), array_a1)),
                    [],
                )
            log.info("Range %s: key columns unchanged by the sort (keys=%s); no rows moved.", range_str.upper(), keys)
            message = sort_unchanged_message(range_str, keys)
            # LibreOffice sorts pivot output like ordinary cells
            # (ScDBDocFunc::Sort, sc/source/ui/docshell/dbdocfun.cxx has no pivot check).
            # The header row is not moved, so the overlap uses the same top as the merge check.
            pivot_hit = _pivot_overlapping_range(sheet, sc, merge_top, ec, er)
            if pivot_hit is not None:
                pivot_name, pivot_range = pivot_hit
                message += (
                    f" The range overlaps pivot table '{pivot_name}' ({pivot_range}); "
                    "pivot_table_refresh overwrites any reordering of it."
                )
            return SortOutcome(message, [])
        log.info("Range %s sorted with keys=%s.", range_str.upper(), keys)
        message = sort_done_message(range_str, keys)
        pivot_warnings: list[Diagnostic] = []
        # The header row stays put, so a pivot that only touches that row was not rearranged.
        pivot_hit = _pivot_overlapping_range(sheet, sc, data_top, ec, er)
        if pivot_hit is not None:
            pivot_name, pivot_range = pivot_hit
            pivot_warnings.append(
                {
                    "code": "PIVOT_TABLE_SORTED",
                    "message": (
                        f"Range {range_str} overlaps pivot table '{pivot_name}' ({pivot_range}). "
                        "The sort rearranged that block as ordinary cells; "
                        "pivot_table_refresh restores the pivot output."
                    ),
                }
            )
        if not has_formulas:
            return SortOutcome(message, pivot_warnings)
        after_formulas = sheet.getCellRangeByPosition(sc, data_top, ec, er).getFormulaArray()
        now = sort_cross_row_formula_cells(
            before_formulas,
            after_formulas,
            lambda text: self.dialects.references(text, sheet_idx),
            left=sc,
            top=data_top,
            right=ec,
            bottom=er,
        )
        if not now:
            return SortOutcome(message, pivot_warnings)
        sheet_name = str(sheet.getName())
        sample = [qualify_a1(sheet_name, format_address(c, r)) for c, r in now[:_MAX_REPORTED_CELLS]]
        warning = Diagnostic(
            code="SORT_CROSS_ROW_REFS",
            message=(
                f"{len(now)} formula cell(s) ({', '.join(sample)}) now read other rows than before. "
                "If a total row was in the range, undo and sort without the total row; "
                "if they read a column outside the range, undo and include that column; "
                "otherwise rewrite them for the new order."
            ),
        )
        return SortOutcome(message, [*pivot_warnings, warning])

    def _make_number_formatter(self, doc: Any) -> Any:
        """Attach a NumberFormatter to *doc* once per write invocation.

        Chat tools pass a Layer-A guarded document. ``attachNumberFormatsSupplier``
        is called on the formatter (not through the doc proxy), so the proxy is
        not auto-unwrapped — hand it the raw UNO supplier or attach fails with
        an often-empty UNO message and ISO writes never run.
        """
        uno_ctx = unwrap_uno(get_ctx())
        smgr = uno_ctx.getServiceManager()
        formatter = smgr.createInstanceWithContext("com.sun.star.util.NumberFormatter", uno_ctx)
        formatter.attachNumberFormatsSupplier(unwrap_uno(doc))
        return formatter

    def _classify_write_cell(
        self,
        value: Any,
        formatter: Any,
        std_key: Any,
        *,
        elapsed_key: int | None = None,
        data_text: bool = False,
    ) -> _CellWrite:
        """Classify one write input into data/formula/meta for the ISO write path."""
        if value is None or value == "":
            return _CellWrite("", "", "empty", None, None)

        # bool is a subclass of int; store 1.0/0.0, not the text "True"/"False".
        # input_category "boolean" tells commit to apply the LOGICAL format on General cells.
        if isinstance(value, bool):
            return _CellWrite(1.0 if value else 0.0, "", "number", "boolean", None)

        if isinstance(value, (int, float)):
            return _CellWrite(value, "", "number", None, None)

        if not isinstance(value, str):
            return _CellWrite(str(value), "", "text", None, None)

        if data_text and value.startswith(("=", "'")):
            return _CellWrite(value, "", "forced_text", None, None)

        if not data_text and is_array_formula_text(value):
            raise _braced_formula_error(value)

        if value.startswith("="):
            # Repair literal \n in model-written =PY() code before writing to Calc.
            return _CellWrite("", repair_py_code_newlines(value), "formula", None, None)

        # Leading apostrophe forces literal text and leaves @ — the @ text format is what we want; restoring the snapshot would undo it.
        if value.startswith("'"):
            return _CellWrite(value[1:], "", "forced_text", None, None)

        stripped = value.strip()
        # Duration is WriterAgent arithmetic; Calc's formatter does not parse PT….
        if match_iso_duration(stripped) and elapsed_key is not None:
            try:
                serial = duration_serial_from_iso(stripped)
            except Exception as e:
                if is_disposal(e):
                    raise
                log.debug("Duration convert failed for %r: %s", stripped, e)
                return _CellWrite(value, "", "text", None, None)
            return _CellWrite(float(serial), "", "temporal", "duration", int(elapsed_key))

        input_category = match_iso_temporal(stripped)
        if input_category is not None and formatter is not None:
            try:
                detected_key = formatter.detectNumberFormat(std_key, stripped)
                serial = formatter.convertStringToNumber(std_key, stripped)
                return _CellWrite(float(serial), "", "temporal", input_category, int(detected_key))
            except NotNumericException:
                return _CellWrite(value, "", "text", None, None)
            except Exception as e:
                if is_disposal(e):
                    raise
                log.debug("ISO convert failed for %r: %s", stripped, e)
                return _CellWrite(value, "", "text", None, None)

        try:
            num = float(value)
            return _CellWrite(num, "", "number", None, None)
        except ValueError:
            return _CellWrite(value, "", "text", None, None)

    def _find_column_temporal_templates(
        self,
        sheet: Any,
        columns_needing_templates: dict[int, str],
        scan_start_row: int,
        categories: NumberFormatCategories,
    ) -> dict[int, int]:
        """Find inherited NumberFormat keys by the upward scan that copies a column's existing number format.

        Args:
            sheet: The active sheet.
            columns_needing_templates: {col_index: input_category} for columns needing template.
            scan_start_row: Row index to start scanning upward from (exclusive).
            categories: Shared NumberFormatCategories reader for the document.

        Returns:
            {col_index: inherited_format_key} for columns where a template was found.

        Compatibility uses the stricter template check in ``is_compatible_temporal_template``:
        date does not inherit datetime; clock time skips elapsed FormatString templates.
        """
        column_templates: dict[int, int] = {}
        no_format: tuple[str | None, str | None] = (None, None)
        for col, input_category in columns_needing_templates.items():
            start_r = scan_start_row - 1
            min_r = max(0, scan_start_row - 100)
            for r in range(start_r, min_r - 1, -1):
                # An unreadable cell reads as key 0 and is skipped like a General cell.
                key = uno_read(lambda: int(sheet.getCellByPosition(col, r).getPropertyValue("NumberFormat")), 0)
                if key == 0:
                    continue
                cat, format_code = uno_read(lambda: categories.lookup(key), no_format)
                if is_compatible_temporal_template(input_category, cat, format_code):
                    column_templates[col] = key
                    break
        return column_templates

    def _apply_temporal_format_runs(self, sheet: Any, start: tuple[int, int], decisions: Any) -> None:
        """Apply detected NumberFormat keys with one NumberFormat write per coalesced rectangle.

        Resolves empty-cell bridging per row, finds horizontal apply runs, then
        vertically merges identical ``(c0, c1, key)`` spans before one range set
        per rectangle.
        """
        start_col, start_row = start
        rects = coalesce_temporal_apply_rects(decisions)
        for r0, r1, c0, c1, key in rects:
            target = sheet.getCellRangeByPosition(start_col + c0, start_row + r0, start_col + c1, start_row + r1)
            target.setPropertyValue("NumberFormat", int(key))

    def _set_number_formats(self, sheet: Any, cells: list[tuple[int, int, int]]) -> None:
        """Apply NumberFormat keys in batches, one SheetCellRanges write per distinct key.

        Used to record the ``@`` text format in the write's undo group before writing
        ordinary text or numeric/``=`` forced-text cells, to put snapshot keys back after
        a text commit (S29), and to switch General and BOOLEAN around number, formula,
        and boolean writes. Cells are grouped by key into one SheetCellRanges each so a
        3000-cell write is a few UNO calls, not two per cell.
        """
        if not cells:
            return

        sheet_index = sheet.getRangeAddress().Sheet
        by_key: dict[int, list[Any]] = {}
        for col, row, key in cells:
            addr = uno.createUnoStruct(
                "com.sun.star.table.CellRangeAddress",
                Sheet=sheet_index,
                StartColumn=col,
                EndColumn=col,
                StartRow=row,
                EndRow=row,
            )
            by_key.setdefault(key, []).append(addr)
        for key, addrs in by_key.items():
            ranges = self.bridge.doc.createInstance("com.sun.star.sheet.SheetCellRanges")
            ranges.addRangeAddresses(tuple(addrs), False)
            ranges.setPropertyValue("NumberFormat", key)

    def _probe_array_formula(
        self,
        sheet: Any,
        formula: str,
        start: tuple[int, int],
        end: tuple[int, int],
        premeasured_array_size: tuple[int, int] | None = None,
    ) -> tuple[int, int] | None:
        """Measure an array formula and check target occupancy without committing.

        We use a hidden undo context, not lock(), because Calc still records API edits while
        XUndoManager is locked. This merges the probe's temporary actions cleanly without leaving
        a phantom Ctrl+Z step.
        """
        doc = self.bridge.doc

        was_modified = doc.isModified()
        undo_mgr = doc.getUndoManager()

        was_possible = undo_mgr.isUndoPossible()
        hidden_context_entered = False
        try:
            undo_mgr.enterHiddenUndoContext()
            hidden_context_entered = True
        except EmptyUndoStackException:
            pass
        try:
            if premeasured_array_size is not None:
                measured_size: tuple[int, int] | None = premeasured_array_size
            else:
                measured_size = self._measure_array(sheet, formula, CellRect(*start, *end))
            self._write_array_formula(sheet, formula, start, end, measure_only=True, premeasured_array_size=measured_size)
            return measured_size
        finally:
            if hidden_context_entered:
                quiet_probe_cleanup(undo_mgr.leaveUndoContext, "leaveUndoContext")
            elif not was_possible:
                quiet_probe_cleanup(undo_mgr.clear, "clear")

            if not was_modified:
                quiet_probe_cleanup(lambda: doc.setModified(False), "setModified")

    def plan_writes(
        self,
        values: Sequence[Any],
        formatter: Any,
        std_key: Any,
        elapsed_key: int | None = None,
        *,
        data_text: bool = False,
        kept: Sequence[_CellWrite | None] | None = None,
    ) -> list[_CellWrite]:
        """Classify write inputs into data/formula/meta cell writes without UNO access."""
        if kept is None:
            return [
                self._classify_write_cell(
                    v,
                    formatter,
                    std_key,
                    elapsed_key=elapsed_key,
                    data_text=data_text,
                )
                for v in values
            ]
        return [
            keep
            if keep is not None
            else self._classify_write_cell(
                v,
                formatter,
                std_key,
                elapsed_key=elapsed_key,
                data_text=data_text,
            )
            for v, keep in zip(values, kept)
        ]

    def _kept_writes(
        self, sheet: Any, start: tuple[int, int], end: tuple[int, int], values: Sequence[Any], label: str
    ) -> list[_CellWrite | None]:
        """One entry per value: the placeholder write when the cell already holds it, else None."""
        num_cols = end[0] - start[0] + 1
        existing = CellInspector(self.bridge).read_cell_range(
            sheet.getCellRangeByPosition(start[0], start[1], end[0], end[1]),
            include_format_info=True,
            label=label,
        )
        return [
            _kept_write(cell_info) if _cell_unchanged(values[r_idx * num_cols + c_idx], cell_info) else None
            for r_idx, row_cells in enumerate(existing)
            for c_idx, cell_info in enumerate(row_cells)
        ]

    def _refuse_array_conflicts(
        self, sheet: Any, start: tuple[int, int], end: tuple[int, int], values: Sequence[Any], label: str
    ) -> None:
        """Refuse non-matching ``{=...}`` text and edits of part of an array while nothing has changed yet.

        ``commit`` repeats both checks because an earlier range of the same call may overlap this one.
        """
        formula_array = sheet.getCellRangeByPosition(start[0], start[1], end[0], end[1]).getFormulaArray()
        in_array = [
            isinstance(formula, str) and formula.startswith("{=") for row in formula_array for formula in row
        ]
        if not any(in_array) and not any(isinstance(v, str) and is_array_formula_text(v) for v in values):
            return
        num_cols = end[0] - start[0] + 1
        changed: set[tuple[int, int]] = set()
        for idx, keep in enumerate(self._kept_writes(sheet, start, end, values, label)):
            if keep is not None:
                continue
            value = values[idx]
            if isinstance(value, str) and is_array_formula_text(value):
                raise _braced_formula_error(value)
            if in_array[idx]:
                changed.add((start[0] + idx % num_cols, start[1] + idx // num_cols))
        if changed:
            self.raise_if_intersects_array(sheet, start[0], start[1], end[0], end[1], changed=changed)

    def _clear_existing_arrays(
        self,
        sheet: Any,
        start: tuple[int, int],
        end: tuple[int, int],
        formula_array: Any,
        changed_cells: Sequence[tuple[int, int, int, int]],
    ) -> None:
        """Validate and clear any existing array formulas covered by *changed_cells* in one batched call.

        Checks partial array overlaps before clearing because ``clearContents`` on an array's
        origin cell alone wipes the entire array in LibreOffice 26.8, and on other partial
        selections ``ScDocFunc::DeleteContents`` (``sc/source/ui/docshell/docfunc.cxx:592``)
        silently clears nothing. On a protected sheet with locked cells ``DeleteContents`` also
        clears nothing, leaving protected-sheet refusals to the write step. Clearing via
        ``SheetCellRanges`` with ``CELL_CONTENT_FLAGS`` removes fully covered arrays while
        keeping their comments intact.
        """
        num_rows = end[1] - start[1] + 1
        num_cols = end[0] - start[0] + 1
        array_mask: list[list[bool]] | None = None
        array_coords: set[tuple[int, int]] = set()
        for r_idx, c_idx, col, row in changed_cells:
            raw_f = formula_array[r_idx][c_idx]
            if isinstance(raw_f, str) and raw_f.startswith("{="):
                if array_mask is None:
                    array_mask = [[False] * num_cols for _idx in range(num_rows)]
                array_mask[r_idx][c_idx] = True
                array_coords.add((col, row))
        if array_mask is None:
            return
        self.raise_if_intersects_array(sheet, start[0], start[1], end[0], end[1], changed=array_coords)
        sheet_index = sheet.getRangeAddress().Sheet
        addrs = tuple(
            uno.createUnoStruct(
                "com.sun.star.table.CellRangeAddress",
                Sheet=sheet_index,
                StartColumn=start[0] + c0,
                EndColumn=start[0] + c1,
                StartRow=start[1] + r0,
                EndRow=start[1] + r1,
            )
            for r0, r1, c0, c1 in _changed_rects(array_mask)
        )
        ranges = self.bridge.doc.createInstance("com.sun.star.sheet.SheetCellRanges")
        ranges.addRangeAddresses(addrs, False)
        ranges.clearContents(CELL_CONTENT_FLAGS)

    def commit(
        self,
        sheet: Any,
        start: tuple[int, int],
        end: tuple[int, int],
        cell_metas: list[_CellWrite],
        formats: Any,
        *,
        data_text: bool = False,
        locale: Any = None,
        formatter: Any = None,
    ) -> _CommitResult:
        """Commit changed data, formulas, and text writes to the sheet and restore number format snapshots.

        Unchanged cells (``kind == "keep"``) are skipped so comments, links, rich text, and
        sub-display precision stay intact; comment-free unchanged plain numbers and blanks may
        still be bridged inside a coalesced ``setDataArray`` rectangle to avoid scattered UNO
        calls (``lcl_PutDataArray`` writes nothing for ``""``, ``cellsuno.cxx:1119``). The format
        snapshot is one native format-group read of the box, taken when the write has changed
        text, forced-text, temporal, number, or formula cells; each format pass is one NumberFormat
        write per distinct key.
        """
        data_array: list[list[Any]] = []
        formula_cells: list[tuple[int, int, str]] = []  # (col, row, formula)
        forced_text_cells: list[tuple[int, int, str]] = []
        forced_text_candidates: list[tuple[int, int, str]] = []
        s29_snapshots: list[tuple[int, int, int]] = []  # col, row, key
        dest_categories: dict[tuple[int, int], str | None] = {}
        categories = NumberFormatCategories(formats)
        cols_needing: dict[int, str] = {}

        num_cols = end[0] - start[0] + 1
        num_rows = end[1] - start[1] + 1

        needs_keys = any(m.kind in ("text", "temporal", "forced_text", "number", "formula") for m in cell_metas)
        prior_keys: dict[tuple[int, int], int] = uno_read(lambda: _number_format_keys(sheet, start, end), {}) if needs_keys else {}
        format_types: dict[int, int] = {}
        value_cells: list[tuple[int, int, int, _CellWrite]] = []

        changed_cells: list[tuple[int, int, int, int]] = []  # (r_idx, c_idx, col, row)
        for r_idx in range(num_rows):
            row = start[1] + r_idx
            data_row: list[Any] = []
            for c_idx in range(num_cols):
                col = start[0] + c_idx
                cell_write = cell_metas[r_idx * num_cols + c_idx]
                if cell_write.kind == "keep":
                    # Carry plain numeric values (and "" for kept blanks) so a coalesced rectangle
                    # can bridge over them without changing their content.
                    data_row.append(cell_write.data if cell_write.input_category == "value" else "")
                    continue
                changed_cells.append((r_idx, c_idx, col, row))
                data_val = cell_write.data
                formula = cell_write.formula
                if cell_write.kind == "forced_text":
                    forced_text_candidates.append((col, row, str(data_val)))
                if data_text and cell_write.kind == "forced_text":
                    # setDataArray/SetString parses a leading '=' as a formula
                    # and float() would drop leading zeros. Commit text via setString.
                    forced_text_cells.append((col, row, str(data_val)))
                    data_val = ""
                if formula:
                    formula_cells.append((col, row, formula))
                data_row.append(data_val)
                if cell_write.kind == "text" or cell_write.kind == "temporal":
                    # A failed group read leaves prior_keys empty. Text cells with no known key
                    # are then not restored at all: writing General over a date column would be
                    # worse than the stray @ Calc leaves on a few parseable strings.
                    key = prior_keys.get((col, row))
                    if cell_write.kind == "text" and key is not None:
                        s29_snapshots.append((col, row, key))
                    if cell_write.kind == "temporal":
                        dest_cat = uno_read(lambda: categories.category(key if key is not None else 0), None)
                        dest_categories[(col, row)] = dest_cat
                        if dest_cat is None and col not in cols_needing:
                            cols_needing[col] = cell_write.input_category or ""
                elif cell_write.kind in ("number", "formula"):
                    key = prior_keys.get((col, row))
                    if key is not None:
                        value_cells.append((col, row, key, cell_write))
            data_array.append(data_row)

        if not changed_cells:
            return _CommitResult(data_array, dest_categories, categories, cols_needing, "")

        cell_range = sheet.getCellRangeByPosition(start[0], start[1], end[0], end[1])
        # One getFormulaArray read locates both existing array formulas ({=...) and blank cells ("").
        formula_array = cell_range.getFormulaArray()
        self._clear_existing_arrays(sheet, start, end, formula_array, changed_cells)

        if value_cells:
            # BOOLEAN shows every non-zero number as TRUE, and a 1/0 on General
            # shows 1/0 rather than TRUE/FALSE. A formula over LOGICAL resets
            # General of the same language (viewfunc.cxx:587-603). A typed
            # number or TRUE overwrites only the default format of NUMBER, DATE,
            # TIME, or LOGICAL (column3.cxx:2256-2276). A formula that returns
            # TRUE/FALSE gets BOOLEAN again from ScFormulaCell::InterpretTail
            # (formulacell.cxx:2060-2079). Dates, percent, currency, and other
            # NUMBER formats such as ``0`` stay as they are.
            logical_keys: dict[int, int] = {}
            format_changes: list[tuple[int, int, int]] = []
            for col, row, prior_key, cell_write in value_cells:
                if cell_write.input_category == "boolean":
                    if _format_is_general(formats, prior_key, format_types):
                        logical_key = logical_keys.get(prior_key)
                        if logical_key is None:
                            format_locale = formats.getByKey(prior_key).getPropertyValue("Locale")
                            logical_key = int(formats.getStandardFormat(_NUMBER_FORMAT_LOGICAL, format_locale))
                            logical_keys[prior_key] = logical_key
                        format_changes.append((col, row, logical_key))
                elif format_is_logical(formats, prior_key, format_types):
                    general_key = prior_key - prior_key % _SV_COUNTRY_LANGUAGE_OFFSET
                    format_changes.append((col, row, general_key))
            self._set_number_formats(sheet, format_changes)

        if forced_text_candidates or s29_snapshots:
            # ScDocFunc::SetStringCell (sc/source/ui/docshell/docfunc.cxx:992) and
            # lcl_PutDataArray (sc/source/ui/unoobj/cellsuno.cxx:1131) call ParseString with
            # setTextInput(), which applies '@' via ScColumn::ApplyPattern without an undo
            # action when the text starts with '=' and is longer than one character or
            # SvNumberFormatter::IsNumberFormat accepts it under the cell's prior key
            # (sc/source/core/data/column3.cxx:2139-2150,2320-2326). Setting NumberFormat first
            # records ScUndoSelectionAttr in this write's undo group so Undo restores the prior
            # format instead of '@'. Ordinary text cells with a known prior key are pre-marked
            # wholesale without parsing because S29 restores them all anyway; only forced text
            # is parsed, because plain labels such as 'Total must keep their existing format.
            resolved_locale = locale if locale is not None else resolve_document_locale(self.bridge.doc)
            text_key = int(formats.getStandardFormat(_NUMBER_FORMAT_TEXT, resolved_locale))
            to_mark: list[tuple[int, int, int]] = [
                (col, row, text_key) for col, row, prior_key in s29_snapshots if prior_key != text_key
            ]
            for col, row, text in forced_text_candidates:
                prior_key = prior_keys.get((col, row), 0)
                if prior_key == text_key or not text:
                    continue
                if len(text) > 1 and text.startswith("="):
                    to_mark.append((col, row, text_key))
                    continue
                if formatter is None:
                    formatter = self._make_number_formatter(self.bridge.doc)
                try:
                    formatter.detectNumberFormat(prior_key, text)
                except NotNumericException:
                    continue
                to_mark.append((col, row, text_key))
            self._set_number_formats(sheet, to_mark)

        # setDataArray undo does not clear previously-empty cells.
        # Above 2000 changed cells, speed wins over that undo quirk.
        has_blank = len(changed_cells) <= 2000 and any(
            formula_array[r_idx][c_idx] == "" for r_idx, c_idx, _col, _row in changed_cells
        )
        if has_blank:
            for r_idx, c_idx, col, row in changed_cells:
                meta = cell_metas[r_idx * num_cols + c_idx]
                _write_single_cell(sheet, col, row, data_array[r_idx][c_idx], meta.kind, data_text=data_text)
        else:
            # On a protected sheet, keep commented cells inside setDataArray so Calc's IsBlockEditable
            # checks cell locks (setValue/setString skips that check, docfunc.cxx:910), and do not
            # bridge across unchanged cells that may be locked.
            protected = bool(sheet.isProtected())
            # setDataArray deletes cell notes because lcl_PutDataArray clears with InsertDeleteFlags::CONTENTS
            # (sc/source/ui/unoobj/cellsuno.cxx:1077). Write commented cells individually on unprotected sheets.
            annotated = set() if protected else _annotated_cells(cell_range)
            batch_mask = [[False] * num_cols for _idx in range(num_rows)]
            for r_idx, c_idx, col, row in changed_cells:
                if (col, row) in annotated:
                    meta = cell_metas[r_idx * num_cols + c_idx]
                    _write_single_cell(sheet, col, row, data_array[r_idx][c_idx], meta.kind, data_text=data_text)
                else:
                    batch_mask[r_idx][c_idx] = True
            bridge_mask: list[list[bool]] | None = None
            if not protected and len(changed_cells) < num_rows * num_cols:
                bridge_mask = [
                    [
                        cell_metas[r_idx * num_cols + c_idx].kind == "keep"
                        and cell_metas[r_idx * num_cols + c_idx].input_category in ("value", "empty")
                        and (start[0] + c_idx, start[1] + r_idx) not in annotated
                        for c_idx in range(num_cols)
                    ]
                    for r_idx in range(num_rows)
                ]
            for r0, r1, c0, c1 in _changed_rects(batch_mask, bridge_mask):
                sub_range = (
                    cell_range
                    if (r0, r1, c0, c1) == (0, num_rows - 1, 0, num_cols - 1)
                    else sheet.getCellRangeByPosition(start[0] + c0, start[1] + r0, start[0] + c1, start[1] + r1)
                )
                sub_data = tuple(tuple(data_array[r][c0 : c1 + 1]) for r in range(r0, r1 + 1))
                sub_range.setDataArray(sub_data)

        self._set_number_formats(sheet, s29_snapshots)

        # Non-=PY formula errors are scanned post-write in _write_report so forward references evaluate first.
        # =PY() errors and #SPILL! still compare diagnostics before and after setFormula here.
        py_warning = ""
        for col, row, formula in formula_cells:
            cell = sheet.getCellByPosition(col, row)
            parts = py_formula_or_none(formula) if not py_warning else None
            prior = _latest_py_diagnostic(self.bridge.doc, parts) if parts is not None else None
            cell.setFormula(formula)
            if parts is not None and not py_warning:
                err = int(cell.Error)
                if err != 0:
                    detail = _py_run_detail(self.bridge.doc, parts, prior)
                    py_warning = f"; warning: formula gives Err:{err}{detail}"
                else:
                    shown = cell.getString()
                    if shown == "#SPILL!":
                        detail = _py_run_detail(self.bridge.doc, parts, prior)
                        py_warning = f"; warning: {format_address(col, row)} shows #SPILL!{detail}"
                    elif is_failed_run_text(shown):
                        py_warning = f"; warning: {format_address(col, row)} shows an error message instead of a result: {_squeeze_clip(shown)}"

        for col, row, text_value in forced_text_cells:
            sheet.getCellByPosition(col, row).setString(text_value)

        return _CommitResult(data_array, dest_categories, categories, cols_needing, py_warning)

    def apply_temporal_formats(
        self,
        sheet: Any,
        start: tuple[int, int],
        range_str: str,
        cell_metas: list[_CellWrite],
        committed: _CommitResult,
    ) -> str:
        """Apply detected temporal formats with upward template inheritance and coalesced writes."""
        data_array = committed.data_array
        dest_categories = committed.dest_categories
        categories = committed.categories
        cols_needing = committed.cols_needing
        if not any(m.kind == "temporal" for m in cell_metas):
            return ""

        format_warning = ""
        num_cols = len(data_array[0]) if data_array else 0
        column_templates = self._find_column_temporal_templates(sheet, cols_needing, start[1], categories)

        # Build row decisions: None | "empty" | ("apply", key) | ("preserve", None)
        decisions: list[list[tuple[str, int | None] | str | None]] = []
        for r_idx, row_vals in enumerate(data_array):
            row = start[1] + r_idx
            row_dec: list[tuple[str, int | None] | str | None] = []
            for c_idx, data_val in enumerate(row_vals):
                col = start[0] + c_idx
                meta = cell_metas[r_idx * num_cols + c_idx]
                if meta.kind == "temporal":
                    dest_cat = dest_categories.get((col, row))
                    if should_preserve_temporal_format(meta.input_category or "", float(data_val), dest_cat):
                        row_dec.append(("preserve", None))
                    else:
                        apply_key = column_templates.get(col, meta.detected_key)
                        row_dec.append(("apply", apply_key))
                elif meta.kind == "empty" or (meta.kind == "keep" and meta.input_category == "empty"):
                    row_dec.append("empty")
                else:
                    row_dec.append(None)
            decisions.append(row_dec)
        try:
            self._apply_temporal_format_runs(sheet, start, decisions)
        except Exception as e:
            if is_disposal(e):
                raise
            log.exception("Date/time format pass failed for range %s", range_str)
            # The warning counts cells that needed a new format, not cells whose format was kept.
            apply_n = sum(1 for row_dec in decisions for d in row_dec if isinstance(d, tuple) and d[0] == "apply")
            if apply_n:
                format_warning = f"; could not apply date/time formats to {apply_n} cells in {range_str}"
            else:
                format_warning = f"; date/time format pass failed for {range_str}"
        return format_warning

    def _write_errors(self, range_str: str) -> _WriteErrors:
        """Shared by plan_write and commit_write so a failure in either is explained the same way."""
        return _WriteErrors(self, range_str)

    def _refuse_py_inside_own_data(
        self,
        sheet: Any,
        start: tuple[int, int],
        end: tuple[int, int],
        values: list[Any],
    ) -> None:
        """Refuse writing a =PY formula onto a cell covered by its own data argument."""
        sheet_name = sheet.getName()
        width = end[0] - start[0] + 1
        suggest = len(values) == 1
        for idx, value in enumerate(values):
            # Plain text is never a formula; skip before py_formula_or_none so
            # long string writes cannot hit PyFormula.parse's 8192-char @deal contract.
            if not isinstance(value, str) or not value.startswith("="):
                continue
            parts = py_formula_or_none(value)
            if parts is None:
                continue
            col = start[0] + (idx % width)
            row = start[1] + (idx // width)
            _refuse_circular_py(sheet, sheet_name, value, parts, (col, row), (col, row), suggest=suggest)

    def _refuse_py_array_write(self, sheet: Any, formula: str, start: tuple[int, int], end: tuple[int, int]) -> PyFormula | None:
        """Return the =PY call *formula* is, or None; refuse one nested in another formula, overlapping its data, or before LibreOffice 26.8."""
        # Before 26.8 a nested =PY passes only its top-left value to the outer function.
        # On any version its failure text can land in any result cell, or be hidden by IFERROR,
        # so a failed run cannot be told from data.
        if nests_py_call(formula):
            raise CalcError(
                'An array formula with =PY must be exactly one =PY(...) call (double any quote inside the code as ""). '
                "Nothing was written. Do the whole calculation in one =PY formula, or write =PY to its own cell "
                "and use the cells it fills in the other formula.",
                code="INVALID_PARAM",
            )
        parts = py_formula_or_none(formula)
        if parts is None:
            return None
        keeps_block = accepts_returned_any(unwrap_uno(get_ctx()))
        # Before 26.8 the answer below suggests the origin cell alone, so only that cell must be outside the data.
        _refuse_circular_py(sheet, sheet.getName(), formula, parts, start, end if keeps_block else start, suggest=True, array=keeps_block)
        if keeps_block:
            return parts
        raise CalcError(
            "This LibreOffice (before 26.8) shows only the first value of a =PY result in every cell of an array formula. "
            "Write it to one cell without array=true; the result spills from there when Python auto-spill is on.",
            code="INVALID_PARAM",
            details={"suggested_call": suggest_call("write_range", range=[qualify_a1(sheet.getName(), format_address(*start))], values=formula)},
        )

    def plan_write(
        self,
        range_str: str,
        values: Any,
        array: bool | None = None,
        *,
        data_text: bool = False,
        check_cell_types: bool = False,
        premeasured_array_size: tuple[int, int] | None = None,
    ) -> WritePlan:
        """Resolve ``range_str`` once and decide what ``values`` means there without changing a cell.

        Raises ``CalcError`` for a shape or type that does not fit or an array conflict on the
        target cells, so a caller writing several ranges can refuse before the first is touched.
        """
        with self._write_errors(range_str):
            # Handle empty values as a clear_range operation; resolve and check array
            # boundaries first so an unknown range or partial array clear is refused
            # during planning before any earlier range changes.
            if values is None or values == "" or values == [] or values == "[]" or values == "{}":
                _cell_range, addr, sheet = self._resolve_range_sheet(range_str)
                self.raise_if_intersects_array(
                    sheet, addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow, allow_contained=True
                )
                return WritePlan("clear", range_str)

            cell_range = self.bridge.resolve_range_or_address(range_str)
            addr = cell_range.getRangeAddress()
            sheet = cell_range.getSpreadsheet()
            start = (addr.StartColumn, addr.StartRow)
            end = (addr.EndColumn, addr.EndRow)
            ref_pos = make_cell_address(addr.Sheet, addr.StartColumn, addr.StartRow)
            formulas_on = not data_text

            if formulas_on and isinstance(values, str) and values.startswith("="):
                values = self.dialects.to_api(values, ref_pos)

            # LibreOffice does not spill: setFormula on =SORT(FILTER(...)) shows only
            # the first value. A top-level dynamic-array function is entered with
            # setArrayFormula over its result size instead of being filled down;
            # =SUM(FILTER()) stays a scalar formula.
            if formulas_on and _requests_array_formula(values, array):
                # Repair literal \n in model-written =PY() code before probing or planning.
                values = repair_py_code_newlines(values)
                py_parts = self._refuse_py_array_write(sheet, values, start, end)
                array_size = self._probe_array_formula(sheet, values, start, end, premeasured_array_size)
                if py_parts is not None and start == end and array_size is not None:
                    rows, cols = array_size
                    _refuse_circular_py(
                        sheet,
                        sheet.getName(),
                        values,
                        py_parts,
                        start,
                        (start[0] + cols - 1, start[1] + rows - 1),
                        suggest=True,
                        array=True,
                    )
                return WritePlan(
                    "array",
                    range_str,
                    sheet,
                    start,
                    end,
                    values,
                    array_size=array_size,
                )

            notes: list[Diagnostic] = []

            num_rows = addr.EndRow - addr.StartRow + 1
            num_cols = addr.EndColumn - addr.StartColumn + 1
            total = num_rows * num_cols
            _check_write_cap(total)

            # A JSON array string becomes the array; other text is refused when it
            # would be ambiguous as one value.
            if isinstance(values, str):
                parsed = parse_json_array_string(values)
                if parsed is not None:
                    values = parsed
                else:
                    refusal = delimited_text_message(range_str, values, single_cell=start == end)
                    if refusal:
                        raise CalcError(refusal, code="INVALID_PARAM")
            caller_list = isinstance(values, (list, tuple))

            rows_2d = caller_list and bool(values) and isinstance(values[0], (list, tuple))
            r_cnt = 0
            c_cnt = 0
            bad_row: int | None = None
            if rows_2d:
                r_cnt, c_cnt = len(values), len(values[0])
                bad_row = first_ragged_row(values)
                if total > 1 and (bad_row is not None or (r_cnt, c_cnt) != (num_rows, num_cols)):
                    raise CalcError(grid_mismatch_message(range_str, values, num_rows, num_cols, start, bad_row))
            elif caller_list and len(values) != total:
                raise CalcError(values_length_mismatch_message(range_str, len(values), total, num_rows, num_cols))

            if check_cell_types and caller_list:
                err = write_values_grid_cell_error(list(values))
                if err:
                    raise CalcError(err)

            expanded = False
            if rows_2d:
                if total == 1:
                    if bad_row is not None:
                        raise CalcError(grid_mismatch_message(range_str, values, 1, 1, start, bad_row))
                    end = (start[0] + c_cnt - 1, start[1] + r_cnt - 1)
                    _check_write_cap(r_cnt * c_cnt)
                    range_str = format_range(start[0], start[1], end[0], end[1])
                    expanded = True
                values = [v for row in values for v in row]
            elif not caller_list:
                # One formula written to a multi-cell range is filled like Calc's
                # fill-down: relative A1 refs shift per cell (expand_single_formula), and
                # =PY formulas follow the direction-aware span policy in formula_fill.
                if formulas_on and isinstance(values, str) and values.startswith("=") and total > 1:
                    values = expand_single_formula(values, num_rows, num_cols)
                else:
                    values = [values] * total
            else:
                values = list(values)

            if formulas_on and caller_list:
                values = _calc_grammar_in_values(self.dialects, values, ref_pos)
                rows = end[1] - start[1] + 1
                cols = end[0] - start[0] + 1
                sheet_name = sheet.getName()
                for col_offset, head in repeated_formula_columns(values, start[1], rows, cols):
                    col_idx = start[0] + col_offset
                    col_letter = index_to_column(col_idx)
                    col_range = format_range(col_idx, start[1], col_idx, end[1])
                    target_range = qualify_a1(sheet_name, col_range) if isinstance(sheet_name, str) and sheet_name else col_range
                    notes.append({
                        "code": "REPEATED_FORMULA",
                        "message": (
                            f"Column {col_letter} repeated {head} on every row, so every row stayed pinned to {head}. "
                            "If you meant fill-down, resend as a single formula string (or use $ to pin intentionally)."
                        ),
                        "suggested_call": suggest_call("write_range", range=[target_range], values=head),
                    })

            if formulas_on:
                self._refuse_py_inside_own_data(sheet, start, end, values)
                self._refuse_array_conflicts(sheet, start, end, values, range_str)

            return WritePlan(
                "cells",
                range_str,
                sheet,
                start,
                end,
                values,
                expanded=expanded,
                data_text=data_text,
                notes=tuple(notes),
            )

    def commit_write(self, plan: WritePlan) -> dict[str, Any]:
        """Execute a ``WritePlan`` produced by ``plan_write``."""
        with self._write_errors(plan.range_str):
            if plan.kind == "clear":
                sheet, addr = self.clear_range(plan.range_str)
                return _attach_pivot_write_warning(
                    {"message": f"Range {plan.range_str} cleared."},
                    sheet,
                    int(addr.StartColumn),
                    int(addr.StartRow),
                    int(addr.EndColumn),
                    int(addr.EndRow),
                )
            if plan.kind == "array":
                result = self._write_array_formula(
                    plan.sheet,
                    plan.values,
                    plan.start,
                    plan.end,
                    premeasured_array_size=plan.array_size,
                )
                (sc, sr), (ec, er) = parse_range_string(result["array_range"])
                return _attach_pivot_write_warning(result, plan.sheet, sc, sr, ec, er)

            range_str = plan.range_str
            sheet = plan.sheet
            start = plan.start
            end = plan.end
            values = plan.values
            data_text = plan.data_text

            expand_overwrite_warning: str | None = None
            if plan.expanded:
                # One getFormulaArray read replaces a UNO round trip per cell.
                non_empty_count = len(_occupied_cells(sheet, start[0], start[1], end[0], end[1]))
                if non_empty_count > 0:
                    expand_overwrite_warning = f"overwrote {non_empty_count} non-empty cell(s)"

            doc = self.bridge.doc
            formats = doc.getNumberFormats()
            locale = resolve_document_locale(doc)
            std_key = formats.getStandardIndex(locale)

            kept: list[_CellWrite | None] | None = None
            if not data_text:
                kept = self._kept_writes(sheet, start, end, values, range_str)

            changed_values = (
                [v for v, keep in zip(values, kept) if keep is None]
                if kept is not None
                else values
            )
            cands = [v.strip() for v in changed_values if isinstance(v, str) and not v.startswith(("=", "'"))]
            needs_formatter = any(match_iso_temporal(v) for v in cands)
            needs_duration = any(match_iso_duration(v) for v in cands)
            formatter = self._make_number_formatter(doc) if needs_formatter else None
            elapsed_key = elapsed_format_key(formats, locale) if needs_duration else None

            cell_metas = self.plan_writes(
                values,
                formatter,
                std_key,
                elapsed_key=elapsed_key,
                data_text=data_text,
                kept=kept,
            )

            committed = self.commit(
                sheet,
                start,
                end,
                cell_metas,
                formats,
                data_text=data_text,
                locale=locale,
                formatter=formatter,
            )

            format_warning = self.apply_temporal_formats(
                sheet,
                start,
                range_str,
                cell_metas,
                committed,
            )

            msg = _write_summary(
                range_str,
                cell_metas,
                format_warning + committed.py_warning,
                expand_overwrite_warning,
            )

            log.info("%s", msg)
            return _attach_pivot_write_warning(
                _with_notes(
                    {
                        "message": msg,
                        **_write_report(
                            sheet,
                            start,
                            end,
                            values,
                            cell_metas,
                            scan_text=not data_text,
                        ),
                    },
                    plan.notes,
                ),
                sheet,
                start[0],
                start[1],
                end[0],
                end[1],
            )

    def write_formula_range(
        self,
        range_str: str,
        formula_or_values: Any,
        array: bool | None = None,
        *,
        data_text: bool = False,
    ) -> dict[str, Any]:
        """Write formula(s) or value(s) to a cell range.

        ISO date/time strings matching the wire gate become Calc serials with
        category-compatible NumberFormat preservation (see docs/calc/date-time-handling.md).

        Args:
            range_str: Cell range (e.g. "A1:A10", "B2:D2").
            formula_or_values: Single formula/value for all cells, or a
                list/array of values for each cell. A single ordinary
                formula into a 1×N or N×1 range fill-down/across with
                relative A1 adjust. ``=PY`` uses a span-peek (multi-row
                DataRange stays verbatim). A 2-D range plus one formula
                is an error — pass an explicit array instead.
                Excel-style formula text (commas, Sheet!A1, {1,2;3,4}) is
                translated to Calc's API grammar by ``formula_dialect``, and
                list columns repeating one row-aligned formula stay as sent with a
                ``REPEATED_FORMULA`` warning.
                A top-level FILTER/SORT/UNIQUE (or ``array=True``) is
                entered with ``setArrayFormula`` so the whole result shows.
            array: Optional override. ``True`` forces an array formula
                (LET/XLOOKUP); ``False`` forces scalar ``setFormula``.
            data_text: Stores strings starting with '=' or '\'' verbatim with
                ``setString``; everything else is classified as usual.

        Returns:
            A dict with ``message``, plus optional ``error_cells``,
            ``text_that_looks_numeric``, ``apostrophe_removed``, and
            ``warnings`` when applicable; an array formula adds
            ``array_range`` / ``rows`` / ``cols`` / ``preview``.
        """
        return self.commit_write(
            self.plan_write(
                range_str,
                formula_or_values,
                array,
                data_text=data_text,
            )
        )

    @staticmethod
    def _array_probe_origin(used: Any, target: CellRect, refs: Sequence[CellRect]) -> tuple[int, int]:
        """``(column, first_row)`` for the two-cell ``ROWS``/``COLUMNS`` probe.

        Places the two-row, one-column scratch block outside the used area (so
        it never erases user cells), the write target, and the formula's direct
        references on *target*'s sheet. A scratch cell inside a referenced area
        makes the measured formula circular (Err:522 native, Err:504 for ``=PY``),
        e.g. ``1:3`` covers row 0 in every column. Falls back to ignoring *refs*
        when the formula covers the whole sheet.
        """
        col0 = min(max(used.EndColumn, target.right) + 2, MAX_COL)
        cols = [col0, *sorted(r.right + 1 for r in refs if col0 <= r.right < MAX_COL)]
        rows = [0, max(used.EndRow, target.bottom) + 1, *sorted(r.bottom + 1 for r in refs)]
        # gotoEndOfUsedArea(False) gives only the last used cell (ScCellCursorObj::gotoEndOfUsedArea,
        # sc/source/ui/unoobj/cursuno.cxx), so every cell up to it counts as used.
        own = [CellRect(0, 0, used.EndColumn, used.EndRow), target]
        # A formula over the whole sheet (ROWS(1:1048576)) leaves no unreferenced cell; it may still not read cell values.
        for taken in ([*own, *refs], own):
            for row in rows:
                for col in cols:
                    if row + 1 <= MAX_ROW and not any(
                        b.left <= col <= b.right and b.top <= row + 1 and row <= b.bottom for b in taken
                    ):
                        return col, row
        raise CalcError("Cannot measure the array formula: no free cells below the used area in column XFD.")

    def _measure_array(self, sheet: Any, formula: str, target: CellRect) -> tuple[int, int] | None:
        """``(rows, columns)`` of *formula*'s result, measured by LibreOffice, or ``None`` if unmeasurable.

        ``=ROWS(expr)`` and ``=COLUMNS(expr)`` are entered as array formulas
        in two scratch cells outside the used area, *target*, and *formula*'s
        own references (otherwise a scratch cell inside a referenced area makes
        the formula circular and one inside the used area would erase user cells),
        read, then cleared.
        A single value measures 1 x 1; raises ``CalcError`` when the formula itself fails or ``=PY`` returns failure text.
        On a protected sheet whose scratch cells are locked, returns ``None`` for an
        explicit multi-cell target so the write can still proceed onto that range,
        and raises ``CELLS_PROTECTED`` for a single-cell target whose size is unknown.
        """
        cursor = sheet.createCursor()
        cursor.gotoEndOfUsedArea(False)
        used = cursor.getRangeAddress()
        refs = self.dialects.references(formula, used.Sheet)
        col, row0 = self._array_probe_origin(used, target, refs)
        if sheet.isProtected() and range_has_locked_cell(sheet.getCellRangeByPosition(col, row0, col, row0 + 1)):
            if (target.left, target.top) != (target.right, target.bottom):
                return None
            name = sheet.getName()
            raise CalcError(
                f"Sheet '{name}' is protected and the array formula's size cannot be measured "
                "while the scratch cells outside the used area are locked. "
                "Ask the user before unprotecting it with sheet_protect.",
                code="CELLS_PROTECTED",
            )
        expr = formula[1:] if formula.startswith("=") else formula
        parts = py_formula_or_none(formula)
        prior = _latest_py_diagnostic(self.bridge.doc, parts)
        sizes: list[int] = []
        try:
            for row, fn in ((row0, "ROWS"), (row0 + 1, "COLUMNS")):
                probe = sheet.getCellRangeByPosition(col, row, col, row)
                probe.setArrayFormula("=%s(%s)" % (fn, expr))
                cell = sheet.getCellByPosition(col, row)
                if int(cell.Error):
                    # ROWS and COLUMNS reject a plain value (ScInterpreter::ScRows / ScColumns,
                    # sc/source/core/tool/interpr1.cxx), so evaluate the formula alone: without an
                    # error it returned one value. The parentheses keep a =PY here from being
                    # located as a formula cell that spills beside the scratch cell.
                    probe.setArrayFormula("=(%s)" % expr)
                    _raise_if_array_failed(self.bridge.doc, cell, parts, prior)
                    return 1, 1
                sizes.append(int(round(cell.getValue())))
        finally:
            for row in (row0, row0 + 1):
                best_effort(lambda: _clear_array_range(sheet.getCellRangeByPosition(col, row, col, row)), "clear measurement array cell")
        return sizes[0], sizes[1]

    @staticmethod
    def _array_block(sheet: Any, col: int, row: int) -> Any | None:
        """Range address of the array formula covering (*col*, *row*), or None."""

        def block() -> Any | None:
            cursor = sheet.createCursorByRange(sheet.getCellRangeByPosition(col, row, col, row))
            cursor.collapseToCurrentArray()
            addr = cursor.getRangeAddress()
            rng = sheet.getCellRangeByPosition(addr.StartColumn, addr.StartRow, addr.EndColumn, addr.EndRow)
            return addr if rng.getArrayFormula() else None

        return uno_read(block, None)

    def _write_array_formula(self, sheet: Any, formula: str, start: tuple[int, int], end: tuple[int, int], measure_only: bool = False, premeasured_array_size: tuple[int, int] | None = None) -> dict[str, Any]:
        """Enter *formula* as an array formula so its whole result shows.

        From a single cell, the result range is sized from the result and
        must be empty except the origin (an array formula already anchored
        there is replaced). On an explicit range, that range is used as
        given; the answer says if the result is larger (rows cut) or
        smaller (a single row or column repeats, otherwise #N/A).
        """
        c1, r1 = start
        c2, r2 = end
        explicit = (c1, r1) != (c2, r2)
        if explicit:
            height, width = r2 - r1 + 1, c2 - c1 + 1
            if height * width > MAX_ARRAY_CELLS:
                raise CalcError("The target range is %d x %d cells, over the %d-cell limit." % (height, width, MAX_ARRAY_CELLS))

        if premeasured_array_size is not None:
            measured_size: tuple[int, int] | None = premeasured_array_size
        elif measure_only:
            measured_size = None
        else:
            measured_size = self._measure_array(sheet, formula, CellRect(c1, r1, c2, r2))

        if measured_size is not None:
            rows, cols = measured_size
            target, notes = plan_target(c1, r1, c2, r2, rows, cols)
        else:
            target = CellRect(c1, r1, c2, r2)
            notes = [
                "The result's size could not be checked because the sheet is protected, "
                "so rows or columns may be cut or show #N/A."
            ]

        block_name = format_range(target.left, target.top, target.right, target.bottom)

        # Rewriting the same array formula in place is an update.
        # Cells inside the array being replaced are not occupied, and the
        # clear runs only after the new target is accepted. Clearing first
        # with setArrayFormula("") deletes the old array before an occupied
        # target cell can refuse the write.
        existing = self._array_block(sheet, c1, r1)
        replaced_box: tuple[int, int, int, int] | None = None
        if existing is not None:
            if (existing.StartColumn, existing.StartRow) == (c1, r1):
                replaced_box = (int(existing.StartColumn), int(existing.StartRow), int(existing.EndColumn), int(existing.EndRow))
            else:
                # The occupancy check below skips the first cell, so refuse here. Calc itself
                # writes nothing over part of another array and does not raise:
                # ScDocFunc::EnterMatrix (sc/source/ui/docshell/docfunc.cxx) returns false, and
                # ScCellRangeObj::SetArrayFormula_Impl (sc/source/ui/unoobj/cellsuno.cxx) ignores it.
                self.raise_if_intersects_array(sheet, c1, r1, c1, r1)

        refuse_occupied_cells(
            sheet,
            target.left,
            target.top,
            target.right,
            target.bottom,
            skip=[(c1, r1, c1, r1)] + ([replaced_box] if replaced_box is not None else []),
        )

        if measure_only:
            return {}

        if replaced_box is not None:
            sheet.getCellRangeByPosition(*replaced_box).setArrayFormula("")

        rng = sheet.getCellRangeByPosition(*target)
        parts = py_formula_or_none(formula)
        prior = _latest_py_diagnostic(self.bridge.doc, parts)
        rng.setArrayFormula(formula)
        anchor = sheet.getCellByPosition(target.left, target.top)
        # Read anchor error/text before clearing the block, because clearing resets them to 0 / "".
        try:
            _raise_if_array_failed(self.bridge.doc, anchor, parts, prior)
        except CalcError:
            best_effort(lambda: _clear_array_range(rng), "clear rejected array formula")
            raise
        preview_max_c = min(target.right, target.left + _ARRAY_PREVIEW_COLS - 1)
        preview_max_r = min(target.bottom, target.top + _ARRAY_PREVIEW_ROWS - 1)
        preview_rng = sheet.getCellRangeByPosition(target.left, target.top, preview_max_c, preview_max_r)
        preview = [list(r) for r in preview_rng.getDataArray()]
        if measured_size is not None:
            rows, cols = measured_size
            payload: dict[str, Any] = {
                "message": "Array formula entered on %s (%d x %d)." % (block_name, rows, cols),
                "array_range": block_name,
                "rows": rows,
                "cols": cols,
                "preview": preview,
            }
            check_rows, check_cols = rows, cols
        else:
            payload = {
                "message": "Array formula entered on %s." % block_name,
                "array_range": block_name,
                "preview": preview,
            }
            check_rows = target.bottom - target.top + 1
            check_cols = target.right - target.left + 1
        if check_rows > _ARRAY_PREVIEW_ROWS or check_cols > _ARRAY_PREVIEW_COLS:
            payload["preview_truncated"] = True
        if notes:
            payload["warning"] = " ".join(notes)
        log.info("%s", payload["message"])
        return payload

    def copy_formula_range(self, source_str: str, dest_str: str) -> dict[str, Any]:
        """Copy formulas and values from *source_str* onto *dest_str* start.

        Uses sheet ``copyRange`` (``XCellRangeMovement``) so the paste matches
        Calc: relative refs shift by the dest offset, ``$`` anchors stay.
        Dest is the top-left (or a range whose start is used); size is the
        source extent.
        """
        try:
            source_obj = self.bridge.resolve_range_or_address(source_str)
            source_ra = source_obj.getRangeAddress()
            _dest_obj, dest_ra, dest_sheet = self._resolve_range_sheet(dest_str)
            rows = int(source_ra.EndRow) - int(source_ra.StartRow) + 1
            cols = int(source_ra.EndColumn) - int(source_ra.StartColumn) + 1

            filtered = count_filtered_rows(source_obj, source_ra)

            dest_col = int(dest_ra.StartColumn)
            dest_row = int(dest_ra.StartRow)
            dest_cell = make_cell_address(dest_ra.Sheet, dest_col, dest_row)
            watch = _UndoAddedWatch()
            undo_mgr = self.bridge.doc.getUndoManager()
            # Sample before copyRange: ScTableSheetObj::copyRange
            # (sc/source/ui/unoobj/cellsuno.cxx:6839) leaves the manager unlocked
            # even when it was locked before the call. A locked manager records
            # nothing, so the listener can't tell whether the copy happened.
            undo_was_locked = is_undo_locked(undo_mgr)
            undo_mgr.addUndoManagerListener(watch)
            try:
                dest_sheet.copyRange(dest_cell, source_ra)
            finally:
                undo_mgr.removeUndoManagerListener(watch)

            # ScTableSheetObj::copyRange ignores MoveBlock's bool. A refused copy
            # records no undo action: a source merge that lands on an already
            # merged destination returns false (ScDocFunc::MoveBlock,
            # sc/source/ui/docshell/docfunc.cxx:3047-3053).
            if not watch.added and not undo_was_locked:
                raise CalcError(
                    f"LibreOffice refused to copy {source_str} onto {dest_str}, usually because merged cells in the source would land on merged cells or an array formula. Pick another place or unmerge them.",
                    code="INVALID_PARAM",
                )

            if rows == 1 and filtered == 1:
                # ScDocument::CopyFromClip tries CopyOneCellFromClip
                # (sc/source/core/data/document10.cxx) before skipping filtered rows,
                # so a filtered one-row source copies unless the clip doc has extra
                # tables or the source is merged. Calc blanks the row before pasting.
                pasted_row = dest_sheet.getCellRangeByPosition(
                    dest_ra.StartColumn, dest_ra.StartRow, dest_ra.StartColumn + cols - 1, dest_ra.StartRow
                )
                if any(pasted_row.getFormulaArray()[0]):
                    filtered = 0

            copied_rows = rows - filtered
            msg = f"Copied {copied_rows}×{cols} from {source_str} onto {dest_str}."
            result: dict[str, Any] = {"message": msg, "rows_copied": copied_rows, "cols_copied": cols}
            if filtered:
                result["message"] = msg + filtered_copy_note(filtered, cleared_first_row=copied_rows == 0)
                result["rows_filtered_out"] = filtered
            log.info("%s", result["message"])
            # A fully hidden source still blanks the first destination row
            # (ScDocument::GetClipArea, sc/source/core/data/document.cxx).
            return _attach_pivot_write_warning(
                result,
                dest_sheet,
                dest_col,
                dest_row,
                dest_col + cols - 1,
                dest_row + max(1, copied_rows) - 1,
            )
        except Exception as e:
            if is_disposal(e) or isinstance(e, WriterAgentException):
                raise
            msg = str(e) or getattr(e, "Message", None) or type(e).__name__
            log.exception("Range copy failed from %s onto %s", source_str, dest_str)
            raise CalcError(msg) from e

    # ── Structure operations ───────────────────────────────────────────

    def _structure_mutate(
        self,
        structure_type: str,
        start: Any,
        count: int,
        *,
        insert: bool,
        sheet: Any | None = None,
        index: int | None = None,
    ) -> dict[str, Any]:
        # The tool schema and the tool's assert restrict structure_type to "rows" or "columns".
        target = sheet if sheet is not None else self.bridge.get_active_sheet()
        name = str(target.getName())
        resolved_index = _structure_index(structure_type, start) if index is None else index
        if structure_type == "rows":
            collection = target.getRows()
            kind, where = "row", start
        else:
            where = str(start).upper()
            kind = "column"
            collection = target.getColumns()
        limit = int(collection.getCount())
        if resolved_index + count > limit:
            raise CalcError(
                f"{count} {kind}(s) starting at {kind} {where} passes the sheet's last {kind} (limit: {limit}).",
                code="INVALID_PARAM",
            )
        try:
            if insert:
                collection.insertByIndex(resolved_index, count)
            else:
                collection.removeByIndex(resolved_index, count)
        except RuntimeException as exc:
            if is_disposal(exc):
                raise
            # ScTableRowsObj/ScTableColumnsObj turn ScTable::IsEditActionAllowed
            # (sc/source/core/data/table7.cxx:342) refusals into an empty RuntimeException:
            # protection rules, and partial array-formula bands on unprotected sheets or on
            # protected sheets that allow inserts (:372, :388, :397).
            start_col, start_row, end_col, end_row = (
                (0, resolved_index, None, resolved_index + count - 1)
                if structure_type == "rows"
                else (resolved_index, 0, resolved_index + count - 1, None)
            )
            hit = self._intersecting_array(
                target, start_col, start_row, end_col, end_row, allow_contained=True
            )
            if target.isProtected():
                msg = (
                    f"Sheet '{name}' is protected and does not allow "
                    f"{'inserting' if insert else 'deleting'} {structure_type} here. "
                    "Ask the user before unprotecting it with sheet_protect."
                )
                if hit is not None:
                    cell_name, arr_name = hit
                    msg += (
                        f" {cell_name} is also part of array formula {arr_name}, "
                        "so this edit would still be refused after unprotecting."
                    )
                raise CalcError(msg, code="CELLS_PROTECTED") from exc
            pivot_hit = _pivot_blocking_structure(
                target, structure_type, resolved_index, count, insert=insert
            )
            if pivot_hit is not None:
                pivot_name, pivot_rect = pivot_hit
                raise CalcError(
                    _pivot_structure_message(
                        insert=insert,
                        count=count,
                        kind=kind,
                        where=where,
                        sheet_name=name,
                        pivot_name=pivot_name,
                        pivot_rect=pivot_rect,
                    ),
                    code="PIVOT_TABLE",
                ) from exc
            if hit is not None:
                cell_name, arr_name = hit
                action = "insert" if insert else "delete"
                raise CalcError(
                    f"Cannot {action} {count} {kind}(s) starting at {kind} {where} on sheet {name}: "
                    f"{cell_name} is part of array formula {arr_name}. "
                    f"Choose a start where none of the {count} {kind}(s) overlap the array, or clear the whole array first.",
                    code="INVALID_PARAM",
                ) from exc
            raise
        verb = "inserted starting at" if insert else "deleted starting from"
        msg = f"{count} {kind}(s) {verb} {kind} {where} on sheet {name}."
        log.info("%s", msg)
        return {"message": msg, "sheet": name}

    def delete_structure(
        self,
        structure_type: str,
        start: Any,
        count: int = 1,
        *,
        sheet: Any | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Delete rows or columns, refusing when formulas or named ranges would turn into ``#REF!`` unless *confirm* is true."""
        target = sheet if sheet is not None else self.bridge.get_active_sheet()
        name = str(target.getName())
        index = _structure_index(structure_type, start)
        rows = structure_type == "rows"
        doc = self.bridge.doc
        before = _ref_formula_cells(doc)
        names_before = _ref_named_ranges(doc)
        # UNO has no dry run for row/column removal (sc/source/ui/unoobj/cellsuno.cxx),
        # and predicting breaks across relative refs, names, 3-D refs, and INDIRECT
        # is far more code than deleting inside an undo group and rolling back.
        group = UndoStepOrRollback(doc, _("WriterAgent: Delete rows or columns"))
        result: dict[str, Any] = {}
        details: dict[str, Any] | None = None
        what = ""
        held: _DeleteHeldBack | None = None
        # ScUndoDeleteCells::Undo calls ScSimpleUndo::ShowTable
        # (sc/source/ui/undo/undobase.cxx), switching the active sheet when a
        # held-back delete rolls back on another sheet; restore the prior view.
        with PreserveCalcView(doc, when=lambda: group.rolled_back):
            try:
                with group:
                    result = self._structure_mutate(structure_type, start, count, insert=False, sheet=target, index=index)
                    broken = sorted(
                        _ref_formula_cells(doc) - _surviving_ref_cells(before, name, rows, index, count),
                        key=lambda t: (t[0], t[2], t[1]),
                    )
                    broken_names = sorted(_ref_named_ranges(doc) - names_before)
                    if broken or broken_names:
                        details, what = _broken_refs_payload(SheetRefs(broken, broken_names), {"sheet": name})
                        if not confirm:
                            raise _DeleteHeldBack(
                                f"Deleting {count} {structure_type} on sheet {name} would turn {what} into #REF!.",
                                details=details,
                            )
            except _DeleteHeldBack as exc:
                held = exc

        if details is not None:
            if held is not None and group.rolled_back:
                raise CalcError(
                    f"{held.message} {_refusal_tail('delete_structure')}",
                    code="REFS_WOULD_BREAK",
                    details=details,
                )
            result.update(details)
            undo_note = (
                "One Ctrl+Z undoes the deletion."
                if group.entered
                else "Undo was unavailable, so the deletion could not be held for confirmation."
            )
            result["warnings"] = [
                Diagnostic(code="REFS_BROKEN", message=f"{what} now show #REF!. {undo_note}")
            ]
        return result

    def insert_structure(
        self, structure_type: str, start: Any, count: int = 1, *, sheet: Any | None = None
    ) -> dict[str, Any]:
        """Insert empty rows or columns."""
        return self._structure_mutate(structure_type, start, count, insert=True, sheet=sheet)
