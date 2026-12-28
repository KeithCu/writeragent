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
from plugin.framework.errors import make_tool_ok, name_miss_details, uno_read
from plugin.framework.i18n import _
from plugin.framework.uno_context import create_property_value, enum_has_more
from plugin.calc.address_utils import format_range_address
from plugin.calc.base import CALC_SHEET_PREFIX_NOTE, ToolCalcConditionalBase
from plugin.calc.bridge import CalcBridge
from plugin.calc.calc_utils import range_args
from plugin.calc.cells import opt_color
from plugin.calc.formula_dialect import make_cell_address, to_api
from plugin.calc.manipulator import check_editable
from plugin.doc.visual_helpers import clear_complex_color, color_param

from com.sun.star.awt import FontWeight

if TYPE_CHECKING:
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


def _entry_to_dict(entry: Any, idx: int) -> dict[str, Any]:
    """Convert a conditional entry to a readable dict."""
    result: dict[str, Any] = {"index": idx}
    op_code = int(entry.getConditionOperator())
    op_name = _OPS[op_code] if 0 <= op_code < len(_OPS) else str(op_code)
    result["operator_code"] = op_code
    result["operator"] = op_name
    f1 = entry.getFormula1()
    if f1:
        result["formula1"] = f1
    f2 = entry.getFormula2()
    if op_name in ("BETWEEN", "NOT_BETWEEN") and f2 is not None:
        result["formula2"] = f2
    sn = entry.getStyleName()
    if sn:
        result["style"] = sn

    return result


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


def _sheet_formats_covering(cell_range: Any) -> list[Any]:
    """Return ``sheet.ConditionalFormats`` entries whose ``Range`` covers all of *cell_range*."""
    addr = cell_range.getRangeAddress()
    target_cells = _addr_cell_count(addr)
    return [
        fmt
        for fmt in _sheet_formats_on(cell_range)
        if sum(_addr_cell_count(a) for a in fmt.getPropertyValue("Range").queryIntersection(addr).getRangeAddresses()) == target_cells
    ]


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
    grp_enum = cell_range.getUniqueCellFormatRanges().createEnumeration()
    common: Any = None
    common_sig: tuple[tuple[int, str, str, str, int, int], ...] | None = None
    while enum_has_more(grp_enum):
        group = grp_enum.nextElement()
        if group.getCount() == 0:
            continue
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
            um = uno_read(lambda: doc.getUndoManager(), None)
            if um is not None:
                add_undo_action(
                    um,
                    title,
                    lambda: None,
                    lambda: cell_range.setPropertyValue("ConditionalFormat", formats),
                )


class ListConditionalFormats(ToolCalcConditionalBase):
    """List conditional formatting rules on a cell range."""

    name: str | None = "conditional_formatting_list"
    description: str = "List conditional formatting rules on a Calc cell range. Returns operator, formulas, and applied cell style for each rule. Extended LibreOffice operators (e.g. DUPLICATE) use operator_code when present."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"range": {"type": "array", "items": {"type": "string"}, "description": f"Cell range (A1:D10 or a named range); omit to scan the used area. {CALC_SHEET_PREFIX_NOTE}"}}, "required": []}

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge = CalcBridge(ctx.doc)
        raw_range = kwargs.get("range")
        # Omitted or empty: list the used area. Given: it must name exactly one block.
        range_str = range_args(raw_range, exactly_one=True)[0] if raw_range else None

        if range_str is not None:
            cell_range = bridge.resolve_range_or_address(range_str)
            resolved_range_name = range_str
        else:
            sheet = bridge.get_active_sheet()
            cursor = sheet.createCursor()
            cursor.gotoStartOfUsedArea(False)
            cursor.gotoEndOfUsedArea(True)
            cell_range = cursor
            addr = cell_range.getRangeAddress()
            resolved_range_name = format_range_address(addr)

        formats = _read_conditional_format(cell_range)
        rules = [_entry_to_dict(formats.getByIndex(i), i) for i in range(formats.getCount())] if formats is not None else []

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
        # Same full-coverage guard as RemoveConditionalFormats: GetOnePropertyValue
        # (cellsuno.cxx:2406-2412) reads only rIndex[0], while SetOnePropertyValue
        # (cellsuno.cxx:2233-2240) strips every format on the range. Refuse before
        # creating any inline style so nothing is overwritten or orphaned.
        # Merging via TableConditionalFormat cannot preserve non-classic entries or
        # SourcePosition (condformatuno.cxx:67-76, 772-785) and would resurrect
        # deleted rules left stale by handleOneRange (rangelst.cxx:551-577).
        if len(_sheet_formats_covering(cell_range)) > 1:
            return self._tool_error(
                f"Multiple conditional formats cover {range_str}; cannot add a rule without overwriting them.",
                code="INVALID_PARAM",
            )
        ra = cell_range.getRangeAddress()
        addr = make_cell_address(ra.Sheet, ra.StartColumn, ra.StartRow)

        created: bool | None = None
        if inline:
            resolved_style = _inline_style_name(bg, font, bold)
            if cell_styles.hasByName(resolved_style):
                st = cell_styles.getByName(resolved_style)
                created = False
            else:
                st = ctx.doc.createInstance("com.sun.star.style.CellStyle")
                cell_styles.insertByName(resolved_style, st)
                created = True
            # Re-apply properties even on reuse so user edits to the hidden style do not stick.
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

        formula1 = to_api(ctx.doc, formula1, addr)
        formula2 = to_api(ctx.doc, formula2, addr)

        props = [
            create_property_value("Operator", idx),
            create_property_value("Formula1", formula1),
            create_property_value("SourcePosition", addr),
        ]
        if formula2:
            props.append(create_property_value("Formula2", formula2))
        props.append(create_property_value("StyleName", resolved_style))

        formats = _ensure_table_conditional_format(ctx, cell_range)
        formats.addNew(tuple(props))
        _replace_conditional_format(ctx.doc, cell_range, _("WriterAgent: Add conditional format"), formats)

        log.info("Conditional format added to %s.", range_str.upper())
        if inline:
            return make_tool_ok(range=range_str, rule_count=formats.getCount(), style=resolved_style, style_created=created)
        return make_tool_ok(range=range_str, rule_count=formats.getCount())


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
            # ScCellRangesBase::GetOnePropertyValue (sc/source/ui/unoobj/cellsuno.cxx:2406-2412)
            # returns only rIndex[0] when a range is uniformly covered by multiple formats,
            # while SetOnePropertyValue (cellsuno.cxx:2233-2240) strips all of them.
            # Require full coverage rather than mere overlap because handleOneRange
            # (sc/source/core/tool/rangelst.cxx:551-577) trims overwritten top rows to
            # nDeleteRow1+1, leaving stale entries that still touch the overwritten range;
            # a sub-range wholly inside those stale rows is still refused because both entries cover it.
            if len(_sheet_formats_covering(cell_range)) > 1:
                return self._tool_error(
                    f"Multiple conditional formats cover {range_str}; cannot remove a single rule by index.",
                    code="INVALID_PARAM",
                )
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
