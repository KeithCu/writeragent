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
"""Calc conditional formatting tools."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from plugin.doc.compound_undo import UndoStepOrRollback, add_undo_action
from plugin.framework.errors import make_tool_ok, name_miss_details
from plugin.framework.i18n import _
from plugin.framework.uno_context import create_property_value, enum_has_more, lo_version_below
from plugin.calc.address_utils import format_range_address
from plugin.calc.array_formula import CellRect
from plugin.calc.base import CALC_SHEET_PREFIX_NOTE, ToolCalcConditionalBase
from plugin.calc.bridge import CalcBridge
from plugin.calc.calc_utils import range_args
from plugin.calc.cells import opt_color
from plugin.calc.formula_dialect import FormulaDialects, make_cell_address, make_formula_parser, to_api, unreadable_content_error
from plugin.calc.manipulator import check_editable
from plugin.doc.visual_helpers import clear_complex_color, color_param

from com.sun.star.awt import FontWeight

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from plugin.framework.tool import ToolContext

log = logging.getLogger(__name__)

_OPS: list[str] = [
    "NONE",
    "EQUAL",
    "NOT_EQUAL",
    "GREATER",
    "GREATER_EQUAL",
    "LESS",
    "LESS_EQUAL",
    "BETWEEN",
    "NOT_BETWEEN",
    "FORMULA",
    "DUPLICATE",
    "NOT_DUPLICATE",
]
# com.sun.star.sheet.ConditionEntryType.CONDITION and ConditionFormatOperator
# (offapi/com/sun/star/sheet/ConditionEntryType.idl, ConditionFormatOperator.idl).
# Sheet-level entries use these codes; TableConditionalFormat uses ConditionOperator2.
_CF_TYPE_CONDITION = 0
_SHEET_OPS: dict[str, int] = {
    "EQUAL": 0,
    "LESS": 1,
    "GREATER": 2,
    "LESS_EQUAL": 3,
    "GREATER_EQUAL": 4,
    "NOT_EQUAL": 5,
    "BETWEEN": 6,
    "NOT_BETWEEN": 7,
    "DUPLICATE": 8,
    "NOT_DUPLICATE": 9,
    "FORMULA": 24,
}
_SHEET_OP_NAMES: dict[int, str] = {code: name for name, code in _SHEET_OPS.items()}


def _rule_dict(idx: int, op_code: int, op_name: str, f1: Any, f2: Any, style: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"index": idx, "operator_code": op_code, "operator": op_name}
    if f1:
        result["formula1"] = f1
    if op_name in ("BETWEEN", "NOT_BETWEEN") and f2 is not None:
        result["formula2"] = f2
    if style:
        result["style"] = style
    return result


def _entry_to_dict(entry: Any, idx: int) -> dict[str, Any]:
    """Convert a conditional entry to a readable dict."""
    op_code = int(entry.getConditionOperator())
    op_name = _OPS[op_code] if 0 <= op_code < len(_OPS) else str(op_code)
    return _rule_dict(idx, op_code, op_name, entry.getFormula1(), entry.getFormula2(), entry.getStyleName())


def _format_rule_signature(formats: Any) -> tuple[tuple[int, str, str, str, int, int], ...]:
    """Comparable tuple of rules in a ``TableConditionalFormat``.

    Captures the legacy view's operator, formulas, style, and ``SourcePosition``.
    Modes that ``lcl_ConditionModeToOperatorNew`` (``sc/source/ui/unoobj/fmtuno.cxx``)
    maps to ``NONE`` are distinguished separately by ``_sheet_rule_signature`` via
    sheet-level ``ConditionFormatOperator``.
    """
    out: list[tuple[int, str, str, str, int, int]] = []
    for idx in range(formats.getCount()):
        entry = formats.getByIndex(idx)
        pos = entry.getSourcePosition()
        out.append((
            int(entry.getConditionOperator()),
            str(entry.getFormula1() or ""),
            str(entry.getFormula2() or ""),
            str(entry.getStyleName() or ""),
            int(pos.Column),
            int(pos.Row),
        ))
    return tuple(out)


def _sheet_formats_on(cell_range: Any) -> list[Any]:
    """Return the ``sheet.ConditionalFormats`` entries that touch *cell_range*.

    Unlike the range's ``ConditionalFormat`` property, these include color scales,
    data bars and icon sets, and every format on a cell covered by several.
    """
    addr = cell_range.getRangeAddress()
    return [
        fmt
        for fmt in cell_range.getSpreadsheet().ConditionalFormats.getConditionalFormats()
        if fmt.getPropertyValue("Range").queryIntersection(addr).getCount()
    ]


def _addr_cell_count(addr: Any) -> int:
    return (addr.EndColumn - addr.StartColumn + 1) * (addr.EndRow - addr.StartRow + 1)


def _sheet_classic_rules(fmt: Any) -> tuple[tuple[str, str], ...]:
    """``(Formula1, StyleName)`` pairs for classic entries in a sheet-level ``ConditionalFormat``.

    Skips non-classic entries (``ConditionEntryType.CONDITION != 0``) to match
    ``ScTableConditionalFormat`` (``sc/source/ui/unoobj/fmtuno.cxx:169-171``).
    """
    out: list[tuple[str, str]] = []
    for idx in range(fmt.getCount()):
        entry = fmt.getByIndex(idx)
        if int(entry.getType()) != 0:
            continue
        out.append((str(entry.getPropertyValue("Formula1") or ""), str(entry.getPropertyValue("StyleName") or "")))
    return tuple(out)


def _sheet_formats_covering(cell_range: Any) -> list[Any]:
    """Return distinct live ``sheet.ConditionalFormats`` entries covering all of *cell_range*.

    Calc's ``SC_WID_UNO_CONDFMT`` getter (``sc/source/ui/unoobj/cellsuno.cxx:2406-2412``)
    returns only ``rIndex[0]`` while the setter (``cellsuno.cxx:2233-2240``) strips every
    format on the range. To avoid false refusals from stale rows left by ``handleOneRange``
    (``sc/source/core/tool/rangelst.cxx:551-577``) and identical split-ID entries from Undo:
    - Return ``[]`` when ``cell_range`` has ``DEFAULT_VALUE`` state (no live format).
    - Sort covering entries by ``ID`` (``ScCondFormatIndexes`` is a sorted vector,
      ``sc/inc/attrib.hxx:271``, so the getter reads the lowest live ID). Read the range's
      ``ConditionalFormatLocal`` so formula text matches the sheet-level entries' separators,
      decimal comma, and localized function names, then drop entries before the first match
      on ``(Formula1, StyleName)``, then ``Formula1`` alone (range getters return programmatic
      style names, ``fmtuno.cxx:532-535``, while sheet entries return display names,
      ``condformatuno.cxx:769-771``), then ``StyleName`` alone (for relative formulas printed
      from a different source position). Non-classic entries are skipped while matching (so a
      format holding a color scale plus a classic rule is never dropped as stale), while
      ``_sheet_rule_signature`` still returns ``None`` for them so real overlaps stay refused.
    - When all remaining entries share one non-``None`` ``_sheet_rule_signature``, return
      only the first since no distinct rule can be lost.
    """
    if cell_range.getPropertyState("ConditionalFormat").value == "DEFAULT_VALUE":
        return []
    addr = cell_range.getRangeAddress()
    target_cells = _addr_cell_count(addr)
    covering = sorted(
        (
            fmt
            for fmt in _sheet_formats_on(cell_range)
            if sum(_addr_cell_count(a) for a in fmt.getPropertyValue("Range").queryIntersection(addr).getRangeAddresses()) == target_cells
        ),
        key=lambda fmt: int(fmt.ID),
    )
    local = cell_range.getPropertyValue("ConditionalFormatLocal")
    if local is not None and local.getCount() > 0:
        target = tuple(
            (str(e.getFormula1() or ""), str(e.getStyleName() or ""))
            for e in (local.getByIndex(i) for i in range(local.getCount()))
        )
        rules = [_sheet_classic_rules(fmt) for fmt in covering]
        candidates: tuple[tuple[Any, list[Any]], ...] = (
            (target, rules),
            (tuple(f for f, _st in target), [tuple(f for f, _st in r) for r in rules]),
            (tuple(st for _f, st in target), [tuple(st for _f, st in r) for r in rules]),
        )
        for want, haystack in candidates:
            hit = next((i for i, r in enumerate(haystack) if r == want), None)
            if hit is not None:
                covering = covering[hit:]
                break
    if len(covering) > 1:
        signatures = {_sheet_rule_signature(fmt) for fmt in covering}
        if len(signatures) == 1 and None not in signatures:
            return covering[:1]
    return covering


def _format_groups(cell_range: Any) -> Iterator[Any]:
    """Yield non-empty unique cell-format range groups covering *cell_range*."""
    grp_enum = cell_range.getUniqueCellFormatRanges().createEnumeration()
    while enum_has_more(grp_enum):
        group = grp_enum.nextElement()
        if group.getCount() > 0:
            yield group


def _collect_mixed_format_groups(ctx: Any, cell_range: Any) -> list[tuple[Any, Any]] | None:
    """Group *cell_range*'s format ranges by identical conditional rules.

    Returns ``(SheetCellRanges, TableConditionalFormat)`` pairs ready for writing,
    or ``None`` if any group has more than one live format. Merging groups with
    identical rules keeps a rule such as ``DUPLICATE`` intact across differently
    formatted cells (e.g. a bold cell in the middle of the range).
    """
    merged: dict[tuple[Any, Any], tuple[Any, Any]] = {}
    for group in _format_groups(cell_range):
        rep_formats = _ensure_table_conditional_format(ctx, group.getByIndex(0).getCellByPosition(0, 0))
        # All sub-ranges in a group share one cell pattern, so the first reflects the group's live IDs.
        live = _sheet_formats_covering(group.getByIndex(0))
        if len(live) > 1:
            return None
        key = (_format_rule_signature(rep_formats), _sheet_rule_signature(live[0]) if live else ())
        if key not in merged:
            merged[key] = (ctx.doc.createInstance("com.sun.star.sheet.SheetCellRanges"), rep_formats)
        # Join adjacent ranges into one block; Calc's setter is very slow with thousands of separate rows.
        merged[key][0].addRangeAddresses(group.getRangeAddresses(), True)
    return list(merged.values())


def _multiple_formats_message(range_str: str, action: str) -> str:
    return (
        f"Multiple conditional formats cover {range_str}; cannot {action}. "
        "Clear the range first or edit the rules in Format \u25b8 Conditional \u25b8 Manage."
    )


def _format_has_special_entry(fmt: Any) -> bool:
    """True when *fmt* holds a non-classic entry (color scale, data bar, icon set, or date).

    ``ConditionEntryType.CONDITION`` is 0. LibreOffice 26.8.3 returns 5 and 6 at
    runtime for imported 2-stop and 3-stop color scales.
    """
    return any(int(fmt.getByIndex(i).getType()) != _CF_TYPE_CONDITION for i in range(fmt.getCount()))


def _format_range_equals(fmt: Any, cell_range: Any) -> bool:
    """True when *fmt* applies to exactly the same rectangle as *cell_range*."""
    addrs = fmt.getPropertyValue("Range").getRangeAddresses()
    if len(addrs) != 1:
        return False
    addr = cell_range.getRangeAddress()
    other = addrs[0]
    return int(other.Sheet) == int(addr.Sheet) and CellRect.from_address(other) == CellRect.from_address(addr)


def _live_formats(cell_range: Any) -> list[Any]:
    """Live sheet-level formats on *cell_range*, dropping stale list rows.

    Callers only need this set when a special format is present, so the walk
    returns ``[]`` when no format from ``_sheet_formats_on`` holds a color
    scale, data bar, icon set, or date condition. ``_sheet_formats_covering``
    already drops a stale ``handleOneRange`` entry
    (``sc/source/core/tool/rangelst.cxx:551``). Unique format groups can each
    carry a different live ID, so this walks the first sub-range of every
    ``getUniqueCellFormatRanges`` group and unions the results by ID.
    """
    if not any(_format_has_special_entry(fmt) for fmt in _sheet_formats_on(cell_range)):
        return []
    by_id: dict[int, Any] = {}
    for group in _format_groups(cell_range):
        for fmt in _sheet_formats_covering(group.getByIndex(0)):
            by_id[int(fmt.ID)] = fmt
    return list(by_id.values())


def _special_format_add_plan(cell_range: Any) -> str | None:
    """How ``conditional_formatting_add`` should treat special formats on *cell_range*.

    ``None`` means no live color scale, data bar, icon set, or date condition.
    ``"append"`` means every live format covers exactly this range and the
    range's ``ConditionalFormat`` state is ``DIRECT_VALUE``, so a classic entry
    can be added beside the special format. After a partial clear the listed
    range can still match while some cells no longer carry the format
    (``AMBIGUOUS_VALUE``); appending then would skip those cells.
    ``"separate"`` means the ranges differ, or the exact range is not
    ``DIRECT_VALUE``, and LibreOffice 26.8 attaches a new ``createByRange``
    format to the cells. ``"leave"`` is the same case below 26.8, where that
    new format would not draw until reload.
    """
    live = _live_formats(cell_range)
    if not any(_format_has_special_entry(fmt) for fmt in live):
        return None
    if (
        all(_format_range_equals(fmt, cell_range) for fmt in live)
        and cell_range.getPropertyState("ConditionalFormat").value == "DIRECT_VALUE"
    ):
        return "append"
    if lo_version_below(26, 8):
        return "leave"
    return "separate"


def _kept_special_message(range_str: str) -> str:
    return _(
        "The rule was not added to {range} because it already has a data bar, "
        "color scale, icon set, or date condition. The existing format was left unchanged."
    ).format(range=range_str)


def _special_remove_message(range_str: str) -> str:
    return _(
        "The rule was not removed from {range} because LibreOffice can't remove "
        "this rule on its own here. Undo the add, or edit the rules in "
        "Format \u25b8 Conditional \u25b8 Manage."
    ).format(range=range_str)


def _formula_to_native(doc: Any, text: str, addr: Any) -> str:
    """Print *text* in the document grammar ``ScConditionEntryObj`` compiles.

    ``ScConditionEntryObj::setPropertyValue`` uses ``GetDocument().GetGrammar()``
    (``sc/source/ui/unoobj/condformatuno.cxx:716-718``), unlike the range
    ``ConditionalFormat`` setter which compiles API grammar.
    """
    if not text:
        return text
    api = make_formula_parser(doc, english=True)
    native = make_formula_parser(doc, english=False)
    tokens = api.parseFormula(text, addr)
    return str(native.printFormula(tokens, addr))


def _classic_entry_count(fmt: Any) -> int:
    return sum(1 for i in range(fmt.getCount()) if int(fmt.getByIndex(i).getType()) == _CF_TYPE_CONDITION)


def _sheet_classic_entry_to_dict(entry: Any, idx: int) -> dict[str, Any]:
    """Convert a sheet-level classic entry to the same keys ``_entry_to_dict`` returns.

    Formulas are in the document's own syntax and style names are display names
    (``ScConditionEntryObj::getPropertyValue``, ``condformatuno.cxx:769-776``),
    unlike the range getter which returns API formulas and programmatic names.
    """
    sheet_op = int(entry.getPropertyValue("Operator"))
    op_name = _SHEET_OP_NAMES.get(sheet_op, str(sheet_op))
    op_code = _OPS.index(op_name) if op_name in _OPS else sheet_op
    f2 = entry.getPropertyValue("Formula2")
    return _rule_dict(
        idx,
        op_code,
        op_name,
        str(entry.getPropertyValue("Formula1") or ""),
        str(f2) if f2 is not None else None,
        str(entry.getPropertyValue("StyleName") or ""),
    )


def _exact_range_formats(cell_range: Any) -> list[Any]:
    """Sheet-level formats whose range is exactly *cell_range*, lowest ID first."""
    return sorted(
        (
            fmt
            for fmt in cell_range.getSpreadsheet().ConditionalFormats.getConditionalFormats()
            if _format_range_equals(fmt, cell_range)
        ),
        key=lambda fmt: int(fmt.ID),
    )


def _bounding_range_for_formats(cell_range: Any, formats: list[Any]) -> Any:
    """Smallest rectangle covering *cell_range* and every address in *formats*."""
    addr = cell_range.getRangeAddress()
    start_col = int(addr.StartColumn)
    start_row = int(addr.StartRow)
    end_col = int(addr.EndColumn)
    end_row = int(addr.EndRow)
    for fmt in formats:
        for other in fmt.getPropertyValue("Range").getRangeAddresses():
            start_col = min(start_col, int(other.StartColumn))
            start_row = min(start_row, int(other.StartRow))
            end_col = max(end_col, int(other.EndColumn))
            end_row = max(end_row, int(other.EndRow))
    return cell_range.getSpreadsheet().getCellRangeByPosition(start_col, start_row, end_col, end_row)


def _closed_snapshot_range(cell_range: Any) -> Any:
    """Grow *cell_range* until no sheet format sticks out of the snapshot box.

    A box that cuts through another format makes Undo restore the cut piece as
    extra formats. Starting from the add range, take the bounding box of every
    format that touches the box, and of every format whose ID is at or above
    the lowest ID in the box, and repeat until the box stops growing.
    LibreOffice gives restored formats new IDs starting at the highest remaining
    ID + 1 (``ScTable::CopyConditionalFormat``,
    ``sc/source/core/data/table2.cxx:697-720``) while the cells keep their old
    IDs. Including those later-ID formats lets the restore put the old IDs back.
    """
    box = cell_range
    while True:
        touching = _sheet_formats_on(box)
        low = min(int(fmt.ID) for fmt in touching)
        later = [
            fmt
            for fmt in box.getSpreadsheet().ConditionalFormats.getConditionalFormats()
            if int(fmt.ID) >= low
        ]
        grown = _bounding_range_for_formats(box, later)
        if CellRect.from_address(grown.getRangeAddress()) == CellRect.from_address(box.getRangeAddress()):
            return grown
        box = grown


def _record_range_snapshot(cell_range: Any) -> None:
    """Record the range's attributes and conditional formats for Undo.

    ``setPropertyToDefault`` on any cell attribute runs ``ClearItems``, which
    copies the marked cells into an undo document (``ScDocFunc::ClearItems``,
    ``sc/source/ui/docshell/docfunc.cxx:4205``). ``ScUndoClearItems::Undo``
    (``sc/source/ui/undo/undoblk.cxx:2206``) puts those attributes back through
    ``ScTable::CopyConditionalFormat``. The call is only that snapshot; its one
    side effect is clearing foreign XML attributes on the cells, which Undo
    restores.
    """
    cell_range.setPropertyToDefault("UserDefinedAttributes")


def _sheet_style_display_name(doc: Any, programmatic: str) -> str:
    """Display name ``ScConditionEntryObj`` stores for a cell style.

    A sheet-level entry keeps the text as given (``condformatuno.cxx:709``).
    The range setter converts the programmatic name first (``fmtuno.cxx:541``).
    """
    return str(doc.getStyleFamilies().getByName("CellStyles").getByName(programmatic).DisplayName)


def _write_classic_entry(target: Any, sheet_op: int, native1: str, native2: str, style: str) -> None:
    pos = int(target.getCount())
    target.createEntry(_CF_TYPE_CONDITION, pos)
    entry = target.getByIndex(pos)
    entry.setPropertyValue("Operator", sheet_op)
    if native1:
        entry.setPropertyValue("Formula1", native1)
    if native2:
        entry.setPropertyValue("Formula2", native2)
    entry.setPropertyValue("StyleName", style)


def _classic_format_on_exact_range(cell_range: Any) -> Any | None:
    """Lowest-ID classic-only format that is live on every cell of *cell_range*.

    After a partial clear the sheet list can still name the old rectangle while
    some cells no longer carry the format (``handleOneRange``,
    ``sc/source/core/tool/rangelst.cxx:551-577``). Appending then would skip
    those cells, so the ID must appear in ``_sheet_formats_covering`` for the
    first sub-range of every unique format group.
    """
    for fmt in _exact_range_formats(cell_range):
        if _format_has_special_entry(fmt):
            continue
        fmt_id = int(fmt.ID)
        live = True
        for group in _format_groups(cell_range):
            if fmt_id not in [int(other.ID) for other in _sheet_formats_covering(group.getByIndex(0))]:
                live = False
                break
        if live:
            return fmt
    return None


def _native_formulas(doc: Any, cell_range: Any, formula1: str, formula2: str) -> tuple[str, str]:
    range_addr = cell_range.getRangeAddress()
    addr = make_cell_address(range_addr.Sheet, range_addr.StartColumn, range_addr.StartRow)
    return _formula_to_native(doc, formula1, addr), _formula_to_native(doc, formula2, addr)


def _write_with_snapshot(
    doc: Any,
    snapshot_range: Any,
    title: str,
    undo_fn: Callable[[], None],
    redo_fn: Callable[[], Any],
) -> Any:
    """Record a range snapshot, register *undo_fn* / *redo_fn*, and run *redo_fn* as the first write.

    The snapshot is recorded first so Undo runs *undo_fn* before the native restore;
    the other way round, *undo_fn* could remove a restored format.
    """
    with UndoStepOrRollback(doc, title):
        _record_range_snapshot(snapshot_range)
        add_undo_action(doc.getUndoManager(), title, undo_fn, redo_fn)
        return redo_fn()


def _append_classic_beside_special(
    doc: Any,
    cell_range: Any,
    operator: str,
    formula1: str,
    formula2: str,
    style: str,
    title: str,
) -> int:
    """Add a classic entry to the lowest-ID live format covering *cell_range*.

    The range ``ConditionalFormat`` setter deletes every format on the range
    (``sc/source/ui/unoobj/cellsuno.cxx:2233-2240``), so this mutates the already
    attached sheet-level format instead. ``createEntry`` records no undo
    (``condformatuno.cxx:466``), and ``removeByIndex`` rejects every valid index
    (``condformatuno.cxx:507``). Undo therefore records a native attribute
    snapshot first and leaves the restore to put the format back; a Python
    ``removeByID`` would drop the data bar when LibreOffice did not record the
    snapshot (an array formula crossing the add range). In that array case the
    added rule stays after Undo, and Redo writes it a second time. Redo looks
    the format up by range because its ID changes after Undo.
    """
    sheet_op = _SHEET_OPS[operator]
    native1, native2 = _native_formulas(doc, cell_range, formula1, formula2)
    display_style = _sheet_style_display_name(doc, style)

    def _append() -> None:
        _write_classic_entry(_exact_range_formats(cell_range)[0], sheet_op, native1, native2, display_style)

    _write_with_snapshot(doc, cell_range, title, lambda: None, _append)
    return _classic_entry_count(_exact_range_formats(cell_range)[0])


def _add_separate_classic_format(
    doc: Any,
    cell_range: Any,
    operator: str,
    formula1: str,
    formula2: str,
    style: str,
    title: str,
) -> int:
    """Add a classic rule on *cell_range* beside a special format.

    LibreOffice 26.8 ``createByRange`` attaches the format to the cells. If a
    classic-only format is live on every cell of this exact range, append to it
    so a second table-wide add does not leave two classic formats on a column
    that has no data bar. The snapshot grows until no sheet format sticks out
    and every later-ID format is inside the box, so Undo restores a neighbour
    that the first bounding box would cut and LibreOffice can put the old IDs
    back (``ScTable::CopyConditionalFormat``,
    ``sc/source/core/data/table2.cxx:697-720``). Undo of a format this add
    created is ``removeByID``; Undo of an append relies on the native restore,
    as on the exact-range path. Redo repeats the same write. If an array
    formula crosses the edge of the snapshot box, LibreOffice does not record
    the snapshot: Undo then removes the created rule, but ``removeByID`` leaves
    the ID on the cells (``condformatuno.cxx:363``), and the next format created
    can take that ID and also apply there.
    """
    sheet_op = _SHEET_OPS[operator]
    native1, native2 = _native_formulas(doc, cell_range, formula1, formula2)
    display_style = _sheet_style_display_name(doc, style)
    snapshot_range = _closed_snapshot_range(cell_range)
    created = _classic_format_on_exact_range(cell_range) is None

    def _write() -> Any:
        existing = _classic_format_on_exact_range(cell_range)
        if existing is not None:
            _write_classic_entry(existing, sheet_op, native1, native2, display_style)
            return existing
        sheet = cell_range.getSpreadsheet()
        ranges = doc.createInstance("com.sun.star.sheet.SheetCellRanges")
        ranges.addRangeAddress(cell_range.getRangeAddress(), False)
        cf_id = sheet.ConditionalFormats.createByRange(ranges)
        fmt = next(cf for cf in sheet.ConditionalFormats.getConditionalFormats() if int(cf.ID) == int(cf_id))
        _write_classic_entry(fmt, sheet_op, native1, native2, display_style)
        return fmt

    def _undo_write() -> None:
        if not created:
            return
        fmt = _exact_range_formats(cell_range)[-1]
        cell_range.getSpreadsheet().ConditionalFormats.removeByID(int(fmt.ID))

    return _classic_entry_count(_write_with_snapshot(doc, snapshot_range, title, _undo_write, _write))


def _sheet_rule_signature(fmt: Any) -> tuple[tuple[int, str, str, str], ...] | None:
    """Comparable tuple of classic rules in a sheet-level ``ConditionalFormat``.

    Returns ``None`` if any entry is not a classic condition
    (``ConditionEntryType.CONDITION == 0``), so color scales, data bars, icon
    sets, and date conditions are never flattened into a single legacy format.
    """
    out: list[tuple[int, str, str, str]] = []
    for idx in range(fmt.getCount()):
        entry = fmt.getByIndex(idx)
        if int(entry.getType()) != 0:
            return None
        out.append((
            int(entry.getPropertyValue("Operator")),
            str(entry.getPropertyValue("Formula1") or ""),
            str(entry.getPropertyValue("Formula2") or ""),
            str(entry.getPropertyValue("StyleName") or ""),
        ))
    return tuple(out)


def _read_conditional_format(cell_range: Any) -> Any:
    """Read ``ConditionalFormat`` for *cell_range*, recovering split-ID ranges with identical rules.

    After Undo of a partial-overlap edit, LibreOffice can leave cells in a range
    carrying the exact same rules under distinct ``ATTR_CONDITIONAL`` IDs, which
    makes ``ScCellRangesBase::GetOnePropertyValue`` return an empty container
    (``SfxItemState::DONTCARE``). Recover the first format group's container only
    when every sheet-level format touching *cell_range* holds the same classic
    rules (distinguishing overlapping formats, non-classic entries, and
    ``ConditionFormatOperator`` modes the legacy view reports as ``NONE``) and
    every cell format group shares that rule list and source position.
    """
    formats = cell_range.getPropertyValue("ConditionalFormat")
    if formats is None or formats.getCount() > 0:
        return formats
    signatures = {_sheet_rule_signature(fmt) for fmt in _sheet_formats_on(cell_range)}
    if len(signatures) != 1 or None in signatures:
        return formats
    common: Any = None
    common_sig: tuple[tuple[int, str, str, str, int, int], ...] | None = None
    for group in _format_groups(cell_range):
        rep_formats = group.getByIndex(0).getCellByPosition(0, 0).getPropertyValue("ConditionalFormat")
        if rep_formats is None or rep_formats.getCount() == 0:
            return formats
        sig = _format_rule_signature(rep_formats)
        if common_sig is None:
            common = rep_formats
            common_sig = sig
        elif sig != common_sig:
            return formats
    return common if common is not None else formats


def _ensure_table_conditional_format(ctx: Any, cell_range: Any) -> Any:
    """Return ``TableConditionalFormat`` for *cell_range*, creating it if missing.

    LibreOffice's ``cellsuno.cxx ScCellRangesBase::GetOnePropertyValue``
    (``SC_WID_UNO_CONDFMT``) returns an entries object whenever the range has
    an attribute pattern, so creation is only the fallback for a range with none.
    """
    formats = _read_conditional_format(cell_range)
    if formats is not None:
        return formats
    return ctx.ctx.getServiceManager().createInstanceWithContext("com.sun.star.sheet.TableConditionalFormat", ctx.ctx)


def _replace_conditional_format(doc: Any, cell_range: Any, title: str, formats: Any) -> None:
    """Reset and write *formats* to ``ConditionalFormat`` in one undo step.

    ``ScCellRangesBase::SetOnePropertyValue`` (``SC_WID_UNO_CONDFMT``,
    ``sc/source/ui/unoobj/cellsuno.cxx:2212-2258``) removes existing entries via
    ``RemoveCondFormatData`` / ``DeleteArea`` without recording undo and skips
    ``ReplaceConditionalFormat`` when *formats* is empty. Calling
    ``setPropertyToDefault("ConditionalFormat")`` first runs ``ClearItems`` on
    ``ATTR_CONDITIONAL``, which records the prior rules so Undo restores them,
    while the trailing write updates ``sheet.ConditionalFormats`` (including
    clearing it when *formats* is empty). When *formats* is empty, an extra redo
    action repeats that empty write because ``ScUndoClearItems::Redo`` clears
    only cell attributes and leaves the restored sheet-level list entry behind.
    """
    with UndoStepOrRollback(doc, title):
        cell_range.setPropertyToDefault("ConditionalFormat")
        cell_range.setPropertyValue("ConditionalFormat", formats)
        if formats.getCount() == 0:
            add_undo_action(
                doc.getUndoManager(),
                title,
                lambda: None,
                lambda: cell_range.setPropertyValue("ConditionalFormat", formats),
            )


def _classic_rules_from_formats(formats: list[Any]) -> list[dict[str, Any]]:
    """Convert sheet-level formats (lowest ID first) to classic rule dicts."""
    rules: list[dict[str, Any]] = []
    for fmt in sorted(formats, key=lambda item: int(item.ID)):
        for idx in range(fmt.getCount()):
            entry = fmt.getByIndex(idx)
            if int(entry.getType()) != _CF_TYPE_CONDITION:
                continue
            rules.append(_sheet_classic_entry_to_dict(entry, len(rules)))
    return rules


def _range_rules(cell_range: Any, *, has_special: bool | None = None) -> list[dict[str, Any]]:
    """Return classic rules on *cell_range* in API syntax.

    When *has_special* is passed (the whole-sheet path precomputes it from one
    read of ``sheet.ConditionalFormats``), plain ranges skip ``_live_formats`` so
    listing a sheet with many formats stays linear.
    """
    if has_special is None:
        live = _live_formats(cell_range)
        has_special = any(_format_has_special_entry(fmt) for fmt in live)
    elif has_special:
        live = _live_formats(cell_range)
    else:
        live = []
    if has_special:
        # The range ConditionalFormat getter returns only the lowest live ID
        # (cellsuno.cxx:2406-2412). A classic rule in its own format above a
        # data bar would otherwise list as empty.
        return _classic_rules_from_formats(live)
    formats = _read_conditional_format(cell_range)
    return [_entry_to_dict(formats.getByIndex(i), i) for i in range(formats.getCount())] if formats is not None else []


class ListConditionalFormats(ToolCalcConditionalBase):
    """List conditional formatting rules on a cell range."""

    name: str | None = "conditional_formatting_list"
    description: str = "List conditional formatting rules on a Calc cell range. Returns operator, formulas, and applied cell style for each rule. Extended LibreOffice operators (e.g. DUPLICATE) use operator_code when present."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"range": {"type": "array", "items": {"type": "string"}, "description": f"Cell range (A1:D10 or a named range); omit to list every conditional format on the active sheet, including rules on blank cells (each rule then includes its range and per-range index). {CALC_SHEET_PREFIX_NOTE}"}}, "required": []}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge = CalcBridge(ctx.doc)
        raw_range = kwargs.get("range")
        # Omitted or empty: list all conditional formats on the active sheet. Given: it must name exactly one block.
        range_str = range_args(raw_range, exactly_one=True)[0] if raw_range else None

        if range_str is not None:
            cell_range = bridge.resolve_range_or_address(range_str)
            resolved_range_name = range_str
            rules = _range_rules(cell_range)
        else:
            sheet = bridge.get_active_sheet()
            cursor = sheet.createCursor()
            cursor.gotoStartOfUsedArea(False)
            cursor.gotoEndOfUsedArea(True)
            fmts = sorted(sheet.ConditionalFormats.getConditionalFormats(), key=lambda item: int(item.ID))
            cached = [(_format_has_special_entry(fmt), fmt.getPropertyValue("Range").getRangeAddresses()) for fmt in fmts]
            special_rects = [CellRect.from_address(a) for special, addrs in cached if special for a in addrs]
            rules: list[dict[str, Any]] = []
            seen: set[CellRect] = set()
            live_addrs: list[Any] = []
            for _special, addrs in cached:
                for addr in addrs:
                    rect = CellRect.from_address(addr)
                    if rect in seen:
                        continue
                    seen.add(rect)
                    rng = sheet.getCellRangeByPosition(*rect)
                    if rng.getPropertyState("ConditionalFormat").value == "DEFAULT_VALUE":
                        continue
                    live_addrs.append(addr)
                    has_special = any(rect.overlaps(sr) for sr in special_rects)
                    rng_label = format_range_address(addr)
                    rules.extend({"range": rng_label, **rule} for rule in _range_rules(rng, has_special=has_special))
            if live_addrs:
                base = cursor.getRangeAddress()
                start_col = min([int(base.StartColumn), *(int(a.StartColumn) for a in live_addrs)])
                start_row = min([int(base.StartRow), *(int(a.StartRow) for a in live_addrs)])
                end_col = max([int(base.EndColumn), *(int(a.EndColumn) for a in live_addrs)])
                end_row = max([int(base.EndRow), *(int(a.EndRow) for a in live_addrs)])
                resolved_range_name = format_range_address(
                    sheet.getCellRangeByPosition(start_col, start_row, end_col, end_row).getRangeAddress()
                )
            else:
                resolved_range_name = format_range_address(cursor.getRangeAddress())

        return make_tool_ok(range=resolved_range_name, rules=rules, count=len(rules))


def _inline_style_name(bg: int | None, font: int | None, bold: bool | None) -> str:
    """Return a deterministic hidden CellStyle name for inline conditional formatting."""
    parts = ["WA CF"]
    if bg is not None:
        parts.append(f"bg #{bg:06X}")
    if font is not None:
        parts.append(f"font #{font:06X}")
    if bold is not None:
        parts.append("bold" if bold else "not bold")
    return " ".join(parts)


def _inline_style_has_look(style: Any, bg: int | None, font: int | None, bold: bool | None) -> bool:
    """True when *style* already has the requested inline colours and weight.

    A style can exist without any values of its own.
    """
    if bg is not None and (
        style.getPropertyState("CellBackColor").value != "DIRECT_VALUE"
        or int(style.getPropertyValue("CellBackColor")) != bg
    ):
        return False
    if font is not None and (
        style.getPropertyState("CharColor").value != "DIRECT_VALUE"
        or int(style.getPropertyValue("CharColor")) != font
    ):
        return False
    if bold is not None:
        want = FontWeight.BOLD if bold else FontWeight.NORMAL
        if (
            style.getPropertyState("CharWeight").value != "DIRECT_VALUE"
            or float(style.getPropertyValue("CharWeight")) != float(want)
        ):
            return False
    return True


def _protected_sheet_name(doc: Any) -> str | None:
    """Name of the first protected sheet, or None.

    ``ScStyleObj`` refuses every cell-style change while any sheet is protected
    (``lcl_AnyTabProtected``, ``sc/source/ui/unoobj/styleuno.cxx:424``).
    """
    sheets = doc.getSheets()
    for idx in range(sheets.getCount()):
        sheet = sheets.getByIndex(idx)
        if sheet.isProtected():
            return str(sheet.getName())
    return None


class AddConditionalFormat(ToolCalcConditionalBase):
    """Add a conditional formatting rule to a cell range."""

    name: str | None = "conditional_formatting_add"
    description: str = (
        "Add a conditional formatting rule to a Calc cell range. "
        "Applies a cell style when the condition is met. "
        "Pass style or inline formatting (bg_color, font_color, bold), not both. "
        "DUPLICATE and NOT_DUPLICATE highlight duplicate or unique values in the range; "
        "formula1 may be omitted or empty for those. "
        "Use formula2 for BETWEEN and NOT_BETWEEN."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "range": {"type": "array", "items": {"type": "string"}, "description": f"Cell range to apply the rule to (A1:D10 or a named range). {CALC_SHEET_PREFIX_NOTE}"},
            "operator": {"type": "string", "enum": _OPS[1:], "description": "Condition operator."},
            "formula1": {"type": "string", "description": ("First formula/value. For FORMULA, the condition in Calc syntax (e.g. 'A1>100' or 'AND($A1>1;$A1<5)'). For value comparisons, the threshold (e.g. '50'). Omit or leave empty for DUPLICATE / NOT_DUPLICATE.")},
            "formula2": {"type": "string", "description": "Second value (required for BETWEEN and NOT_BETWEEN)."},
            "style": {"type": "string", "description": ("Cell style to apply when condition is true. Use style_list with family='CellStyles' to see available styles.")},
            "bg_color": color_param("Inline formatting instead of style: creates (or reuses) a hidden cell style named from the formatting."),
            "font_color": color_param("Inline formatting instead of style: creates (or reuses) a hidden cell style named from the formatting."),
            "bold": {"type": "boolean", "description": "Inline formatting instead of style: creates (or reuses) a hidden cell style named from the formatting."},
        },
        "required": ["range", "operator"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge = CalcBridge(ctx.doc)
        range_str = range_args(kwargs.get("range"), exactly_one=True)[0]

        operator = kwargs["operator"]
        style_name = kwargs.get("style")
        bg, err = opt_color(kwargs, "bg_color")
        if err:
            return self._tool_error(err, code="INVALID_PARAM")
        font, err = opt_color(kwargs, "font_color")
        if err:
            return self._tool_error(err, code="INVALID_PARAM")
        bold = kwargs.get("bold")
        inline = bg is not None or font is not None or bold is not None

        if style_name and inline:
            return self._tool_error("Pass style or inline formatting (bg_color, font_color, bold), not both.", code="INVALID_PARAM")
        if not style_name and not inline:
            return self._tool_error("Pass style, or bg_color / font_color / bold.", code="INVALID_PARAM")

        formula1 = kwargs.get("formula1") or ""
        formula2 = kwargs.get("formula2") or ""

        # The schema enum only admits _OPS[1:]'s upper-case names; the index is the ConditionOperator2 code.
        idx = _OPS.index(operator)

        if operator in ("BETWEEN", "NOT_BETWEEN") and not formula2.strip():
            return self._tool_error("formula2 is required for BETWEEN and NOT_BETWEEN.", code="MISSING_FORMULA")
        if operator not in ("DUPLICATE", "NOT_DUPLICATE") and not formula1.strip():
            return self._tool_error("formula1 is required for this operator.", code="MISSING_FORMULA")

        cell_styles = ctx.doc.getStyleFamilies().getByName("CellStyles")
        if style_name and not cell_styles.hasByName(style_name):
            return self._tool_error(
                f"Unknown cell style '{style_name}'.",
                code="INVALID_STYLE",
                **name_miss_details(
                    style_name,
                    list(cell_styles.getElementNames()),
                    "style_list with family='CellStyles'",
                ),
            )

        # Resolve the target range and check protection before creating an inline
        # style so an invalid range or protected sheet leaves no orphan style.
        # ScDocFunc::ReplaceConditionalFormat (sc/source/ui/docshell/docfunc.cxx:5732)
        # refuses any protected sheet regardless of cell lock.
        cell_range = bridge.resolve_range_or_address(range_str)
        check_editable(ctx.doc, cell_range=cell_range, allow_unlocked=False)
        special_plan = _special_format_add_plan(cell_range)
        if special_plan == "leave":
            return make_tool_ok(range=range_str, message=_kept_special_message(range_str))
        formats = _ensure_table_conditional_format(ctx, cell_range)
        mixed = formats.getCount() == 0 and cell_range.getPropertyState("ConditionalFormat").value != "DEFAULT_VALUE"
        group_writes: list[tuple[Any, Any]] = []
        if special_plan is None and mixed:
            grouped = _collect_mixed_format_groups(ctx, cell_range)
            if grouped is None:
                return self._tool_error(_multiple_formats_message(range_str, "add a rule without overwriting them"), code="INVALID_PARAM")
            group_writes = grouped
            if len(group_writes) > 1 and operator in ("DUPLICATE", "NOT_DUPLICATE"):
                return self._tool_error(
                    f"{operator} cannot be added across {range_str} because cells in that range have different conditional formats. "
                    "Clear the range first or edit the rules in Format \u25b8 Conditional \u25b8 Manage.",
                    code="INVALID_PARAM",
                )
        # Refuse before creating any inline style so nothing is overwritten or orphaned.
        elif special_plan is None and len(_sheet_formats_covering(cell_range)) > 1:
            return self._tool_error(_multiple_formats_message(range_str, "add a rule without overwriting them"), code="INVALID_PARAM")
        ra = cell_range.getRangeAddress()
        addr = make_cell_address(ra.Sheet, ra.StartColumn, ra.StartRow)

        formula1 = to_api(ctx.doc, formula1, addr)
        formula2 = to_api(ctx.doc, formula2, addr)
        dialects = FormulaDialects(ctx.doc)
        to_check: list[tuple[str, str]] = []
        if operator not in ("DUPLICATE", "NOT_DUPLICATE") and formula1:
            to_check.append((formula1, _("conditional format formula1")))
        if operator in ("BETWEEN", "NOT_BETWEEN") and formula2:
            to_check.append((formula2, _("conditional format formula2")))
        for expr, where in to_check:
            # Reject unparseable formulas before creating any inline style: Calc
            # stores them verbatim and ODS round-trip turns them into ``0``.
            unread = dialects.unreadable_parts(expr, addr)
            if unread:
                message, details = unreadable_content_error(
                    ctx.doc, expr, unread, addr, where=where, suggest_quotes=True,
                )
                return self._tool_error(message, code="INVALID_PARAM", **details)

        created: bool | None = None
        if inline:
            resolved_style = _inline_style_name(bg, font, bold)
            st = cell_styles.getByName(resolved_style) if cell_styles.hasByName(resolved_style) else None
            created = st is None
            if st is None or not _inline_style_has_look(st, bg, font, bold):
                # Creating or rewriting a cell style fails while any sheet is protected
                # (``ScStyleObj::setPropertyValue_Impl``, ``styleuno.cxx:1542``). Values set
                # before ``insertByName`` are dropped, so refuse before inserting.
                protected_name = _protected_sheet_name(ctx.doc)
                if protected_name is not None:
                    return self._tool_error(
                        f"Sheet '{protected_name}' is protected. LibreOffice doesn't allow new colors "
                        "for rules while a sheet is protected. "
                        'Pass style with an existing cell style such as "Good" or "Bad".',
                        code="CELLS_PROTECTED",
                    )
                if st is None:
                    st = ctx.doc.createInstance("com.sun.star.style.CellStyle")
                    cell_styles.insertByName(resolved_style, st)
                # Re-apply properties on reuse so user edits to the hidden style do not stick.
                if bg is not None:
                    st.setPropertyValue("CellBackColor", bg)
                    clear_complex_color(st, "CellBackgroundComplexColor", doc=ctx.doc)
                if font is not None:
                    st.setPropertyValue("CharColor", font)
                    clear_complex_color(st, "CharComplexColor", doc=ctx.doc)
                if bold is not None:
                    st.setPropertyValue("CharWeight", FontWeight.BOLD if bold else FontWeight.NORMAL)
                # Hidden keeps the Styles deck clean while Calc's Conditional Formatting dialog
                # still lists the style (condformatdlgentry.cxx FillStyleListBox uses SfxStyleSearchBits::All,
                # include/svl/style.hxx). Style insertion is not undoable (styleuno.cxx
                # ScStyleFamilyObj::insertByName), so Ctrl+Z removes the rule and leaves the unused style.
                st.setPropertyValue("Hidden", True)
        else:
            assert isinstance(style_name, str)
            resolved_style = style_name

        if special_plan in ("append", "separate"):
            writer = _append_classic_beside_special if special_plan == "append" else _add_separate_classic_format
            rule_count = writer(
                ctx.doc,
                cell_range,
                operator,
                formula1,
                formula2,
                resolved_style,
                _("WriterAgent: Add conditional format"),
            )
        else:
            props = [
                create_property_value("Operator", idx),
                create_property_value("Formula1", formula1),
                create_property_value("SourcePosition", addr),
            ]
            if formula2:
                props.append(create_property_value("Formula2", formula2))
            props.append(create_property_value("StyleName", resolved_style))

            if mixed:
                prop_tuple = tuple(props)
                for _grp, group_formats in group_writes:
                    group_formats.addNew(prop_tuple)
                # Write the empty container to the whole range before each group so
                # Redo clears stale entries when the sub-range rule is at the top.
                with UndoStepOrRollback(ctx.doc, _("WriterAgent: Add conditional format")):
                    cell_range.setPropertyToDefault("ConditionalFormat")
                    cell_range.setPropertyValue("ConditionalFormat", formats)
                    for group, group_formats in group_writes:
                        group.setPropertyValue("ConditionalFormat", group_formats)
                # Report the largest rule count across merged groups.
                rule_count = max(gf.getCount() for _grp, gf in group_writes)
            else:
                formats.addNew(tuple(props))
                _replace_conditional_format(ctx.doc, cell_range, _("WriterAgent: Add conditional format"), formats)
                rule_count = formats.getCount()

        log.info("Conditional format added to %s.", range_str.upper())
        extras = {"style": resolved_style, "style_created": created} if inline else {}
        return make_tool_ok(range=range_str, rule_count=rule_count, **extras)


class RemoveConditionalFormats(ToolCalcConditionalBase):
    """Remove or clear conditional formatting rules from a cell range."""

    name: str | None = "conditional_formatting_remove"
    description: str = "Remove a conditional formatting rule from a Calc cell range by index, or clear all rules if no index is provided. Use conditional_formatting_list to see current rules and their indices."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {"range": {"type": "array", "items": {"type": "string"}, "description": f"Cell range (A1:D10 or a named range). {CALC_SHEET_PREFIX_NOTE}"}, "rule_index": {"type": "integer", "description": "0-based index of the rule to remove. If omitted, all rules are cleared."}},
        "required": ["range"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge = CalcBridge(ctx.doc)
        range_str = range_args(kwargs.get("range"), exactly_one=True)[0]
        index = kwargs.get("rule_index")

        cell_range = bridge.resolve_range_or_address(range_str)
        check_editable(ctx.doc, cell_range=cell_range, allow_unlocked=False)
        formats = _read_conditional_format(cell_range)

        if index is not None:
            live = _live_formats(cell_range)
            if any(_format_has_special_entry(fmt) for fmt in live):
                if not any(_classic_entry_count(fmt) for fmt in live):
                    return self._tool_error(f"No conditional formats on {range_str}.", code="INVALID_PARAM")
                return self._tool_error(_special_remove_message(range_str), code="INVALID_PARAM")
            # Guard against GetOnePropertyValue returning only rIndex[0] (see _sheet_formats_covering).
            if len(_sheet_formats_covering(cell_range)) > 1:
                return self._tool_error(_multiple_formats_message(range_str, "remove a single rule by index"), code="INVALID_PARAM")
            if formats is None or formats.getCount() == 0:
                return self._tool_error(f"No conditional formats on {range_str}.", code="INVALID_PARAM")
            if 0 <= index < formats.getCount():
                formats.removeByIndex(index)
                _replace_conditional_format(ctx.doc, cell_range, _("WriterAgent: Remove conditional format"), formats)
                return make_tool_ok(range=range_str, removed_index=index)
            return self._tool_error(f"Rule index {index} not found on {range_str}.", code="INVALID_PARAM")
        # The guard reads the cell attribute, which every format type sets, color scales
        # included. sheet.ConditionalFormats keeps a stale row after a partial clear
        # (handleOneRange, sc/source/core/tool/rangelst.cxx:551), so a guard on that list
        # would record an empty undo step each time those cells are cleared again.
        if formats is not None and cell_range.getPropertyState("ConditionalFormat").value != "DEFAULT_VALUE":
            formats.clear()
            _replace_conditional_format(ctx.doc, cell_range, _("WriterAgent: Remove conditional format"), formats)
        return make_tool_ok(range=range_str, cleared=True)
