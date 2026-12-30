# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Chat tool for trusted SymPy symbolic math helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from plugin.calc.base import ToolCalcPythonBase
from plugin.calc.calc_utils import refuse_while_user_types
from plugin.doc.agent_undo import track_tool_undo
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE, TEXT_DOCUMENT_SERVICE
from plugin.framework.errors import CalcError
from plugin.framework.queue_executor import main
from plugin.scripting.helper_domain import run_domain
from plugin.scripting.helper_registry import names
from plugin.scripting.symbolic import insert_symbolic_result_into_doc, insert_symbolic_result_into_writer
from plugin.writer.recorded_edit import flag_tracked

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext

_SYMBOLIC_HELPERS = ", ".join(sorted(names("symbolic")))

# Mirrors the venv helper signatures (plugin/scripting/venv/symbolic.py);
# `expression` for latex_to_math_object is the alias trusted_dispatch.run_domain maps onto `latex`.
# tests/scripting/test_symbolic_tool.py checks this table against those signatures.
# The venv still owns required-key and default checks.
_HELPER_PARAM_KEYS: dict[str, frozenset[str]] = {
    "solve_equation": frozenset({"equation", "variable"}),
    "symbolic_simplify": frozenset({"expression"}),
    "integrate": frozenset({"expression", "variable", "lower", "upper"}),
    "differentiate": frozenset({"expression", "variable"}),
    "latex_to_math_object": frozenset({"latex", "expression"}),
}


class SymbolicMathTool(ToolCalcPythonBase):
    """Run trusted SymPy symbolic helpers (solve, simplify, integrate, differentiate)."""

    name: str | None = "math_run_symbolic"
    specialized_cross_cutting: ClassVar[bool] = True
    description: str = f"Run a trusted SymPy symbolic math helper. Helpers: {_SYMBOLIC_HELPERS}. On Writer, the result inserts as a Math object when LaTeX conversion succeeds. On Calc, results write to the active sheet."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "helper": {"type": "string", "description": "Symbolic helper name (e.g. solve_equation, symbolic_simplify, integrate)."},
            "params": {"type": "object", "description": "Helper-specific parameters (expression, equation, variable, …)."},
            "task_hint": {"type": "string", "description": "Optional hint echoed in result context."},
            "display_block": {"type": "boolean", "description": "Writer only: insert as display (block) math."},
        },
        "required": ["helper"],
    }
    # Calc and Writer only: Draw and Impress are doc_type "draw", and
    # run_domain accepts only Writer and Calc, so offering the tool there would
    # fail with "Symbolic helpers require a Writer or Calc document." Draw and
    # Impress insert formulas with math_insert.
    uno_services: list[str] | None = [
        CALC_DOCUMENT_SERVICE,
        TEXT_DOCUMENT_SERVICE,
    ]
    long_running: bool = True

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        helper = kwargs["helper"].strip()
        params = kwargs.get("params")
        # run_domain rejects a blank or unknown helper with SYMBOLIC_ERROR; only known helpers have a key set here.
        accepted = _HELPER_PARAM_KEYS.get(helper)
        if params and accepted is not None:
            unknown = sorted(set(params) - accepted)
            if unknown:
                return self._tool_error(
                    f"Unknown parameter(s) for {helper}: {', '.join(unknown)}. Accepted: {', '.join(sorted(accepted))}.",
                    code="INVALID_PARAM",
                )

        task_hint = str(kwargs["task_hint"]) if kwargs.get("task_hint") else None
        display_block = bool(kwargs.get("display_block", False))

        # Pass ToolContext (not ctx.ctx) so run_trusted_worker_action reads
        # send_cancellation on the tool context; the UNO context has neither.
        result = run_domain("math", ctx, ctx.doc, helper=helper, params=params, task_hint=task_hint, doc_type=ctx.doc_type)

        if result.get("status") != "ok":
            return result

        try:
            is_calc = ctx.doc_type == "calc"
            if is_calc:
                def _insert_calc() -> None:
                    # The result goes to the selected cell. While the user types there, LibreOffice
                    # still reports it empty, so the occupied-cell check passes and Enter would replace
                    # the first result cell. Check after the calculation: the user can start typing during it.
                    refuse_while_user_types(ctx.ctx, ctx.doc)
                    with track_tool_undo(ctx.doc):
                        insert_symbolic_result_into_doc(ctx.ctx, ctx.doc, result, display_block=display_block)

                main.call(_insert_calc)
                recorded = False
            else:
                def _insert_writer() -> bool:
                    with track_tool_undo(ctx.doc):
                        return insert_symbolic_result_into_writer(ctx.ctx, ctx.doc, result, display_block=display_block)

                recorded = main.call(_insert_writer)
            # Calc writes cells via tabular_egress; math_inserted is true only when a Math object is inserted.
            result["math_inserted"] = not is_calc
            result["message"] = "Symbolic result written to active sheet" if is_calc else "Math formula inserted in document"
            if recorded:
                flag_tracked(result)
        except CalcError:
            # Occupied target cells or an open cell entry: propagate so execute_safe preserves code and details.
            raise
        except Exception as exc:
            result["insert_error"] = str(exc)

        return result
