# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Emit ``=PY()`` formulas and build the converted sheet's new formulas."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.spreadsheet_import.input_names import sheet_input_names
from plugin.calc.spreadsheet_import.models import (
    ConversionReport,
    ReportCode,
    SheetModel,
    TodoCell,
    TranslationResult,
)
from plugin.calc.spreadsheet_import.pretty import named_code, readable_code
from plugin.calc.spreadsheet_import.preserve import normalized_py_formula
from plugin.calc.spreadsheet_import.range_clip import clip_workbook_data_ranges
from plugin.calc.spreadsheet_import.table_refs import resolve_this_row
from plugin.calc.spreadsheet_import.translate import MAX_CODE_CHARS, TranslationError, translate_formula
from plugin.calc.spreadsheet_import.vectorize import detect_vectorized_columns

if TYPE_CHECKING:
    from collections.abc import Sequence

    from plugin.calc.spreadsheet_import.input_names import LabelReader

log = logging.getLogger(__name__)


def emit_py_formula(
    code: str,
    data_ranges: list[str],
    *,
    names: Sequence[str | None] = (),
    statements: bool = True,
    sheet_bounds: dict[str, tuple[int, int]] | None = None,
    current_sheet: str | None = None,
) -> str:
    """Build canonical ``=PY("…"; ranges…)``, laid out to read and with *names* on the first line when they fit.

    An IF that gives the cell its value is written as an if block unless *statements* is false.
    Raises ``TranslationError("CODE_TOO_LONG", ...)`` when the if block does not fit Calc's string limit.
    """
    clipped = clip_workbook_data_ranges(data_ranges, sheet_bounds=sheet_bounds, current_sheet=current_sheet)
    text = named_code(code, names, MAX_CODE_CHARS, statements=statements) or readable_code(code, MAX_CODE_CHARS, statements=statements)
    if text is None:
        raise TranslationError("CODE_TOO_LONG", "the if block is longer than a Calc string allows")
    return PyFormula.compose(text, clipped)


def _translate_or_none(addr: str, formula: str, model: SheetModel, text_cells: set[str]) -> TranslationResult | None:
    try:
        formula = resolve_this_row(formula, addr, model.sheet_name, model.tables)
        return translate_formula(
            formula, cell_addr=addr, functions_only=True, search_mode=model.search_mode, names=model.names, text_cells=text_cells
        )
    except Exception:
        # parse/_emit recurse the AST; RecursionError escapes translate_formula
        # (it catches only ValueError/TypeError/IndexError/TranslationError).
        # Per-cell failure must not abort the whole sheet—keep the formula and report this cell.
        log.exception("build_converted_output_model: cell %s failed", addr)
        return None


def build_converted_output_model(
    model: SheetModel,
    *,
    vectorize: bool,
    sheet_bounds: dict[str, tuple[int, int]] | None = None,
    read_labels: LabelReader | None = None,
    statements: bool = True,
) -> tuple[dict[str, str], ConversionReport]:
    """The new formula of each cell that changes (translated, or an existing ``=PY()`` normalized), and the report."""
    report = ConversionReport()
    circular = {addr for group in model.circular_groups for addr in group}

    text_cells = {addr for addr, rec in model.cells.items() if rec.type != "error" and isinstance(rec.value, str) and rec.value}
    translations = {
        addr: _translate_or_none(addr, rec.formula, model, text_cells)
        for addr, rec in sorted(model.cells.items())
        if rec.type in ("formula", "error") and rec.formula and addr not in circular
    }
    formulas: dict[str, str] = {}

    for run in (detect_vectorized_columns(model, translations) if vectorize else []):
        try:
            group_formulas = {
                addr: emit_py_formula(run.code, [run.column, str(idx)], sheet_bounds=sheet_bounds, current_sheet=model.sheet_name)
                for idx, addr in enumerate(run.cells)
            }
        except Exception:
            log.exception("build_converted_output_model: vector group at %s failed", run.cells[0])
            continue
        formulas.update(group_formulas)
        report.converted.extend(group_formulas)

    # Names come after the shared columns, so which columns share one piece of code does not depend on them.
    names: dict[str, list[str | None]] = {}
    if read_labels is not None:
        inputs = {
            addr: (t.code, t.data_ranges)
            for addr, t in translations.items()
            if addr not in formulas and t is not None and t.ok and t.code and t.data_ranges and len(t.data_ranges) > 1
        }
        names = sheet_input_names(inputs, model.sheet_name, read_labels, sheet_bounds)

    def _pass_through(addr: str, reason: ReportCode | None, function: str = "") -> None:
        report.pass_through.append(addr)
        if reason is not None:
            report.skipped.append(TodoCell(address=addr, reason=reason, function=function))

    for addr in sorted(model.cells):
        if addr in formulas:
            continue

        record = model.cells[addr]
        if record.type in ("empty", "constant") or not record.formula:
            continue
        if record.type == "py_formula":
            formulas[addr] = normalized_py_formula(record.formula)
            continue
        if record.type == "prompt":
            _pass_through(addr, "PROMPT")
            continue
        if record.type == "array_formula":
            _pass_through(addr, "ARRAY_FORMULA")
            continue
        if addr in circular:
            _pass_through(addr, "CIRCULAR_REF")
            continue

        translation = translations[addr]
        if translation is None:
            _pass_through(addr, "EMIT_ERROR")
            continue
        try:
            if translation.has_function is False:
                # A formula with no function call (=A1*2, =B3) stays native Calc; it is not a skip.
                _pass_through(addr, None)
            elif translation.ok and translation.code and translation.data_ranges is not None:
                formulas[addr] = emit_py_formula(
                    translation.code,
                    translation.data_ranges,
                    names=names.get(addr, ()),
                    statements=statements,
                    sheet_bounds=sheet_bounds,
                    current_sheet=model.sheet_name,
                )
                report.converted.append(addr)
            else:
                _pass_through(addr, translation.reason or "UNSUPPORTED_FUNCTION", translation.function)
        except TranslationError as exc:
            # An if block over Calc's string limit stays native, reported like code the translator found too long.
            _pass_through(addr, exc.reason)
        except Exception:
            # Per-cell emit failure (e.g. range_clip / PyFormula) must not abort the sheet.
            log.exception("build_converted_output_model: cell %s failed", addr)
            _pass_through(addr, "EMIT_ERROR")

    return formulas, report
