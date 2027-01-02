# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for spreadsheet import ingest (no LibreOffice)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from plugin.calc.spreadsheet_import.ingest import (
    classify_cell,
    ingest_from_arrays,
)
_FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "spreadsheet_import_corpus" / "simple_budget_snapshot.json"


def test_classify_empty():
    cell_type, value, formula = classify_cell(None, "")
    assert cell_type == "empty"
    assert value is None
    assert formula is None


@pytest.mark.parametrize(
    "value_2, expected",
    [
        pytest.param(42.0, 42.0, id="test_classify_constant_number"),
        pytest.param("hello", "hello", id="test_classify_constant_text"),
    ],
)
def test_classify_constant_number(value_2, expected):
    cell_type, value, formula = classify_cell(value_2, "")
    assert cell_type == "constant"
    assert value == expected
    assert formula is None

def test_classify_text_that_starts_with_equals_is_a_constant():
    # A text cell "=SUM(1;2)" reads the same in getFormulaArray and getDataArray (LibreOffice 26.8);
    # converting it would turn text into a live formula.
    cell_type, value, formula = classify_cell("=DATEDIF($K2;$L2;K$1)", "=DATEDIF($K2;$L2;K$1)")
    assert cell_type == "constant"
    assert value == "=DATEDIF($K2;$L2;K$1)"
    assert formula is None
    # ="=A1" is a formula whose result is the text =A1.
    assert classify_cell("=A1", '="=A1"')[0] == "formula"
    # =B1 where B1 holds the text "=B1" reads like a text cell; the sheet says it is a formula.
    assert classify_cell("=B1", "=B1", lambda: True)[0] == "formula"
    assert classify_cell("=B1", "=B1", lambda: False)[0] == "constant"


def test_classify_sum_formula():
    cell_type, value, formula = classify_cell(10.0, "=SUM(A1:A3)")
    assert cell_type == "formula"
    assert value == 10.0
    assert formula == "=SUM(A1:A3)"


@pytest.mark.parametrize(
    "value, value_2, expected, expected_2",
    [
        pytest.param(1.0, '=PY("result = 1"; A1)', "py_formula", '=PY("result = 1"; A1)', id="test_classify_py_formula"),
        pytest.param(2.0, '=PYTHON("result = 2")', "py_formula", '=PYTHON("result = 2")', id="test_classify_python_alias"),
        pytest.param("answer", '=PROMPT("summarize")', "prompt", '=PROMPT("summarize")', id="test_classify_prompt_formula"),
        pytest.param(6.0, "{=SUM(A1:A2)}", "array_formula", "{=SUM(A1:A2)}", id="test_classify_array_formula"),
    ],
)
def test_classify_py_formula(value, value_2, expected, expected_2):
    cell_type, unused_val, formula = classify_cell(value, value_2)
    assert cell_type == expected
    assert formula == expected_2

def test_classify_error_display():
    cell_type, value, formula = classify_cell("#DIV/0!", "=A1/0")
    assert cell_type == "error"
    assert value == "#DIV/0!"
    assert formula == "=A1/0"

    cell_type, value, formula = classify_cell("Err:519", "=A1")
    assert cell_type == "error"
    assert value == "Err:519"
    assert formula == "=A1"

    cell_type, value, formula = classify_cell("hello", "=A1")
    assert cell_type == "formula"
    assert value == "hello"
    assert formula == "=A1"


def test_classify_and_ingest_resolve_none_formula_error_display():
    # Calc's getDataArray() returns None for every formula error; error_display supplies the token.
    assert classify_cell(None, "=NA()", error_display=lambda: "#N/A") == ("error", "#N/A", "=NA()")
    assert classify_cell(None, "=A1", error_display=lambda: None) == ("formula", None, "=A1")

    def _boom():
        raise AssertionError("error_display must not run for non-None values")

    assert classify_cell(1.0, "=ABS(-1)", error_display=_boom) == ("formula", 1.0, "=ABS(-1)")

    errors = {(0, 0): "#DIV/0!", (1, 0): "#VALUE!", (2, 0): "#N/A"}
    model = ingest_from_arrays(
        sheet_name="S",
        start_col=0,
        start_row=0,
        data_array=[[None, None, None]],
        formula_array=[["=1/0", '=1+"abc"', "=NA()"]],
        error_at=lambda c, r: errors.get((c, r)),
    )
    assert [(model.cells[a].type, model.cells[a].value) for a in ("A1", "B1", "C1")] == [
        ("error", "#DIV/0!"),
        ("error", "#VALUE!"),
        ("error", "#N/A"),
    ]


def test_ingest_precedents_extraction_and_scope():
    model = ingest_from_arrays(
        sheet_name="S",
        start_col=0,
        start_row=0,
        data_array=[[1.0, 2.0, 3.0, 0.0]],
        formula_array=[["", "", "", "=SUM($A$1:B1)+C1"]],
    )
    assert model.cells["D1"].precedents == ["A1", "B1", "C1"]

    model2 = ingest_from_arrays(
        sheet_name="S",
        start_col=0,
        start_row=0,
        data_array=[[1.0, 2.0, 0.0]],
        formula_array=[["", "", "=A1+B1+Z9+A1"]],
    )
    assert model2.cells["C1"].precedents == ["A1", "B1"]

    model3 = ingest_from_arrays(
        sheet_name="S",
        start_col=0,
        start_row=0,
        data_array=[[0.0]],
        formula_array=[["=A1+1"]],
    )
    assert model3.cells["A1"].precedents == []


def test_ingest_golden_budget_grid():
    data = [
        ["Item", "Amount", "Tax", "Total"],
        ["Rent", 1000.0, 0.1, 1100.0],
        ["Food", 300.0, 0.1, 330.0],
        ["", 1300.0, "", 1430.0],
    ]
    formulas = [
        ["", "", "", ""],
        ["", "", "=B2*0.1", "=B2+C2"],
        ["", "", "=B3*0.1", "=B3+C3"],
        ["", "=SUM(B2:B3)", "", "=SUM(D2:D3)"],
    ]
    model = ingest_from_arrays(
        sheet_name="Budget",
        start_col=0,
        start_row=0,
        data_array=data,
        formula_array=formulas,
    )
    assert model.used_range == "A1:D4"
    assert model.cells["B2"].type == "constant"
    assert model.cells["C2"].type == "formula"
    assert model.cells["C2"].precedents == ["B2"]
    assert model.cells["D2"].precedents == ["B2", "C2"]


def test_ingest_precedents_exclude_out_of_scope():
    data = [[1.0, 2.0]]
    formulas = [["=Z99+A1", ""]]
    model = ingest_from_arrays(
        sheet_name="S",
        start_col=0,
        start_row=0,
        data_array=data,
        formula_array=formulas,
    )
    assert model.cells["A1"].precedents == []


def test_fixture_simple_budget_snapshot():
    raw = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    model = ingest_from_arrays(
        sheet_name=raw["sheet_name"],
        start_col=raw["start_col"],
        start_row=raw["start_row"],
        data_array=raw["data_array"],
        formula_array=raw["formula_array"],
    )
    for addr, expected_type in raw["expected_types"].items():
        assert model.cells[addr].type == expected_type


def test_ingest_precedents_skip_other_sheets_and_text():
    formulas = [
        [
            "=Sheet2.A1+B1",
            "='My Sheet'.A1:B2+C1",
            "=$S.A1",
            "=S.A1:B2",
            '=IF(A1>0;"B1";"")',
            '="say ""C3"""&D1',
            "=NETWORKDAYS.INTL(A1;B1)",
            "=F.DIST(A1;2;3)",
            "=SUM(Sheet2.A1:Sheet2.B3)+E1",
            "=Données.A1+B1",
            "=$'O''Brien'.A1+A1",
        ]
    ]
    data = [[0.0] * len(formulas[0])]
    model = ingest_from_arrays(
        sheet_name="S",
        start_col=0,
        start_row=0,
        data_array=data,
        formula_array=formulas,
    )
    assert model.cells["A1"].precedents == ["B1"]
    assert model.cells["B1"].precedents == ["C1"]
    assert model.cells["C1"].precedents == ["A1"]
    assert model.cells["D1"].precedents == ["A1"]
    assert model.cells["E1"].precedents == ["A1"]
    assert model.cells["F1"].precedents == ["D1"]
    assert model.cells["G1"].precedents == ["A1", "B1"]
    assert model.cells["H1"].precedents == ["A1"]
    assert model.cells["I1"].precedents == ["E1"]
    assert model.cells["J1"].precedents == ["B1"]
    assert model.cells["K1"].precedents == ["A1"]

    # Two cells pointing at each other's addresses on another sheet must not form a circular group.
    model_cross = ingest_from_arrays(
        sheet_name="S",
        start_col=0,
        start_row=0,
        data_array=[[0.0, 0.0]],
        formula_array=[["=Sheet2.B1", "=Sheet2.A1"]],
    )
    assert model_cross.circular_groups == []


@pytest.mark.slow
def test_ingest_performance_100k_cells():
    rows, cols = 5000, 20
    data = [[float(c) if c == 0 else "" for c in range(cols)] for _ in range(rows)]
    formulas = [["" for _ in range(cols)] for _ in range(rows)]
    formulas[0][0] = "=SUM(A2:A5000)"
    t0 = time.perf_counter()
    model = ingest_from_arrays(
        sheet_name="Perf",
        start_col=0,
        start_row=0,
        data_array=data,
        formula_array=formulas,
    )
    elapsed = time.perf_counter() - t0
    assert len(model.cells) == rows * cols
    assert elapsed < 2.0, f"ingest took {elapsed:.2f}s"
