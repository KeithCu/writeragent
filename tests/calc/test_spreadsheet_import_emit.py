# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for spreadsheet import =PY() emission."""

from __future__ import annotations

import re
from typing import Any

import pytest

from plugin.calc.address_utils import parse_address
from plugin.calc.python.formula_edit import MAX_LITERAL_UNITS, PyFormula, quote_code_for_formula
from plugin.calc.spreadsheet_import.emit import build_converted_output_model, emit_py_formula
from plugin.calc.spreadsheet_import.ingest import ingest_from_arrays
from plugin.calc.spreadsheet_import.models import CellRecord, SheetModel
from plugin.calc.spreadsheet_import.translate import translate_formula
from plugin.framework.text_tokens import utf16_units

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
        "A1": CellRecord(address="A1", type="formula", value=0, formula="=INVALID(++"),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=True)

    assert output == {}
    assert "A1" in report.pass_through
    assert any(todo.address == "A1" for todo in report.skipped)


def test_emit_deep_formula_does_not_abort_sheet():
    deep = "=" + "1+" * 3000 + "1"
    cells = {
        "A1": CellRecord(address="A1", type="formula", value=0, formula=deep),
        "B1": CellRecord(address="B1", type="constant", value=3, formula=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:B1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=False)

    assert output == {}
    assert any(todo.address == "A1" and todo.reason == "EMIT_ERROR" for todo in report.skipped)


def test_emit_one_bad_cell_does_not_abort_sheet(monkeypatch):
    import plugin.calc.spreadsheet_import.emit as emit_mod

    def _boom(*args, **kwargs):
        raise RuntimeError("emitter exploded")

    monkeypatch.setattr(emit_mod, "emit_py_formula", _boom)
    cells = {
        "A1": CellRecord(address="A1", type="formula", value=0, formula="=ABS(1)*2"),
        "B1": CellRecord(address="B1", type="formula", value=0, formula="=ROUNDUP(1;0)"),
        "C1": CellRecord(address="C1", type="constant", value=7, formula=None),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:C1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=False)

    assert output == {}
    assert sorted(t.address for t in report.skipped if t.reason == "EMIT_ERROR") == ["A1", "B1"]
    assert report.converted == []


def test_emit_function_free_formula_passes_through_without_reason():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value=4, formula=None),
        "B1": CellRecord(address="B1", type="formula", value=8, formula="=A1*2"),
        "C1": CellRecord(address="C1", type="formula", value=0, formula="=1+#N/A"),
        "D1": CellRecord(address="D1", type="formula", value=0, formula="=1+#N/A+ABS(1)"),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:D1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=False)

    assert output == {}
    assert report.pass_through == ["B1", "C1", "D1"]
    assert [(t.address, t.reason) for t in report.skipped] == [("D1", "PARSE_ERROR")]


def test_emit_long_function_free_chain_is_not_reported():
    chain = "=" + "1+" * 600 + "1"
    cells = {
        "A1": CellRecord(address="A1", type="formula", value=601, formula=chain),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=False)

    assert output == {}
    assert report.pass_through == ["A1"]
    assert report.skipped == []


def test_emit_vector_pass_keeps_text_format_per_cell():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value=1, formula=None),
        "A2": CellRecord(address="A2", type="constant", value=2, formula=None),
        "A3": CellRecord(address="A3", type="constant", value=3, formula=None),
        "B1": CellRecord(address="B1", type="formula", value="1.0", formula='=TEXT(A1;"0.0")'),
        "B2": CellRecord(address="B2", type="formula", value="2.0", formula='=TEXT(A2;"0.0")'),
        "B3": CellRecord(address="B3", type="formula", value="3.0", formula='=TEXT(A3;"0.0")'),
        "C1": CellRecord(address="C1", type="formula", value=2, formula="=ABS(A1)*2"),
        "C2": CellRecord(address="C2", type="formula", value=4, formula="=ABS(A2)*2"),
        "C3": CellRecord(address="C3", type="formula", value=6, formula="=ABS(A3)*2"),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:C3", cells=cells)
    output, report = build_converted_output_model(model, vectorize=True)

    assert output["B1"] == '=PY("calc.fmt(data, \'0.0\')";A1)'
    assert output["B2"] == '=PY("calc.fmt(data, \'0.0\')";A2)'
    assert output["B3"] == '=PY("calc.fmt(data, \'0.0\')";A3)'
    assert output["C1"] == '=PY("(np.abs(calc.num(np.asarray(data[0]).ravel(), 1)) * 2)[int(data[1])]";A1:A3;0)'
    assert output["C2"] == '=PY("(np.abs(calc.num(np.asarray(data[0]).ravel(), 1)) * 2)[int(data[1])]";A1:A3;1)'
    assert output["C3"] == '=PY("(np.abs(calc.num(np.asarray(data[0]).ravel(), 1)) * 2)[int(data[1])]";A1:A3;2)'
    assert report.skipped == []


def test_emit_vector_pass_values_match_each_row():
    import numpy as np

    import plugin.scripting.calc_functions as calc

    cells = {
        "A1": CellRecord(address="A1", type="constant", value=-1, formula=None),
        "A2": CellRecord(address="A2", type="constant", value=2, formula=None),
        "A3": CellRecord(address="A3", type="constant", value=-3, formula=None),
        "B1": CellRecord(address="B1", type="formula", value=1, formula="=ABS(A1)*2-1"),
        "B2": CellRecord(address="B2", type="formula", value=3, formula="=ABS(A2)*2-1"),
        "B3": CellRecord(address="B3", type="formula", value=5, formula="=ABS(A3)*2-1"),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:B3", cells=cells)
    output, _unused_report = build_converted_output_model(model, vectorize=True)

    col_data = np.asarray([[-1], [2], [-3]])
    for idx, addr in enumerate(("B1", "B2", "B3")):
        parsed = PyFormula.parse(output[addr])
        assert parsed is not None
        assert parsed.data_args() == ["A1:A3", str(idx)]
        ns: dict[str, object] = {"data": [col_data, idx], "np": np, "calc": calc}
        exec(f"result = {parsed.code}", ns)
        assert float(ns["result"]) == cells[addr].value


def test_emit_vector_pass_keeps_unsafe_columns_per_cell():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value=1, formula=None),
        "A2": CellRecord(address="A2", type="constant", value=2, formula=None),
        "B1": CellRecord(address="B1", type="constant", value=10, formula=None),
        "B2": CellRecord(address="B2", type="constant", value=20, formula=None),
        "H1": CellRecord(address="H1", type="constant", value="txt1", formula=None),
        "H2": CellRecord(address="H2", type="constant", value="txt2", formula=None),
        "D1": CellRecord(address="D1", type="formula", value=11, formula="=ABS(A1)+ABS(B1)"),
        "D2": CellRecord(address="D2", type="formula", value=22, formula="=ABS(A2)+ABS(B2)"),
        "E1": CellRecord(address="E1", type="formula", value="txt", formula="=LEFT(H1;3)"),
        "E2": CellRecord(address="E2", type="formula", value="txt", formula="=LEFT(H2;3)"),
        "F1": CellRecord(address="F1", type="formula", value="1A1", formula='=ABS(A1)&"A1"'),
        "F2": CellRecord(address="F2", type="formula", value="2A2", formula='=ABS(A2)&"A2"'),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:H2", cells=cells)
    vec_out, _unused_r1 = build_converted_output_model(model, vectorize=True)
    cell_out, _unused_r2 = build_converted_output_model(model, vectorize=False)

    for addr in ("D1", "D2", "E1", "E2", "F1", "F2"):
        assert vec_out[addr] == cell_out[addr]
    assert "'A2'" in (vec_out["F2"])


def test_emit_vector_pass_survives_sheet_and_digit_names():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value=45000, formula=None),
        "A2": CellRecord(address="A2", type="constant", value=45001, formula=None),
        "B1": CellRecord(address="B1", type="constant", value=45030, formula=None),
        "B2": CellRecord(address="B2", type="constant", value=45031, formula=None),
        "C1": CellRecord(address="C1", type="formula", value=1, formula="=ABS(Sheet2.A1)"),
        "C2": CellRecord(address="C2", type="formula", value=2, formula="=ABS(Sheet2.A2)"),
        "D1": CellRecord(address="D1", type="formula", value=30, formula="=DAYS360(A1;B1)"),
        "D2": CellRecord(address="D2", type="formula", value=30, formula="=DAYS360(A2;B2)"),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:D2", cells=cells)
    _unused_out, report = build_converted_output_model(model, vectorize=True)

    for addr in ("C1", "C2", "D1", "D2"):
        assert addr in report.converted


def test_emit_passes_the_document_search_settings_to_each_cell():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value="D.", formula=None),
        "B1": CellRecord(address="B1", type="formula", value=1.0, formula='=COUNTIF(C1:C2;A1)'),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:C2", cells=cells, search_mode="r")
    output, _unused_report = build_converted_output_model(model, vectorize=False)
    assert (output["B1"]).startswith('=PY("calc.searching(\'r\', lambda: calc.countif(')


def _sheet_model_and_reader(
    sheet_name: str,
    values: dict[str, Any],
    formulas: dict[str, str],
    *,
    other_sheets: dict[str, dict[str, Any]] | None = None,
    names: dict[str, str] | None = None,
):
    coords = [parse_address(addr) for addr in (*values, *formulas)]
    max_col = max(col for col, _row in coords)
    max_row = max(row for _col, row in coords)
    data_rows: list[list[Any]] = [["" for _ in range(max_col + 1)] for _ in range(max_row + 1)]
    formula_rows: list[list[str]] = [["" for _ in range(max_col + 1)] for _ in range(max_row + 1)]
    for addr, val in values.items():
        col, row = parse_address(addr)
        data_rows[row][col] = val
    for addr, text in formulas.items():
        col, row = parse_address(addr)
        if data_rows[row][col] == "":
            data_rows[row][col] = 0.0
        formula_rows[row][col] = text
    model = ingest_from_arrays(
        sheet_name=sheet_name,
        start_col=0,
        start_row=0,
        data_array=data_rows,
        formula_array=formula_rows,
    )
    if names:
        model.names = dict(names)

    grids: dict[str, list[list[Any]]] = {sheet_name.upper(): data_rows}
    for other_name, other_vals in (other_sheets or {}).items():
        o_coords = [parse_address(addr) for addr in other_vals]
        o_col = max(col for col, _row in o_coords)
        o_row = max(row for _col, row in o_coords)
        o_grid: list[list[Any]] = [["" for _ in range(o_col + 1)] for _ in range(o_row + 1)]
        for addr, val in other_vals.items():
            col, row = parse_address(addr)
            o_grid[row][col] = val
        grids[other_name.upper()] = o_grid

    def read_labels(name: str, end_col: int, end_row: int):
        grid = grids.get(name.upper())
        if grid is None:
            return None
        return tuple(
            tuple(grid[r][c] if r < len(grid) and c < len(grid[r]) else "" for c in range(end_col + 1))
            for r in range(end_row + 1)
        )

    return model, read_labels


def _twelve_example_cases():
    return [
        # 1
        (
            "C21",
            {"A16": "Index", "A18": "Comm", "A19": "Surcharges", "A20": "Fuel", **{f"C{r}": float(r) for r in range(16, 21)}},
            {"C21": "=ROUND(+C16/(1-C20)+(C18+C19);4)-C16"},
            {},
            {},
            "index, fuel, comm, surcharges = data\ncalc.round_(index / (1 - fuel) + (comm + surcharges), 4) - index",
        ),
        # 2
        (
            "H7",
            {
                "A7": "Revenue",
                "A19": "Revenue growth",
                **{f"{col}6": f"FY{20 + i}" for i, col in enumerate("BCDEFGHI")},
                "G7": 100.0,
                "H19": 0.05,
                "I19": 0.06,
            },
            {"H7": "=ROUND(G7*(1+H19);2)", "I7": "=ROUND(H7*(1+I19);2)"},
            {},
            {},
            "revenue, revenue_growth = data\ncalc.round_(revenue * (1 + revenue_growth), 2)",
        ),
        # 3
        (
            "H5",
            {
                "C20": "Department",
                "D20": "City",
                "F20": "Bonus",
                **{f"C{r}": "Sales" for r in range(21, 36)},
                **{f"D{r}": "London" for r in range(21, 36)},
                **{f"F{r}": float(r) for r in range(21, 36)},
            },
            {"H5": '=SUMIFS(F21:F35;C21:C35;"Sales";D21:D35;"London")'},
            {},
            {},
            "bonus, department, city = data\ncalc.sumifs(bonus, department, 'Sales', city, 'London')",
        ),
        # 4
        (
            "E10",
            {"C1": "Start date", "D1": "End date", **{f"C{r}": float(45000 + r) for r in range(2, 11)}, **{f"D{r}": float(45010 + r) for r in range(2, 11)}},
            {f"E{r}": f'=IF(C{r}="";"";D{r}-C{r})' for r in range(2, 11)},
            {},
            {},
            "start_date, start_date_cell, end_date = data\n"
            "if calc.is_empty(start_date_cell):\n"
            "\t''\n"
            "else:\n"
            "\tend_date - start_date",
        ),
        # 5
        (
            "E12",
            {"B6": "Beta input type", "B7": "Beta input", "B10": "Debt / equity (D/E)", "B11": "Tax rate", "E6": "Unlevered", "E7": 1.1, "E10": 0.4, "E11": 0.25},
            {"E12": '=IF(E6="Unlevered";E7*(1+(1-E11)*E10);E7)'},
            {},
            {},
            "beta_input_type, beta_input, tax_rate, debt_equity = data\n"
            "if calc.eq(beta_input_type, 'Unlevered'):\n"
            "\tbeta_input * (1 + (1 - tax_rate) * debt_equity)\n"
            "else:\n"
            "\tbeta_input",
        ),
        # 6
        (
            "K4",
            {
                "G3": "Maximum percentage",
                "H3": "Company philosophy test",
                "I3": "Financial skills test",
                "J3": "Pass/Fail",
                **{f"{col}{r}": 0.6 for col in "GHIJ" for r in range(4, 13)},
            },
            {f"K{r}": f'=IF(OR(G{r}<0.5;H{r}<0.5;I{r}<0.5;J{r}=0);"Yes";"No")' for r in range(4, 13)},
            {},
            {},
            "maximum_percentage, company_philosophy_test, financial_skills_test, pass_fail = data\n"
            "if (\n"
            "\tmaximum_percentage < 0.5\n"
            "\tor company_philosophy_test < 0.5\n"
            "\tor financial_skills_test < 0.5\n"
            "\tor pass_fail == 0\n"
            "):\n"
            "\t'Yes'\n"
            "else:\n"
            "\t'No'",
        ),
        # 7
        (
            "G6",
            {"F3": "SARON", **{f"F{r}": 0.01 * r for r in range(4, 8)}},
            {f"G{r}": f'=MAX(SARON_FLOOR;IF(F{r}="";0;F{r}))' for r in range(4, 8)},
            {},
            {"SARON_FLOOR": "$Sheet1.$A$1"},
            "saron_floor, saron, saron_cell = data\ncalc.max_or_zero(calc.numbers(saron_floor, 0 if calc.is_empty(saron_cell) else saron))",
        ),
        # 8
        (
            "B70",
            {"A1": "Employee Code", **{f"A{r}": float(r) for r in range(2, 73)}},
            {f"B{r}": f"=IF(A{r}=A{r - 1};1;0)" for r in range(70, 73)},
            {},
            {},
            "employee_code, employee_code_above = data\n"
            "if employee_code == employee_code_above:\n"
            "\t1\n"
            "else:\n"
            "\t0",
        ),
        # 9
        (
            "F3",
            {"E1": "Package", "E2": 1.0, "E3": 1.0, "E4": 2.0},
            {"F3": '=IF(E3=E2;"Same";"New")', "F4": '=IF(E4=E3;"Same";"New")'},
            {},
            {},
            "package, package_above = data\n"
            "if package == package_above:\n"
            "\t'Same'\n"
            "else:\n"
            "\t'New'",
        ),
        # 10
        (
            "D3",
            {
                "B2": "Beginn",
                "C2": "Ende",
                "A44": "Pausenzeit 6-9 Stunden",
                "A45": "Pausenzeit 9-10 Stunden",
                "E44": 0.5 / 24,
                "E45": 0.75 / 24,
                **{f"B{r}": 8.0 / 24 for r in range(3, 9)},
                **{f"C{r}": 17.0 / 24 for r in range(3, 9)},
            },
            {f"D{r}": f"=IF(C{r}-B{r}>9/24;C{r}-B{r}-$E$45;IF(C{r}-B{r}>6/24;C{r}-B{r}-$E$44;C{r}-B{r}))" for r in range(3, 9)},
            {},
            {},
            "ende, beginn, pausenzeit_9_10_stunden, pausenzeit_6_9_stunden = data\n"
            "if ende - beginn > 9 / 24:\n"
            "\tende - beginn - pausenzeit_9_10_stunden\n"
            "elif ende - beginn > 6 / 24:\n"
            "\tende - beginn - pausenzeit_6_9_stunden\n"
            "else:\n"
            "\tende - beginn",
        ),
        # 11
        (
            "C5",
            {"C5": 0.0},
            {"C5": "=ROUND('Historical FS'.C41/SUM('Historical FS'.C55:C56);4)"},
            {"Historical FS": {"A41": "Net Profit", "C40": "FY24", "C41": 100.0, "C55": 400.0, "C56": 500.0}},
            {},
            "net_profit = data[0]\ncalc.round_(net_profit / calc.sum_(data[1]), 4)",
        ),
        # 12
        (
            "H40",
            {"H1": "kWh", **{f"H{r}": float(r) for r in range(2, 38)}, "G40": 10.0},
            {"H40": "=ROUND(SUM(H1:H37)/G40;2)"},
            {},
            {},
            "kwh = data[0]\ncalc.round_(calc.sum_(kwh) / data[1], 2)",
        ),
    ]


@pytest.mark.parametrize(
    ("target_cell", "values", "formulas", "other_sheets", "names", "expected_code"),
    _twelve_example_cases(),
    ids=[f"example_{i}" for i in range(1, 13)],
)
def test_emit_twelve_named_examples(target_cell, values, formulas, other_sheets, names, expected_code):
    model, read_labels = _sheet_model_and_reader("Sheet1", values, formulas, other_sheets=other_sheets, names=names)
    named_out, _r1 = build_converted_output_model(model, vectorize=False, read_labels=read_labels)
    plain_out, _r2 = build_converted_output_model(model, vectorize=False)

    parsed_named = PyFormula.parse(named_out[target_cell])
    parsed_plain = PyFormula.parse(plain_out[target_cell])
    assert parsed_named is not None and parsed_plain is not None
    assert parsed_named.code == expected_code
    assert " = data" not in parsed_plain.code.splitlines()[0]
    assert parsed_named.data_args() == parsed_plain.data_args()


def test_emit_without_read_labels_keeps_data_indexing():
    model, _read_labels = _sheet_model_and_reader(
        "Sheet1",
        {"A1": "Price", "B1": "Qty", "A2": 2.5, "B2": 4.0},
        {"C2": "=ROUND(A2*B2;2)"},
    )
    output, _report = build_converted_output_model(model, vectorize=False)
    assert output["C2"] == '=PY("calc.round_(data[0] * data[1], 2)";A2;B2)'


def test_emit_vectorized_column_unchanged_with_read_labels():
    model, read_labels = _sheet_model_and_reader(
        "Sheet1",
        {"A1": "Price", "A2": -1.0, "A3": 2.0, "A4": -3.0},
        {"B2": "=ABS(A2)*2", "B3": "=ABS(A3)*2", "B4": "=ABS(A4)*2"},
    )
    with_names, _r1 = build_converted_output_model(model, vectorize=True, read_labels=read_labels)
    without_names, _r2 = build_converted_output_model(model, vectorize=True)
    assert with_names == without_names


def test_emit_keeps_names_when_the_code_is_long():
    headers = {f"{chr(65 + i)}1": f"Long Header Name Number {i}" for i in range(18)}
    nums = {f"{chr(65 + i)}2": float(i + 1) for i in range(18)}
    terms = "+".join(f"ROUND({chr(65 + i)}2*1.123456789;4)" for i in range(18))
    formula = f"={terms}"
    model, read_labels = _sheet_model_and_reader("Sheet1", {**headers, **nums}, {"Z2": formula})
    named_out, named_report = build_converted_output_model(model, vectorize=False, read_labels=read_labels)

    assert "Z2" in named_report.converted
    parsed_named = PyFormula.parse(named_out["Z2"])
    assert parsed_named is not None
    assert parsed_named.code.startswith("(\n\tlong_header_name_number_0,")
    assert ") = data\n" in parsed_named.code
    assert utf16_units(parsed_named.code) > MAX_LITERAL_UNITS
    assert quote_code_for_formula(parsed_named.code) in named_out["Z2"]


def test_emit_py_formula_writes_an_if_block():
    assert emit_py_formula("(1 if (data > 0) else 0)", ["A1"]) == '=PY("if data > 0:\n\t1\nelse:\n\t0";A1)'
    assert emit_py_formula("(1 if (data > 0) else 0)", ["A1"], statements=False) == '=PY("1 if data > 0 else 0";A1)'


def test_emit_long_if_block_converts_inline():
    long_text = "x" * 1050
    cells = {
        "A1": CellRecord(address="A1", type="constant", value=1.0, formula=None),
        "Z1": CellRecord(address="Z1", type="formula", value=long_text, formula=f'=IF(ISNUMBER(A1);"{long_text}";"y")'),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:Z1", cells=cells)

    output, report = build_converted_output_model(model, vectorize=False)
    assert report.converted == ["Z1"]
    assert report.skipped == []
    parsed = PyFormula.parse(output["Z1"])
    assert parsed is not None
    assert len(parsed.code.splitlines()) == 4
    assert '"&"' in output["Z1"]
    assert quote_code_for_formula(parsed.code) in output["Z1"]


def _then_nested_if(depth: int) -> str:
    expr = "9"
    for i in range(depth, 0, -1):
        expr = f"IF(A1>{i};{expr};{i})"
    return "=" + expr


def _balanced_if_tree(depth: int) -> str:
    def build(level: int, leaf: int) -> tuple[str, int]:
        if level == 0:
            return str(leaf), leaf + 1
        left, leaf = build(level - 1, leaf)
        right, leaf = build(level - 1, leaf)
        return f"IF(A1>{level};{left};{right})", leaf

    expr, _leaf = build(depth, 0)
    return "=" + expr


def test_emit_deep_nested_if_converts_with_top_level_block():
    def _convert(formula: str) -> list[str]:
        cells = {
            "A1": CellRecord(address="A1", type="constant", value=1.0, formula=None),
            "Z1": CellRecord(address="Z1", type="formula", value=1.0, formula=formula),
        }
        model = SheetModel(sheet_name="Sheet1", used_range="A1:Z1", cells=cells)
        output, report = build_converted_output_model(model, vectorize=False)
        assert report.converted == ["Z1"]
        assert report.skipped == []
        parsed = PyFormula.parse(output["Z1"])
        assert parsed is not None
        return parsed.code.splitlines()

    lines_10 = _convert(_then_nested_if(10))
    assert lines_10[0] == "if data > 1:"
    assert lines_10[1] == "\tif data > 2:"

    lines_20 = _convert(_then_nested_if(20))
    assert lines_20[0] == "if data > 1:"
    assert lines_20[1] == "\tif data > 2:"

    lines_bal = _convert(_balanced_if_tree(5))
    assert lines_bal[0] == "if data > 5:"


def test_emit_vector_pass_keeps_cells_apart_when_shared_code_nests_too_deep():
    # The per-cell code is at Python's limit of 200 nested brackets, so the deeper shared form cannot compile.
    cells = {}
    for row in (1, 2):
        cells[f"A{row}"] = CellRecord(address=f"A{row}", type="constant", value=float(row), formula=None)
        cells[f"B{row}"] = CellRecord(address=f"B{row}", type="formula", value=199.0 * row, formula=f"=ABS(A{row})" + f"+A{row}" * 198)
    model = SheetModel(sheet_name="Sheet1", used_range="A1:B2", cells=cells)

    vec_out, report = build_converted_output_model(model, vectorize=True)
    cell_out, _unused_report = build_converted_output_model(model, vectorize=False)

    assert report.converted == ["B1", "B2"]
    assert vec_out == cell_out
    parsed = PyFormula.parse(vec_out["B1"])
    assert parsed is not None
    compile(parsed.code, "<cell>", "exec")


def test_emit_empty_string_formula_cell_is_in_text_cells():
    cells = {
        "A1": CellRecord(address="A1", type="formula", value="", formula='=""'),
        "B1": CellRecord(address="B1", type="formula", value=False, formula="=IF(A1<5;TRUE();FALSE())"),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:B1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=False)
    assert report.converted == ["B1"]
    assert "calc.lt(" in output["B1"]


def test_emit_self_sheet_qualified_text_cell_uses_calc_number():
    cells = {
        "A1": CellRecord(address="A1", type="constant", value=1.0, formula=None),
        "B1": CellRecord(address="B1", type="constant", value="5", formula=None),
        "C1": CellRecord(address="C1", type="formula", value=6.0, formula="=IF(A1=1;Sheet1.B1;0)+1"),
    }
    model = SheetModel(sheet_name="Sheet1", used_range="A1:C1", cells=cells)
    output, report = build_converted_output_model(model, vectorize=False)
    assert report.converted == ["C1"]
    assert "calc.number(" in output["C1"]
