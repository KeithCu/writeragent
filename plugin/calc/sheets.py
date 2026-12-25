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
"""Calc sheet management tools (list, switch, create, rename, delete, protect, copy, move, hide, summary)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
import uno

from plugin.doc.compound_undo import UndoStepOrRollback
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE
from plugin.framework.errors import ToolExecutionError, is_disposal, make_tool_ok
from plugin.framework.i18n import _
from plugin.framework.prompts import SHEETS_CREATED_NOT_POPULATED_INSTRUCTION
from plugin.framework.tool import ToolBase

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

from plugin.calc.address_utils import format_address, format_range
from plugin.calc.base import ToolCalcSheetBase
from plugin.calc.bridge import CalcBridge, filter_agent_sheet_names, is_agent_visible_sheet
from plugin.calc.analyzer import SheetAnalyzer
from plugin.calc.calc_utils import CELL_FLAG_FORMULA, REF_SHEET_3D, REF_SHEET_DELETED, REF_SHEET_RELATIVE
from plugin.calc.manipulator import confirm_or_refuse_delete, refs_to_sheet
from plugin.calc.python.sheet_modify import migrate_sheet_rename

log = logging.getLogger(__name__)

_INVALID_SHEET_CHARS = set("[]*?:/\\")
_MAX_UNFIXED_REPORT = 10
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


def _sheet_name_error(doc: Any, name: str, *, exclude: str | None = None) -> str | None:
    """Validate sheet name for create or rename.

    Returns an error message string if invalid, or None if valid.
    Rejects empty/whitespace names, invalid characters ([]*?:/\\),
    leading underscores (reserved for internal sheets), and case-insensitive
    duplicates (ignoring `exclude`).
    """
    if not name.strip():
        return "Sheet name cannot be empty."
    for ch in name:
        if ch in _INVALID_SHEET_CHARS:
            return f"Sheet name cannot contain '{ch}'."
    if name.startswith("_"):
        return "Sheet names starting with '_' are reserved for internal sheets."
    target_cf = name.casefold()
    exclude_cf = exclude.casefold() if exclude is not None else None
    for existing in doc.getSheets().getElementNames():
        folded = existing.casefold()
        if folded == target_cf and folded != exclude_cf:
            return f"A sheet named '{existing}' already exists in the document."
    return None


def _user_sheet(doc: Any, name: str, verb: str) -> Any:
    """Return sheet *name* for a sheet verb, refusing LibreOffice-internal tabs.

    A missing name raises CalcBridge.get_sheet's UnoObjectError, which lists the
    visible sheets. A leading-underscore tab (xlsx import leftovers such as
    __Anonymous_Sheet_DB__0) exists but is hidden from the agent, so every verb
    refuses it with the same sentence.
    """
    sheet = CalcBridge(doc).get_sheet(name)
    if not is_agent_visible_sheet(name):
        raise ToolExecutionError(f"Cannot {verb} internal sheet '{name}'.", code="INVALID_PARAM")
    return sheet


def _insert_position(sheets: Any, position: int | None) -> int:
    """0-based index for a new tab. Omitted appends; 0..count is valid (count appends).

    prepare_tool_call has already checked that *position* is an integer; only the
    bound depends on the workbook.
    """
    count = sheets.getCount()
    if position is None:
        return count
    if position < 0 or position > count:
        raise ToolExecutionError(f"Position {position} is out of range (0..{count}).", code="INVALID_PARAM")
    return position


class ListSheets(ToolCalcSheetBase):
    """List all sheet names in the workbook."""

    name: str | None = "sheet_list"
    description: str = (
        "Lists user-visible sheets (omits leading-`_` internal tabs). "
        "Each entry is {name, protected, visible}."
    )
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}}
    is_mutation: bool | None = False

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        sheets = doc.getSheets()
        entries: list[dict[str, Any]] = []
        for name in filter_agent_sheet_names(sheets.getElementNames()):
            sheet = sheets.getByName(name)
            entries.append(
                {
                    "name": name,
                    "protected": sheet.isProtected(),
                    "visible": sheet.getPropertyValue("IsVisible"),
                }
            )
        log.info("Sheets listed: %s", [entry["name"] for entry in entries])
        return make_tool_ok(result=entries)


class SwitchSheet(ToolCalcSheetBase):
    """Switch to a specified sheet."""

    name: str | None = "sheet_switch"
    description: str = "Switches to the specified sheet (makes it active)."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"sheet": {"type": "string", "description": "Name of the sheet to switch to"}}, "required": ["sheet"]}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        sheet_name = kwargs["sheet"]

        doc = ctx.doc
        sheet = _user_sheet(doc, sheet_name, "switch to")
        controller = doc.getCurrentController()
        controller.setActiveSheet(sheet)
        log.info("Switched to sheet: %s", sheet_name)
        return make_tool_ok(message=f"Switched to sheet '{sheet_name}'.")


class CreateSheet(ToolCalcSheetBase):
    """Create a new sheet."""

    name: str | None = "sheet_create"
    description: str = "Creates a new empty sheet (tab exists; no cells copied). sheet_create is not Sample/deliverable populate — after create, write_range with source to copy a block onto the new sheet."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {"sheet": {"type": "string", "description": ("Exact new sheet title from the request; preserve spaces (do not snake_case or invent aliases).")}, "position": {"type": "integer", "description": "Sheet position (0-based). Appended to end if not specified."}},
        "required": ["sheet"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        sheet_name = kwargs["sheet"]
        position = kwargs.get("position")

        doc = ctx.doc
        err = _sheet_name_error(doc, sheet_name)
        if err:
            return self._tool_error(err, code="INVALID_PARAM")

        sheets = doc.getSheets()
        position = _insert_position(sheets, position)

        sheets.insertNewByName(sheet_name, position)
        log.info("New sheet created: %s (position: %d)", sheet_name, position)
        return make_tool_ok(
            sheet=sheet_name,
            message=(
                f"New sheet named '{sheet_name}' created; no cells copied. "
                f"Not activated: qualify writes with the sheet name (e.g. '{sheet_name}'.A1)."
            ),
            instruction=SHEETS_CREATED_NOT_POPULATED_INSTRUCTION,
        )


class RenameSheet(ToolCalcSheetBase):
    """Rename an existing sheet."""

    name: str | None = "sheet_rename"
    description: str = "Renames an existing sheet."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"old_name": {"type": "string", "description": "Current name of the sheet"}, "new_name": {"type": "string", "description": "New name for the sheet"}}, "required": ["old_name", "new_name"]}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        old_name = kwargs["old_name"]
        new_name = kwargs["new_name"]

        doc = ctx.doc
        sheet = _user_sheet(doc, old_name, "rename")
        err = _sheet_name_error(doc, new_name, exclude=old_name)
        if err:
            return self._tool_error(err, code="INVALID_PARAM")
        sheet.setName(new_name)
        if sheet.getName() != new_name:
            return self._tool_error(f"LibreOffice did not rename '{old_name}' (invalid name or read-only document).")
        migrate_sheet_rename(doc, old_name, new_name)
        log.info("Sheet renamed from '%s' to '%s'.", old_name, new_name)
        return make_tool_ok(message=f"Sheet renamed to '{new_name}'.")


class DeleteSheet(ToolCalcSheetBase):
    """Delete an existing sheet."""

    name: str | None = "sheet_delete"
    description: str = (
        "Deletes an existing sheet by name. Refused (nothing deleted) when deleting the only visible sheet, "
        "or when formulas, named ranges, charts, or pivot tables on other sheets would break unless confirm=true."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "sheet": {"type": "string", "description": "Name of the sheet to delete"},
            "confirm": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Set true to delete even when formulas, named ranges, charts, or pivot tables would break "
                    "(#REF!, #NAME?, or ranges silently retargeted to another sheet). "
                    "When false, such a delete is refused and nothing changes."
                ),
            },
        },
        "required": ["sheet"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        sheet_name = kwargs["sheet"]
        confirm = kwargs.get("confirm", False) is True

        doc = ctx.doc
        sheet = _user_sheet(doc, sheet_name, "delete")
        # Calc looks sheets up case-insensitively; use the real tab name so the
        # visibility check below cannot count this sheet as a second visible tab.
        sheet_name = str(sheet.getName())
        sheets = doc.getSheets()
        agent_names = filter_agent_sheet_names(sheets.getElementNames())
        if len(agent_names) <= 1:
            return self._tool_error("Cannot delete the only sheet in the document.", code="INVALID_PARAM")
        if sheet.getPropertyValue("IsVisible"):
            other_visible = [
                name for name in agent_names if name != sheet_name and sheets.getByName(name).getPropertyValue("IsVisible")
            ]
            if not other_visible:
                hidden = [name for name in agent_names if name != sheet_name]
                return self._tool_error(
                    f"Cannot delete the only visible sheet in the document (hidden: {', '.join(hidden)}).",
                    code="INVALID_PARAM",
                )

        target_idx = int(sheet.getRangeAddress().Sheet)
        refs = refs_to_sheet(doc, target_idx, sheet_name)

        def _mutate() -> dict[str, Any]:
            sheets.removeByName(sheet_name)
            log.info("Sheet deleted: %s", sheet_name)
            return {"message": f"Sheet '{sheet_name}' deleted."}

        def _would_break(what: str) -> str:
            notes: list[str] = []
            if refs.cells or refs.names:
                notes.append("Formulas and named ranges would break.")
            if refs.charts:
                notes.append("LibreOffice moves these charts to another sheet's cells.")
            if refs.pivots:
                notes.append(
                    "LibreOffice moves these pivot tables' sources to another sheet's cells on the next refresh."
                )
            return f"Deleting sheet '{sheet_name}' affects {what}. " + " ".join(notes)

        def _now_broken(what: str) -> str:
            notes: list[str] = []
            if refs.cells or refs.names:
                notes.append(
                    "Formulas and named ranges are now broken; Ctrl+Z restores the deleted sheet, "
                    "but formulas on other sheets may keep #REF!."
                )
            if refs.charts:
                notes.append("These charts now show another sheet's cells; Ctrl+Z restores them.")
            if refs.pivots:
                notes.append(
                    "These pivot tables keep their numbers until the next refresh, then read another "
                    "sheet's cells; Ctrl+Z may not restore their source."
                )
            return f"{what}. " + " ".join(notes)

        # ScUndoDeleteTab::Undo (sc/source/ui/undo/undotab.cxx:384) restores the
        # deleted sheet, but formulas on other sheets keep #REF! when another sheet
        # follows the deleted one, so references are pre-scanned before deletion.
        result = confirm_or_refuse_delete(
            tool_name="sheet_delete",
            confirm=confirm,
            mutate=_mutate,
            refs=refs,
            would_break_msg=_would_break,
            now_broken_msg=_now_broken,
            extra_details={"sheet": sheet_name},
        )
        return make_tool_ok(**result)


class ProtectSheet(ToolCalcSheetBase):
    """Protect or unprotect a sheet."""

    name: str | None = "sheet_protect"
    description: str = "Protects or unprotects a sheet. When protected, cells cannot be edited unless they are explicitly unlocked."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"sheet": {"type": "string", "description": "Sheet name (active sheet if empty)"}, "protect": {"type": "boolean", "default": True, "description": "True to protect, False to unprotect"}}, "required": []}
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        sheet_name = kwargs.get("sheet")
        should_protect = kwargs["protect"]

        doc = ctx.doc
        bridge = CalcBridge(doc)
        sheet = bridge.sheet_or_active(sheet_name)

        actual_name = sheet.getName()
        is_currently_protected = sheet.isProtected()
        state = "protected" if should_protect else "unprotected"
        if should_protect == is_currently_protected:
            return make_tool_ok(message=f"Sheet '{actual_name}' is already {state}.")

        try:
            if should_protect:
                sheet.protect("")
            else:
                sheet.unprotect("")
        except Exception as e:
            if is_disposal(e):
                raise
            if should_protect:
                return self._tool_error(f"Could not protect sheet '{actual_name}': {e}")
            return self._tool_error(f"Sheet '{actual_name}' is password-protected; unprotect it in LibreOffice.")

        if sheet.isProtected() == is_currently_protected:
            return self._tool_error(f"Failed to set sheet '{actual_name}' to {state}.")

        msg = f"Sheet '{actual_name}' is now {state}."

        log.info("%s", msg)
        return make_tool_ok(message=msg)


def _retarget_single_ref(
    src_ref: Any,
    dst_ref: Any,
    src_idx: int,
    dst_idx: int,
    *,
    self_abs_to_dst: bool = False,
) -> tuple[Any, bool]:
    """Adjust *dst_ref* so a copied reference keeps reading the same sheet as *src_ref*.

    Relative self-references (``RelativeSheet == 0``) stay pointed at the copy, matching
    Calc's own copy semantics. Cross-sheet relative references and displaced absolute
    references are corrected back to *src_ref*'s target sheet.
    """
    src_flags = int(src_ref.Flags)
    if src_flags & REF_SHEET_DELETED:
        return dst_ref, False
    dst_flags = int(dst_ref.Flags)
    if src_flags & REF_SHEET_RELATIVE:
        if int(src_ref.RelativeSheet) == 0:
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
    desired_sheet = dst_idx if (self_abs_to_dst and src_sheet == src_idx) else src_sheet
    if (dst_flags & REF_SHEET_DELETED) or (dst_flags & REF_SHEET_RELATIVE) or int(dst_ref.Sheet) != desired_sheet:
        dst_ref.Flags = dst_flags & ~(REF_SHEET_DELETED | REF_SHEET_RELATIVE)
        dst_ref.Sheet = desired_sheet
        dst_ref.RelativeSheet = 0
        return dst_ref, True
    return dst_ref, False


def _retarget_tokens(
    src_tokens: Any,
    dst_tokens: Any,
    src_idx: int,
    dst_idx: int,
    *,
    self_abs_to_dst: bool = False,
) -> tuple[Any, ...] | None:
    """Return a corrected copy of *dst_tokens* when any sheet reference shifted, else None."""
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
            r1, m1 = _retarget_single_ref(
                sdata.Reference1, ddata.Reference1, src_idx, dst_idx, self_abs_to_dst=self_abs_to_dst
            )
            r2, m2 = _retarget_single_ref(
                sdata.Reference2, ddata.Reference2, src_idx, dst_idx, self_abs_to_dst=self_abs_to_dst
            )
            if m1 or m2:
                ddata.Reference1 = r1
                ddata.Reference2 = r2
                dt = uno.createUnoStruct("com.sun.star.sheet.FormulaToken", OpCode=dt.OpCode, Data=ddata)
                changed = True
        out.append(dt)
    return tuple(out) if changed else None


def _has_explicit_self_ref(tokens: Any) -> bool:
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


def _retarget_formula_str(
    parser: Any,
    formula: str,
    src_pos: Any,
    dst_pos: Any,
    src_idx: int,
    dst_idx: int,
    *,
    include_explicit_self: bool = False,
) -> tuple[str, bool]:
    """Parse *formula* at *src_pos* (on *src_idx*), retarget cross-sheet refs to *dst_idx*, print at *dst_pos*."""
    toks = parser.parseFormula(formula, src_pos)
    fixed = _retarget_tokens(toks, toks, src_idx, dst_idx)
    if fixed is None and not (include_explicit_self and _has_explicit_self_ref(toks)):
        return formula, False
    return str(parser.printFormula(fixed if fixed is not None else toks, dst_pos)), True


def _get_formula_parser(doc: Any, cache: list[Any]) -> Any:
    """Create and cache one CONV_OOO FormulaParser on *doc*."""
    if not cache:
        parser = doc.createInstance("com.sun.star.sheet.FormulaParser")
        parser.FormulaConvention = 0  # com.sun.star.sheet.AddressConvention.CONV_OOO
        cache.append(parser)
    return cache[0]


def _restore_copied_named_ranges(doc: Any, src_sheet: Any, dst_sheet: Any, src_idx: int, dst_idx: int) -> list[str]:
    """Fix sheet-local named ranges on *dst_sheet* shifted by ``ScDocument::CopyTab``."""
    unfixed: list[str] = []
    src_nrs = src_sheet.NamedRanges
    dst_nrs = dst_sheet.NamedRanges
    doc_nrs = doc.NamedRanges
    for name in dst_nrs.getElementNames():
        if src_nrs.hasByName(name):
            src_nr = src_nrs.getByName(name)
            base_idx = src_idx
        elif doc_nrs.hasByName(name):
            # ScDocument::CopyTab copies used global names to local names on the new tab
            # (bGlobalNamesToLocal = true, sc/source/core/data/documen2.cxx:918-923).
            src_nr = doc_nrs.getByName(name)
            base_idx = int(src_nr.getReferencePosition().Sheet)
        else:
            continue
        dst_nr = dst_nrs.getByName(name)
        fixed = _retarget_tokens(src_nr.getTokens(), dst_nr.getTokens(), base_idx, dst_idx, self_abs_to_dst=True)
        if fixed is None:
            continue
        before = str(dst_nr.getContent())
        dst_nr.setTokens(fixed)
        if str(dst_nr.getContent()) == before:
            unfixed.append(f"named range '{name}'")
    return unfixed


def _restore_copied_formulas(src_sheet: Any, dst_sheet: Any, src_idx: int, dst_idx: int) -> list[str]:
    """Fix scalar and array formulas on *dst_sheet* whose relative sheet references shifted."""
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
                if isinstance(src_f, str) and src_f.startswith("{="):
                    cursor = src_sheet.createCursorByRange(src_sheet.getCellByPosition(col, row))
                    cursor.collapseToCurrentArray()
                    arr = cursor.getRangeAddress()
                    box = (int(arr.StartColumn), int(arr.StartRow), int(arr.EndColumn), int(arr.EndRow))
                    if box in handled_arrays:
                        continue
                    handled_arrays.add(box)
                    src_rng = src_sheet.getCellRangeByPosition(*box)
                    dst_rng = dst_sheet.getCellRangeByPosition(*box)
                    fixed = _retarget_tokens(src_rng.getArrayTokens(), dst_rng.getArrayTokens(), src_idx, dst_idx)
                    if fixed is None:
                        continue
                    before = str(dst_rng.getArrayFormula())
                    dst_rng.setArrayTokens(fixed)
                    if str(dst_rng.getArrayFormula()) == before:
                        unfixed.append(f"array formula {format_range(*box)}")
                else:
                    src_cell = src_sheet.getCellByPosition(col, row)
                    dst_cell = dst_sheet.getCellByPosition(col, row)
                    fixed = _retarget_tokens(src_cell.getTokens(), dst_cell.getTokens(), src_idx, dst_idx)
                    if fixed is None:
                        continue
                    before = str(dst_cell.getFormula())
                    dst_cell.setTokens(fixed)
                    if str(dst_cell.getFormula()) == before:
                        unfixed.append(f"formula {format_address(col, row)}")
    return unfixed


def _ranges_overlap(addrs_a: Any, addrs_b: Any) -> bool:
    """True when any rectangle in *addrs_a* intersects any rectangle in *addrs_b*."""
    for a in addrs_a:
        for b in addrs_b:
            if (
                int(a.StartColumn) <= int(b.EndColumn)
                and int(b.StartColumn) <= int(a.EndColumn)
                and int(a.StartRow) <= int(b.EndRow)
                and int(b.StartRow) <= int(a.EndRow)
            ):
                return True
    return False


def _restore_copied_conditional_formats(
    doc: Any,
    src_sheet: Any,
    dst_sheet: Any,
    src_idx: int,
    dst_idx: int,
    parser_cache: list[Any],
) -> list[str]:
    """Fix shifted sheet references in conditional formats on *dst_sheet*, naming any UNO cannot edit."""
    src_cfs_obj = src_sheet.ConditionalFormats
    if int(src_cfs_obj.getLength()) == 0:
        return []
    src_cfs = src_cfs_obj.getConditionalFormats()
    dst_cfs = dst_sheet.ConditionalFormats.getConditionalFormats()
    dst_addrs_list = [cf.Range.getRangeAddresses() for cf in dst_cfs]
    unfixed: list[str] = []

    for cf_idx, (src_cf, dst_cf) in enumerate(zip(src_cfs, dst_cfs)):
        rng_label = str(dst_cf.Range.getRangeAddressesAsString())
        count = int(src_cf.getCount())
        all_condition = True
        cond_differs = False

        for i in range(count):
            se = src_cf.getByIndex(i)
            de = dst_cf.getByIndex(i)
            etype = int(se.getType())
            if etype != _CF_TYPE_CONDITION:
                all_condition = False
                info = _CF_FORMULA_SUBENTRY_INFO.get(etype)
                if info is not None:
                    prop_name, formula_type, label = info
                    # ScColorScaleEntryObj/ScDataBarEntryObj/ScIconSetEntryObj leave FORMULA
                    # getFormula/setFormula unimplemented (sc/source/ui/unoobj/condformatuno.cxx:886,1137,1514).
                    if any(int(sub.getType()) == formula_type for sub in de.getPropertyValue(prop_name)):
                        unfixed.append(f"{label} conditional format on {rng_label} (formula thresholds cannot be inspected or adjusted via UNO)")
            elif not cond_differs:
                if str(se.getPropertyValue("Formula1")) != str(de.getPropertyValue("Formula1")) or str(
                    se.getPropertyValue("Formula2")
                ) != str(de.getPropertyValue("Formula2")):
                    cond_differs = True

        if not cond_differs:
            continue

        parser = _get_formula_parser(doc, parser_cache)
        overlaps_other = any(
            other_idx != cf_idx and _ranges_overlap(dst_addrs_list[cf_idx], other_addrs)
            for other_idx, other_addrs in enumerate(dst_addrs_list)
        )
        if all_condition and not overlaps_other:
            s_entries = src_cf.Range.getPropertyValue("ConditionalFormat")
            d_entries = dst_cf.Range.getPropertyValue("ConditionalFormat")
            if int(s_entries.getCount()) == count and int(d_entries.getCount()) == count:
                any_updated = False
                expected: list[tuple[str, str]] = []
                for i in range(count):
                    se = s_entries.getByIndex(i)
                    de = d_entries.getByIndex(i)
                    spos, dpos = se.getSourcePosition(), de.getSourcePosition()
                    f1, f2 = str(de.getFormula1()), str(de.getFormula2())
                    sf1, sf2 = str(se.getFormula1()), str(se.getFormula2())
                    if sf1 and sf1 != f1:
                        new_f1, ch1 = _retarget_formula_str(parser, sf1, spos, dpos, src_idx, dst_idx)
                        if ch1 and new_f1 != f1:
                            de.setFormula1(new_f1)
                            f1 = new_f1
                            any_updated = True
                    if sf2 and sf2 != f2:
                        new_f2, ch2 = _retarget_formula_str(parser, sf2, spos, dpos, src_idx, dst_idx)
                        if ch2 and new_f2 != f2:
                            de.setFormula2(new_f2)
                            f2 = new_f2
                            any_updated = True
                    expected.append((f1, f2))
                if any_updated:
                    dst_cf.Range.setPropertyValue("ConditionalFormat", d_entries)
                    check = dst_cf.Range.getPropertyValue("ConditionalFormat")
                    actual = [(str(check.getByIndex(i).getFormula1()), str(check.getByIndex(i).getFormula2())) for i in range(int(check.getCount()))]
                    if actual != expected:
                        unfixed.append(f"conditional format on {rng_label}")
                continue

        # Mixed entry types or overlapping CFs: ConditionalFormat property would overwrite sibling rules.
        if dst_sheet.isProtected():
            unfixed.append(f"conditional format on {rng_label}")
            continue
        first_addr = dst_addrs_list[cf_idx][0]
        spos = uno.createUnoStruct(
            "com.sun.star.table.CellAddress", Sheet=src_idx, Column=int(first_addr.StartColumn), Row=int(first_addr.StartRow)
        )
        dpos = uno.createUnoStruct(
            "com.sun.star.table.CellAddress", Sheet=dst_idx, Column=int(first_addr.StartColumn), Row=int(first_addr.StartRow)
        )
        for i in range(count):
            se, de = src_cf.getByIndex(i), dst_cf.getByIndex(i)
            if int(se.getType()) != _CF_TYPE_CONDITION:
                continue
            for prop in ("Formula1", "Formula2"):
                sf, df = str(se.getPropertyValue(prop)), str(de.getPropertyValue(prop))
                if sf and sf != df:
                    new_f, ch = _retarget_formula_str(parser, sf, spos, dpos, src_idx, dst_idx)
                    if ch and new_f != df:
                        de.setPropertyValue(prop, new_f)
    return unfixed


def _restore_copied_validations(
    doc: Any,
    dst_sheet: Any,
    src_idx: int,
    dst_idx: int,
    parser_cache: list[Any],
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
        parser = _get_formula_parser(doc, parser_cache)
        dpos = uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=dst_idx, Column=int(sp.Column), Row=int(sp.Row))
        new_f1, ch1 = _retarget_formula_str(parser, f1, sp, dpos, src_idx, dst_idx, include_explicit_self=True) if f1 else (f1, False)
        new_f2, ch2 = _retarget_formula_str(parser, f2, sp, dpos, src_idx, dst_idx, include_explicit_self=True) if f2 else (f2, False)
        if not (ch1 or ch2):
            continue
        val.setSourcePosition(dpos)
        if ch1:
            val.setFormula1(new_f1)
        if ch2:
            val.setFormula2(new_f2)
        group.setPropertyValue("Validation", val)
        if int(rep.getPropertyValue("Validation").getSourcePosition().Sheet) != dst_idx:
            unfixed.append(f"validation on {group.getRangeAddressesAsString()}")
    return unfixed


def _restore_copied_sheet_refs(doc: Any, src_sheet: Any, dst_sheet: Any) -> list[str]:
    """Undo ``ScDocument::CopyTab``'s relative sheet-reference shift on *dst_sheet*.

    ``ScDocument::CopyTab`` (``sc/source/core/data/documen2.cxx:932-937``) runs
    ``UpdateReference(URM_COPY)`` with ``mnTabDelta = nNewPos - nOldPos``, which shifts
    relative cross-sheet references (``Sales.A1``) by the copy distance while keeping
    self-references (``Costs.A1`` -> ``Copy.A1``). Restoring formulas, sheet-local named
    ranges, conditional formats, and validations inside the same undo group keeps every
    cross-sheet reference pointing at the same sheet as *src_sheet*.
    """
    src_idx = int(src_sheet.getRangeAddress().Sheet)
    dst_idx = int(dst_sheet.getRangeAddress().Sheet)
    if src_idx == dst_idx:
        return []
    parser_cache: list[Any] = []
    unfixed: list[str] = []
    unfixed.extend(_restore_copied_named_ranges(doc, src_sheet, dst_sheet, src_idx, dst_idx))
    unfixed.extend(_restore_copied_formulas(src_sheet, dst_sheet, src_idx, dst_idx))
    unfixed.extend(_restore_copied_conditional_formats(doc, src_sheet, dst_sheet, src_idx, dst_idx, parser_cache))
    unfixed.extend(_restore_copied_validations(doc, dst_sheet, src_idx, dst_idx, parser_cache))
    return unfixed


class SheetCopy(ToolCalcSheetBase):
    """Copy a sheet to a new tab."""

    name: str | None = "sheet_copy"
    description: str = "Copies an existing sheet to a new tab (cells included; does not activate the copy)."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "source": {"type": "string", "description": "Name of the sheet to copy."},
            "new_name": {"type": "string", "description": "Name for the new sheet tab."},
            "position": {"type": "integer", "description": "0-based index for the copy (appended if omitted)."},
        },
        "required": ["source", "new_name"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        source = kwargs["source"]
        new_name = kwargs["new_name"]
        position = kwargs.get("position")

        doc = ctx.doc
        _user_sheet(doc, source, "copy")
        err = _sheet_name_error(doc, new_name)
        if err:
            return self._tool_error(err, code="INVALID_PARAM")

        sheets = doc.getSheets()
        position = _insert_position(sheets, position)

        # ScTableSheetsObj::copyByName (sc/source/ui/unoobj/docuno.cxx:4277) calls MoveTable
        # and RenameTable separately, pushing two undo actions unless grouped.
        with UndoStepOrRollback(doc, _("WriterAgent: Copy sheet")):
            sheets.copyByName(source, new_name, position)
            unfixed = _restore_copied_sheet_refs(doc, sheets.getByName(source), sheets.getByName(new_name))
        log.info("Sheet copied from '%s' to '%s' at position %d.", source, new_name, position)
        msg = f"Sheet '{source}' copied to '{new_name}'."
        if unfixed:
            shown = ", ".join(unfixed[:_MAX_UNFIXED_REPORT])
            if len(unfixed) > _MAX_UNFIXED_REPORT:
                shown += f" (and {len(unfixed) - _MAX_UNFIXED_REPORT} more)"
            msg += f" Could not adjust shifted references in: {shown}."
        return make_tool_ok(message=msg)


class SheetMove(ToolCalcSheetBase):
    """Move a sheet to a new position."""

    name: str | None = "sheet_move"
    description: str = "Moves a sheet to a new 0-based index in the workbook."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "sheet": {"type": "string", "description": "Name of the sheet to move."},
            "position": {"type": "integer", "description": "New 0-based index (0..sheet count minus 1)."},
        },
        "required": ["sheet", "position"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        sheet_name = kwargs["sheet"]
        position = kwargs["position"]

        doc = ctx.doc
        _user_sheet(doc, sheet_name, "move")

        sheets = doc.getSheets()
        count = sheets.getCount()
        # prepare_tool_call has already checked that position is an integer; only the bound depends on the workbook.
        if position < 0 or position >= count:
            return self._tool_error(f"Position {position} is out of range (0..{count - 1}).", code="INVALID_PARAM")

        sheets.moveByName(sheet_name, position)
        log.info("Sheet '%s' moved to position %d.", sheet_name, position)
        return make_tool_ok(message=f"Sheet '{sheet_name}' moved to position {position}.")


class SheetHide(ToolCalcSheetBase):
    """Hide or show a sheet tab."""

    name: str | None = "sheet_hide"
    description: str = "Hides or shows a sheet tab (visible=false hides; default hides)."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "sheet": {"type": "string", "description": "Name of the sheet."},
            "visible": {"type": "boolean", "default": False, "description": "True to show the tab; false to hide."},
        },
        "required": ["sheet"],
    }
    is_mutation: bool | None = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        sheet_name = kwargs["sheet"]
        visible = kwargs["visible"]

        doc = ctx.doc
        sheet = _user_sheet(doc, sheet_name, "hide")

        if not visible:
            sheets = doc.getSheets()
            visible_count = sum(
                1
                for name in sheets.getElementNames()
                if sheets.getByName(name).getPropertyValue("IsVisible")
            )
            if sheet.getPropertyValue("IsVisible") and visible_count <= 1:
                return self._tool_error("Cannot hide the only visible sheet in the document.", code="INVALID_PARAM")

        sheet.setPropertyValue("IsVisible", visible)
        state = "visible" if visible else "hidden"
        log.info("Sheet '%s' is now %s.", sheet_name, state)
        return make_tool_ok(message=f"Sheet '{sheet_name}' is now {state}.")


class GetSheetSummary(ToolBase):
    """Return a summary of a sheet."""

    name: str | None = "get_sheet_summary"
    tier: str = "core"
    description: str = "Returns a comprehensive summary of the active or specified sheet: used area, first_empty_col / first_empty_row (first column right of / row below the used area — a safe output spot), column headers, charts, merged cells, annotations, and shapes."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"sheet": {"type": "string", "description": "Sheet name (active sheet if empty)"}}, "required": []}
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    is_mutation: bool | None = False

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        bridge = CalcBridge(ctx.doc)
        analyzer = SheetAnalyzer(bridge)
        sheet_name = kwargs.get("sheet")
        # Leading '_' tabs are LO internals (xlsx→ods ``__Anonymous_Sheet_DB__*``).
        # Omit from agent summaries; do not delete the sheet.
        if sheet_name and not is_agent_visible_sheet(sheet_name):
            return self._tool_error(f"No user-visible sheet named '{sheet_name}'.", code="INVALID_PARAM")

        result = analyzer.get_sheet_summary(sheet_name=sheet_name)
        if not is_agent_visible_sheet(result.get("sheet_name", "")):
            return self._tool_error("Active sheet is a LibreOffice internal tab; specify a user-visible sheet.", code="INVALID_PARAM")
        return make_tool_ok(result=result)
