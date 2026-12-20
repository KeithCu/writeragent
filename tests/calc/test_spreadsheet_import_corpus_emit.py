# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Corpus-style emission checks (no LibreOffice required)."""

from __future__ import annotations

from plugin.calc.spreadsheet_import.emit import build_converted_output_model, emit_py_formula
from plugin.calc.spreadsheet_import.ingest import ingest_from_arrays
from plugin.calc.spreadsheet_import.models import CellRecord, SheetModel
from plugin.calc.spreadsheet_import.translate import translate_formula
from tests.calc.test_spreadsheet_import_emit import _lexer_collision_names
import pytest


def _assert_lexer_safe_formula(formula: str | None) -> None:
    assert formula is not None
    assert formula.startswith("=PY(")
    assert not _lexer_collision_names(formula)


def test_corpus_sum_left_as_calc():
    res = translate_formula("=SUM(C5:C6)", "A1")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"


@pytest.mark.parametrize(
    "value, value_2",
    [
        pytest.param('=TEXT(B5; "MMMM")', "calc.fmt", id="test_corpus_text_month_emission"),
        pytest.param("=ROUNDUP(C4; 0)", "calc.roundup", id="test_corpus_roundup_emission"),
    ],
)
def test_corpus_text_month_emission(value, value_2):
    res = translate_formula(value, "A1")
    assert res.ok
    formula = emit_py_formula(res.code, res.data_ranges or [])
    _assert_lexer_safe_formula(formula)
    assert value_2 in formula

def test_corpus_ratio_arithmetic_emission():
    res = translate_formula("=C4/C5", "A1")
    assert res.ok
    formula = emit_py_formula(res.code, res.data_ranges or [])
    _assert_lexer_safe_formula(formula)


def test_vectorize_skipped_for_cross_sheet_sumifs():
    cells = {
        "C8": CellRecord(
            address="C8",
            type="formula",
            value=0,
            formula='=SUMIFS(Actual.F:F;Actual.C:C;\'Dashboard Finished\'.C4;Actual.D:D;B8)',
            number_format=None,
        ),
        "C9": CellRecord(
            address="C9",
            type="formula",
            value=0,
            formula='=SUMIFS(Actual.F:F;Actual.C:C;\'Dashboard Finished\'.C4;Actual.D:D;B9)',
            number_format=None,
        ),
    }
    model = SheetModel(sheet_name="Dashboard Finished", used_range="C8:C9", cells=cells)
    output, report = build_converted_output_model(model, vectorize=True)
    non_vec, _non_vec_report = build_converted_output_model(model, vectorize=False)
    assert len(report.converted) == 2
    for addr in ("C8", "C9"):
        formula = output.cells[addr].formula
        _assert_lexer_safe_formula(formula)
        assert formula == non_vec.cells[addr].formula


def test_clip_whole_column_data_ranges():
    bounds = {"ACTUAL": (5, 54)}  # end_col, end_row (0-based row 54 → row 55)
    formula = emit_py_formula(
        "calc.sumifs(data[0], data[1], data[2], data[3], data[4])",
        ["ACTUAL.F:F", "ACTUAL.C:C", "DASHBOARD FINISHED.C4", "ACTUAL.D:D", "B8"],
        sheet_bounds=bounds,
        current_sheet="Dashboard Finished",
    )
    assert "ACTUAL.F1:F55" in formula
    assert "ACTUAL.C1:C55" in formula
    assert "ACTUAL.D1:D55" in formula
    assert "F:F" not in formula
    assert "C:C" not in formula
    assert "D:D" not in formula

    formula_multi = emit_py_formula(
        "calc.sum(data[0], data[1])",
        ["Actual.A:C", "Actual.1:3"],
        sheet_bounds={"ACTUAL": (5, 54)},
        current_sheet="Dashboard Finished",
    )
    assert "Actual.A1:C55" in formula_multi
    assert "Actual.A1:F3" in formula_multi


def test_income_statement_style_grid():
    model = ingest_from_arrays(
        sheet_name="Income Statement",
        start_col=2,
        start_row=4,
        data_array=[[100.0, 200.0], [300.0, 400.0]],
        formula_array=[
            ["=AVERAGE(C5:C6)", "=AVERAGE(D5:D6)"],
            ["", ""],
        ],
    )
    output, report = build_converted_output_model(model, vectorize=False)
    assert len(report.converted) == 2
    for addr in report.converted:
        _assert_lexer_safe_formula(output.cells[addr].formula)
