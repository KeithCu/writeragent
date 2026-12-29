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

from functools import partial
import logging
from typing import TYPE_CHECKING, Any

import uno

from plugin.doc.compound_undo import UndoLock, UndoStepOrRollback, add_undo_action
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE
from plugin.framework.errors import ToolExecutionError, is_disposal, make_tool_ok
from plugin.framework.i18n import _
from plugin.framework.prompts import SHEETS_CREATED_NOT_POPULATED_INSTRUCTION
from plugin.framework.tool import ToolBase

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

from plugin.calc.array_formula import CellRect
from plugin.calc.base import ToolCalcSheetBase
from plugin.calc.bridge import CalcBridge, filter_agent_sheet_names, is_agent_visible_sheet
from plugin.calc.analyzer import SheetAnalyzer
from plugin.calc.calc_utils import (
    REF_SHEET_3D,
    REF_SHEET_DELETED,
    REF_SHEET_RELATIVE,
    has_explicit_self_ref,
    retarget_copied_tokens,
    restore_copied_formulas,
    restore_copied_named_ranges,
    source_ref_sheet,
)
from plugin.calc.manipulator import confirm_or_refuse_delete, refs_to_sheet
from plugin.calc.python.sheet_modify import migrate_sheet_rename
from plugin.draw.tree import restore_shape_names, shape_names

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
    if not formula:
        return formula, False
    toks = parser.parseFormula(formula, src_pos)
    fixed = retarget_copied_tokens(toks, toks, src_idx, dst_idx)
    if fixed is None and not (include_explicit_self and has_explicit_self_ref(toks)):
        return formula, False
    return str(parser.printFormula(fixed if fixed is not None else toks, dst_pos)), True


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


def _make_formula_parser(doc: Any, *, english: bool) -> Any:
    """Create a FormulaParser for English API grammar (*english=True*) or the document's native grammar.

    ``ScConditionEntryObj`` compiles and returns formulas in ``GetDocument().GetGrammar()``
    (``sc/source/ui/unoobj/condformatuno.cxx:716-718``). Setting ``FormulaConvention``
    explicitly to the document's own convention makes ``ScCompiler::GetSetupTabNames``
    (``sc/source/core/tool/compiler.cxx:486``) quote sheet names with apostrophes properly
    in Calc A1, Excel A1, and Excel R1C1.
    """
    parser = doc.createInstance("com.sun.star.sheet.FormulaParser")
    if english:
        parser.FormulaConvention = 0  # com.sun.star.sheet.AddressConvention.CONV_OOO
    else:
        ref = uno.createUnoStruct("com.sun.star.sheet.SingleReference", Flags=REF_SHEET_3D)
        tok = uno.createUnoStruct("com.sun.star.sheet.FormulaToken", OpCode=0, Data=ref)
        text = str(parser.printFormula((tok,), uno.createUnoStruct("com.sun.star.table.CellAddress")))
        parser.FormulaConvention = 0 if text.endswith(".$A$1") else 1 if text.endswith("!$A$1") else 2
    parser.CompileEnglish = english
    return parser


def _ranges_overlap(addrs_a: Any, addrs_b: Any) -> bool:
    """True when any rectangle in *addrs_a* intersects any rectangle in *addrs_b*."""
    rects_b = [CellRect.from_address(b) for b in addrs_b]
    return any(CellRect.from_address(a).overlaps(b) for a in addrs_a for b in rects_b)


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


def _restore_copied_conditional_formats(
    src_sheet: Any,
    dst_sheet: Any,
    src_idx: int,
    dst_idx: int,
    api_parser: Any,
    native_parser: Any,
) -> tuple[list[str], list[str]]:
    """Fix shifted sheet references in conditional formats on *dst_sheet*.

    Returns ``(unfixed, unchecked)``: *unfixed* names conditional formats with shifted
    references that could not be updated (e.g. protected sheet); *unchecked* names
    color-scale/data-bar/icon-set rules with formula thresholds UNO cannot inspect.
    """
    src_cfs_obj = src_sheet.ConditionalFormats
    if int(src_cfs_obj.getLength()) == 0:
        return [], []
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
        # Hold dst_rng before any write: ConditionalFormat setter deletes the old rule and
        # inserts one with a new key (cellsuno.cxx:2231-2248), invalidating dst_cf.Range.
        dst_rng = dst_rngs[cf_idx]
        rng_label = str(dst_rng.getRangeAddressesAsString())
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
                        unchecked.append(f"{label} conditional format on {rng_label}")
            elif not cond_differs:
                if str(se.getPropertyValue("Formula1")) != str(de.getPropertyValue("Formula1")) or str(
                    se.getPropertyValue("Formula2")
                ) != str(de.getPropertyValue("Formula2")):
                    cond_differs = True

        if not cond_differs:
            continue

        # Check protection before ConditionalFormat setter: cellsuno.cxx:2233-2248 strips the
        # old rule before ReplaceConditionalFormat refuses the protected sheet, losing the rule.
        if dst_sheet.isProtected():
            unfixed.append(f"conditional format on {rng_label}")
            continue

        overlaps_other = any(
            other_idx != cf_idx and _ranges_overlap(dst_addrs_list[cf_idx], other_addrs)
            for other_idx, other_addrs in enumerate(dst_addrs_list)
        )
        if all_condition and not overlaps_other:
            s_entries = src_cf.Range.getPropertyValue("ConditionalFormat")
            d_entries = dst_rng.getPropertyValue("ConditionalFormat")
            if int(s_entries.getCount()) == count and int(d_entries.getCount()) == count:
                any_updated = False
                expected: list[tuple[str, str]] = []
                for i in range(count):
                    se = s_entries.getByIndex(i)
                    de = d_entries.getByIndex(i)
                    spos, dpos = se.getSourcePosition(), de.getSourcePosition()
                    pair: list[str] = []
                    for sf, df, setter in (
                        (str(se.getFormula1()), str(de.getFormula1()), de.setFormula1),
                        (str(se.getFormula2()), str(de.getFormula2()), de.setFormula2),
                    ):
                        if sf != df:
                            new_f, ch = _retarget_formula_str(api_parser, sf, spos, dpos, src_idx, dst_idx)
                            if ch and new_f != df:
                                setter(new_f)
                                df = new_f
                                any_updated = True
                        pair.append(df)
                    expected.append((pair[0], pair[1]))
                if any_updated:
                    dst_rng.setPropertyValue("ConditionalFormat", d_entries)
                    check = dst_rng.getPropertyValue("ConditionalFormat")
                    actual = [
                        (str(check.getByIndex(i).getFormula1()), str(check.getByIndex(i).getFormula2()))
                        for i in range(int(check.getCount()))
                    ]
                    if actual != expected:
                        unfixed.append(f"conditional format on {rng_label}")
                continue

        # Mixed entry types or overlapping CFs: ScConditionEntryObj uses native UI grammar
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
            new_f, ch = _retarget_formula_str(api_parser, formula, sp, dpos, src_idx, dst_idx, include_explicit_self=True)
            if ch:
                if not updated:
                    val.setSourcePosition(dpos)
                    updated = True
                setter(new_f)
        if not updated:
            continue
        group.setPropertyValue("Validation", val)
        if int(rep.getPropertyValue("Validation").getSourcePosition().Sheet) != dst_idx:
            unfixed.append(f"validation on {group.getRangeAddressesAsString()}")
    return unfixed


def _restore_copied_sheet_refs(doc: Any, src_sheet: Any, dst_sheet: Any) -> tuple[list[str], list[str]]:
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
        return [], []
    api_parser = _make_formula_parser(doc, english=True)
    native_parser = _make_formula_parser(doc, english=False)
    unfixed: list[str] = []
    unfixed.extend(restore_copied_named_ranges(doc, src_sheet, dst_sheet, src_idx, dst_idx))
    unfixed.extend(restore_copied_formulas(src_sheet, dst_sheet, retarget_self=True))
    cf_unfixed, unchecked = _restore_copied_conditional_formats(
        src_sheet, dst_sheet, src_idx, dst_idx, api_parser, native_parser
    )
    unfixed.extend(cf_unfixed)
    unfixed.extend(_restore_copied_validations(dst_sheet, src_idx, dst_idx, api_parser))
    return unfixed, unchecked


def _format_report_items(items: list[str]) -> str:
    """Format up to ``_MAX_UNFIXED_REPORT`` items for a tool message."""
    shown = ", ".join(items[:_MAX_UNFIXED_REPORT])
    if len(items) > _MAX_UNFIXED_REPORT:
        shown += f" (and {len(items) - _MAX_UNFIXED_REPORT} more)"
    return shown


def _renamed_charts(old_names: tuple[str, ...], sheet: Any) -> dict[str, dict[str, str]]:
    """``renamed_charts`` for a tool result: chart names on *sheet* that differ from *old_names*, in order.

    LibreOffice names the charts of a moved or copied sheet ``Object N``: each OLE object on a
    page put back or cloned reconnects (``SdrPage::SetInserted``, ``svx/source/svdraw/svdpage.cxx``)
    and enters the container under a new name (``SdrOle2Obj::Connect_Impl``,
    ``svx/source/svdraw/svdoole2.cxx``). ``setName`` on a chart has no effect, so the caller is
    told the new names instead.
    """
    renamed = {old: new for old, new in zip(old_names, sheet.getCharts().getElementNames()) if old != new}
    return {"renamed_charts": renamed} if renamed else {}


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
        charts = sheets.getByName(source).getCharts().getElementNames()
        with UndoStepOrRollback(doc, _("WriterAgent: Copy sheet")):
            sheets.copyByName(source, new_name, position)
            copy = sheets.getByName(new_name)
            unfixed, unchecked = _restore_copied_sheet_refs(doc, sheets.getByName(source), copy)
        log.info("Sheet copied from '%s' to '%s' at position %d.", source, new_name, position)
        msg = f"Sheet '{source}' copied to '{new_name}'."
        if unfixed:
            msg += f" Could not adjust shifted references in: {_format_report_items(unfixed)}."
        if unchecked:
            msg += f" Could not check formula thresholds in: {_format_report_items(unchecked)} (UNO does not expose them)."
        renamed = _renamed_charts(charts, copy)
        if renamed:
            # The keys are the source's names, which the source keeps.
            msg += f" Charts on '{new_name}' are named as in renamed_charts."
        return make_tool_ok(message=msg, **renamed)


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

        sheet = sheets.getByName(sheet_name)
        names = shape_names(sheet.getDrawPage())
        charts = sheet.getCharts().getElementNames()
        old_position = sheet.getRangeAddress().Sheet

        def move_to(target: int) -> None:
            with UndoLock(doc):
                sheets.moveByName(sheet_name, target)
            # moveByName can switch undo recording back on, so the restore takes its own lock.
            with UndoLock(doc):
                restore_shape_names(sheets.getByName(sheet_name).getDrawPage(), names)

        # The move is not recorded natively: LibreOffice records its own shape rename before the
        # move, and undoing that rename after the move records a new step, which clears Redo.
        if position != old_position:
            move_to(position)
            add_undo_action(doc.getUndoManager(), _("WriterAgent: Move sheet"), partial(move_to, old_position), partial(move_to, position))
        log.info("Sheet '%s' moved to position %d.", sheet_name, position)
        return make_tool_ok(message=f"Sheet '{sheet_name}' moved to position {position}.", **_renamed_charts(charts, sheets.getByName(sheet_name)))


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
