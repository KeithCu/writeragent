# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for spreadsheet import =PY() emission."""

from __future__ import annotations

import re

from plugin.calc.python.formula_edit import PyFormula
from plugin.calc.spreadsheet_import.emit import build_converted_output_model, emit_py_formula
from plugin.calc.spreadsheet_import.models import CellRecord, SheetModel
from plugin.calc.spreadsheet_import.translate import translate_formula

_LEXER_COLLISIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("float", re.compile(r"\bfloat\s*\(")),
    ("int", re.compile(r"\bint\s*\(")),
    ("str", re.compile(r"\bstr\s*\(")),
    ("calc.text", re.compile(r"\bcalc\.text\s*\(")),
)


def _lexer_collision_names(code: str) -> list[str]:
    """Token names that #NAME? if the quotes around PY code are lost."""
    return [name for name, pattern in _LEXER_COLLISIONS if pattern.search(code)]


def test_emit_py_formula_semicolons():
    formula = emit_py_formula("np.sum(data)", ["A1:A10"])
    assert formula.startswith('=PY("')
    assert ";A1:A10)" in formula
    assert "," not in formula.split(";", 1)[-1]
    assert "float(" not in formula


def test_emit_multi_range():
    formula = emit_py_formula("data[0] + data[1]", ["B2", "C2"])
    assert ";B2;C2)" in formula
    assert not _lexer_collision_names(formula)


def test_emit_cross_sheet_range_quotes():
    formula = emit_py_formula("np.sum(data)", ["Dashboard Finished.C4:C6"])
    assert "'Dashboard Finished'.C4:C6" in formula


def test_emit_round_trip_semantics():
    translation = translate_formula("=AVERAGE(B2:B3)", "A1")
    assert translation.ok
    emitted = emit_py_formula(translation.code, translation.data_ranges or [])
    parsed = PyFormula.parse(emitted)
    assert parsed is not None
    assert "np.mean" in parsed.code
    assert parsed.data_args() == ["B2:B3"]


def test_emit_unparseable_formula_handled_gracefully():
    cells = {
        "A1": CellRecord(address="A1", type="formula", value=0, formula="=INVALID(++", number_format=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=True)

    assert output.cells["A1"].formula == "=INVALID(++"
    assert "A1" in report.pass_through
    assert any(todo.address == "A1" for todo in report.skipped)


def test_emit_deep_formula_does_not_abort_sheet():
    deep = "=" + "1+" * 3000 + "1"
    cells = {
        "A1": CellRecord(address="A1", type="formula", value=0, formula=deep, number_format=None),
        "B1": CellRecord(address="B1", type="constant", value=3, formula=None, number_format=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:B1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=False)

    assert output.cells["A1"].formula == deep
    assert output.cells["B1"].value == 3
    assert any(todo.address == "A1" and todo.reason == "EMIT_ERROR" for todo in report.skipped)


def test_emit_one_bad_cell_does_not_abort_sheet(monkeypatch):
    import plugin.calc.spreadsheet_import.emit as emit_mod

    def _boom(*args, **kwargs):
        raise RuntimeError("emitter exploded")

    monkeypatch.setattr(emit_mod, "emit_py_formula", _boom)
    cells = {
        "A1": CellRecord(address="A1", type="formula", value=0, formula="=ABS(1)*2", number_format=None),
        "B1": CellRecord(address="B1", type="formula", value=0, formula="=ROUNDUP(1;0)", number_format=None),
        "C1": CellRecord(address="C1", type="constant", value=7, formula=None, number_format=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:C1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=False)

    assert output.cells["C1"].value == 7
    assert output.cells["A1"].formula == "=ABS(1)*2"
    assert output.cells["B1"].formula == "=ROUNDUP(1;0)"
    assert sorted(t.address for t in report.skipped if t.reason == "EMIT_ERROR") == ["A1", "B1"]
    assert report.converted == []


def test_emit_function_free_formula_passes_through_without_reason():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value=4, formula=None, number_format=None),
        "B1": CellRecord(address="B1", type="formula", value=8, formula="=A1*2", number_format=None),
        "C1": CellRecord(address="C1", type="formula", value=0, formula="=1+#N/A", number_format=None),
        "D1": CellRecord(address="D1", type="formula", value=0, formula="=1+#N/A+ABS(1)", number_format=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:D1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=False)

    assert output.cells["B1"].formula == "=A1*2"
    assert output.cells["C1"].formula == "=1+#N/A"
    assert report.pass_through == ["B1", "C1", "D1"]
    assert [(t.address, t.reason) for t in report.skipped] == [("D1", "PARSE_ERROR")]


def test_emit_long_function_free_chain_is_not_reported():
    chain = "=" + "1+" * 600 + "1"
    cells = {
        "A1": CellRecord(address="A1", type="formula", value=601, formula=chain, number_format=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=False)

    assert output.cells["A1"].formula == chain
    assert report.pass_through == ["A1"]
    assert report.skipped == []


def test_emit_vector_pass_keeps_text_format_per_cell():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value=1, formula=None, number_format=None),
        "A2": CellRecord(address="A2", type="constant", value=2, formula=None, number_format=None),
        "A3": CellRecord(address="A3", type="constant", value=3, formula=None, number_format=None),
        "B1": CellRecord(address="B1", type="formula", value="1.0", formula='=TEXT(A1;"0.0")', number_format=None),
        "B2": CellRecord(address="B2", type="formula", value="2.0", formula='=TEXT(A2;"0.0")', number_format=None),
        "B3": CellRecord(address="B3", type="formula", value="3.0", formula='=TEXT(A3;"0.0")', number_format=None),
        "C1": CellRecord(address="C1", type="formula", value=2, formula="=ABS(A1)*2", number_format=None),
        "C2": CellRecord(address="C2", type="formula", value=4, formula="=ABS(A2)*2", number_format=None),
        "C3": CellRecord(address="C3", type="formula", value=6, formula="=ABS(A3)*2", number_format=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:C3", cells=cells)
    output, report = build_converted_output_model(model, vectorize=True)

    assert output.cells["B1"].formula == '=PY("calc.fmt(data, \'0.0\')";A1)'
    assert output.cells["B2"].formula == '=PY("calc.fmt(data, \'0.0\')";A2)'
    assert output.cells["B3"].formula == '=PY("calc.fmt(data, \'0.0\')";A3)'
    assert output.cells["C1"].formula == '=PY("((np.abs(calc.num(np.asarray(data[0]).ravel(), 1)) * 2))[int(data[1])]";A1:A3;0)'
    assert output.cells["C2"].formula == '=PY("((np.abs(calc.num(np.asarray(data[0]).ravel(), 1)) * 2))[int(data[1])]";A1:A3;1)'
    assert output.cells["C3"].formula == '=PY("((np.abs(calc.num(np.asarray(data[0]).ravel(), 1)) * 2))[int(data[1])]";A1:A3;2)'
    assert report.skipped == []


def test_emit_vector_pass_values_match_each_row():
    import numpy as np

    import plugin.scripting.calc_functions as calc

    cells = {
        "A1": CellRecord(address="A1", type="constant", value=-1, formula=None, number_format=None),
        "A2": CellRecord(address="A2", type="constant", value=2, formula=None, number_format=None),
        "A3": CellRecord(address="A3", type="constant", value=-3, formula=None, number_format=None),
        "B1": CellRecord(address="B1", type="formula", value=1, formula="=ABS(A1)*2-1", number_format=None),
        "B2": CellRecord(address="B2", type="formula", value=3, formula="=ABS(A2)*2-1", number_format=None),
        "B3": CellRecord(address="B3", type="formula", value=5, formula="=ABS(A3)*2-1", number_format=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:B3", cells=cells)
    output, _unused_report = build_converted_output_model(model, vectorize=True)

    col_data = np.asarray([[-1], [2], [-3]])
    for idx, addr in enumerate(("B1", "B2", "B3")):
        parsed = PyFormula.parse(output.cells[addr].formula or "")
        assert parsed is not None
        assert parsed.data_args() == ["A1:A3", str(idx)]
        ns: dict[str, object] = {"data": [col_data, idx], "np": np, "calc": calc}
        exec(f"result = {parsed.code}", ns)
        assert float(ns["result"]) == cells[addr].value


def test_emit_vector_pass_keeps_unsafe_columns_per_cell():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value=1, formula=None, number_format=None),
        "A2": CellRecord(address="A2", type="constant", value=2, formula=None, number_format=None),
        "B1": CellRecord(address="B1", type="constant", value=10, formula=None, number_format=None),
        "B2": CellRecord(address="B2", type="constant", value=20, formula=None, number_format=None),
        "H1": CellRecord(address="H1", type="constant", value="txt1", formula=None, number_format=None),
        "H2": CellRecord(address="H2", type="constant", value="txt2", formula=None, number_format=None),
        "D1": CellRecord(address="D1", type="formula", value=11, formula="=ABS(A1)+ABS(B1)", number_format=None),
        "D2": CellRecord(address="D2", type="formula", value=22, formula="=ABS(A2)+ABS(B2)", number_format=None),
        "E1": CellRecord(address="E1", type="formula", value="txt", formula="=LEFT(H1;3)", number_format=None),
        "E2": CellRecord(address="E2", type="formula", value="txt", formula="=LEFT(H2;3)", number_format=None),
        "F1": CellRecord(address="F1", type="formula", value="1A1", formula='=ABS(A1)&"A1"', number_format=None),
        "F2": CellRecord(address="F2", type="formula", value="2A2", formula='=ABS(A2)&"A2"', number_format=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:H2", cells=cells)
    vec_out, _unused_r1 = build_converted_output_model(model, vectorize=True)
    cell_out, _unused_r2 = build_converted_output_model(model, vectorize=False)

    for addr in ("D1", "D2", "E1", "E2", "F1", "F2"):
        assert vec_out.cells[addr].formula == cell_out.cells[addr].formula
    assert "'A2'" in (vec_out.cells["F2"].formula or "")


def test_emit_vector_pass_survives_sheet_and_digit_names():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value=45000, formula=None, number_format=None),
        "A2": CellRecord(address="A2", type="constant", value=45001, formula=None, number_format=None),
        "B1": CellRecord(address="B1", type="constant", value=45030, formula=None, number_format=None),
        "B2": CellRecord(address="B2", type="constant", value=45031, formula=None, number_format=None),
        "C1": CellRecord(address="C1", type="formula", value=1, formula="=ABS(Sheet2.A1)", number_format=None),
        "C2": CellRecord(address="C2", type="formula", value=2, formula="=ABS(Sheet2.A2)", number_format=None),
        "D1": CellRecord(address="D1", type="formula", value=30, formula="=DAYS360(A1;B1)", number_format=None),
        "D2": CellRecord(address="D2", type="formula", value=30, formula="=DAYS360(A2;B2)", number_format=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:D2", cells=cells)
    _unused_out, report = build_converted_output_model(model, vectorize=True)

    for addr in ("C1", "C2", "D1", "D2"):
        assert addr in report.converted


def test_emit_passes_the_document_search_settings_to_each_cell():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value="D.", formula=None, number_format=None),
        "B1": CellRecord(address="B1", type="formula", value=1.0, formula='=COUNTIF(C1:C2;A1)', number_format=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:C2", cells=cells, search_mode="r")
    output, _unused_report = build_converted_output_model(model, vectorize=False)
    assert (output.cells["B1"].formula or "").startswith('=PY("calc.searching(\'r\', lambda: calc.countif(')
