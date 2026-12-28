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
"""Calc formula integration tools.

Provides built-in Calc function discovery and arbitrary formula pre-evaluation tools.

``EvaluateFormula`` copies the active sheet to a temporary sheet, restores
copied sheet-local named ranges and formula references shifted by the copy,
writes the formula at a bare cell coordinate on the copy (a sheet prefix is not
followed, and a defined name is rejected), reads the result (temporarily
enabling AutoCalc if off so the cell is calculated; only the live cells this
formula reads and ``==`` forced formulas are recalculated, while other dirty
live formulas stay as they are), and removes the copy in a ``finally``. An empty
scratch sheet would evaluate ``=A1+B1`` to 0.
"""

from __future__ import annotations

from plugin.framework.constants import now_aware
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from com.sun.star.document import EmptyUndoStackException
else:
    try:
        from com.sun.star.document import EmptyUndoStackException
    except ImportError:
        pass

from plugin.calc.address_utils import parse_address, split_sheet_prefix_with_names
from plugin.calc.array_formula import nests_py_call, returns_array
from plugin.calc.bridge import CalcBridge
from plugin.calc.calc_utils import cell_value_and_type, restore_copied_formulas, restore_copied_named_ranges
from plugin.calc.error_detector import ERROR_TYPES
from plugin.calc.formula_dialect import make_cell_address, to_api
from plugin.framework.errors import ToolExecutionError, is_disposal, make_tool_ok, reraise_if_disposed, uno_read
from plugin.framework.tool import ToolBase

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

from plugin.calc.base import ToolCalcErrorBase
from plugin.calc.manipulator import quiet_probe_cleanup
from plugin.calc.python.formula_edit import repair_py_code_newlines

log = logging.getLogger(__name__)


class _EvaluationUndoGuard:
    """Isolate evaluation sheet copy from document undo history and modified state."""

    def __init__(self, doc: Any) -> None:
        self.doc: Any = doc
        self.was_modified: bool = False
        self.undo_mgr: Any = None
        self.was_possible: bool = False
        self.hidden_context_entered: bool = False
        self.sheet_removed: bool = False

    def __enter__(self) -> _EvaluationUndoGuard:
        doc = self.doc
        self.was_modified = uno_read(lambda: bool(doc.isModified()), False)
        self.undo_mgr = doc.getUndoManager()
        self.was_possible = uno_read(lambda: bool(self.undo_mgr.isUndoPossible()), False)
        if self.was_possible:
            try:
                self.undo_mgr.enterHiddenUndoContext()
                self.hidden_context_entered = True
            except EmptyUndoStackException:
                pass
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self.hidden_context_entered:
            quiet_probe_cleanup(self.undo_mgr.leaveUndoContext, "leaveUndoContext")
        elif not self.was_possible and self.sheet_removed:
            quiet_probe_cleanup(self.undo_mgr.clear, "clear")

        if self.sheet_removed and not self.was_modified:
            quiet_probe_cleanup(lambda: self.doc.setModified(False), "setModified")


def _drop_eval_sheet(sheets: Any, name: str, undo_guard: _EvaluationUndoGuard) -> bool:
    """Remove the temporary evaluation sheet. False (logged) when that fails."""
    try:
        if sheets.hasByName(name):
            sheets.removeByName(name)
        undo_guard.sheet_removed = True
        return True
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("Failed to cleanup evaluation sheet")
        return False


class ListCalcFunctions(ToolBase):
    """Retrieve available spreadsheet functions inside LibreOffice Calc."""

    name: str | None = "list_functions"
    description: str = "Lists available Calc spreadsheet functions. Use filter to search function names and descriptions; listing all of them bloats context."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"filter": {"type": "string", "description": "Optional substring to filter functions by (case-insensitive search anywhere in the name or description)."}}, "required": []}
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    tier: str = "core"
    is_mutation: bool | None = False

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        filter_str = (kwargs.get("filter") or "").strip().upper()
        uno_ctx = ctx.ctx
        if not uno_ctx:
            raise ToolExecutionError("UNO context not available.")

        smgr = uno_ctx.getServiceManager()
        func_descr_service = smgr.createInstanceWithContext("com.sun.star.sheet.FunctionDescriptions", uno_ctx)
        if not func_descr_service:
            raise ToolExecutionError("FunctionDescriptions service not available.")

        matched_functions = []
        for i in range(func_descr_service.getCount()):
            props = func_descr_service.getByIndex(i)
            func_data = {prop.Name: prop.Value for prop in props}
            name = func_data.get("Name", "")
            desc = func_data.get("Description", "")

            if filter_str and (filter_str not in name.upper() and filter_str not in desc.upper()):
                continue

            arguments = func_data.get("Arguments") or ()
            arg_list = [
                {"name": a.Name, "description": a.Description, "optional": a.IsOptional}
                for a in arguments
            ]

            matched_functions.append({"name": name, "description": desc, "category_id": func_data.get("Category", 0), "arguments": arg_list})
        log.info("Found %d matching Calc functions for filter '%s'", len(matched_functions), filter_str)
        return make_tool_ok(functions=matched_functions)


def formula_evaluation_error_message(error_code: int) -> str:
    """Human-readable evaluate_formula message for a Calc error code."""
    info = ERROR_TYPES.get(error_code)
    if info is None:
        return f"Formula evaluation error: code {error_code}"
    token, name = info["code"], info["name"]
    # A # token is what the cell shows, so it leads; an Err:NNN token only repeats the code.
    label = f"{token} ({name}, code {error_code})" if token.startswith("#") else f"{name} (code {error_code})"
    return f"Formula evaluation error: {label}"


# Formula context cell when the caller omits cell or passes an empty string.
_EVAL_CONTEXT_CELL = "A1"


class EvaluateFormula(ToolCalcErrorBase):
    """Pre-evaluate a spreadsheet formula on a temporary worksheet copy without side effects."""

    name: str | None = "evaluate_formula"
    description: str = "Evaluates a Calc formula on a temporary duplicate sheet and returns the result or error, without modifying the active sheets."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {"formula": {"type": "string", "description": "The formula to evaluate, e.g. '=SUM(A1:B2)' or '=A1*1.1'."}, "cell": {"type": "string", "default": _EVAL_CONTEXT_CELL, "description": "Optional bare cell on the copied active sheet whose coordinate is the formula context, e.g. 'C5'. A sheet prefix is ignored. A defined name is rejected."}},
        "required": ["formula"],
    }
    uno_services: list[str] | None = [CALC_DOCUMENT_SERVICE]
    tier: str = "specialized"
    is_mutation: bool | None = False

    def requires_document_lock(self, arguments: Any = None) -> bool:
        # Copies and deletes a temporary sheet on the workbook (under an undo
        # guard), so it must serialize with mutations despite is_mutation=False.
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        formula_string = kwargs["formula"].strip()
        cell_address = kwargs["cell"].strip() or _EVAL_CONTEXT_CELL
        if not formula_string:
            return self._tool_error("formula is required", code="INVALID_PARAM")
        if not formula_string.startswith("="):
            formula_string = "=" + formula_string
        formula_string = repair_py_code_newlines(formula_string)

        # Reject a defined name before copying a sheet. A sheet prefix is
        # dropped here; only the bare coordinate is used below.
        try:
            names: tuple[str, ...] = ()
            if ctx.doc is not None and ("." in cell_address or "!" in cell_address):
                names = tuple(ctx.doc.getSheets().getElementNames())
            _prefix, local = split_sheet_prefix_with_names(cell_address, names)
            col, row = parse_address(local.replace("$", ""))
        except ValueError as e:
            return self._tool_error(f"Invalid cell context address '{cell_address}': {e}", code="INVALID_PARAM")

        doc = ctx.doc
        if not doc:
            raise ToolExecutionError("Document model not available.")

        sheets = doc.getSheets()

        active_sheet = CalcBridge(doc).get_active_sheet()
        active_name = active_sheet.getName()
        active_idx = int(active_sheet.getRangeAddress().Sheet)
        ref_pos = make_cell_address(active_idx, col, row)
        formula_string = to_api(doc, formula_string, ref_pos)

        counter = 0
        while True:
            temp_sheet_name = f"__wa_eval_copy_{int(now_aware().timestamp())}_{counter}__"
            if not sheets.hasByName(temp_sheet_name):
                break
            counter += 1

        with _EvaluationUndoGuard(doc) as undo_guard:
            sheets.copyByName(active_name, temp_sheet_name, sheets.getCount())
            cleanup_msg = f"Failed to clean up temporary evaluation sheet '{temp_sheet_name}'"
            try:
                sheet = sheets.getByName(temp_sheet_name)
                dst_idx = int(sheet.getRangeAddress().Sheet)
                # ScDocument::CopyTab (sc/source/core/data/documen2.cxx:932-937) shifts relative
                # cross-sheet references by the copy distance, so without restoring sheet-local
                # named ranges and formulas first an unrestored =Src.A1 reads the next sheet along
                # and the result differs from the live sheet.
                unfixed = restore_copied_named_ranges(doc, active_sheet, sheet, active_idx, dst_idx)
                unfixed.extend(restore_copied_formulas(active_sheet, sheet))
                result = self._evaluate_on_copy(doc, sheet, col, row, formula_string, cell_address)
            except BaseException as exc:
                cleaned = _drop_eval_sheet(sheets, temp_sheet_name, undo_guard)
                # A failed cleanup turns an ordinary evaluation error into a
                # tool error. A disposed document (or a BaseException such as
                # KeyboardInterrupt) still propagates; a disposal during cleanup
                # raises DocumentDisposedError instead.
                if not cleaned and isinstance(exc, Exception) and not is_disposal(exc):
                    return self._tool_error(cleanup_msg)
                raise
            warnings: list[str] = []
            if unfixed:
                noun = "reference" if len(unfixed) == 1 else "references"
                warnings.append(
                    f"Could not restore {len(unfixed)} copied {noun} (first: {unfixed[0]}); "
                    "the result may differ from the live sheet."
                )
            if not _drop_eval_sheet(sheets, temp_sheet_name, undo_guard):
                warnings.append(cleanup_msg)
            if warnings:
                result["warning"] = " ".join(warnings)
            return result

    def _evaluate_on_copy(
        self,
        doc: Any,
        sheet: Any,
        col: int,
        row: int,
        formula_string: str,
        cell_address: str,
    ) -> dict[str, Any]:
        # getCellByPosition stays on this sheet. getCellRangeByName would
        # follow Sheet1.C5 or a defined name back to the live workbook.
        try:
            cell = sheet.getCellByPosition(col, row)
        except Exception as e:
            reraise_if_disposed(e)
            return self._tool_error(f"Invalid cell context address '{cell_address}': {e}", code="INVALID_PARAM")

        # With AutoCalc off, setFormula leaves the cell uncalculated (value 0, Error 0).
        # Turning it on only while writing and reading this cell avoids doc.calculate();
        # only the live cells this formula reads (ScFormulaCell::NeedsInterpret,
        # sc/inc/formulacell.hxx:440-452) and == forced formulas (ScDocument::SetAutoCalc,
        # sc/source/core/data/documen7.cxx:602-613; sc/source/core/tool/compiler.cxx:5150-5151)
        # are recalculated, while other dirty live formulas stay as they are.
        was_auto_calc = bool(doc.isAutomaticCalculationEnabled())
        if not was_auto_calc:
            doc.enableAutomaticCalculation(True)
        try:
            try:
                cell.setFormula(formula_string)
            except Exception as e:
                reraise_if_disposed(e)
                return self._tool_error(f"Failed to set formula '{formula_string}' at cell '{cell_address}': {e}")

            error_code = cell.Error
            if error_code != 0:
                return self._tool_error(
                    formula_evaluation_error_message(error_code),
                    code="CALC_ERROR",
                    top_level={"error_code": error_code},
                )

            result, result_type_str = cell_value_and_type(
                cell, formula_error_as_string=False, empty_as_none=False
            )
        finally:
            if not was_auto_calc:
                quiet_probe_cleanup(lambda: doc.enableAutomaticCalculation(False), "enableAutomaticCalculation")

        eval_result = make_tool_ok(formula=formula_string, result=result, result_type=result_type_str)
        if returns_array(formula_string):
            eval_result["requires_array"] = True
            # write_range refuses a nested =PY array formula (_refuse_py_array_write).
            if nests_py_call(formula_string):
                action = (
                    "Write =PY to its own cell and use the cells it fills, "
                    "or do the whole calculation in one =PY."
                )
            else:
                action = "Write it with write_range to get the full result."
            eval_result["note"] = (
                f"Calc does not spill arrays: only the top-left value is reported. {action}"
            )
        return eval_result
