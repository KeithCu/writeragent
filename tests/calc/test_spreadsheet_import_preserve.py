# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for spreadsheet import preserve output model and PY normalization."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.spreadsheet_import.emit import build_converted_output_model
from plugin.calc.spreadsheet_import.ingest import ingest_from_arrays
from plugin.calc.spreadsheet_import.models import CellRecord, SheetModel
from plugin.calc.spreadsheet_import.preserve import apply_formulas_to_sheet, normalized_py_formula
from tests.calc.serialization_cases import all_serialization_cases, case_input_grids

_GEN_PATH = Path(__file__).resolve().parents[2] / "scripts" / "generate_serialization_spreadsheet.py"


def test_build_output_leaves_out_what_does_not_change():
    model = ingest_from_arrays(
        sheet_name="S",
        start_col=0,
        start_row=0,
        data_array=[[10.0, 20.0]],
        formula_array=[['=SUM("3";A1)', ""]],
    )
    output, _report = build_converted_output_model(model, vectorize=False)
    assert output == {}


def test_build_output_normalizes_py_formula():
    model = ingest_from_arrays(
        sheet_name="S",
        start_col=0,
        start_row=0,
        data_array=[[1.0, 2.0]],
        formula_array=[["", '=PYTHON("np.sum(data)",A1)']],
    )
    output, _report = build_converted_output_model(model, vectorize=False)
    assert output["B1"].startswith("=PY(")
    assert ";" in output["B1"]


def test_build_output_leaves_out_prompt_and_array():
    model = SheetModel(
        sheet_name="S",
        used_range="A1:B1",
        cells={
            "A1": CellRecord("A1", "prompt", "x", '=PROMPT("hi")'),
            "B1": CellRecord("B1", "array_formula", 6.0, "{=SUM(A1:A2)}"),
        },
    )
    output, _report = build_converted_output_model(model, vectorize=False)
    assert output == {}


def test_apply_formulas_writes_only_the_given_cells():
    sheet = MagicMock()
    apply_formulas_to_sheet(sheet, {"B2": '=PY("1")'})
    sheet.getCellByPosition.assert_called_once_with(1, 1)
    sheet.getCellByPosition.return_value.setFormula.assert_called_once_with('=PY("1")')
    assert len(sheet.mock_calls) == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('=ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PYTHON("np.sum(data)";A1:A2)', '=PY("np.sum(data)";A1:A2)'),
        ('=ORG.COLLABORAOFFICE.SHEET.ADDIN.PYTHONCOMPUTEFUNCTIONS.GETPY("np.sum(data)";A1:A2)', '=PY("np.sum(data)";A1:A2)'),
        ('=PYTHON("np.sum(data)",A1:B2)', '=PY("np.sum(data)";A1:B2)'),
        ("=PY($Z$5;A1)", "=PY($Z$5;A1)"),
        ("=PYTHON($Z$5,A1)", "=PY($Z$5;A1)"),
        ("=PY(py_code_Sheet1.B2;A1)", "=PY(py_code_Sheet1.B2;A1)"),
        ("=PY(py_code_Sheet1.B2)", "=PY(py_code_Sheet1.B2)"),
    ],
)
def test_normalize_to_canonical_py_prefix(raw, expected):
    assert normalized_py_formula(raw) == expected


def test_build_output_preserves_py_cell_ref_and_bank_ref():
    model = ingest_from_arrays(
        sheet_name="Sheet1",
        start_col=0,
        start_row=0,
        data_array=[[3.0, 6.0, 42.0]],
        formula_array=[["", "=PY($Z$5;A1)", "=PY(py_code_Sheet1.C1;A1)"]],
    )
    output, _report = build_converted_output_model(model, vectorize=False)
    assert output["B1"] == "=PY($Z$5;A1)"
    assert output["C1"] == "=PY(py_code_Sheet1.C1;A1)"
    for addr in ("B1", "C1"):
        parsed = PyFormula.parse(output[addr])
        assert parsed is not None and parsed.code_is_ref is True


@pytest.mark.parametrize(
    "value",
    [
        pytest.param('=PYTHON("np.sum(data)"; Sheet1.A1:B2; C3)', id="test_normalize_preserves_code_and_data_args"),
        pytest.param('=PYTHON("x = ""hi""")', id="test_normalize_escapes_quotes_in_code"),
        pytest.param('=PY("np.sum(data)"; A1:B2)', id="test_normalize_already_canonical_semantics_unchanged"),
    ],
)
def test_normalize_preserves_code_and_data_args(value):
    formula = value
    norm = normalized_py_formula(formula)
    raw_p = PyFormula.parse(formula)
    norm_p = PyFormula.parse(norm)
    assert raw_p is not None and norm_p is not None
    assert (raw_p.code, raw_p.data_args()) == (norm_p.code, norm_p.data_args())


@pytest.mark.parametrize("formula", ["=PY(broken", "=SUM(A1)"])
def test_preserve_keeps_formula_that_does_not_parse_as_py(formula):
    assert normalized_py_formula(formula) == formula


@pytest.fixture
def _gen_module(monkeypatch: pytest.MonkeyPatch):
    if not _GEN_PATH.is_file():
        pytest.skip("generate_serialization_spreadsheet.py not available")
    spec = importlib.util.spec_from_file_location("generate_serialization_spreadsheet", _GEN_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # Register in sys.modules for @dataclass string-annotation resolution during exec_module.
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_all_serialization_cases_normalize_semantically(_gen_module):
    for case in all_serialization_cases():
        grids = case_input_grids(case)
        max_nrows = max((_gen_module.grid_dimensions(g)[0] for g in grids), default=0)
        data_top = 2 + 1 if max_nrows else 2
        data_ranges = _gen_module.data_ranges_for_case(case, data_top)
        formula = _gen_module._python_formula(case, data_ranges)
        norm = normalized_py_formula(formula)
        raw_p = PyFormula.parse(formula)
        norm_p = PyFormula.parse(norm)
        assert raw_p is not None and norm_p is not None
        assert (raw_p.code, raw_p.data_args()) == (norm_p.code, norm_p.data_args()), case.id
