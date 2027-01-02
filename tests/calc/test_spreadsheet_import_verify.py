# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for spreadsheet import verify helpers."""

from __future__ import annotations

from plugin.calc.spreadsheet_import.emit import build_converted_output_model
from plugin.calc.spreadsheet_import.ingest import ingest_from_arrays
from plugin.calc.spreadsheet_import.models import ConversionReport, SheetModel
from plugin.calc.spreadsheet_import.verify import _values_equal, verify_converted_cells


def test_values_equal_float_tolerance():
    ok, _ = _values_equal(1.0, 1.0 + 1e-12)
    assert ok


def test_values_equal_ignores_the_last_digits_of_a_large_sum():
    # enron-54 X55 and enron-51 H7: Calc's sum and math.fsum differ in the 16th digit.
    assert _values_equal(-11193492.100000001, -11193492.1)[0]
    assert _values_equal(11687165.68847371, 11687165.688473709)[0]
    assert not _values_equal(11687165.68847371, 11687165.6884)[0]


def test_values_equal_string():
    ok, _ = _values_equal("hello", "hello")
    assert ok


def test_values_equal_distinguishes_formula_errors():
    assert not _values_equal("#N/A", "#VALUE!")[0]
    assert not _values_equal("#N/A", "#DIV/0!")[0]
    assert not _values_equal("#N/A", None)[0]
    assert not _values_equal("#N/A", 0.0)[0]
    assert _values_equal("#N/A", "#N/A")[0]
    assert _values_equal("#n/a", "#N/A")[0]


def test_verify_converted_cells_rejects_mismatched_formula_error():
    model = ingest_from_arrays(
        sheet_name="S",
        start_col=0,
        start_row=0,
        data_array=[[None]],
        formula_array=[["=VLOOKUP(1;A2:B3;2;0)"]],
        error_at=lambda _c, _r: "#N/A",
    )
    report = ConversionReport(converted=["A1"])
    formulas = {"A1": '=PY("calc.vlookup(1, data, 2, 0)";A2:B3)'}

    assert verify_converted_cells(model, formulas, report, actual_values={"A1": "#N/A"}) == []
    failed = verify_converted_cells(model, formulas, report, actual_values={"A1": "#VALUE!"})
    assert len(failed) == 1
    assert failed[0].address == "A1"
    assert (failed[0].expected, failed[0].actual) == ("#N/A", "#VALUE!")


def _build_sample() -> tuple[SheetModel, dict[str, str], ConversionReport]:
    data = [
        ["", 1000.0, 0.1, 1100.0],
        ["", "", 1000.0, 1100.0],
    ]
    formulas = [
        ["", "", "", ""],
        ["", "", "=ABS(B2)", "=AVERAGE(B2:D2)"],
    ]
    model = ingest_from_arrays(
        sheet_name="S",
        start_col=1,
        start_row=1,
        data_array=data,
        formula_array=formulas,
    )
    output, report = build_converted_output_model(model, vectorize=False)
    return model, output, report


def test_verify_converted_cells_smoke():
    model, output, report = _build_sample()
    actual_values = {addr: model.cells[addr].value for addr in report.converted}
    result = verify_converted_cells(model, output, report, actual_values=actual_values)
    assert result == []


def test_verify_converted_cells_wrong_actual_fails():
    model, output, report = _build_sample()
    actual_values = {addr: model.cells[addr].value for addr in report.converted}
    bad_addr = report.converted[0]
    actual_values[bad_addr] = -1.0
    result = verify_converted_cells(model, output, report, actual_values=actual_values)
    assert len(result) == 1
    assert result[0].address == bad_addr


def test_verify_rejects_non_py_formula():
    model, output, report = _build_sample()
    addr = report.converted[0]
    output[addr] = "=PYRAMID(1)"
    actual_values = {a: model.cells[a].value for a in report.converted}
    result = verify_converted_cells(model, output, report, actual_values=actual_values)
    assert len(result) == 1
    assert result[0].address == addr
    assert result[0].message == "missing PY formula"


def test_verify_accepts_stored_python_formula():
    model, output, report = _build_sample()
    addr = report.converted[0]
    output[addr] = '=PYTHON("result = 1")'
    actual_values = {a: model.cells[a].value for a in report.converted}
    result = verify_converted_cells(model, output, report, actual_values=actual_values)
    assert addr not in [m.address for m in result]


def test_verify_converted_cells_checks_every_converted_cell():
    """A mismatch after the first converted cell must still be reported."""
    model, output, report = _build_sample()
    assert len(report.converted) >= 2
    actual_values = {addr: model.cells[addr].value for addr in report.converted}
    last_addr = report.converted[-1]
    actual_values[last_addr] = -1.0
    result = verify_converted_cells(model, output, report, actual_values=actual_values)
    assert [m.address for m in result] == [last_addr]

    # Every bad cell is reported, in converted order, not just the first.
    for addr in report.converted:
        actual_values[addr] = -1.0
    result = verify_converted_cells(model, output, report, actual_values=actual_values)
    assert [m.address for m in result] == list(report.converted)


def test_verify_rejects_non_py_formula_after_first_cell():
    model, output, report = _build_sample()
    addr = report.converted[-1]
    assert addr != report.converted[0]
    output[addr] = "=SUM(1)"
    actual_values = {a: model.cells[a].value for a in report.converted}
    result = verify_converted_cells(model, output, report, actual_values=actual_values)
    assert [(m.address, m.message) for m in result] == [(addr, "missing PY formula")]
