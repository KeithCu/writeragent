# SPDX-License-Identifier: GPL-3.0-or-later
"""DAG ``xl("%Pn%")`` / legacy ``data`` patterns → Excel package ``xl(%Pn%)``.

Forward import keeps runnable ``xl("%Pn%", …)`` call sites (sandbox binding-only
``xl``). Export:

* If code already has binding-style ``xl(`` / ``%P``, unquote tokens for the
  Microsoft package (``xl("%P2%")`` → ``xl(%P2%)``) and normalize headers spacing.
* Legacy DAG workbooks that still use ``data`` / ``data[i]`` / ``ranges[i]`` /
  ``.to_pandas()`` (and the older ``pd.DataFrame(data[1:], columns=data[0])``
  form) are reversed to ``xl(...)``.

Native OOXML write banks restored scripts into ``pythonScripts.xml`` and cell
formulas as ``_xlfn._xlws.PY(...)`` (see ``xlws_py_formula`` /
``python_scripts_xml``). Ordering-only deps are ignored when reconstructing
``xl(%Pn%)``. Header mode and ``return_type`` are preserved when present on the
conversion report / cell metadata.
"""

from __future__ import annotations

import ast
import re
from typing import Any, Sequence

from plugin.calc.excel_py_convert.models import (
    BindingInfo,
    ConvertedCell,
    ConversionReport,
    DagCellMeta,
    DagFormulaItem,
    HeaderMode,
    as_header_mode,
)
from plugin.calc.excel_py_convert.to_dag import (
    OBJECT_SUPPRESS,
    normalize_excel_placeholders,
    analyze_xl_calls,
    format_python_syntax_issue,
)
from plugin.calc.python.formula_edit import PyFormula
from plugin.framework.ast_stmt_edit import line_starts_exact, node_span

# Calc ``Sheet.A1`` → Excel ``Sheet!A1`` for _xlws.PY deps (leave ranges without a sheet alone).
_CALC_SHEET_REF_RE = re.compile(r"^((?:'[^']*(?:''[^']*)*')|[^'!.]+)\.(\$?[A-Za-z]+\$?\d+(?::\$?[A-Za-z]+\$?\d+)?)$")


def _xl_expr(index: int, header_mode: HeaderMode) -> str:
    # Match Microsoft samples: no space after the comma in ``headers=…``.
    suffix = {"true": ",headers=True", "false": ",headers=False"}.get(header_mode, "")
    return f"xl(%P{index + 2}%{suffix})"


def _data_header_modes(bindings: Sequence[BindingInfo]) -> list[HeaderMode]:
    return [as_header_mode(b.header_mode) for b in bindings if b.role != "ordering"]


def _data_index(node: ast.AST, names: tuple[str, ...]) -> int | None:
    if isinstance(node, ast.Name) and node.id in names:
        return 0
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id in names
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, int)
    ):
        return node.slice.value
    return None


def _collect_legacy_spans(
    tree: ast.AST,
    src: str,
    line_starts: list[int],
    deps: list[str],
    modes: list[HeaderMode],
) -> tuple[list[tuple[int, int, str]], list[str], bool]:
    """Find legacy data / ranges / to_pandas / DataFrame AST nodes and their replacement spans."""
    issues: list[str] = []
    fatal = False
    spans: list[tuple[int, int, str]] = []
    handled: set[int] = set()

    def _add_span(node: ast.AST, repl: str) -> None:
        start, end = node_span(node, src, line_starts)
        if start >= 0 and end > start:
            spans.append((start, end, repl))

    def _emit_walk(node: ast.AST, idx: int, mode: HeaderMode, issue: str) -> None:
        nonlocal fatal
        for descendant in ast.walk(node):
            handled.add(id(descendant))
        if idx >= len(deps):
            issues.append(issue)
            fatal = True
            return
        _add_span(node, _xl_expr(idx, mode))

    for node in ast.walk(tree):
        # 1. pd.DataFrame(data[1:], columns=data[0]) or data[i] form
        if isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "pd"
                and func.attr.lower() == "dataframe"
                and len(node.args) == 1
                and len(node.keywords) == 1
            ):
                arg0 = node.args[0]
                if (
                    isinstance(arg0, ast.Subscript)
                    and isinstance(arg0.slice, ast.Slice)
                    and isinstance(arg0.slice.lower, ast.Constant)
                    and arg0.slice.lower.value == 1
                    and arg0.slice.upper is None
                    and arg0.slice.step is None
                ):
                    idx = _data_index(arg0.value, ("data",))

                    kw = node.keywords[0]
                    if (
                        idx is not None
                        and kw.arg == "columns"
                        and isinstance(kw.value, ast.Subscript)
                        and isinstance(kw.value.slice, ast.Constant)
                        and kw.value.slice.value == 0
                    ):
                        cols_ok = False
                        if idx == 0 and isinstance(kw.value.value, ast.Name) and kw.value.value.id == "data":
                            cols_ok = True
                        elif (
                            idx != 0
                            and isinstance(kw.value.value, ast.Subscript)
                            and isinstance(kw.value.value.value, ast.Name)
                            and kw.value.value.value.id == "data"
                            and isinstance(kw.value.value.slice, ast.Constant)
                            and kw.value.value.slice.value == idx
                        ):
                            cols_ok = True

                        if cols_ok:
                            _emit_walk(node, idx, "true", f"DataFrame pattern references data[{idx}] but only {len(deps)} deps")
                            continue

            # 2. (ranges|data)(?:[i])?.to_pandas(...)
            if isinstance(func, ast.Attribute) and func.attr.lower() == "to_pandas" and len(node.args) == 0:
                header_mode: HeaderMode | None = None
                if len(node.keywords) == 0:
                    header_mode = "true"
                elif len(node.keywords) == 1:
                    kw = node.keywords[0]
                    if kw.arg == "header_row" and isinstance(kw.value, ast.Constant) and kw.value.value is None:
                        header_mode = "false"

                if header_mode is not None:
                    target = func.value
                    tp_idx = _data_index(target, ("data", "ranges"))

                    if tp_idx is not None:
                        _emit_walk(node, tp_idx, header_mode, f"to_pandas pattern references index {tp_idx} but only {len(deps)} deps")
                        continue

    # 3. Subscripts data[i] / ranges[i] and bare data
    for node in ast.walk(tree):
        if id(node) in handled:
            continue
        if isinstance(node, ast.Subscript):
            sub_idx = _data_index(node, ("data", "ranges"))
            if sub_idx is not None and isinstance(node.value, ast.Name):
                handled.add(id(node))
                handled.add(id(node.value))
                if sub_idx >= len(deps):
                    issues.append(f"{node.value.id}[{sub_idx}] with only {len(deps)} deps")
                    fatal = True
                else:
                    _add_span(node, _xl_expr(sub_idx, modes[sub_idx]))
                continue

        if isinstance(node, ast.Name) and node.id == "data" and isinstance(node.ctx, ast.Load):
            # Tip: bare ``data`` is a CalcRange only for a single formula arg; with several args it is the ranges list.
            if len(deps) == 1:
                handled.add(id(node))
                _add_span(node, _xl_expr(0, modes[0]))

    return spans, issues, fatal


def rewrite_dag_code_to_excel(
    code: str,
    data_args: list[str],
    *,
    header_modes: list[HeaderMode] | None = None,
) -> tuple[str, list[str], list[str], bool]:
    """Rewrite DAG code to Excel package ``xl(%Pn%)`` / ``xl(%Pn%, headers=…)``.

    Returns ``(excel_code, deps, issues, fatal)``. ``data_args`` are the formula's data ranges.
    """
    issues: list[str] = []
    deps = list(data_args)
    modes: list[HeaderMode] = list(header_modes or [])
    while len(modes) < len(deps):
        modes.append("omit")
    text = code
    if text.endswith(OBJECT_SUPPRESS):
        text = text[:-len(OBJECT_SUPPRESS)]

    if not text.strip():
        return text, deps, issues, False

    # Tip: the runnable DAG form quotes xl("%Pn%"); the Excel package uses bare %Pn%.
    normalized = normalize_excel_placeholders(text)
    try:
        tree = ast.parse(normalized)
    except (SyntaxError, TypeError, MemoryError, RecursionError) as exc:
        issues.append(format_python_syntax_issue(exc))
        return code, deps, issues, True

    line_starts = line_starts_exact(text)
    all_spans: list[tuple[int, int, str]] = []

    analysis = analyze_xl_calls(text, num_deps=len(deps))
    issues.extend(analysis.issues)
    if analysis.fatal:
        return code, deps, issues, True

    for call in analysis.calls:
        if call.p_num is not None:
            idx = call.p_num - 2
            repl = _xl_expr(idx, as_header_mode(call.header_mode))
            all_spans.append((call.start, call.end, repl))

    legacy_spans, legacy_issues, legacy_fatal = _collect_legacy_spans(tree, text, line_starts, deps, modes)
    issues.extend(legacy_issues)
    if legacy_fatal:
        return code, deps, issues, True

    all_spans.extend(legacy_spans)
    if not all_spans:
        return text, deps, issues, False

    # Apply spans from end of string to keep earlier offsets valid.
    all_spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    kept_spans: list[tuple[int, int, str]] = []
    last_end = -1
    for s in all_spans:
        if s[0] < last_end:
            continue
        kept_spans.append(s)
        last_end = s[1]

    out = text
    for start, end, repl in reversed(kept_spans):
        out = out[:start] + repl + out[end:]

    return out, deps, issues, False


def excel_dep_ref(ref: str) -> str:
    """Normalize a Calc/Excel range token for ``_xlws.PY`` args (``Sheet.A1`` → ``Sheet!A1``)."""
    raw = ref.strip()
    if not raw or "!" in raw:
        return raw
    m = _CALC_SHEET_REF_RE.match(raw)
    if not m:
        return raw
    return f"{m.group(1)}!{m.group(2)}"


def deps_for_xlws_export(cell: ConvertedCell) -> list[str]:
    """Deps to write on ``_xlws.PY``: prefer ``excel_deps`` tokens when aligned with ``data_args``.

    Policy: ``plugin.calc.excel_py_convert.models`` module doc.
    """
    data = [a for a in cell.data_args if a]
    excel = [a for a in cell.excel_deps if a]
    if excel and len(excel) == len(data):
        return excel
    return data


def xlws_py_formula(script_index: int, return_type: int, data_args: Sequence[str]) -> str:
    """Build ``_xlfn._xlws.PY(scriptIndex, returnType, deps…)`` (no leading ``=``)."""
    parts = [str(script_index), str(return_type)]
    parts.extend(excel_dep_ref(a) for a in data_args if a)
    return "_xlfn._xlws.PY(" + ",".join(parts) + ")"


def assign_script_bank(cells: Sequence[ConvertedCell]) -> list[str]:
    """Content-dedup ``converted_code`` → ``scripts`` and set ``script_index`` on each cell.

    *cells* are mutated in place.
    """
    scripts: list[str] = []
    index_by_code: dict[str, int] = {}
    for cell in cells:
        if not cell.converted or not cell.converted_code.strip():
            continue
        code = cell.converted_code
        idx = index_by_code.get(code)
        if idx is None:
            idx = len(scripts)
            scripts.append(code)
            index_by_code[code] = idx
        cell.script_index = idx
        cell.excel_formula = "=" + xlws_py_formula(idx, cell.return_type, deps_for_xlws_export(cell))
    return scripts


def convert_dag_formula_to_excel(formula: str, *, sheet: str = "Sheet1", cell: str = "A1", meta: DagCellMeta | None = None) -> ConvertedCell:
    """Convert one DAG-style ``=PY("…"; ranges)`` formula string to Excel shape."""
    parts = PyFormula.parse(formula)
    if parts is None:
        return ConvertedCell(sheet=sheet, cell=cell, direction="excel", original_code=formula, converted_code="", issues=["not a =PY/=PYTHON formula"], converted=False)
    if not parts.code_was_quoted:
        # The argument is a Calc reference or expression; exporting its text would run that text as Python.
        return ConvertedCell(
            sheet=sheet,
            cell=cell,
            direction="excel",
            original_code=parts.code,
            converted_code="",
            issues=[f"code argument {parts.code!r} is not a quoted script and cannot be exported"],
            converted=False,
        )

    if meta is None:
        meta = DagCellMeta()

    # xlws_py_formula writes no empty arguments, so %Pn% must not count them.
    data_args = [a for a in parts.data_args() if a] if meta.data_args is None else list(meta.data_args)
    modes = _data_header_modes(meta.bindings)

    excel_code, deps, issues, fatal = rewrite_dag_code_to_excel(parts.code, data_args, header_modes=modes)
    # Keep export tokens aligned with rewritten data_args length.
    excel_deps_out = list(meta.excel_deps) if len(meta.excel_deps) == len(deps) else []
    out = ConvertedCell(
        sheet=sheet,
        cell=cell,
        direction="excel",
        original_code=parts.code,
        converted_code=excel_code,
        data_args=deps,
        excel_deps=excel_deps_out,
        bindings=list(meta.bindings),
        excel_formula="",  # filled by assign_script_bank
        issues=issues,
        shared_kernel=not deps and "data" not in parts.code,
        return_type=meta.return_type,
        converted=not fatal,
        array_ref=meta.array_ref,
    )
    assign_script_bank([out])
    return out


def convert_dag_cells_to_excel(formulas: Sequence[DagFormulaItem], *, report_meta: dict[str, Any] | None = None) -> ConversionReport:
    """Convert DAG workbook formulas / report cells to Excel-shaped export."""
    report = ConversionReport(direction="excel")
    report.source_path = str((report_meta or {}).get("source_path") or "")
    for item in formulas:
        report.cells.append(convert_dag_formula_to_excel(item.formula, sheet=item.sheet, cell=item.cell, meta=item.meta))
    assign_script_bank(report.cells)
    return report


def convert_dag_report_to_excel(dag_report: ConversionReport) -> ConversionReport:
    """Reverse a DAG ``ConversionReport`` to Excel shape (preserves return_type / excel_deps).

    ``_xlws.PY`` deps use ``deps_for_xlws_export`` (original Table/ANCHORARRAY tokens when
    present — see models module doc).
    """
    out = ConversionReport(direction="excel", source_path=dag_report.source_path)
    for cell in dag_report.cells:
        if not cell.converted or not cell.converted_code.strip():
            out.cells.append(
                ConvertedCell(sheet=cell.sheet, cell=cell.cell, direction="excel", original_code=cell.converted_code or cell.original_code, converted_code="", issues=list(cell.issues) + ["skipped: not converted on DAG pass"], converted=False, return_type=cell.return_type, array_ref=cell.array_ref)
            )
            continue
        modes = _data_header_modes(cell.bindings)
        excel_code, deps, issues, fatal = rewrite_dag_code_to_excel(cell.converted_code, list(cell.data_args), header_modes=modes)
        excel_deps = list(cell.excel_deps)
        if excel_deps and len(excel_deps) != len(deps):
            # data_args rewrite rarely changes length; if it does, fall back to A1.
            excel_deps = []
        out.cells.append(
            ConvertedCell(
                sheet=cell.sheet,
                cell=cell.cell,
                direction="excel",
                original_code=cell.converted_code,
                converted_code=excel_code,
                data_args=deps,
                excel_deps=excel_deps,
                bindings=list(cell.bindings),
                issues=issues,
                shared_kernel=cell.shared_kernel,
                snapshot_deps=list(cell.snapshot_deps),
                return_type=cell.return_type,
                converted=not fatal,
                array_ref=cell.array_ref,
            )
        )
    assign_script_bank(out.cells)
    return out
