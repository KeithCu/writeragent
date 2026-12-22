"""Outside an array formula Calc intersects a range in a lookup's first argument with the
formula's row or column: VLOOKUP(A1:A9;...) in row 3 looks up A3. A named column is intersected
the same way once its address is known."""

from __future__ import annotations

import math
from types import SimpleNamespace

import numpy as np

import plugin.scripting.calc_functions as calc
from plugin.calc.spreadsheet_import.pipeline import document_range_names
from plugin.calc.spreadsheet_import.translate import translate_formula
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_util import nan_error_code

NAMES = {"COLUMN1": "$Sheet1.$AE$2:$AE$9", "TABLE": "$Sheet1.$A$1:$B$9", "ONE": "$Sheet1.$C$3"}


def test_a_range_lookup_value_reads_the_cell_on_the_formula_row():
    res = translate_formula("=VLOOKUP(AE2:AE9;A1:B9;2;0)", "AH3")
    assert res.ok
    assert res.code == "calc.vlookup(data[1], data[0], 2, 0)"
    # The cell is passed as a one-cell range, so an empty one arrives as None and finds nothing.
    assert res.data_ranges == ["A1:B9", "AE3:AE3"]


def test_a_named_column_lookup_value_reads_the_cell_on_the_formula_row():
    res = translate_formula("=VLOOKUP(column1;table;2;0)", "AH3", names=NAMES)
    assert res.ok
    assert res.data_ranges == ["TABLE", "Sheet1.$AE3:$AE3"]


def test_a_single_cell_name_and_an_unknown_name_are_left_as_names():
    assert translate_formula("=VLOOKUP(One;table;2;0)", "AH3", names=NAMES).data_ranges == ["ONE", "TABLE"]
    assert translate_formula("=VLOOKUP(column1;table;2;0)", "AH3").data_ranges == ["COLUMN1", "TABLE"]


def test_a_lookup_value_range_with_no_cell_on_the_row_stays_native():
    assert not translate_formula("=VLOOKUP(column1;table;2;0)", "AH20", names=NAMES).ok


def test_a_lookup_value_inside_an_array_function_is_not_intersected():
    res = translate_formula("=SUMPRODUCT(MATCH(A1:A3;B1:B3;0))", "Z2")
    assert res.data_ranges == ["A1:A3", "B1:B3"]


class _Names:
    def __init__(self, contents: dict[str, str]) -> None:
        self._contents = contents

    def getElementNames(self):  # noqa: N802 - UNO method name
        return tuple(self._contents)

    def getByName(self, name):  # noqa: N802 - UNO method name
        return SimpleNamespace(getContent=lambda: self._contents[name])


def test_document_range_names_keeps_absolute_ranges_not_hidden_by_the_sheet():
    doc = SimpleNamespace(NamedRanges=_Names({
        "column1": "$Sheet1.$AE$2:$AE$9",
        "Spaced": "$'My Sheet'.$B$2",
        "relative": "$Sheet1.A1:A9",
        "relative_sheet": "Sheet1.$A$1:$A$9",
        "formula": "SUM($Sheet1.$A$1:$A$3)",
        "local": "$Sheet1.$A$1:$A$3",
    }))
    sheet = SimpleNamespace(NamedRanges=_Names({"local": "$Sheet1.$B$1"}))
    assert document_range_names(doc, sheet) == {"COLUMN1": "$Sheet1.$AE$2:$AE$9", "SPACED": "$'My Sheet'.$B$2"}


def test_one_value_functions_read_the_cell_of_a_range_on_the_formula_row_or_column():
    # COMBIN(E13:G13;2) in F264 reads F13, and COMBIN(23;D263:D265) in L264 reads D264.
    assert translate_formula("=COMBIN(E13:G13;2)", "F264").data_ranges == ["F13"]
    assert translate_formula("=COMBIN(23;D263:D265)", "L264").data_ranges == ["D264"]
    # EXACT's own single cell K9 is passed as K9:K9 so an empty cell is "".
    assert translate_formula("=EXACT(J9:L9;K9)", "K492").data_ranges == ["K9", "K9:K9"]
    # A range with no cell on the formula's row or column is #VALUE! in Calc: the formula stays native.
    assert not translate_formula("=DOLLAR(K9:L10)", "M436").ok


def test_an_empty_lookup_cell_finds_nothing():
    # LibreOffice 26.8: VLOOKUP, HLOOKUP, LOOKUP, MATCH, XLOOKUP and XMATCH of an empty cell are #N/A.
    table = CalcRange([[0, "zero"], [5, "five"], [None, "blank"], [9, "nine"]])
    keys = CalcRange([[0], [5], [None], [9]])
    empty = CalcRange([[None]])
    for formula, data in [
        ("=VLOOKUP(D1;A1:B4;2;1)", [empty, table]),
        ("=VLOOKUP(D1;A1:B4;2;0)", [empty, table]),
        ("=MATCH(D1;A1:A4;0)", [empty, keys]),
        ("=MATCH(D1;A1:A4)", [empty, keys]),
        ("=XMATCH(D1;A1:A4)", [empty, keys]),
    ]:
        res = translate_formula(formula, "K1")
        assert res.ok and res.data_ranges[0] == "D1:D1", formula
        got = eval(res.code, {"calc": calc, "np": np, "math": math, "data": data})
        assert nan_error_code(got) == 32767 or got == "#N/A", formula


def test_a_lookup_value_of_spaces_is_looked_up():
    # Only an empty value finds nothing; " " is text to look for.
    assert calc.xmatch(" ", [[" "], ["x"]], 0) == 1.0
    assert calc.xlookup(" ", [[" "], ["x"]], [[1], [2]]) == 1
