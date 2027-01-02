# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Table references of the formula's own row, as Excel tables write them."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from plugin.calc.spreadsheet_import.emit import build_converted_output_model
from plugin.calc.spreadsheet_import.models import CellRecord, SheetModel
from plugin.calc.spreadsheet_import.pipeline import document_tables
from plugin.calc.spreadsheet_import.table_refs import TableArea, resolve_this_row
from plugin.calc.spreadsheet_import.translate import translate_formula

# Header in row 7 (0-based 6), data in rows 8 to 37.
JANUAR = TableArea("Januar", 0, 6, 36, ("DATUM", "BEGINN", "ENDE", "ARBEITS#ZEIT"))
TABLES = {"JANUAR": JANUAR, "ANDERE": TableArea("Zweites Blatt", 2, 0, 40, ("WERT", "X")), "\\_T.1": TableArea("Januar", 2, 6, 36, ("N", "M"))}


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        pytest.param("=Januar[[#This Row];[Ende]]-Januar[[#This Row];[Beginn]]", "=C9-B9", id="two_columns"),
        pytest.param("=SUM(januar[[#this row];[beginn]:[ende]])", "=SUM(B9:C9)", id="column_span_any_case"),
        pytest.param("=SUM($C$8:Januar[[#This Row];[Ende]])", "=SUM($C$8:C9)", id="running_total"),
        pytest.param("=Januar[[#This Row];[Arbeits'#Zeit]]", "=D9", id="escaped_name"),
        pytest.param("=ABS(Andere[[#This Row];[Wert]])", "=ABS(Andere[[#This Row];[Wert]])", id="table_on_another_sheet"),
        pytest.param("=COUNTIF(Januar[Arbeits'#Zeit];Januar[[#This Row];[Arbeits'#Zeit]])", "=COUNTIF(Januar[Arbeits'#Zeit];D9)", id="after_an_escaped_column"),
        pytest.param(r"=\_t.1[[#This Row];[n]]*2", "=C9*2", id="name_with_a_backslash"),
        pytest.param('=LEN("Januar[[#This Row];[Ende]]")', '=LEN("Januar[[#This Row];[Ende]]")', id="inside_a_text"),
        pytest.param("=Januar[[#This Row];[Fehlt]]", "=Januar[[#This Row];[Fehlt]]", id="unknown_column"),
        pytest.param("=SUM(Januar[Ende])", "=SUM(Januar[Ende])", id="whole_column"),
    ],
)
def test_this_row_becomes_a_cell(formula, expected):
    assert resolve_this_row(formula, "D9", "Januar", TABLES) == expected


@pytest.mark.parametrize("cell", ["D7", "D38", "E9"])
def test_a_formula_outside_the_table_is_left(cell):
    # Beside the table (E9), the reference reads whatever row the formula stands on, also after a row is
    # inserted into the table; the plain cell would move with the table.
    formula = "=ABS(Januar[[#This Row];[Ende]])"
    assert resolve_this_row(formula, cell, "Januar", TABLES) == formula


def test_a_table_formula_converts():
    # churun_data in gh-66: 7,043 cells of =IF(T[[#This Row];[Churn]]="Yes";1;...) were refused as
    # an IF with four arguments.
    formula = '=IF(Januar[[#This Row];[Ende]]="Yes";1;0)'
    cells = {"D9": CellRecord("D9", "formula", 1.0, formula)}
    model = SheetModel("Januar", "A1:D9", cells, tables=TABLES)
    output, report = build_converted_output_model(model, vectorize=False)
    assert report.converted == ["D9"]
    assert output["D9"] == '=PY("if calc.eq(data, \'Yes\'):\n\t1\nelse:\n\t0";C9)'


@pytest.mark.parametrize("formula", ["=SUM(T[[#Headers];[x]])", "=SUM($E$8:T[[#This Row];[x]])"])
def test_an_unresolved_item_stays_native(formula):
    # Split at its semicolon, the reference would be read as two arguments.
    assert not translate_formula(formula, "F9").ok


def test_document_tables_reads_the_header_row():
    header = SimpleNamespace(getDataArray=lambda: (("Datum", 2024.0),))
    sheet = SimpleNamespace(getName=lambda: "S", getCellRangeByPosition=lambda *_args: header)
    area = SimpleNamespace(Sheet=0, StartColumn=1, StartRow=2, EndColumn=2, EndRow=9)
    ranges = {
        "Tab": SimpleNamespace(ContainsHeader=True, getDataArea=lambda: area),
        "Plain": SimpleNamespace(ContainsHeader=False, getDataArea=lambda: area),
    }
    doc = SimpleNamespace(
        DatabaseRanges=SimpleNamespace(getElementNames=lambda: list(ranges), getByName=ranges.__getitem__),
        getSheets=lambda: SimpleNamespace(getByIndex=lambda _i: sheet),
    )
    assert document_tables(doc) == {"TAB": TableArea("S", 1, 2, 9, ("DATUM", "2024"))}


def test_document_tables_handles_error_header_cell():
    headers = {
        "Broken": (("Good", None, 2024.0),),
        "Valid": (("ColA", "ColB"),),
    }
    sheets = {
        name: SimpleNamespace(
            getName=lambda n=name: n,
            getCellRangeByPosition=lambda *_args, h=hdr: SimpleNamespace(getDataArray=lambda: h),
        )
        for name, hdr in headers.items()
    }
    ranges = {
        "Broken": SimpleNamespace(
            ContainsHeader=True,
            getDataArea=lambda: SimpleNamespace(Sheet=0, StartColumn=0, StartRow=0, EndColumn=2, EndRow=5),
        ),
        "Valid": SimpleNamespace(
            ContainsHeader=True,
            getDataArea=lambda: SimpleNamespace(Sheet=1, StartColumn=0, StartRow=0, EndColumn=1, EndRow=5),
        ),
    }
    order = ["Broken", "Valid"]
    doc = SimpleNamespace(
        DatabaseRanges=SimpleNamespace(getElementNames=lambda: list(ranges), getByName=ranges.__getitem__),
        getSheets=lambda: SimpleNamespace(getByIndex=lambda i: sheets[order[i]]),
    )
    assert document_tables(doc) == {
        "BROKEN": TableArea("Broken", 0, 0, 5, ("GOOD", "", "2024")),
        "VALID": TableArea("Valid", 0, 0, 5, ("COLA", "COLB")),
    }
