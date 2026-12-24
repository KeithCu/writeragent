# SPDX-License-Identifier: GPL-3.0-or-later
"""Excel Python-in-Excel ↔ DAG-style ``=PY`` conversion: offline stages and the udprop meta payload.

No single caller runs every stage. The four pipelines:

================  ==========================================  ==============================================
                  from a file (CLI, ``cli.py``)               from the live document (``auto_open.py``)
================  ==========================================  ==============================================
Excel → ``=PY``   ``convert_path`` → ``convert_to_dag``       open: ``has_excel_python_xlsx`` →
                  (``load_excel_model`` → ``convert_model_    ``convert_to_dag`` → ``apply_dag_formulas_to_
                  to_dag``) → ``write_dag_formulas_xlsx``     calc_doc`` → ``store_dag_meta_on_doc``
``=PY`` → Excel   ``convert_path`` → ``convert_to_excel``     save: ``convert_uno_doc_to_excel`` (reads
                  (``iter_dag_py_formulas_xlsx`` →            ``ExcelPyDagMeta``) → ``write_excel_python_
                  ``convert_dag_cells_to_excel``, or          xlsx`` → ``has_excel_python_xlsx`` check
                  ``--from-report``) →
                  ``write_excel_python_xlsx``
================  ==========================================  ==============================================

Per-cell rewrite rules are in ``to_dag.py`` and ``to_excel.py``. The ``ExcelPyDagMeta`` udprop
read and write (``store_dag_meta_on_doc`` / ``load_dag_meta_from_doc``) are in ``uno_snapshot.py``,
because they need UNO and the command-line converter loads this module without LibreOffice.
"""

from __future__ import annotations

import ast
import json
import logging
from pathlib import Path
from typing import Any

from plugin.calc.excel_py_convert.models import ConversionReport, DagCellMeta, DagFormulaItem
from plugin.calc.excel_py_convert.parse_dag_formulas import iter_dag_py_formulas_xlsx
from plugin.calc.excel_py_convert.parse_excel_ooxml import load_excel_model
from plugin.calc.excel_py_convert.to_dag import convert_model_to_dag
from plugin.calc.excel_py_convert.to_excel import (
    convert_dag_cells_to_excel,
    convert_dag_report_to_excel,
)
from plugin.calc.python.xl_static_rewrite import P_TOKEN_RE

log = logging.getLogger(__name__)


def collect_safety_warnings(code: str) -> list[str]:
    """Advisory checks: non-binding ``xl()``, imports blocked by the sandbox.

    ``xl("%Pn%")`` is the converted Excel shape (sandbox injects binding-only ``xl``).
    Warn only on A1 / dynamic / non-string forms that are not DAG-safe.
    """
    warnings: list[str] = []

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        warnings.append(f"syntax error: {exc.msg}")
        return warnings
    except (ValueError, TypeError, MemoryError, RecursionError) as exc:
        warnings.append(f"source is not parseable: {exc}")
        return warnings

    # Cross-app, and it loads the script engine's gate module; only scripts being converted need it.
    from plugin.contrib.compiled_python_executor.policy import build_sandbox_policy, policy_blocked_imports
    from plugin.scripting.sandbox_imports import import_authorized

    blocked = policy_blocked_imports(build_sandbox_policy())

    def is_blocked(name: str) -> bool:
        return not import_authorized(name, (), blocked)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name and is_blocked(alias.name):
                    warnings.append(f"import is blocked by the Python sandbox: {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            if is_blocked(node.module):
                warnings.append(f"import is blocked by the Python sandbox: {node.module}")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "xl":
            # xl("%Pn%") is the intentional sandbox bridge (pattern owned by xl_static_rewrite.P_TOKEN_RE); warn on live reads/dynamic forms.
            ref = node.args[0] if node.args else None
            if not (
                isinstance(ref, ast.Constant)
                and isinstance(ref.value, str)
                and P_TOKEN_RE.match(ref.value.strip())
            ):
                warnings.append('non-binding xl() call (sandbox xl only resolves "%Pn%" formula bindings; no live sheet reads)')
    return list(dict.fromkeys(warnings))


def add_safety_warnings(report: ConversionReport) -> None:
    """Append per-cell sandbox advisories to ``cell.issues`` in *report*.

    Advisory only; shows in the JSON report and does not affect ``ConversionReport.ok``.
    """
    by_code: dict[str, list[str]] = {}
    for cell in report.cells:
        if not cell.converted or not cell.converted_code:
            continue
        code = cell.converted_code
        ws = by_code.get(code)
        if ws is None:
            ws = collect_safety_warnings(code)
            by_code[code] = ws
        cell.issues.extend(ws)


def convert_to_dag(path: str | Path, *, best_effort: bool = False) -> ConversionReport:
    """Excel XLSX or JSON fixture → DAG-style conversion report.

    The sandbox advisories are added to each converted cell's issues; ``ok`` ignores them.
    """
    model = load_excel_model(path)
    report = convert_model_to_dag(model, best_effort=best_effort)
    add_safety_warnings(report)
    return report


def convert_to_excel(path: str | Path) -> ConversionReport:
    """Workbook with DAG ``=PY`` formulas → Excel report (``xl(%Pn%)`` + script indices).

    Pair with ``write_excel_python_xlsx`` to emit native ``pythonScripts.xml`` /
    ``_xlfn._xlws.PY``.

    For fidelity (return_type / data_args), prefer ``convert_dag_report_to_excel`` on
    an in-memory DAG report, or pass cell meta via udprop ``ExcelPyDagMeta``.
    """
    path = Path(path)
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("direction") == "dag":
            return convert_dag_report_to_excel(ConversionReport.from_dict(data))
        return convert_dag_cells_to_excel(_items_from_json(data), report_meta=data if isinstance(data, dict) else None)
    items = iter_dag_py_formulas_xlsx(path)
    report = convert_dag_cells_to_excel(items)
    report.source_path = str(path)
    return report


def cell_meta_key(sheet: str, cell: str) -> str:
    return f"{sheet}!{cell}"


def dag_report_to_meta_payload(report: ConversionReport) -> dict[str, Any]:
    """Compact per-cell meta for udprop (auto-save / CLI reverse), read by ``DagCellMeta``.

    Includes ``excel_deps`` for Table/ANCHORARRAY export fidelity — see models module doc.
    """
    return {cell_meta_key(c.sheet, c.cell): c.dag_meta() for c in report.cells if c.converted}


def _items_from_json(data: Any) -> list[DagFormulaItem]:
    if isinstance(data, dict) and "cells" in data:
        out: list[DagFormulaItem] = []
        for c in data["cells"]:
            formula = c.get("dag_formula") or c.get("formula")
            if not formula:
                continue
            out.append(DagFormulaItem(str(c.get("sheet", "Sheet1")), str(c.get("cell", "A1")), str(formula), DagCellMeta.from_dict(c)))
        return out
    if isinstance(data, list):
        return [DagFormulaItem(str(x["sheet"]), str(x["cell"]), str(x["formula"]), DagCellMeta.from_dict(x)) for x in data]
    raise ValueError("JSON must be a dag report or list of {sheet, cell, formula}")


def convert_path(path: str | Path, *, direction: str, out_report: str | Path | None = None, best_effort: bool = False, from_report: str | Path | None = None) -> ConversionReport:
    """Convert *path* in *direction* ``dag`` or ``excel``; optionally write JSON report.

    When ``direction == "excel"`` and *from_report* is a DAG conversion JSON,
    use ``convert_dag_report_to_excel`` (preserves return_type / data_args).
    """
    direction = direction.strip().lower()
    if direction == "dag":
        report = convert_to_dag(path, best_effort=best_effort)
    elif direction == "excel":
        if from_report is not None:
            data = json.loads(Path(from_report).read_text(encoding="utf-8"))
            report = convert_dag_report_to_excel(ConversionReport.from_dict(data))
            report.source_path = report.source_path or str(path)
        else:
            report = convert_to_excel(path)
    else:
        raise ValueError("direction must be 'dag' or 'excel'")
    if out_report is not None:
        Path(out_report).write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
    return report
