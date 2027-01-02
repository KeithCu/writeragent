# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for spreadsheet import P1 formula translation."""

from __future__ import annotations

import ast
import cmath
import datetime as dt
import inspect
import math
import re
import symtable
import types
from collections.abc import Iterator, Mapping
from typing import Any
import numpy as np


import plugin.scripting.calc_functions as calc
from plugin.contrib.compiled_python_executor._gates import ERRORS
from plugin.scripting.calc_range import CalcRange
from plugin.contrib.compiled_python_executor.policy import build_sandbox_policy
from plugin.scripting.venv.venv_sandbox import CellNamespace

from plugin.calc.spreadsheet_import.preprocess import normalize_lo_formula_for_parse
from plugin.calc.spreadsheet_import.pretty import readable_code
from plugin.calc.spreadsheet_import.translate import FUNCTION_EMITTERS, TranslationError, translate_formula
from tests.calc.import_data import BLANK, cell_data, with_blank_flags
from plugin.scripting.venv.calc_functions_util import CalcErrorValue, nan_error_code
from plugin.scripting.venv.doc_settings import DocSettings, reset_doc_settings, set_doc_settings
import pytest


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param("=IF(A1>0;B1;C1)", "=IF(A1>0,B1,C1)", id="test_preprocess_semicolon_to_comma"),
        pytest.param('=CONCAT("a;b";A1)', '=CONCAT("a;b",A1)', id="test_preprocess_preserves_quoted_semicolon"),
        pytest.param("='My;Sheet'.A1", "='My;Sheet'.A1", id="test_preprocess_preserves_semicolon_in_quoted_sheet"),
        pytest.param("='O''Brien;X'.A1", "='O''Brien;X'.A1", id="test_preprocess_preserves_semicolon_in_escaped_sheet"),
        pytest.param('="a"";b"', '="a"";b"', id="test_preprocess_preserves_semicolon_in_doubled_quote_text"),
        pytest.param("=SUM({1;2|3;4})", "=SUM({1;2|3;4})", id="test_preprocess_preserves_array_column_separator"),
        pytest.param("=SUM('My;Sheet'.A1;B1)", "=SUM('My;Sheet'.A1,B1)", id="test_preprocess_still_replaces_argument_separator"),
    ],
)
def test_preprocess_semicolon_to_comma(value, expected):
    assert normalize_lo_formula_for_parse(value) == expected

@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param('=SUM("3";A1:A10)', "UNSUPPORTED_FUNCTION", id="test_translate_sum_text_argument"),
        pytest.param("not a formula", "PARSE_ERROR", id="test_translate_parse_error"),
    ],
)
def test_translate_sum_range(value, expected):
    result = translate_formula(value, "A1")
    assert not result.ok
    assert result.reason == expected


@pytest.mark.parametrize("formula", ["=1E400", "=1E400%", "=A1^1E400"])
def test_number_literal_too_large_for_a_double_stays_native(formula):
    """Python spells the overflowed literal inf, which is not a sandbox name."""
    result = translate_formula(formula, "B1")
    assert not result.ok
    assert result.reason == "PARSE_ERROR"


def test_translate_if_semicolon():
    result = translate_formula("=IF(A1>0;B1;C1)", "A1")
    assert result.ok
    assert "data[1] if" in result.code
    assert result.data_ranges == ["A1", "B1", "C1"]


def test_translate_arithmetic_literal():
    result = translate_formula("=B2*0.1", "A1")
    assert result.ok
    assert "data * 0.1" in result.code
    assert result.data_ranges == ["B2"]


def test_translate_binary_plus():
    result = translate_formula("=B2+C2", "A1")
    assert result.ok
    assert "data[0] + data[1]" in result.code
    assert result.data_ranges == ["B2", "C2"]


def test_translate_unsupported_function():
    result = translate_formula("=OFFSET(A1;1;1)", "A1")
    assert not result.ok
    assert result.reason in ("UNSUPPORTED_FUNCTION", "PARSE_ERROR", "CROSS_SHEET_REF")

def test_translate_row_column_origin():
    assert exec_result(translate_formula("=ROW()", "B5"), []) == 5
    assert exec_result(translate_formula("=COLUMN()", "B5"), []) == 2


def test_translate_cross_sheet_references():
    res = translate_formula("=Sheet2.A1", "A1")
    assert res.ok
    assert res.data_ranges == ["Sheet2.A1"]


@pytest.mark.parametrize(
    ("formula", "expected_ranges", "expected_code"),
    [
        ("=Sheet2.A1+SHEET2.A1", ["Sheet2.A1"], "(data + data)"),
        ("=SHEET2.A1+Sheet2.A1", ["SHEET2.A1"], "(data + data)"),
        ("='My Sheet'.A1+'my sheet'.A1+'MY SHEET'.A1", ["'My Sheet'.A1"], "((data + data) + data)"),
        ("='my sheet'.A1+'My Sheet'.A1", ["'my sheet'.A1"], "(data + data)"),
    ],
)
def test_translate_cross_sheet_case_insensitive_dedupe(formula, expected_ranges, expected_code):
    res = translate_formula(formula, "A1")
    assert res.ok
    assert res.data_ranges == expected_ranges
    assert res.code == expected_code


def test_translate_and_exec_new_functions():
    base_locs = {"np": np, "calc": calc, "math": math, "dt": dt}

    # 1. SUMIF
    res = translate_formula("=SUMIF(A1:A5; \">10\"; B1:B5)", "A1")
    assert res.ok
    locs = {**base_locs, "data": [[5.0, 12.0, 3.0, 15.0, 8.0], [1.0, 2.0, 3.0, 4.0, 5.0]]}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 6.0

    # 2. SUMIFS
    res = translate_formula("=SUMIFS(B1:B5; A1:A5; \">5\"; A1:A5; \"<=12\")", "A1")
    assert res.ok
    locs = {**base_locs, "data": [[1.0, 2.0, 3.0, 4.0, 5.0], [5.0, 12.0, 3.0, 15.0, 8.0]]}
    exec(f"result = {res.code}", locs)
    # sum range is B1:B5 (data[0]): 1, 2, 3, 4, 5.
    # criteria range is A1:A5 (data[1]): 5, 12, 3, 15, 8.
    # A1:A5 > 5 and <= 12 are 12 (index 1) and 8 (index 4).
    # Corresponding elements in B1:B5 are 2 and 5. Sum = 7.0.
    assert locs["result"] == 7.0

    # 3. COUNTIF
    res = translate_formula("=COUNTIF(A1:A5; \"<=5\")", "A1")
    assert res.ok
    locs = {**base_locs, "data": [5.0, 12.0, 3.0, 15.0, 8.0]}
    exec(f"result = {res.code}", locs)
    # Elements <= 5 are 5 and 3. count = 2.
    assert locs["result"] == 2.0

    # 4. COUNTIFS
    res = translate_formula("=COUNTIFS(A1:A5; \">5\"; B1:B5; \"<10\")", "A1")
    assert res.ok
    locs = {**base_locs, "data": [[5.0, 12.0, 3.0, 15.0, 8.0], [1.0, 2.0, 3.0, 4.0, 5.0]]}
    exec(f"result = {res.code}", locs)
    # A1:A5 > 5 are 12, 15, 8.
    # Corresponding B1:B5 are 2, 4, 5. All are < 10. Count = 3.
    assert locs["result"] == 3.0

    # 5. AVERAGEIF
    res = translate_formula("=AVERAGEIF(A1:A5; \">5\"; B1:B5)", "A1")
    assert res.ok
    locs = {**base_locs, "data": [[5.0, 12.0, 3.0, 15.0, 8.0], [1.0, 2.0, 3.0, 4.0, 5.0]]}
    exec(f"result = {res.code}", locs)
    # A1:A5 > 5 are 12, 15, 8.
    # Corresponding B1:B5 are 2, 4, 5. Mean = (2+4+5)/3 = 3.6666...
    assert abs(locs["result"] - 11.0 / 3.0) < 1e-9

    # 6. AVERAGEIFS
    res = translate_formula("=AVERAGEIFS(B1:B5; A1:A5; \">5\")", "A1")
    assert res.ok
    locs = {**base_locs, "data": [[1.0, 2.0, 3.0, 4.0, 5.0], [5.0, 12.0, 3.0, 15.0, 8.0]]}
    exec(f"result = {res.code}", locs)
    assert abs(locs["result"] - 11.0 / 3.0) < 1e-9

    # 7. XLOOKUP
    res = translate_formula("=XLOOKUP(\"apple\"; A1:A3; B1:B3; \"Not Found\")", "A1")
    assert res.ok
    locs = {**base_locs, "data": [["pear", "apple", "banana"], [10.0, 20.0, 30.0]]}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 20.0

    res = translate_formula("=XLOOKUP(\"orange\"; A1:A3; B1:B3; \"Not Found\")", "A1")
    assert res.ok
    locs = {**base_locs, "data": [["pear", "apple", "banana"], [10.0, 20.0, 30.0]]}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == "Not Found"

    # 8. TEXTJOIN
    res = translate_formula("=TEXTJOIN(\", \"; TRUE; A1:A3)", "A1")
    assert res.ok
    locs = {**base_locs, "data": ["apple", "", "banana"]}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == "apple, banana"

    # 9. REGEX
    res = translate_formula("=REGEX(\"123-456\"; \"[0-9]+\"; \"XXX\"; \"g\")", "A1")
    assert res.ok
    locs = dict(base_locs)
    exec(f"result = {res.code}", locs)
    assert locs["result"] == "XXX-XXX"

    # 10. EOMONTH
    # 2026-06-09 is 46182 days from 1899-12-30 (since 2026-06-09 is ordinal 739776. 739776 - 693594 = 46182)
    # EOMONTH(46182; 1) -> End of July 2026 -> 2026-07-31 -> ordinal 739828 -> 739828 - 693594 = 46234
    res = translate_formula("=EOMONTH(46182; 1)", "A1")
    assert res.ok
    locs = dict(base_locs)
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 46234.0

    # 11. NETWORKDAYS
    # 2026-06-08 (Mon) to 2026-06-12 (Fri) should be 5 network days.
    # 2026-06-08 is ordinal 739775 -> 46181
    # 2026-06-12 is ordinal 739779 -> 46185
    res = translate_formula("=NETWORKDAYS(46181; 46185)", "A1")
    assert res.ok
    locs = dict(base_locs)
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 5.0


def test_translate_maxifs_minifs():
    res_max = translate_formula('=MAXIFS(A1:A4; B1:B4; "B"; C1:C4; ">1")', "D1")
    assert res_max.ok
    assert exec_result(res_max, [[10, 25, 5, 40], ["A", "B", "A", "B"], [1, 1, 2, 2]]) == 40.0

    res_min = translate_formula('=MINIFS(A1:A4; B1:B4; "B")', "D1")
    assert res_min.ok
    assert exec_result(res_min, [[10, 25, 5, 40], ["A", "B", "A", "B"]]) == 25.0


def test_translate_tier_abc_functions():

    # Tier A
    # One empty cell reaches =PY() as 0, so these stay native on a single cell; A1:A1 sends a blank as None.
    res = translate_formula("=ISBLANK(A1:A1)", "A1")
    assert res.ok
    assert exec_result(res, CalcRange([[None]])) is True
    assert exec_result(res, CalcRange([[5.0]])) is False

    res = translate_formula("=ISNUMBER(A1:A1)", "A1")
    assert res.ok
    assert exec_result(res, CalcRange([[5.0]])) is True
    assert exec_result(res, CalcRange([["x"]])) is False

    res = translate_formula("=IFS(A1>10; \"big\"; A1>5; \"mid\"; TRUE; \"small\")", "A1")
    assert res.ok
    assert exec_result(res, 12.0) == "big"
    assert exec_result(res, 7.0) == "mid"
    assert exec_result(res, 1.0) == "small"

    res = translate_formula("=MEDIAN(A1:A5)", "A1")
    assert res.ok
    assert exec_result(res, [1.0, 2.0, 3.0, 4.0, 100.0]) == 3.0

    res = translate_formula("=COUNTBLANK(A1:A4)", "A1")
    assert res.ok
    assert exec_result(res, [1.0, "", None, 4.0]) == 2.0

    res = translate_formula("=ROUNDUP(A1; 1)", "A1")
    assert res.ok
    assert exec_result(res, 1.23) == 1.3

    res = translate_formula("=LOG(A1; 2)", "A1")
    assert res.ok
    assert abs(exec_result(res, 8.0) - 3.0) < 1e-9

    res = translate_formula("=QUOTIENT(A1; B1)", "A1")
    assert res.ok
    assert exec_result(res, [10.0, 3.0]) == 3.0

    res = translate_formula("=SUMPRODUCT(A1:A3; B1:B3)", "A1")
    assert res.ok
    assert exec_result(res, [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]]) == 32.0

    res = translate_formula("=DATEDIF(46181; 46185; \"D\")", "A1")
    assert res.ok
    assert exec_result(res, []) == 4.0

    # Tier B
    res = translate_formula("=ISTEXT(A1:A1)", "A1")
    assert res.ok
    assert exec_result(res, CalcRange([["hello"]])) is True

    res = translate_formula("=LARGE(A1:A5; 2)", "A1")
    assert res.ok
    assert exec_result(res, [1.0, 5.0, 3.0, 4.0, 2.0]) == 4.0

    res = translate_formula("=SMALL(A1:A5; 2)", "A1")
    assert res.ok
    assert exec_result(res, [1.0, 5.0, 3.0, 4.0, 2.0]) == 2.0

    res = translate_formula("=AVERAGEA(A1:A3)", "A1")
    assert res.ok
    assert exec_result(res, [10.0, "", 20.0]) == 10.0

    res = translate_formula("=EVEN(A1)", "A1")
    assert res.ok
    assert exec_result(res, 3.0) == 4.0

    res = translate_formula("=XMATCH(\"b\"; A1:A3)", "A1")
    assert res.ok
    assert exec_result(res, [["a", "b", "c"]]) == 2.0

    res = translate_formula('=TEXT(B5; "MMMM")', "A1")
    assert res.ok
    assert "calc.fmt" in res.code
    assert "calc.text(" not in res.code
    # A code the port of Calc's formatter leaves out, and one argument (an error in Calc), stay native.
    assert translate_formula('=TEXT(B5; "[NatNum1]0")', "A1").reason == "UNSUPPORTED_FUNCTION"
    assert translate_formula("=TEXT(B5)", "A1").reason == "UNSUPPORTED_ARITY"
    # 46181 is 2026-06-08. Executing the translated formula raises
    # AttributeError unless calc.fmt is exported.
    assert exec_result(res, 46181) == "June"

    res = translate_formula("=ROUNDUP(7692.30769230769; 0)", "A1")
    assert res.ok
    assert "int(" not in res.code

    # Tier C
    res = translate_formula("=FILTER(A1:A5; B1:B5)", "A1")
    assert res.ok
    assert exec_result(res, [[1.0, 2.0, 3.0, 4.0, 5.0], [True, False, True, False, True]]) == [1.0, 3.0, 5.0]

    res = translate_formula("=SORT(A1:A3; 1; -1)", "A1")
    assert res.ok
    assert exec_result(res, [3.0, 1.0, 2.0]) == [3.0, 2.0, 1.0]

    res = translate_formula("=UNIQUE(A1:A5)", "A1")
    assert res.ok
    assert exec_result(res, [1.0, 2.0, 1.0, 3.0, 2.0]) == [1.0, 2.0, 3.0]


def exec_result(res, data):
    locs = {"data": with_blank_flags(res, data), "np": np, "calc": calc, "math": math, "dt": dt}
    code = f"result = {res.code}"
    exec(code, locs)
    return locs["result"]


def test_translate_tier_d_functions():
    # Financial
    res = translate_formula("=PMT(0.05/12; 60; 10000)", "A1")
    assert res.ok
    assert "calc.pmt" in res.code
    # PMT(0.05/12, 60, 10000) approx -188.71
    assert abs(exec_result(res, []) - (-188.712336)) < 1e-2

    res = translate_formula("=FV(0.05/12; 60; -200; -10000)", "A1")
    assert res.ok
    assert "calc.fv" in res.code
    # FV approx 26434.80
    assert abs(exec_result(res, []) - 26434.80) < 1.0

    res = translate_formula("=PV(0.05/12; 60; -200; 26434.80)", "A1")
    assert res.ok
    assert "calc.pv" in res.code
    assert abs(exec_result(res, []) - (-10000.0)) < 1.0

    # Math
    res = translate_formula("=MROUND(1.23; 0.5)", "A1")
    assert res.ok
    assert exec_result(res, []) == 1.0

    res = translate_formula("=SUMSQ(A1; B1)", "A1")
    assert res.ok
    assert exec_result(res, [3.0, 4.0]) == 25.0

    # Information
    res = translate_formula("=ISEVEN(4)", "A1")
    assert res.ok
    assert exec_result(res, []) is True

    res = translate_formula("=ISODD(4)", "A1")
    assert res.ok
    assert exec_result(res, []) is False

    # Date/Time
    res = translate_formula("=DAYS(46185; 46181)", "A1")  # 2026-06-12 - 2026-06-08
    assert res.ok
    assert exec_result(res, []) == 4.0

    res = translate_formula("=TIME(12; 0; 0)", "A1")
    assert res.ok
    assert exec_result(res, []) == 0.5

    res = translate_formula("=TRIMMEAN(A1:A5; 0.2)", "A1")
    assert res.ok
    assert exec_result(res, [1.0, 2.0, 3.0, 4.0, 5.0]) == 3.0

    res = translate_formula("=FORECAST(6; A1:A5; B1:B5)", "A1")
    assert res.ok
    # y = [1,2,3,4,5], x = [1,2,3,4,5] -> y = x. for x=6, y=6.
    assert exec_result(res, [[1.0, 2.0, 3.0, 4.0, 5.0], [1.0, 2.0, 3.0, 4.0, 5.0]]) == 6.0


_DB_ROWS = [
    ["Tree", "Height", "Age", "Yield", "Profit"],
    ["Apple", 18.0, 20.0, 14.0, 105.0],
    ["Pear", 12.0, 12.0, 10.0, 96.0],
    ["Cherry", 13.0, 7.0, 8.0, 105.0],
    ["Apple", 14.0, 15.0, 10.0, 75.0],
    ["Pear", 9.0, 8.0, 8.0, 77.0],
    ["Apple", 8.0, 9.0, 6.0, 45.0],
]
_DB_CRIT = [["Tree", "Height"], ["Apple", ">10"]]
_DB_CRIT_SINGLE = [["Tree", "Height"], ["Apple", ">15"]]


@pytest.mark.parametrize(
    "formula, data, expected",
    [
        # Hyperbolic, math, text, date/time, info
        pytest.param("=ACOSH(2)", [], pytest.approx(1.3169578969, abs=1e-9), id="acosh"),
        pytest.param("=ASINH(1)", [], pytest.approx(0.881373587, abs=1e-9), id="asinh"),
        pytest.param("=ATANH(0.5)", [], pytest.approx(0.5493061443, abs=1e-9), id="atanh"),
        pytest.param("=COSH(1)", [], pytest.approx(1.5430806348, abs=1e-9), id="cosh"),
        pytest.param("=SINH(1)", [], pytest.approx(1.1752011936, abs=1e-9), id="sinh"),
        pytest.param("=TANH(1)", [], pytest.approx(0.76159415595, abs=1e-9), id="tanh"),
        pytest.param("=FACT(5)", [], 120.0, id="fact"),
        pytest.param("=COMBIN(5; 2)", [], 10.0, id="combin"),
        pytest.param('=REPT("abc"; 3)', [], "abcabcabc", id="rept"),
        pytest.param('=EXACT("abc"; "ABC")', [], False, id="exact_false"),
        pytest.param('=EXACT("abc"; "abc")', [], True, id="exact_true"),
        pytest.param('=ARABIC("MCMLXXXIV")', [], 1984.0, id="arabic"),
        pytest.param('=DATEVALUE("2023-10-05")', [], float(dt.date(2023, 10, 5).toordinal() - 693594), id="datevalue"),
        pytest.param('=TIMEVALUE("12:00:00")', [], 0.5, id="timevalue"),
        pytest.param("=N(TRUE)", [], 1.0, id="n_bool"),
        pytest.param('=N("abc")', [], 0.0, id="n_str"),
        pytest.param("=TYPE(123)", [], 1.0, id="type_num"),
        pytest.param('=TYPE("abc")', [], 2.0, id="type_str"),
        # LibreOffice 26.8 gives 1 for a logical (Excel gives 4).
        pytest.param("=TYPE(TRUE)", [], 1.0, id="type_bool"),
        # Lookup, date/time, logic, char, database
        pytest.param('=CHOOSE(2; "a"; "b"; "c")', [], "b", id="choose"),
        pytest.param("=ADDRESS(1; 1)", [], "$A$1", id="address"),
        pytest.param("=AREAS(A1:B10)", [], 1.0, id="areas"),
        pytest.param("=YEARFRAC(45000; 45365)", [], pytest.approx(1.0, abs=0.1), id="yearfrac"),
        pytest.param("=DAYS360(44927; 45292)", [], 360.0, id="days360"),  # 2023-01-01 to 2024-01-01
        pytest.param("=NETWORKDAYS.INTL(46181; 46185; 1)", [], 5.0, id="networkdays_intl"),  # Mon-Fri
        pytest.param("=WORKDAY.INTL(46181; 4; 1)", [], 46185.0, id="workday_intl"),  # Mon + 4 days -> Fri
        pytest.param("=XOR(TRUE; FALSE; TRUE)", [], False, id="xor_false"),
        pytest.param("=XOR(TRUE; FALSE; FALSE)", [], True, id="xor_true"),
        pytest.param("=CHAR(65)", [], "A", id="char"),
        pytest.param('=CODE("A")', [], 65.0, id="code"),
        pytest.param('=DCOUNT(A1:E7; "Yield"; G1:H2)', [_DB_ROWS, _DB_CRIT], 2.0, id="dcount"),
        pytest.param('=DSUM(A1:E7; "Profit"; G1:H2)', [_DB_ROWS, _DB_CRIT], 180.0, id="dsum"),
        pytest.param('=DAVERAGE(A1:E7; "Yield"; G1:H2)', [_DB_ROWS, _DB_CRIT], 12.0, id="daverage"),
        pytest.param('=DMAX(A1:E7; "Height"; G1:H2)', [_DB_ROWS, _DB_CRIT], 18.0, id="dmax"),
        pytest.param('=DMIN(A1:E7; "Height"; G1:H2)', [_DB_ROWS, _DB_CRIT], 14.0, id="dmin"),
        pytest.param('=DCOUNTA(A1:E7; "Tree"; G1:H2)', [_DB_ROWS, _DB_CRIT], 2.0, id="dcounta"),
        pytest.param('=DGET(A1:E7; "Yield"; G1:H2)', [_DB_ROWS, _DB_CRIT], "#NUM!", id="dget_multi"),
        pytest.param('=DGET(A1:E7; "Yield"; G1:H2)', [_DB_ROWS, _DB_CRIT_SINGLE], 14.0, id="dget_single"),
        pytest.param('=DPRODUCT(A1:E7; "Yield"; G1:H2)', [_DB_ROWS, _DB_CRIT], 140.0, id="dproduct"),
        pytest.param('=DSTDEV(A1:E7; "Yield"; G1:H2)', [_DB_ROWS, _DB_CRIT], pytest.approx(np.std([14.0, 10.0], ddof=1), abs=1e-9), id="dstdev"),
        pytest.param('=DSTDEVP(A1:E7; "Yield"; G1:H2)', [_DB_ROWS, _DB_CRIT], pytest.approx(np.std([14.0, 10.0], ddof=0), abs=1e-9), id="dstdevp"),
        pytest.param('=DVAR(A1:E7; "Yield"; G1:H2)', [_DB_ROWS, _DB_CRIT], pytest.approx(np.var([14.0, 10.0], ddof=1), abs=1e-9), id="dvar"),
        pytest.param('=DVARP(A1:E7; "Yield"; G1:H2)', [_DB_ROWS, _DB_CRIT], pytest.approx(np.var([14.0, 10.0], ddof=0), abs=1e-9), id="dvarp"),
        pytest.param("=ISOWEEKNUM(45292)", [], 1.0, id="isoweeknum"),
        pytest.param("=FACTDOUBLE(6)", [], 48.0, id="factdouble"),
        pytest.param("=COMBINA(4; 3)", [], 20.0, id="combina"),
        pytest.param("=AVEDEV(A1:A3)", [2, 4, 9], pytest.approx(8.0 / 3.0, abs=1e-9), id="avedev"),
        pytest.param("=GEOMEAN(A1:A3)", [2, 8, 4], pytest.approx(4.0, abs=1e-9), id="geomean"),
        pytest.param("=HARMEAN(A1:A3)", [2, 4, 1], pytest.approx(3 / (1 / 2.0 + 1 / 4.0 + 1 / 1.0), abs=1e-9), id="harmean"),
        pytest.param("=NPV(0.1; A1:A3)", [100, 200, 300], pytest.approx(100 / 1.1 + 200 / 1.21 + 300 / 1.331, abs=1e-9), id="npv"),
        pytest.param("=IRR(A1:A3)", [-100, 110, 0], pytest.approx(0.1, abs=1e-7), id="irr"),
        # Stats, regression, trig
        pytest.param("=DEVSQ(A1:A3)", [1.0, 3.0, 5.0], 8.0, id="devsq"),
        pytest.param("=KURT(A1:A4)", [1.0, 2.0, 3.0, 4.0], pytest.approx(-1.2, abs=1e-9), id="kurt"),  # Excel/Calc kurtosis of [1,2,3,4] is -1.2
        pytest.param("=SKEW(A1:A3)", [1.0, 2.0, 3.0], pytest.approx(0.0, abs=1e-9), id="skew"),
        pytest.param("=SLOPE(A1:A3; B1:B3)", [[2.0, 4.0, 6.0], [1.0, 2.0, 3.0]], 2.0, id="slope"),
        pytest.param("=INTERCEPT(A1:A3; B1:B3)", [[3.0, 5.0, 7.0], [1.0, 2.0, 3.0]], 1.0, id="intercept"),
        pytest.param("=RSQ(A1:A3; B1:B3)", [[2.0, 4.0, 6.0], [1.0, 2.0, 3.0]], 1.0, id="rsq"),
        pytest.param("=STEYX(A1:A3; B1:B3)", [[2.0, 4.0, 6.0], [1.0, 2.0, 3.0]], 0.0, id="steyx"),
        pytest.param("=ACOT(1)", [], pytest.approx(math.pi / 4, abs=1e-9), id="acot"),
        pytest.param("=ACOTH(2)", [], pytest.approx(0.5 * math.log(3.0), abs=1e-9), id="acoth"),
        pytest.param("=COT(PI()/4)", [], pytest.approx(1.0, abs=1e-9), id="cot"),
        pytest.param("=COTH(1)", [], pytest.approx(1.0 / math.tanh(1.0), abs=1e-9), id="coth"),
        pytest.param("=CSC(PI()/2)", [], pytest.approx(1.0, abs=1e-9), id="csc"),
        pytest.param("=CSCH(1)", [], pytest.approx(1.0 / math.sinh(1.0), abs=1e-9), id="csch"),
        pytest.param("=SEC(0)", [], pytest.approx(1.0, abs=1e-9), id="sec"),
        pytest.param("=SECH(0)", [], pytest.approx(1.0, abs=1e-9), id="sech"),
        # Statistical A, error, engineering, bitwise
        pytest.param("=STDEVA(A1:A3)", [1.0, 2.0, "x"], pytest.approx(1.0, abs=1e-9), id="stdeva"),  # [1, 2, "x"] -> [1, 2, 0]
        pytest.param("=STDEVPA(A1:A3)", [1.0, 2.0, "x"], pytest.approx(0.81649658, abs=1e-7), id="stdevpa"),
        pytest.param("=VARA(A1:A3)", [1.0, 2.0, "x"], pytest.approx(1.0, abs=1e-9), id="vara"),
        pytest.param("=VARPA(A1:A3)", [1.0, 2.0, "x"], pytest.approx(2 / 3.0, abs=1e-9), id="varpa"),  # [1, 2, "x"] -> [1, 2, 0]
        pytest.param("=MAXA(A1:A3)", [-1.0, -2.0, "x"], 0.0, id="maxa"),  # "x" becomes 0.0
        pytest.param("=MINA(A1:A3)", [1.0, 2.0, True], 1.0, id="mina_true"),  # TRUE becomes 1.0
        pytest.param("=MINA(A1:A3)", [1.0, 2.0, False], 0.0, id="mina_false"),  # FALSE becomes 0.0
        pytest.param("=ERF(0.5)", [], pytest.approx(0.520499877, abs=1e-7), id="erf"),
        pytest.param("=ERFC(0.5)", [], pytest.approx(0.479500123, abs=1e-7), id="erfc"),
        pytest.param("=DELTA(5; 5)", [], 1.0, id="delta"),
        pytest.param("=GESTEP(10; 5)", [], 1.0, id="gestep"),
        pytest.param("=SQRTPI(1)", [], pytest.approx(math.sqrt(math.pi), abs=1e-9), id="sqrtpi"),
        pytest.param("=BITAND(6; 3)", [], 2.0, id="bitand"),
        pytest.param("=BITOR(6; 3)", [], 7.0, id="bitor"),
        pytest.param("=BITXOR(6; 3)", [], 5.0, id="bitxor"),
        pytest.param("=BITLSHIFT(1; 3)", [], 8.0, id="bitlshift"),
        pytest.param("=BITRSHIFT(8; 3)", [], 1.0, id="bitrshift"),
        # Group D
        pytest.param("=XIRR(A1:A3, B1:B3)", [[-10000, 2750, 4250], [733042, 733102, 733345]], lambda v: abs(v) > 0, id="xirr"),
        pytest.param("=XNPV(0.1, A1:A3, B1:B3)", [[-10000, 2750, 4250], [733042, 733102, 733345]], lambda v: abs(v) > 0, id="xnpv"),
        pytest.param("=NA()", [], math.isnan, id="na"),
        pytest.param("=AGGREGATE(9, 4, A1:A3)", [1, 2, 3], 6, id="aggregate"),
        pytest.param("=BASE(10, 2)", [], "1010", id="base"),
        pytest.param('=DECIMAL("1010", 2)', [], 10, id="decimal"),
        pytest.param("=MULTINOMIAL(2, 3)", [], 10, id="multinomial"),
        pytest.param("=SERIESSUM(1, 0, 1, A1:A3)", [1, 2, 3], 6, id="seriessum"),
        pytest.param("=FREQUENCY(A1:A5, B1:B2)", [[1, 2, 3, 4, 5], [2, 4]], [[2], [2], [1]], id="frequency"),
        pytest.param("=GROWTH(A1:A3, B1:B3, C1:C2)", [[10, 20, 40], [1, 2, 3], [4, 5]], lambda v: len(v) == 2, id="growth"),
        # Complex
        pytest.param('=COMPLEX(3; 4; "j")', [], "3+4j", id="complex"),
        pytest.param('=IMABS("3+4i")', [], 5.0, id="imabs"),
        pytest.param('=IMAGINARY("3+4i")', [], 4.0, id="imaginary"),
        pytest.param('=IMARGUMENT("0+1i")', [], pytest.approx(math.pi / 2, abs=1e-9), id="imargument"),
        pytest.param('=IMCONJUGATE("3+4i")', [], "3-4i", id="imconjugate"),
        pytest.param('=IMCOS("1+1i")', [], lambda v: "0.83373" in v, id="imcos"),
        pytest.param('=IMDIV("10+10i"; "2")', [], "5+5i", id="imdiv"),
        pytest.param('=IMEXP("1i")', [], lambda v: "0.5403" in v, id="imexp"),
        pytest.param('=IMLN("2.718281828459045")', [], "1", id="imln"),
        pytest.param('=IMLOG10("100")', [], "2", id="imlog10"),
        pytest.param('=IMLOG2("8")', [], "3", id="imlog2"),
        pytest.param('=IMPOWER("2"; 3)', [], "8", id="impower"),
        pytest.param('=IMPRODUCT("2+2i"; "2-2i")', [], "8", id="improduct"),
        pytest.param('=IMREAL("3+4i")', [], 3.0, id="imreal"),
        pytest.param('=IMSIN("1i")', [], lambda v: "1.1752" in v, id="imsin"),
        # Group E matrix
        pytest.param("=MDETERM(A1:B2)", [[[1, 2], [3, 4]]], pytest.approx(-2.0, abs=1e-9), id="mdeterm"),
        pytest.param("=MINVERSE(A1:B2)", [[[1, 2], [3, 4]]], lambda v: abs(v[0][0] - (-2.0)) < 1e-9, id="minverse"),
        pytest.param("=MMULT(A1:B2; C1:D2)", [[[1, 2], [3, 4]], [[2, 0], [1, 2]]], lambda v: v[0][0] == 4.0, id="mmult"),
        pytest.param("=MTRANS(A1:B2)", [[[1, 2], [3, 4]]], lambda v: v[0][1] == 3.0, id="mtrans"),
        pytest.param("=MUNIT(2)", [], lambda v: v[0][0] == 1.0 and v[0][1] == 0.0, id="munit"),
        # Group F distributions
        pytest.param("=EXPONDIST(1.5; 2; 1)", [], pytest.approx(0.9502129316, abs=1e-6), id="expondist_cdf"),
        pytest.param("=EXPONDIST(1.5; 2; 0)", [], pytest.approx(0.0995741367, abs=1e-6), id="expondist_pdf"),
        pytest.param("=FDIST(1.5; 2; 3)", [], pytest.approx(0.3535533906, abs=1e-6), id="fdist"),
        pytest.param("=FINV(0.3535533906; 2; 3)", [], pytest.approx(1.5, abs=1e-6), id="finv"),
        pytest.param("=FISHER(0.5)", [], pytest.approx(0.5493061443, abs=1e-6), id="fisher"),
        pytest.param("=FISHERINV(0.5493061443)", [], pytest.approx(0.5, abs=1e-6), id="fisherinv"),
        pytest.param("=GAMMA(1.5)", [], pytest.approx(0.8862269255, abs=1e-6), id="gamma"),
        pytest.param("=GAMMADIST(1.5; 2; 3; 1)", [], pytest.approx(0.0902040104, abs=1e-6), id="gammadist"),
        pytest.param("=GAMMAINV(0.0902040104; 2; 3)", [], pytest.approx(1.5, abs=1e-6), id="gammainv"),
        pytest.param("=GAMMALN(1.5)", [], pytest.approx(-0.1207822376, abs=1e-6), id="gammaln"),
        pytest.param("=GAUSS(1.5)", [], pytest.approx(0.4331927987, abs=1e-6), id="gauss"),
        pytest.param("=HYPGEOMDIST(1; 3; 4; 10)", [], pytest.approx(0.5, abs=1e-6), id="hypgeomdist"),
        pytest.param("=LOGINV(0.2975321419; 2; 3)", [], pytest.approx(1.5, abs=1e-6), id="loginv"),
        pytest.param("=LOGNORMDIST(1.5; 2; 3; 1)", [], pytest.approx(0.2975321419, abs=1e-6), id="lognormdist"),
        pytest.param("=NEGBINOMDIST(5; 10; 0.5)", [], pytest.approx(0.0610961914, abs=1e-6), id="negbinomdist"),
        pytest.param("=NORMDIST(1.5; 2; 3; 1)", [], pytest.approx(0.4338161674, abs=1e-6), id="normdist"),
        # Group B financial
        pytest.param("=DOLLARDE(1.02; 16)", [], pytest.approx(1.125, abs=1e-9), id="dollarde"),
        pytest.param("=DOLLARFR(1.125; 16)", [], pytest.approx(1.02, abs=1e-9), id="dollarfr"),
        pytest.param("=COM.SUN.STAR.SHEET.ADDIN.ANALYSIS.GETDURATION(45292; 47118; 0.08; 0.09; 2; 1)", [], pytest.approx(4.196131, abs=1e-4), id="duration"),
        pytest.param("=EFFECTIVE(0.0525; 4)", [], pytest.approx(0.053542667, abs=1e-5), id="effect"),
        pytest.param("=FVSCHEDULE(10000; A1:A3)", [0.09, 0.11, 0.1], pytest.approx(13308.9, abs=1e-5), id="fvschedule"),
        pytest.param("=INTRATE(45292; 47118; 100000; 105000; 2)", [], pytest.approx(0.0098576, abs=1e-5), id="intrate"),
        pytest.param("=IPMT(0.08/12; 1; 36; 8000)", [], pytest.approx(-53.33333333, abs=1e-5), id="ipmt"),
        pytest.param("=ISPMT(0.08/12; 1; 36; 8000)", [], pytest.approx(-51.8518518, abs=1e-5), id="ispmt"),
        pytest.param("=MDURATION(45292; 47118; 0.08; 0.09; 2; 1)", [], pytest.approx(4.0154364, abs=1e-4), id="mduration"),
        pytest.param("=MIRR(A1:A4; 0.1; 0.12)", [-120000, 39000, 30000, 21000], pytest.approx(-0.048044655249, abs=1e-3), id="mirr"),
        pytest.param("=NOMINAL(0.053543; 4)", [], pytest.approx(0.0525, abs=1e-4), id="nominal"),
        pytest.param("=NPER(0.12/12; -100; -1000; 10000)", [], pytest.approx(60.0821229, abs=1e-5), id="nper"),
        pytest.param("=ODDFPRICE(45292; 47118; 45000; 45500; 0.08; 0.09; 100; 2; 1)", [], pytest.approx(93.483446, abs=1e-4), id="oddfprice"),
        pytest.param("=ODDFYIELD(45292; 47118; 45000; 45500; 0.08; 95; 100; 2; 1)", [], pytest.approx(0.092309, abs=1e-4), id="oddfyield"),
        pytest.param("=ODDLPRICE(45292; 47118; 45000; 0.08; 0.09; 100; 2; 1)", [], pytest.approx(94.5685732, abs=1e-4), id="oddlprice"),
        pytest.param("=DURATION(0.025; 2000; 2200)", [], pytest.approx(math.log(2200 / 2000) / math.log1p(0.025)), id="pduration_api"),
        pytest.param("=PPMT(0.1/12; 1; 24; 2000)", [], pytest.approx(-75.62, abs=1e-2), id="ppmt"),
        pytest.param("=RATE(48; -200; 8000)", [], pytest.approx(0.007701472488, rel=1e-5), id="rate"),
        pytest.param("=ZGZ(8; 10000; 11000)", [], pytest.approx((11000 / 10000) ** (1.0 / 8.0) - 1.0), id="rri_api"),
        pytest.param("=SLN(30000; 7500; 10)", [], pytest.approx(2250.0), id="sln"),
        pytest.param("=SYD(30000; 7500; 10; 1)", [], pytest.approx(4090.909090909091), id="syd"),
        # P2 & logical/trig/date/lookup
        pytest.param("=CONCAT(A1:B1)", [["foo", "bar"]], "foobar", id="concat"),
        pytest.param("=LEFT(A1;2)", "hello", "he", id="left"),
        pytest.param("=LEN(A1)", "hello", 5, id="len"),
        pytest.param("=TODAY()", [], lambda val: val == dt.date.today().toordinal() - 693594, id="today"),  # the run may cross midnight
        pytest.param("=STDEV(A1:A10)", [1.0, 2.0, 3.0], pytest.approx(1.0, abs=1e-9), id="stdev"),
        pytest.param("=VLOOKUP(A1;B1:C10;2;0)", [2, [[1, 10], [2, 20]]], 20, id="vlookup"),
        # IFERROR(A1;...) of a bare reference stays native; a computed NaN still reaches it.
        pytest.param("=IFERROR(A1*1; 0)", float("nan"), 0, id="iferror_nan"),
        pytest.param("=IFNA(A1*1; 1)", calc.na(), 1, id="ifna_na"),
        pytest.param('=SWITCH(A1; 1; "one"; 2; "two"; "other")', 2, "two", id="switch"),
        pytest.param("=ASIN(A1)", 1.0, pytest.approx(math.pi / 2, abs=1e-9), id="asin"),
        pytest.param("=ATAN2(A1; B1)", [1.0, 1.0], pytest.approx(math.pi / 4, abs=1e-9), id="atan2"),
        pytest.param("=GCD(A1; B1)", [12, 8], 4, id="gcd"),
        pytest.param("=DATE(2023; 10; 5)", [], dt.date(2023, 10, 5).toordinal() - 693594, id="date"),
        pytest.param("=HOUR(A1)", 0.5, 12, id="hour"),
        pytest.param("=ROW(C10:C20)", [], lambda v: v.ravel().tolist() == list(range(10, 21)), id="row_range"),
        pytest.param("=ROWS(A1:B10)", [], 10, id="rows"),
        pytest.param("=ROWS(A:B)", [], 1048576, id="rows-whole-columns"),
        pytest.param("=COLUMNS(Data.A:XFD)", [], 16384, id="columns-whole-sheet"),
        pytest.param("=COLUMNS($2:$3)", [], 16384, id="columns-whole-rows"),
        pytest.param("=COLUMNS(A1:B10)", [], 2, id="columns"),
        # Financial group A & distributions & stats
        pytest.param("=ACCRINT(A1, B1, C1, 0.05, 100, 2)", [45000, 45100, 45200], pytest.approx(2.722222, abs=1e-4), id="accrint"),
        pytest.param("=DB(10000, 1000, 5, 1)", [], pytest.approx(3690.0, abs=1e-4), id="db"),
        pytest.param("=NORMINV(0.5; 0; 1)", [], pytest.approx(0.0, abs=1e-6), id="norminv"),
        pytest.param("=NORMSDIST(1)", [], pytest.approx(0.8413447, abs=1e-6), id="normsdist"),
        pytest.param("=NORMSINV(0.5)", [], pytest.approx(0.0, abs=1e-6), id="normsinv"),
        pytest.param("=PERMUT(5; 2)", [], 20.0, id="permut"),
        pytest.param("=POISSON(2; 2; 0)", [], pytest.approx(0.2706706, abs=1e-6), id="poisson"),
        pytest.param("=POISSON(2; 3)", [], pytest.approx(0.4231901, abs=1e-6), id="poisson_two_args_cumulative"),
        pytest.param("=STANDARDIZE(42; 40; 1.5)", [], pytest.approx(1.3333333, abs=1e-6), id="standardize"),
        pytest.param("=TDIST(1.96; 60; 2)", [], pytest.approx(0.0546449, abs=1e-6), id="tdist"),
        pytest.param("=TINV(0.05; 60)", [], pytest.approx(2.0002978, abs=1e-6), id="tinv"),
        pytest.param("=WEIBULL(105; 20; 100; 1)", [], pytest.approx(0.9295814, abs=1e-6), id="weibull"),
        pytest.param("=PEARSON(A1:A10; B1:B10)", [[1, 2, 3], [2, 4, 6]], pytest.approx(1.0, abs=1e-6), id="pearson"),
        pytest.param("=PERCENTRANK(A1:A10; 3)", [1, 2, 3, 4, 5], pytest.approx(0.5, abs=1e-6), id="percentrank"),
        pytest.param("=PROB(A1:A10; B1:B10; 1; 2)", [[1, 2, 3], [0.2, 0.5, 0.3]], pytest.approx(0.7, abs=1e-6), id="prob"),
        pytest.param("=TTEST(A1:A10; B1:B10; 2; 1)", [[1, 2, 3], [1, 2, 4]], pytest.approx(0.4226497, abs=1e-6), id="ttest"),
        pytest.param("=ZTEST(A1:A10; 3)", [1, 2, 3, 4, 5], pytest.approx(0.5, abs=1e-6), id="ztest"),
        pytest.param("=ASC(A1)", "ＡＢＣ", "ABC", id="asc"),
        # Group H & I
        pytest.param("=CLEAN(A1)", "a\x00b", "ab", id="clean"),
        pytest.param("=DOLLAR(A1; 2)", 1234.5, "$1,234.50", id="dollar"),
        pytest.param("=ENCODEURL(A1)", "a b", "a%20b", id="encodeurl"),
        pytest.param("=FIXED(A1; 2; TRUE)", 1234.5, "1234.50", id="fixed"),
        pytest.param("=JIS(A1)", "ABC", "ＡＢＣ", id="jis"),
        pytest.param('=NUMBERVALUE(A1; "."; ",")', "1,234.5", 1234.5, id="numbervalue"),
        pytest.param("=T(A1)", "hi", "hi", id="t_text"),
        pytest.param('=TEXTAFTER(A1; "-")', "a-b", "b", id="textafter"),
        pytest.param('=TEXTBEFORE(A1; "-")', "a-b", "a", id="textbefore"),
        pytest.param('=TEXTSPLIT(A1; "-")', "a-b", [["a", "b"]], id="textsplit"),
        pytest.param("=UNICHAR(A1)", 65, "A", id="unichar"),
        pytest.param("=UNICODE(A1)", "A", 65.0, id="unicode"),
        pytest.param("=BESSELI(A1; B1)", [1.5, 1], pytest.approx(0.9816664, abs=1e-6), id="besseli"),
        pytest.param("=BESSELJ(A1; B1)", [1.5, 1], pytest.approx(0.5579365, abs=1e-6), id="besselj"),
        pytest.param("=BESSELK(A1; B1)", [1.5, 1], pytest.approx(0.2773878, abs=1e-6), id="besselk"),
        pytest.param("=BESSELY(A1; B1)", [1.5, 1], pytest.approx(-0.4123086, abs=1e-6), id="bessely"),
        pytest.param('=EUROCONVERT(A1; "ATS"; "EUR")', 100, pytest.approx(7.27, abs=1e-4), id="euroconvert"),
        pytest.param("=IMCOSH(A1)", "1+0i", lambda v: complex(v.replace("i", "j")) == pytest.approx(cmath.cosh(1), abs=1e-6), id="imcosh"),
        pytest.param("=IMCOT(A1)", "1+0i", lambda v: complex(v.replace("i", "j")) == pytest.approx(1 / cmath.tan(1), abs=1e-6), id="imcot"),
        pytest.param("=IMCSC(A1)", "1+0i", lambda v: complex(v.replace("i", "j")) == pytest.approx(1 / cmath.sin(1), abs=1e-6), id="imcsc"),
        pytest.param("=IMCSCH(A1)", "1+0i", lambda v: complex(v.replace("i", "j")) == pytest.approx(1 / cmath.sinh(1), abs=1e-6), id="imcsch"),
        pytest.param("=IMSEC(A1)", "1+0i", lambda v: complex(v.replace("i", "j")) == pytest.approx(1 / cmath.cos(1), abs=1e-6), id="imsec"),
        pytest.param("=IMSECH(A1)", "1+0i", lambda v: complex(v.replace("i", "j")) == pytest.approx(1 / cmath.cosh(1), abs=1e-6), id="imsech"),
        pytest.param("=IMSINH(A1)", "1+0i", lambda v: complex(v.replace("i", "j")) == pytest.approx(cmath.sinh(1), abs=1e-6), id="imsinh"),
        pytest.param("=IMSQRT(A1)", "4", "2", id="imsqrt"),
        pytest.param("=IMSUB(A1; B1)", ["3+4i", "1+2i"], "2+2i", id="imsub"),
        pytest.param("=IMSUM(A1; B1)", ["3+4i", "1+2i"], "4+6i", id="imsum"),
        pytest.param("=IMTAN(A1)", "1+0i", lambda v: complex(v.replace("i", "j")) == pytest.approx(cmath.tan(1), abs=1e-6), id="imtan"),
        pytest.param("=IMTANH(A1)", "1+0i", lambda v: complex(v.replace("i", "j")) == pytest.approx(cmath.tanh(1), abs=1e-6), id="imtanh"),
    ],
)
def test_translate_and_exec_functions(formula, data, expected):
    res = translate_formula(formula, "A1")
    assert res.ok
    val = exec_result(res, data)
    if isinstance(expected, bool):
        assert val is expected
    elif callable(expected):
        assert expected(val)
    else:
        assert val == expected


@pytest.mark.parametrize(
    "formula",
    [
        pytest.param("=BAHTTEXT(A1)", id="bahttext"),
        pytest.param("=YIELD(A1, B1, C1, D1, E1, F1)", id="yield"),
        pytest.param("=ISFORMULA(A1)", id="isformula"),
        pytest.param("=ISREF(A1)", id="isref"),
        pytest.param("=AGGREGATE(14, 4, A1:A3, 1)", id="aggregate_unsupported_fn"),
    ],
)
def test_translate_unsupported_group_d_functions(formula):
    res = translate_formula(formula, "A1")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"


@pytest.mark.parametrize(
    "formula, expected_substr",
    [
        pytest.param("=BETADIST(0.5; 2; 3)", "calc.betadist(", id="betadist"),
        pytest.param("=BINOMDIST(2; 10; 0.5; 0)", None, id="binomdist"),
        pytest.param("=CONFIDENCE(0.05; 2.5; 50)", None, id="confidence"),
        pytest.param("=LINEST(A1:A3)", None, id="linest"),
        pytest.param("=LOGEST(A1:A3)", None, id="logest"),
        pytest.param("=TREND(A1:A3)", None, id="trend"),
        pytest.param("=BETAINV(0.5; 2; 3)", "calc.betainv(", id="betainv"),
        pytest.param("=CHIDIST(3; 2)", None, id="chidist"),
        pytest.param("=CHIINV(0.5; 2)", None, id="chiinv"),
        pytest.param("=CRITBINOM(10; 0.5; 0.5)", None, id="critbinom"),
    ],
)
def test_translate_group_e_emit_only(formula, expected_substr):
    """scipy is optional in the venv; these helpers return NaN without it, so only check that the formula translates and names the helper."""
    res = translate_formula(formula, "A1")
    assert res.ok
    if expected_substr is not None:
        assert expected_substr in res.code


def test_translate_multiple_arguments_aggregates():
    res = translate_formula("=AVERAGE(A1:A3; B1:B3)", "A1")
    assert res.ok
    assert exec_result(res, [[10.0, None, 30.0], [20.0, "x", 40.0]]) == 25.0

    res = translate_formula("=PRODUCT(A1; B1)", "A1")
    assert res.ok
    assert res.code == "calc.product(data[0], data[1])"

    res = translate_formula("=COUNT(A1; B1)", "A1")
    assert res.ok
    assert res.code == "calc.count(data[0], data[1])"


def test_translate_emitter_precedence():
    # Bug 1: parenthesize emitted sub-expressions so operator precedence is preserved.
    # MOD(a+b, c) must not emit a + b % c
    res = translate_formula("=MOD(A1+B1, C1)", "A1")
    assert res.ok
    assert res.code == "((data[0] + data[1]) % calc.num(data[2], 1))"
    # Exec with real values: (10 + 5) % 4 == 3 (whereas 10 + (5 % 4) == 11)
    locs = {"data": [10.0, 5.0, 4.0], "np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 3.0

    # 2*MOD(A1, B1) must compute 2 * (a % b), not (2 * a) % b
    res = translate_formula("=2*MOD(A1, B1)", "A1")
    assert res.ok
    assert res.code == "(2 * (calc.num(data[0], 1) % calc.num(data[1], 1)))"
    locs = {"data": [7.0, 4.0], "np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 6.0  # 2 * (7 % 4) == 6; whereas (2*7) % 4 == 2

    # 1/LOG(A1, 2)
    res = translate_formula("=1/LOG(A1, 2)", "A1")
    assert res.ok
    assert "(1 / (np.log(calc.num(data, 1)) / np.log(2)))" in res.code
    locs = {"data": 8.0, "np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert abs(locs["result"] - (1.0 / 3.0)) < 1e-6

    # 1/ROUNDUP(A1, 1)
    res = translate_formula("=1/ROUNDUP(A1, 1)", "A1")
    assert res.ok
    assert "(1 / " in res.code
    locs = {"data": 1.21, "np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert abs(locs["result"] - (1.0 / 1.3)) < 1e-6

    # 1/POWER(A1, 2)
    res = translate_formula("=1/POWER(A1, 2)", "A1")
    assert res.ok
    assert res.code == "(1 / calc.power_cells(calc.num(data, 1), 2))"
    locs = {"data": 4.0, "np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 1.0 / 16.0

    # 1/QUOTIENT(A1, 2)
    res = translate_formula("=1/QUOTIENT(A1, 2)", "A1")
    assert res.ok
    assert res.code == "(1 / calc.quotient(data, 2))"
    locs = {"data": 10.0, "np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 0.2


def test_translate_function_arity_errors():
    # Bug 2: catch IndexError when a function gets too few args and report UNSUPPORTED_ARITY
    for bad_f in ["=MOD(A1)", "=ABS()", "=IF()", "=DATE(2023, 10)", "=ROUND()", "=SWITCH(A1)"]:
        res = translate_formula(bad_f, "A1")
        assert not res.ok, f"Expected failure for {bad_f}"
        assert res.reason == "UNSUPPORTED_ARITY", f"Expected UNSUPPORTED_ARITY for {bad_f}, got {res.reason}"


def test_translate_row_column():
    # Bug 3: ROW/COLUMN strips $ and sheet prefix; an unparseable cell_addr raises unsupported
    # Absolute reference with $
    res = translate_formula("=ROW($A$5)", "A1")
    assert res.ok
    assert res.code == "5"

    # Cross-sheet range reference with sheet prefix
    res = translate_formula("=ROW(Sheet2.A1:A3)", "A1")
    assert res.ok
    assert res.code == "calc.row_numbers(1, 3)"

    res = translate_formula("=ROW(Sheet2.$A$1:$A$3)", "A1")
    assert res.ok
    assert res.code == "calc.row_numbers(1, 3)"

    # COLUMN with absolute reference
    res = translate_formula("=COLUMN($C$5)", "A1")
    assert res.ok
    assert res.code == "3"

    # COLUMN with cross-sheet range
    res = translate_formula("=COLUMN(Sheet2.B1:D3)", "A1")
    assert res.ok
    assert res.code == "calc.column_numbers(2, 4)"

    # Argless ROW/COLUMN with provided cell_addr
    res = translate_formula("=ROW()", cell_addr="B10")
    assert res.ok
    assert res.code == "10"

    res = translate_formula("=COLUMN()", cell_addr="B10")
    assert res.ok
    assert res.code == "2"

    # Argless ROW/COLUMN with unparseable cell_addr fails as unsupported
    res = translate_formula("=ROW()", "ZZ")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"

    res = translate_formula("=COLUMN()", "ZZ")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"

    # Non-range argument fails as unsupported
    res = translate_formula("=ROW(123)", "A1")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"

    res = translate_formula("=ROW(\"abc\")", "A1")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"


def test_translate_if_two_arguments():
    # Bug 4: IF with 2 arguments (no else branch) emits False for the missing else branch
    res = translate_formula("=IF(A1>0, B1)", "A1")
    assert res.ok
    assert res.code == "(data[1] if (data[0] > 0) else False)"

    locs = {"data": [5.0, 42.0], "np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 42.0

    locs = {"data": [-1.0, 42.0], "np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert locs["result"] is False


def test_translate_scientific_notation():
    # Bug 5: scientific notation with signed exponents
    res = translate_formula("=0.5E+3", "A1")
    assert res.ok
    assert res.code == "500"

    res = translate_formula("=10E+3", "A1")
    assert res.ok
    assert res.code == "10000"

    res = translate_formula("=1.E+3", "A1")
    assert res.ok
    assert res.code == "1000"

    res = translate_formula("=12e-3", "A1")
    assert res.ok
    assert res.code == "0.012"


def test_translate_postfix_percent():
    # Bug 6: Postfix % must bind with Excel precedence (tighter than ^ and * /)
    # -50% -> ((-50) / 100)
    res = translate_formula("=-50%", "A1")
    assert res.ok
    assert res.code == "((-50) / 100)"
    locs = {"np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == -0.5

    # 2^50% folds 50% to 0.5, giving 2 ** 0.5 = sqrt(2) (not (2^50)/100).
    res = translate_formula("=2^50%", "A1")
    assert res.ok
    assert res.code == "(2 ** 0.5)"
    locs = {"np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert abs(locs["result"] - math.sqrt(2)) < 1e-6

    # 2*50% folds 50% to 0.5, giving 2 * 0.5 = 1.0.
    res = translate_formula("=2*50%", "A1")
    assert res.ok
    assert res.code == "(2 * 0.5)"
    locs = {"np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 1.0

    # Cell reference with percent: A1%
    res = translate_formula("=A1%", "A1")
    assert res.ok
    assert res.code == "(data / 100)"
    locs = {"data": 25.0, "np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 0.25

    # Compound expression with percent: (A1+B1)%
    res = translate_formula("=(A1+B1)%", "A1")
    assert res.ok
    assert res.code == "((data[0] + data[1]) / 100)"
    locs = {"data": [20.0, 30.0], "np": np, "calc": calc}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == 0.5


def test_translate_quoted_sheet_names():
    # Bug 7: keep quotes and casing on quoted sheet names ('My Sheet'!A1)
    from plugin.calc.spreadsheet_import.emit import emit_py_formula

    res = translate_formula("='My Sheet'!A1", "A1")
    assert res.ok
    assert res.data_ranges == ["'My Sheet'!A1"]
    py_f = emit_py_formula(res.code, res.data_ranges)
    assert "'My Sheet'.A1" in py_f

    res = translate_formula("='My Sheet'.A1", "A1")
    assert res.ok
    assert res.data_ranges == ["'My Sheet'.A1"]
    py_f = emit_py_formula(res.code, res.data_ranges)
    assert "'My Sheet'.A1" in py_f


def _iter_function_emitter_samples() -> Iterator[tuple[str, list[str], str]]:
    """Yield ``(fn_name, args, code)`` for each accepted arity in 0..10 of every FUNCTION_EMITTERS row."""
    for fn_name, emitter in FUNCTION_EMITTERS.items():
        accepted = 0
        for count in range(11):
            args = [str(i + 1) for i in range(count)]
            try:
                code = emitter(args)
            except TranslationError:
                continue
            accepted += 1
            yield fn_name, args, code
        assert accepted > 0, f"{fn_name} accepted no argument count in 0..10"


def test_calc_helper_name_and_arity_contracts():
    """Verify that every calc.* helper emitted by the translate table is in HELPER_NAMES with valid arity."""
    import plugin.scripting.venv.calc_functions as vcf

    checked: set[str] = set()
    for fn_name, args, code in _iter_function_emitter_samples():
        for helper in re.findall(r"\bcalc\.(\w+)\(", code):
            assert helper in vcf.HELPER_NAMES, f"calc.{helper} (from {fn_name} with {len(args)} args) not in HELPER_NAMES"
            checked.add(helper)
            if code == f"calc.{helper}({', '.join(args)})":
                inspect.signature(getattr(vcf, helper)).bind(*args)

    assert {"py_str", "iferror", "ifna", "fmt", "poisson", "na", "aggregate"} <= checked


def _free_names(code: str) -> set[str]:
    """Return free names in expression *code*, using Python's symtable to resolve scopes."""
    names: set[str] = set()

    def walk(table: symtable.SymbolTable) -> None:
        for sym in table.get_symbols():
            if sym.is_global() and not sym.is_assigned():
                names.add(sym.get_name())
        for child in table.get_children():
            walk(child)

    walk(symtable.symtable(code, "<formula>", "eval"))
    return names


def _sandbox_name_violations(
    code: str,
    allowed_names: frozenset[str],
    state: Mapping[Any, Any],
) -> list[str]:
    """Return violations when *code* references a name or module attribute absent from the =PY() sandbox."""
    free = _free_names(code)
    violations = [f"name {name!r}" for name in sorted(free - allowed_names)]
    seen_attrs: set[str] = set()
    for node in ast.walk(ast.parse(code, mode="eval")):
        if not isinstance(node, ast.Attribute):
            continue
        chain: list[str] = []
        cur: ast.AST = node
        while isinstance(cur, ast.Attribute):
            chain.append(cur.attr)
            cur = cur.value
        if not isinstance(cur, ast.Name) or cur.id not in free:
            continue
        obj = state.get(cur.id)
        if not isinstance(obj, types.ModuleType):
            continue
        path = cur.id
        for attr in reversed(chain):
            path = f"{path}.{attr}"
            try:
                obj = getattr(obj, attr)
            except AttributeError:
                if path not in seen_attrs:
                    seen_attrs.add(path)
                    violations.append(f"attribute {path!r}")
                break
    return violations


def test_emitted_formulas_use_only_sandbox_names():
    """Verify every translator emitter references only names exposed in the default =PY() sandbox.

    Other tests in this file exec emitted code with full Python builtins, so names the sandbox
    omits (such as bare ``object``, fixed in #4671) pass them and only fail in LibreOffice.
    Deriving the allowed set from a fresh CellNamespace catches missing builtins and module
    helpers here.
    """
    ns = CellNamespace.fresh(build_sandbox_policy())
    ns.bind(code="", data=None)
    executor = ns.executor
    allowed_names = frozenset(
        {k for k in executor.state if isinstance(k, str) and not k.startswith("_")}
        | set(executor.static_tools)
        | set(executor.custom_tools)
        | set(ERRORS)
    )

    # Confirm the checker rejects both a non-sandbox builtin and a missing module helper.
    assert _sandbox_name_violations(
        "np.asarray(calc.trimrange(data, 2, 2), dtype=object)", allowed_names, executor.state
    ) == ["name 'object'"]
    assert _sandbox_name_violations(
        "calc.no_such_helper(data)", allowed_names, executor.state
    ) == ["attribute 'calc.no_such_helper'"]

    violations: list[str] = []
    for fn_name, args, code in _iter_function_emitter_samples():
        for issue in _sandbox_name_violations(code, allowed_names, executor.state):
            violations.append(f"{fn_name}({len(args)}): {issue} in {code!r}")

    # Hand-maintained formulas for codegen paths outside FUNCTION_EMITTERS (trim references,
    # ROW/COLUMN/ROWS/COLUMNS, operators, function wrappers, search_mode). Any new calc.* helper
    # or builtin emitted outside FUNCTION_EMITTERS needs a formula here, because the emitter loop
    # cannot reach it.
    formula_cases: tuple[tuple[str, str, str], ...] = (
        ("=ROW()", "B5", ""),
        ("=COLUMN()", "B5", ""),
        ("=ROW(A1)", "B5", ""),
        ("=ROW(A1:A3)", "B5", ""),
        ("=COLUMN(A1:C1)", "B5", ""),
        ("=ROWS(A1:A3)", "B5", ""),
        ("=ROWS(A1:.A3)", "B5", ""),
        ("=COLUMNS(A1:C1)", "B5", ""),
        ("=COLUMNS(A1:.C1)", "B5", ""),
        ("=A1:.A10", "B1", ""),
        ("=AVERAGE(A1:.A10)", "B1", ""),
        ("=VSTACK(A1:.A5;B1:B5)", "C1", ""),
        ("=-A1+B1*2/3-50%", "C1", ""),
        ("=A1^2", "C1", ""),
        ("=A1:A3^2", "C1", ""),
        ("=SUM(A1:A3+1)", "C1", ""),
        ("=--(A1>0)", "C1", ""),
        ("=A1=B1", "C1", ""),
        ("=A1<>B1", "C1", ""),
        ("=SUM((A1:A3<>1)*(A1:A3<2)*(A1:A3<=3)*(A1:A3>4)*(A1:A3>=5))", "C1", ""),
        ('=IF(A1="";1;0)', "C1", ""),
        ('=A1:A3="#N/A"', "C1", ""),
        ("=(1>0)&A1", "C1", ""),
        ("=IF(ISBLANK(A1);1;0)", "C1", ""),
        ("=ABS(A1)", "C1", ""),
        ('=ABS(IF(A1>0;"1";"2"))', "C1", ""),
        ("=IF(A1;1;2)", "C1", ""),
        ('=TYPE("#N/A")', "C1", ""),
        ('=SUM(IF(A1>0;"#N/A";0))', "C1", ""),
        ('=CONCAT("#N/A";"x")', "C1", ""),
        ("=SUM(INDEX(A1:A3;1);B1)", "C1", ""),
        ("=SUM(IF(A1>0;1;2);B1)", "C1", ""),
        ("=SUM(IF(A1>0;1;2))", "C1", ""),
        ("=SUM(TRUE())", "C1", ""),
        ("=COUNT(1/0;2)", "C1", ""),
        ("=SUMXMY2(A1:A3;B1:B3)", "C1", ""),
        ("=SUMXMY2(INDEX(A1:A3;1);B1)", "C1", ""),
        ("=LEFT(TRUE();2)", "C1", ""),
        ("=IFERROR(5;1/0)", "C1", ""),
        ("=CHOOSE(1;2;1/0)", "C1", ""),
        ("=SUMPRODUCT(ISNUMBER(A1:A3))", "C1", ""),
        ("=ISERROR(1/0)", "C1", ""),
        ('=ISNA("#N/A")', "C1", ""),
        ("=IF(AND(A1;B1);1;0)", "C1", ""),
        ("=VLOOKUP(A1;B1:C5;2;0)", "D1", "regex"),
    )
    for formula, cell, search_mode in formula_cases:
        res = translate_formula(formula, cell, search_mode=search_mode)
        assert res.ok and res.code is not None, f"{formula} failed to translate: {res.reason}"
        for issue in _sandbox_name_violations(res.code, allowed_names, executor.state):
            violations.append(f"{formula}: {issue} in {res.code!r}")

    assert violations == [], "\n".join(violations)


def test_translate_value_text_argument():
    res = translate_formula("=VALUE(A1)", "A1")
    assert res.ok
    assert exec_result(res, "3.5") == 3.5


def test_translate_date_text_arguments():
    res = translate_formula('=DATE("2023";"10";"5")', "A1")
    assert res.ok
    assert exec_result(res, []) == float(dt.date(2023, 10, 5).toordinal() - 693594)


def test_translate_mid_and_left_cell_valued_counts():
    res_mid = translate_formula("=MID(A1;B1;C1)", "A1")
    assert res_mid.ok
    # Multiple cell references are passed as a list of arguments matching data[i]
    locs = {"data": cell_data(res_mid, {"A1": "abcdef", "B1": 2, "C1": 3}), "np": np, "calc": calc, "math": math, "dt": dt}
    exec(f"result = {res_mid.code}", locs)
    assert locs["result"] == "bcd"

    res_left = translate_formula("=LEFT(A1;B1)", "A1")
    assert res_left.ok
    locs = {"data": cell_data(res_left, {"A1": "abcdef", "B1": 2}), "np": np, "calc": calc, "math": math, "dt": dt}
    exec(f"result = {res_left.code}", locs)
    assert locs["result"] == "ab"


def test_translate_left_negative_count_is_err502():
    res = translate_formula("=LEFT(A1;-3.7)", "A1")
    assert res.ok
    assert nan_error_code(exec_result(res, "abcdef")) == 502


def test_translate_left_mid_date_propagate_nan():
    for formula, data in [
        ("=LEFT(A1;B1)", ["abcdef", float("nan")]),
        ("=LEFT(A1;2)", float("nan")),
        ("=MID(A1;B1;C1)", ["abcdef", float("nan"), 2]),
        ("=MID(A1;B1;C1)", ["abcdef", 2, float("nan")]),
        ("=DATE(A1;B1;C1)", [float("nan"), 10, 5]),
        ("=DATE(A1;B1;C1)", [2023, float("nan"), 5]),
        ("=DATE(A1;B1;C1)", [2023, 10, float("nan")]),
    ]:
        res = translate_formula(formula, "A1")
        assert res.ok
        assert math.isnan(exec_result(res, data)), formula


def test_translate_does_not_rewrite_text_literals():
    res_t = translate_formula('=T("int(x)")', "A1")
    assert res_t.ok
    assert exec_result(res_t, []) == "int(x)"

    res_concat = translate_formula('=LOWER(A1)&"float(z)"', "A1")
    assert res_concat.ok
    assert exec_result(res_concat, "a") == "afloat(z)"


def test_translate_rounding_calc_parity():
    res = translate_formula("=ROUND(2.5;0)", "A1")
    assert res.ok
    assert exec_result(res, []) == 3

    res = translate_formula("=ROUND(-2.5;0)", "A1")
    assert res.ok
    assert exec_result(res, []) == -3

    res = translate_formula("=ROUND(2.4;0)", "A1")
    assert res.ok
    assert exec_result(res, []) == 2

    res = translate_formula("=ROUND(1234.5;-2)", "A1")
    assert res.ok
    assert exec_result(res, []) == 1200

    res = translate_formula("=ROUNDUP(-1.23;1)", "A1")
    assert res.ok
    assert exec_result(res, []) == -1.3

    res = translate_formula("=ROUNDUP(1.23;1)", "A1")
    assert res.ok
    assert exec_result(res, []) == 1.3

    res = translate_formula("=ROUNDDOWN(-1.23;1)", "A1")
    assert res.ok
    assert exec_result(res, []) == -1.2

    res = translate_formula("=ROUNDDOWN(1.23;1)", "A1")
    assert res.ok
    assert exec_result(res, []) == 1.2


def test_translate_reports_has_function():
    no_fn = translate_formula("=A1*2", "A1")
    assert no_fn.ok and no_fn.has_function is False

    err_no_fn = translate_formula("=1+#N/A", "A1")
    assert not err_no_fn.ok and err_no_fn.has_function is False

    with_fn = translate_formula("=ABS(A1)", "A1")
    assert with_fn.ok and with_fn.has_function is True

    unsupported = translate_formula('=SUM("3";A1:A3)', "A1")
    assert not unsupported.ok
    assert unsupported.reason == "UNSUPPORTED_FUNCTION"
    assert unsupported.has_function is True

    bad_syntax = translate_formula("=INVALID(++", "A1")
    assert not bad_syntax.ok and bad_syntax.has_function is None


def test_translate_functions_only_skips_function_free_codegen():
    no_fn = translate_formula("=A1*2", "A1", functions_only=True)
    assert no_fn.ok is False
    assert no_fn.code is None
    assert no_fn.reason is None
    assert no_fn.has_function is False

    with_fn = translate_formula("=ABS(A1)", "A1", functions_only=True)
    assert with_fn.ok is True
    assert with_fn.code == "np.abs(calc.num(data, 1))"
    assert with_fn.has_function is True


def test_translate_now_keeps_time_of_day():
    res = translate_formula("=NOW()", "A1")
    assert res.ok and res.code is not None
    expected = (dt.datetime.now() - dt.datetime(1899, 12, 30)) / dt.timedelta(days=1)
    ns: dict[str, object] = {"np": np, "dt": dt, "calc": calc}
    exec(f"result = {res.code}", ns)
    actual = float(ns["result"])  # type: ignore[arg-type]
    assert abs(actual - expected) < 2.0 / 86400.0
    if expected % 1 != 0:
        assert actual % 1 != 0


def test_translate_today_and_now_follow_doc_null_date():
    today_res = translate_formula("=TODAY()", "A1")
    now_res = translate_formula("=NOW()", "A1")
    assert today_res.ok and today_res.code is not None
    assert now_res.ok and now_res.code is not None
    token = set_doc_settings(DocSettings(null_date=(1904, 1, 1)))
    try:
        today_ns: dict[str, object] = {"np": np, "dt": dt, "calc": calc}
        exec(f"result = {today_res.code}", today_ns)
        assert float(today_ns["result"]) == float(dt.date.today().toordinal() - dt.date(1904, 1, 1).toordinal())  # type: ignore[arg-type]

        expected_now = (dt.datetime.now() - dt.datetime(1904, 1, 1)) / dt.timedelta(days=1)
        now_ns: dict[str, object] = {"np": np, "dt": dt, "calc": calc}
        exec(f"result = {now_res.code}", now_ns)
        assert abs(float(now_ns["result"]) - expected_now) < 2.0 / 86400.0  # type: ignore[arg-type]
    finally:
        reset_doc_settings(token)


def test_translate_match_types():
    def _eval(formula: str, data: object) -> float:
        res = translate_formula(formula, "C1")
        assert res.ok and res.code is not None
        ns: dict[str, object] = {"data": data, "np": np, "calc": calc}
        exec(f"result = {res.code}", ns)
        return float(ns["result"])  # type: ignore[arg-type]

    assert _eval("=MATCH(2.5;A1:A3)", [[1], [2], [3]]) == 2.0
    assert math.isnan(_eval("=MATCH(5;A1:A3;0)", [[1], [2], [3]]))
    assert _eval("=MATCH(2.5;A1:A3;-1)", [[3], [2], [1]]) == 1.0
    assert _eval("=MATCH(A1;B1:B3;0)", [20, [[10], [20], [30]]]) == 2.0

    non_lit = translate_formula("=MATCH(1;A1:A3;B1)", "C1")
    assert non_lit.ok is False
    assert non_lit.reason == "UNSUPPORTED_FUNCTION"


def test_translate_lookup_ifs_switch_miss_is_na():
    def _eval(formula: str, data: object) -> object:
        res = translate_formula(formula, "C1")
        assert res.ok and res.code is not None
        ns: dict[str, object] = {"data": data, "np": np, "calc": calc}
        exec(f"result = {res.code}", ns)
        return ns["result"]

    table = [[1, 10], [2, 20]]
    assert _eval('=IFNA(VLOOKUP(9;A1:B2;2;0);"x")', table) == "x"
    assert _eval('=IFNA(HLOOKUP(9;A1:B2;2;0);"x")', [[1, 2], [10, 20]]) == "x"
    assert _eval('=IFNA(IFS(FALSE;1);"x")', None) == "x"
    assert _eval('=IFNA(SWITCH(A1;1;10);"x")', 3) == "x"
    assert calc.isna(_eval("=VLOOKUP(9;A1:B2;2;0)", table)) is True


@pytest.mark.parametrize(
    ("formula", "cell", "expected"),
    [
        # LibreOffice 26.2. Text matches without case, as in =A1="yes".
        ('=SWITCH(A1;"yes";1;2)', "YES", 1),
        ('=SWITCH(A1;"X";1;"y";2;3)', "x", 1),
        ('=SWITCH(LEFT(A1;1);"y";1;0)', "YES", 1),
        ('=SWITCH(A1;"no";1;2)', "YES", 2),
        # An empty cell is "" and not 0, even when no case is "".
        ('=SWITCH(A1;"";"blank";0;"zero";"other")', None, "blank"),
        ('=SWITCH(A1;0;"zero";"";"blank")', None, "blank"),
        ('=SWITCH(A1;0;"zero";1;"one";"other")', None, "other"),
        ('=SWITCH(A1;"x";1;0;"zero";"other")', None, "other"),
        # The value decides: next to a number, text is read as a number or date; next to text, numbers become text.
        ('=SWITCH(A1;"5";"t";5;"n";"other")', 5.0, "t"),
        ('=SWITCH(A1;5;"n";"5";"t";"other")', "5", "n"),
        ('=SWITCH(A1;1;"one";"other")', "1", "one"),
        ('=SWITCH(LEFT(A1;1);1;"one";2;"two";"other")', "1abc", "one"),
        ('=SWITCH(A1;UPPER("yes");"y";"other")', "yes", "y"),
        ('=SWITCH(A1;"2024-01-15";"launch";"other")', 45306.0, "launch"),
        # Quoted error-spelled text is text, not an error.
        ('=SWITCH(A1;"#N/A";"missing";"ok")', "hello", "ok"),
        ('=SWITCH(A1;"#N/A";"missing";"ok")', "#N/A", "missing"),
        ('=LEN(SWITCH(A1;"#N/A";"abcd";"ok"))', "#N/A", 4.0),
        # TRUE() is the number 1 in Calc, so its text is "1", not "TRUE".
        ('=SWITCH(A1;"x";1;TRUE();2;3)', "TRUE", 3),
        # Numeric SWITCH behavior (empty cell does not match 0, numbers match normally).
        ("=SWITCH(A1;1;10;2;20;0)", 1.0, 10),
        ("=SWITCH(A1;1;10;2;20;0)", 2.0, 20),
        ("=SWITCH(A1;1;10;2;20;0)", None, 0),
    ],
)
def test_switch_compares_like_calc(formula, cell, expected):
    res = translate_formula(formula, "C1")
    assert res.ok and res.code is not None
    # An empty cell arrives as 0, or as None where the formula passes the one-cell range A1:A1.
    data = CalcRange([[cell]]) if res.data_ranges == ["A1:A1"] else 0.0 if cell is None else cell
    ns: dict[str, object] = {"data": data, "np": np, "calc": calc}
    exec(f"result = {res.code}", ns)
    assert ns["result"] == expected


def test_switch_multi_arg_errors_and_ranges():
    def _eval(formula: str, data: object) -> object:
        res = translate_formula(formula, "C1")
        assert res.ok and res.code is not None
        ns: dict[str, object] = {"data": data, "np": np, "calc": calc}
        exec(f"result = {res.code}", ns)
        return ns["result"]

    table = CalcRange([[1.0, 10.0], [2.0, None], [3.0, 30.0]])
    col = CalcRange([[10.0], [None], [30.0]])
    words = CalcRange([["x"], ["b"], ["c"]])

    # Cell-to-cell case-insensitive text, approxEqual floats, and blank cell case as 0.
    assert _eval('=SWITCH(A1;B1;"y";"other")', [CalcRange([["yes"]]), CalcRange([["YES"]])]) == "y"
    assert _eval('=SWITCH(A1+B1;0.3;"y";"other")', [0.1, 0.2]) == "y"
    assert _eval('=SWITCH(A1;B1;"blank-case";"other")', [CalcRange([[0.0]]), CalcRange([[None]])]) == "blank-case"
    assert _eval('=SWITCH(A1;B1;"blank-case";"other")', [CalcRange([[5.0]]), CalcRange([[None]])]) == "other"

    # VLOOKUP empty is the value 0; INDEX empty is "".
    assert _eval('=SWITCH(VLOOKUP(2;A1:B3;2;0);0;"zero";"x";1;"other")', table) == "zero"
    assert _eval('=SWITCH(INDEX(B1:B3;2);0;"zero";"";"blank";"other")', col) == "blank"
    assert _eval('=SWITCH(INDEX(B1:B3;2);"";"blank";0;"zero";"other")', col) == "blank"
    with pytest.raises(ValueError):
        _eval('=SWITCH(VLOOKUP(2;A1:B3;2;0);"";"blank";0;"zero";"other")', table)

    # Non-matching error case is skipped for non-empty text, but surfaces for empty text or empty cell.
    assert _eval('=SWITCH(A1;"x";1;INDEX(D1:D2;9);2;3)', [CalcRange([["hello"]]), CalcRange([[1.0], [2.0]])]) == 3
    with pytest.raises(CalcErrorValue):
        _eval('=SWITCH(A1;"x";1;INDEX(D1:D2;9);2;3)', [CalcRange([[""]]), CalcRange([[1.0], [2.0]])])
    with pytest.raises(CalcErrorValue):
        _eval('=SWITCH(A1;"x";1;INDEX(D1:D2;9);2;3)', [CalcRange([[None]]), CalcRange([[1.0], [2.0]])])

    # Switched error propagates (instead of returning default), so IFERROR catches it.
    keys = CalcRange([[1.0], [2.0], [3.0]])
    vals = CalcRange([["a"], ["b"], ["c"]])
    with pytest.raises(CalcErrorValue):
        _eval('=SWITCH(VLOOKUP(9;A1:B3;2;0);"x";1;"none")', table)
    with pytest.raises(CalcErrorValue):
        _eval('=SWITCH(VLOOKUP(9;A1:B3;2;0);10;1;"none")', table)
    with pytest.raises(CalcErrorValue):
        _eval('=SWITCH(VLOOKUP(2;A1:B3;5;0);"x";1;"none")', table)
    with pytest.raises(CalcErrorValue):
        _eval('=SWITCH(XLOOKUP(9;A1:A3;B1:B3);"x";1;"none")', [keys, vals])
    with pytest.raises(CalcErrorValue):
        _eval('=SWITCH(LOOKUP(0;A1:A3;B1:B3);"x";1;"none")', [keys, vals])
    with pytest.raises(CalcErrorValue):
        _eval('=SWITCH(INDEX(A1:A3;9);"x";1;"none")', words)
    assert _eval('=IFERROR(SWITCH(VLOOKUP(9;A1:B3;2;0);"x";1;"none");"caught")', table) == "caught"
    # Quoted error text from a nested IF stays text when switched on.
    assert _eval('=SWITCH(IF(A1>0;"#N/A";"x");"#N/A";1;2)', 5.0) == 1

    # Number 0 against non-numeric text case raises (#VALUE! in Calc), while nonzero skips it.
    with pytest.raises(ValueError):
        _eval('=SWITCH(A1;"yes";1;"no";2;3)', CalcRange([[0.0]]))
    with pytest.raises(ValueError):
        _eval('=SWITCH(A1;"";"blank";0;"zero";"other")', CalcRange([[0.0]]))
    assert _eval('=SWITCH(A1;"yes";1;"no";2;3)', CalcRange([[5.0]])) == 3

    # Multi-cell range as switched value or case raises rather than silently falling through.
    with pytest.raises(TypeError):
        _eval('=SWITCH(A1:A3;"x";1;3)', words)
    with pytest.raises(TypeError):
        _eval('=SUMPRODUCT(SWITCH(A1:A3;"x";1;3))', words)
    with pytest.raises(TypeError):
        _eval('=SWITCH(A1;B1:B3;"y";"x";1;"other")', [CalcRange([["b"]]), CalcRange([["b"], ["q"], ["c"]])])

    # Named single cell as switched value or case stays native (an empty named cell would arrive as 0).
    named_val = translate_formula('=SWITCH(STATUS;"open";1;"closed";2;0)', "C1", names={"STATUS": "$Sheet1.$A$1"})
    assert named_val.ok is False and named_val.reason == "UNSUPPORTED_FUNCTION"
    named_case = translate_formula('=SWITCH(A1;RATE;"same";"other")', "C1", names={"RATE": "$Sheet1.$B$1"})
    assert named_case.ok is False and named_case.reason == "UNSUPPORTED_FUNCTION"


def test_switch_lazy_cases_error_text_and_compare_token(monkeypatch):
    def _eval(formula: str, data: object = None) -> object:
        res = translate_formula(formula, "C1")
        assert res.ok and res.code is not None
        ns: dict[str, object] = {"data": data, "np": np, "calc": calc}
        exec(f"result = {res.code}", ns)
        return ns["result"]

    # Failing computed case is skipped unless switched value is 0 or "".
    assert _eval('=SWITCH(2;1;"a";1/0;"b";"c")') == "c"
    with pytest.raises(ZeroDivisionError):
        _eval('=SWITCH(0;1;"a";1/0;"b";"c")')
    with pytest.raises(ZeroDivisionError):
        _eval('=SWITCH("";1;"a";1/0;"b";"c")')

    # Out-of-bounds INDEX comparison in a logical-valued case is skipped when value != 0,
    # and keeps #REF! (not #VALUE!) when FALSE(), 0, "", or arithmetic surfaces the error.
    two_cells = CalcRange([[1.0], [2.0]])
    assert _eval('=SWITCH(1;INDEX(A1:A2;9)="x";10;20)', two_cells) == 20
    for ref_formula in (
        '=SWITCH(FALSE();INDEX(A1:A2;9)="x";10;20)',
        '=SWITCH(0;INDEX(A1:A2;9)="x";10;20)',
        '=SWITCH("";INDEX(A1:A2;9)="x";10;20)',
        '=(INDEX(A1:A2;9)="x")+1',
    ):
        with pytest.raises(CalcErrorValue) as ref_exc:
            _eval(ref_formula, two_cells)
        assert ref_exc.value.token == "#REF!"

    # Switched value evaluates once across all cases.
    calls = 0

    def _fixed_randint(_low: object, _high: object) -> int:
        nonlocal calls
        calls += 1
        return 3

    monkeypatch.setattr(np.random, "randint", _fixed_randint)
    assert _eval('=SWITCH(RANDBETWEEN(1;3);1;"a";2;"b";3;"c")') == "c"
    assert calls == 1

    # Error-spelled cell text found by INDEX or VLOOKUP stays text in SWITCH and comparisons.
    na_col = CalcRange([["#N/A"], ["ok"]])
    na_table = CalcRange([[1.0, "#N/A"], [2.0, "ok"]])
    assert _eval('=SWITCH(INDEX(A1:A2;1);"#N/A";1;0)', na_col) == 1
    assert _eval('=SWITCH(VLOOKUP(1;A1:B2;2;0);"#N/A";1;0)', na_table) == 1
    assert _eval('=INDEX(A1:A2;1)="#N/A"', na_col) is True

    # ScSwitch_MS requires at least three arguments.
    two_arg = translate_formula("=SWITCH(A1;1)", "C1")
    assert two_arg.ok is False and two_arg.reason == "UNSUPPORTED_ARITY"


def test_switch_logical_switched_value():
    def _eval(formula: str, data: object) -> object:
        res = translate_formula(formula, "C1")
        assert res.ok and res.code is not None
        ns: dict[str, object] = {"data": data, "np": np, "calc": calc}
        exec(f"result = {res.code}", ns)
        return ns["result"]

    assert _eval('=SWITCH(TRUE();A1>3;"big";"small")', 5.0) == "big"
    assert _eval('=SWITCH(TRUE();A1>3;"big";"small")', 2.0) == "small"
    assert _eval('=SWITCH(A1>3;"TRUE";"yes";"FALSE";"no";"other")', 5.0) == "yes"
    assert _eval('=SWITCH(A1>3;"TRUE";"yes";"FALSE";"no";"other")', 2.0) == "no"
    # Error string from a comparison case in SWITCH(TRUE(); ...) is skipped, not multiplied as a text arg.
    keys = CalcRange([[1.0], [2.0], [3.0]])
    vals = CalcRange([["a"], ["b"], ["c"]])
    assert _eval('=SWITCH(TRUE();XLOOKUP(9;A1:A3;B1:B3)="x";1;A1>0;2;3)', [keys, vals, 5.0]) == 2


def test_translate_omitted_args_and_lookup_helpers():
    # An IF without its branch gives an empty value: the cell shows 0, but a test of it for "" is true.
    for formula in ("=LINEST(A1:A3;;0)", "=IF(A1;;3)", "=IF(A1>5;A1*2;)", "=IFERROR(A1*2;)"):
        res = translate_formula(formula, "C1")
        assert res.ok is False and res.reason == "UNSUPPORTED_ARITY"

    quoted_none = translate_formula('=IF(A1;"None";3)', "C1")
    assert quoted_none.ok is True

    def _eval(formula: str, data: object) -> object:
        res = translate_formula(formula, "C1")
        assert res.ok and res.code is not None
        ns: dict[str, object] = {"data": data, "np": np, "calc": calc}
        exec(f"result = {res.code}", ns)
        return ns["result"]

    table = CalcRange([[1, 10], [2, 20], [3, 30]])
    assert _eval("=VLOOKUP(2.5;A1:B3;2)", table) == 20
    assert _eval("=HLOOKUP(2.5;A1:C2;2)", CalcRange([[1, 2, 3], [10, 20, 30]])) == 20
    assert _eval('=IFNA(INDEX(A1:A2;9);"x")', CalcRange([[1], [2]])) == "#REF!"
    assert _eval('=IFNA(INDEX(A1:A2;MATCH(99;A1:A2;0));"x")', CalcRange([[1], [2]])) == "x"


def test_duration_api_vs_addin_dispatch():
    pd_res = translate_formula("=DURATION(0.025; 2000; 2200)", "B1")
    assert pd_res.ok and pd_res.code == "calc.pduration(0.025, 2000, 2200)"

    addin_res = translate_formula(
        "=COM.SUN.STAR.SHEET.ADDIN.ANALYSIS.GETDURATION(43831; 45657; 0.08; 0.09; 2)",
        "B1",
    )
    assert addin_res.ok and addin_res.code == "calc.duration(43831, 45657, 0.08, 0.09, 2)"

    bare_5 = translate_formula("=DURATION(43831; 45657; 0.08; 0.09; 2)", "B1")
    assert bare_5.ok and bare_5.code == "calc.duration(43831, 45657, 0.08, 0.09, 2)"

    bare_6 = translate_formula("=DURATION(43831; 45657; 0.08; 0.09; 2; 1)", "B1")
    assert bare_6.ok and bare_6.code == "calc.duration(43831, 45657, 0.08, 0.09, 2, 1)"

    bad_bare = translate_formula("=DURATION(43831; 45657; 0.08; 0.09)", "B1")
    assert bad_bare.ok is False and bad_bare.reason == "UNSUPPORTED_ARITY"


def test_effect_plain_and_api_spellings():
    plain = translate_formula("=EFFECT(0.0525; 4)", "A1")
    api = translate_formula("=EFFECTIVE(0.0525; 4)", "A1")
    assert plain.ok and api.ok and plain.code == api.code == "calc.effect(0.0525, 4)"

    addin = translate_formula("=COM.SUN.STAR.SHEET.ADDIN.ANALYSIS.GETEFFECT(0.0525; 4)", "A1")
    assert addin.ok is False and addin.reason == "UNSUPPORTED_FUNCTION"


@pytest.mark.parametrize(
    "new, old",
    [
        ("BINOM.DIST(3;10;0.4;1)", "BINOMDIST(3;10;0.4;1)"),
        ("COVARIANCE.P(A1:A9;B1:B9)", "COVAR(A1:A9;B1:B9)"),
        ("EXPON.DIST(1;2;1)", "EXPONDIST(1;2;1)"),
        ("GAMMA.DIST(1;2;3;1)", "GAMMADIST(1;2;3;1)"),
        ("GAMMA.INV(0.4;2;3)", "GAMMAINV(0.4;2;3)"),
        ("LOGNORM.INV(0.4;2;3)", "LOGINV(0.4;2;3)"),
        ("NORM.DIST(3;2;1.5;1)", "NORMDIST(3;2;1.5;1)"),
        ("PERCENTILE.INC(A1:A9;0.3)", "PERCENTILE(A1:A9;0.3)"),
        ("POISSON.DIST(2;3;1)", "POISSON(2;3;1)"),
        ("STDEV.P(A1:A9)", "STDEVP(A1:A9)"),
        ("_xlfn.STDEV.S(A1:A9)", "STDEV(A1:A9)"),
        ("T.TEST(A1:A9;B1:B9;2;1)", "TTEST(A1:A9;B1:B9;2;1)"),
        ("VAR.P(A1:A9)", "VARP(A1:A9)"),
        ("VAR.S(A1:A9)", "VAR(A1:A9)"),
        ("WEIBULL.DIST(1;2;3;1)", "WEIBULL(1;2;3;1)"),
    ],
)
def test_excel_2010_name_is_the_older_function(new, old):
    renamed = translate_formula(f"={new}", "C1")
    assert renamed.ok and renamed.code == translate_formula(f"={old}", "C1").code


def test_excel_2010_names_without_an_older_twin():
    # LibreOffice 26.8: 0.691462461274013, 0.3520653267643 and 4.1.
    assert exec_result(translate_formula("=NORM.S.DIST(0.5;1)", "C1"), []) == pytest.approx(0.691462461274013)
    assert exec_result(translate_formula("=NORM.S.DIST(0.5;0)", "C1"), []) == pytest.approx(0.3520653267643)
    data = [[1, 2, 4, 7, 3], [5, 3, 9, 8, 4]]
    assert exec_result(translate_formula("=COVARIANCE.S(A1:A5;B1:B5)", "C1"), data) == pytest.approx(4.1)


def test_covariance_skips_pairs_with_text_or_an_empty_cell():
    # LibreOffice 26.8: 3.28 and 4.1, from the five complete pairs.
    data = [["Age", 1, 2, 4, 7, 3, None], ["Pay", 5, 3, 9, 8, 4, 6]]
    assert exec_result(translate_formula("=COVAR(A1:A7;B1:B7)", "C1"), data) == pytest.approx(3.28)
    assert exec_result(translate_formula("=COVARIANCE.S(A1:A7;B1:B7)", "C1"), data) == pytest.approx(4.1)


def test_correl_skips_a_header_row():
    data = [["Age", 1, 2, 4, 7, 3], ["Pay", 5, 3, 9, 8, 4]]
    assert exec_result(translate_formula("=CORREL(A1:A6;B1:B6)", "C1"), data) == pytest.approx(0.688031814737283)


def test_translate_emitters_match_calc_edge_cells():
    assert exec_result(translate_formula("=QUOTIENT(-7;2)", "A1"), []) == -3.0
    assert exec_result(translate_formula('=RIGHT("abc";0)', "A1"), []) == ""
    assert exec_result(translate_formula("=COVAR(A1:A4;B1:B4)", "C1"), [[1, 2, 3, 4], [2, 4, 5, 9]]) == pytest.approx(2.75)
    assert exec_result(translate_formula('=TRIM("a   b")', "A1"), []) == "a b"
    assert nan_error_code(exec_result(translate_formula('=FIND("z";"abc")', "A1"), [])) == 519
    assert exec_result(translate_formula('=FIND("a";"aba";2)', "A1"), []) == 3.0
    assert exec_result(translate_formula('=SEARCH("a*c";"abbc")', "A1"), []) == 1.0
    assert exec_result(translate_formula('=SUBSTITUTE("a-a-a";"-";"+";2)', "A1"), []) == "a-a+a"
    assert exec_result(translate_formula("=GCD(12.5;5)", "A1"), []) == 1.0
    assert exec_result(translate_formula("=LCM(12.5;5)", "A1"), []) == 60.0
    assert exec_result(translate_formula('=VALUE("1,234")', "A1"), []) == 1234.0

    mixed = [10.0, None, 30.0, "hi"]
    assert exec_result(translate_formula("=MEDIAN(A1:A4)", "B1"), mixed) == 20.0
    assert exec_result(translate_formula("=AVERAGE(A1:A4)", "B1"), mixed) == 20.0
    assert exec_result(translate_formula("=STDEV(A1:A4)", "B1"), mixed) == pytest.approx(math.sqrt(200.0))
    assert exec_result(translate_formula("=STDEVP(A1:A4)", "B1"), mixed) == pytest.approx(10.0)
    assert exec_result(translate_formula("=VAR(A1:A4)", "B1"), mixed) == pytest.approx(200.0)
    assert exec_result(translate_formula("=VARP(A1:A4)", "B1"), mixed) == pytest.approx(100.0)

    assert exec_result(translate_formula("=SUMPRODUCT(VALUE(A1:A3))", "B1"), ["1", "2", "3"]) == 6.0
    assert exec_result(translate_formula("=SUMPRODUCT(QUOTIENT(A1:A3;2))", "B1"), [5.0, 7.0, None]) == 5.0
    assert exec_result(translate_formula("=AVERAGE(TRUE;3)", "A1"), []) == 2.0
    assert exec_result(translate_formula('=ISNUMBER(SEARCH("x";A1))', "B1"), "abc") is False
    # Known gap until SEARCH broadcasts over ranges; a visible #VALUE! beats the old silent 'CalcRange(...)' text.
    with pytest.raises(TypeError):
        exec_result(translate_formula('=SUMPRODUCT(--ISNUMBER(SEARCH("a";A1:A3)))', "B1"), ["xyz", "qqq", "zzz"])


@pytest.mark.parametrize(
    ("a", "b"),
    [
        pytest.param([1, None, 3, 4], [2, 4, 5, 9], id="blank_none_in_first"),
        pytest.param([1, 2, 3, 4], [2, None, 5, 9], id="blank_none_in_second"),
        # A numeric range blank arrives as a plain NaN inside CalcRange; a NaN in a list is a computed error.
        pytest.param(
            CalcRange([[1.0], [float("nan")], [3.0], [4.0]]),
            CalcRange([[2.0], [4.0], [5.0], [9.0]]),
            id="blank_nan_in_first",
        ),
        pytest.param(
            CalcRange([[1.0], [2.0], [3.0], [4.0]]),
            CalcRange([[2.0], [float("nan")], [5.0], [9.0]]),
            id="blank_nan_in_second",
        ),
        pytest.param([1, "hi", 3, 4], [2, 4, 5, 9], id="text_in_first"),
        pytest.param([1, 2, 3, 4], [2, "hi", 5, 9], id="text_in_second"),
        pytest.param([1, "2", 3, 4], [2, 4, 5, 9], id="numeric_text_in_first"),
        pytest.param([1, "", 3, 4], [2, 4, 5, 9], id="empty_text_in_first"),
    ],
)
def test_correl_and_covar_skip_blanks_and_text(a, b):
    correl_res = exec_result(translate_formula("=CORREL(A1:A4;B1:B4)", "C1"), [a, b])
    covar_res = exec_result(translate_formula("=COVAR(A1:A4;B1:B4)", "C1"), [a, b])
    assert correl_res == pytest.approx(0.96312313730186)
    assert covar_res == pytest.approx(31.0 / 9.0)


def test_correl_and_covar_error_propagation_and_edges():
    correl_t = translate_formula("=CORREL(A1:A4;B1:B4)", "C1")
    covar_t = translate_formula("=COVAR(A1:A4;B1:B4)", "C1")

    # Error paired with a number propagates its error code.
    assert exec_result(correl_t, [[1, "#DIV/0!", 3, 4], [2, 4, 5, 9]]) == "#DIV/0!"
    assert exec_result(covar_t, [[1, "#DIV/0!", 3, 4], [2, 4, 5, 9]]) == "#DIV/0!"
    # Error paired with a blank or text cell is skipped (CalculatePearsonCovar, interpr3.cxx).
    assert exec_result(correl_t, [[1, "#DIV/0!", 3, 4], [2, None, 5, 9]]) == pytest.approx(0.96312313730186)
    assert exec_result(covar_t, [[1, "#DIV/0!", 3, 4], [2, "hi", 5, 9]]) == pytest.approx(31.0 / 9.0)
    assert exec_result(covar_t, [[1, None, 3, 4], [2, "#N/A", 5, 9]]) == pytest.approx(31.0 / 9.0)
    # Single numeric pair: CORREL is #DIV/0! (532), COVAR is 0.0.
    assert nan_error_code(exec_result(correl_t, [[1, "x", None, None], [2, 4, 5, 6]])) == 532
    assert exec_result(covar_t, [[1, "x", None, None], [2, 4, 5, 6]]) == 0.0
    # Zero numeric pairs: #VALUE! (519).
    assert nan_error_code(exec_result(correl_t, [[None, "x", None, "y"], [2, 4, 5, 6]])) == 519
    assert nan_error_code(exec_result(covar_t, [[None, "x", None, "y"], [2, 4, 5, 6]])) == 519
    # Shape mismatch: Err:502 (502).
    assert nan_error_code(exec_result(correl_t, [[1, 2, 3], [2, 4, 5, 9]])) == 502
    assert nan_error_code(exec_result(covar_t, [[1, 2, 3], [2, 4, 5, 9]])) == 502


def test_translate_excel2010_dotted_aliases():
    assert exec_result(translate_formula("=ERF.PRECISE(1)", "A1"), []) == pytest.approx(math.erf(1.0))
    assert exec_result(translate_formula("=NORM.INV(0.5; 10; 2)", "A1"), []) == pytest.approx(10.0)
    assert exec_result(translate_formula("=MODE.SNGL(A1:A4)", "B1"), [1.0, 2.0, 2.0, 3.0]) == 2.0
    assert exec_result(translate_formula("=RANK.EQ(20; A1:A3)", "B1"), [10.0, 20.0, 30.0]) == 2.0
    assert exec_result(translate_formula("=QUARTILE.INC(A1:A4; 2)", "B1"), [1.0, 2.0, 3.0, 4.0]) == pytest.approx(2.5)
    res_t = translate_formula("=T.INV.2T(0.05; 10)", "A1")
    assert res_t.ok and res_t.code == "calc.t_inv_2t(0.05, 10)"


def test_translate_array_shaping():
    grid = [[1, 2, 3], [4, 5, 6]]
    assert exec_result(translate_formula("=VSTACK(A1:B1; A2:B2)", "C1"), [[[1, 2]], [[3, 4]]]) == [[1, 2], [3, 4]]
    assert exec_result(translate_formula("=HSTACK(A1:A2; B1:B2)", "C1"), [[[1], [2]], [[3], [4]]]) == [[1, 3], [2, 4]]
    assert exec_result(translate_formula("=TAKE(A1:C2; 1; 2)", "D1"), grid) == [[1, 2]]
    assert exec_result(translate_formula("=TAKE(A1:C2)", "D1"), grid) == grid
    assert exec_result(translate_formula("=DROP(A1:C2; 1; 1)", "D1"), grid) == [[5, 6]]
    assert exec_result(translate_formula("=CHOOSECOLS(A1:C2; 3; 1)", "D1"), grid) == [[3, 1], [6, 4]]
    assert exec_result(translate_formula("=CHOOSEROWS(A1:C2; 2)", "D1"), grid) == [[4, 5, 6]]
    assert exec_result(translate_formula("=TOCOL(A1:C2)", "D1"), grid) == [[1], [2], [3], [4], [5], [6]]
    assert exec_result(translate_formula("=TOROW(A1:C2)", "D1"), grid) == [[1, 2, 3, 4, 5, 6]]
    assert exec_result(translate_formula("=WRAPROWS(A1:D1; 2)", "E1"), [1, 2, 3, 4]) == [[1, 2], [3, 4]]
    assert exec_result(translate_formula("=WRAPCOLS(A1:D1; 2)", "E1"), [1, 2, 3, 4]) == [[1, 3], [2, 4]]
    assert exec_result(translate_formula("=EXPAND(A1:B1; 2; 2; 0)", "C1"), [[1, 2]]) == [[1, 2], [0, 0]]
    assert exec_result(translate_formula("=SEQUENCE(2; 2; 1; 5)", "A1"), []) == [[1.0, 6.0], [11.0, 16.0]]
    assert len(exec_result(translate_formula("=RANDARRAY(2; 2)", "A1"), [])) == 2
    assert exec_result(translate_formula("=TRIMRANGE(A1:B2)", "C1"), [[None, None], [None, 7]]) == [[7]]


def test_translate_roundsig():
    assert exec_result(translate_formula("=ROUNDSIG(123.456; 3)", "A1"), []) == 123.0


def test_translate_base_conversions():
    assert exec_result(translate_formula('=BIN2DEC("1100100")', "A1"), []) == 100.0
    assert exec_result(translate_formula("=DEC2HEX(255; 4)", "A1"), []) == "00FF"
    assert exec_result(translate_formula('=HEX2BIN("F"; 8)', "A1"), []) == "00001111"
    assert exec_result(translate_formula('=OCT2DEC("7777777777")', "A1"), []) == -1.0


_ANALYSIS_ADDIN_PREFIX = "COM.SUN.STAR.SHEET.ADDIN.ANALYSIS.GET"


def test_translate_analysis_addin_prefix_stripped():
    for plain, args in [
        ("EDATE", "43831;2"),
        ("EOMONTH", "43831;1"),
        ("WORKDAY", "43831;5"),
        ("QUOTIENT", "-7;2"),
        ("BIN2DEC", '"1010"'),
        ("IMABS", '"3+4i"'),
        ("BESSELI", "1.5;1"),
    ]:
        prefixed_res = translate_formula(f"={_ANALYSIS_ADDIN_PREFIX}{plain}({args})", "A1")
        plain_res = translate_formula(f"={plain}({args})", "A1")
        assert prefixed_res.ok, f"{_ANALYSIS_ADDIN_PREFIX}{plain} failed: {prefixed_res.reason}"
        assert prefixed_res.code == plain_res.code

    bad = translate_formula(f"={_ANALYSIS_ADDIN_PREFIX}NOSUCHFN(1)", "A1")
    assert not bad.ok
    assert bad.reason == "UNSUPPORTED_FUNCTION"


def test_translate_analysis_addin_double_variants_stay_native():
    for name, args in [("LCM", "4;6"), ("ISEVEN", "3")]:
        res = translate_formula(f"={_ANALYSIS_ADDIN_PREFIX}{name}({args})", "A1")
        assert not res.ok, f"{_ANALYSIS_ADDIN_PREFIX}{name} should stay native"
        assert res.reason == "UNSUPPORTED_FUNCTION"

    plain_lcm = translate_formula("=LCM(4;6)", "A1")
    assert plain_lcm.ok
    prefixed_edate = translate_formula(f"={_ANALYSIS_ADDIN_PREFIX}EDATE(43831;2)", "A1")
    assert prefixed_edate.ok


def test_translate_numbers_agg_rejects_string_literal():
    res = translate_formula('=AVERAGE(A1:A3;"x")', "B1")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"
    assert translate_formula("=AVERAGE(1;2)", "A1").ok
    for fn in ("AVERAGE", "MEDIAN", "STDEV", "STDEVP", "VAR", "VARP"):
        assert translate_formula(f"={fn}(A1:A3)", "B1").ok


@pytest.mark.parametrize(
    ("formula", "expected_code", "expected_ranges", "expected_has_function"),
    [
        pytest.param(
            "=AVERAGE(A1:.A10)",
            "np.mean(calc.numbers(np.asarray(calc.trimrange(data, 2, 2), dtype='object')))",
            ["A1:A10"],
            True,
            id="trailing",
        ),
        pytest.param(
            "=AVERAGE(a1.:A10)",
            "np.mean(calc.numbers(np.asarray(calc.trimrange(data, 1, 1), dtype='object')))",
            ["A1:A10"],
            True,
            id="leading_lowercase",
        ),
        pytest.param(
            "=AVERAGE(a1.:.A10)",
            "np.mean(calc.numbers(np.asarray(calc.trimrange(data, 3, 3), dtype='object')))",
            ["A1:A10"],
            True,
            id="both_lowercase",
        ),
        pytest.param(
            "=AVERAGE(a:.a)",
            "np.mean(calc.numbers(np.asarray(calc.trimrange(data, 2, 2), dtype='object')))",
            ["A:A"],
            True,
            id="whole_col",
        ),
        pytest.param(
            "=AVERAGE(1.:.3)",
            "np.mean(calc.numbers(np.asarray(calc.trimrange(data, 3, 3), dtype='object')))",
            ["1:3"],
            True,
            id="whole_row",
        ),
        pytest.param(
            "=COUNT(b1.:.B20)",
            "calc.count(np.asarray(calc.trimrange(data, 3, 3), dtype='object'))",
            ["B1:B20"],
            True,
            id="count_both",
        ),
        pytest.param(
            "=ROUND(A1:.A10;1)",
            "calc.round_(calc.num(np.asarray(calc.trimrange(data, 2, 2), dtype='object')), 1)",
            ["A1:A10"],
            True,
            id="round",
        ),
        pytest.param(
            "=A1:.A10",
            "np.asarray(calc.trimrange(data, 2, 2), dtype='object')",
            ["A1:A10"],
            False,
            id="bare_ref",
        ),
        pytest.param(
            "=VSTACK(A1:.A5;B1:B5)",
            "calc.vstack(np.asarray(calc.trimrange(data[0], 2, 2), dtype='object'), data[1])",
            ["A1:A5", "B1:B5"],
            True,
            id="vstack_order",
        ),
        pytest.param(
            "=IF(A1:.A10>1;1;0)",
            "(1 if calc.gt(np.asarray(calc.trimrange(data, 2, 2), dtype='object'), 1) else 0)",
            ["A1:A10"],
            True,
            id="if_cond",
        ),
        pytest.param(
            "=_xlfn.trimrange(A1:.A10)",
            "calc.trimrange(np.asarray(calc.trimrange(data, 2, 2), dtype='object'))",
            ["A1:A10"],
            True,
            id="nested_trimrange",
        ),
        pytest.param(
            "=AVERAGE($Sheet1.A1:.A10)",
            "np.mean(calc.numbers(np.asarray(calc.trimrange(data, 2, 2), dtype='object')))",
            ["Sheet1.A1:A10"],
            True,
            id="dollar_sheet",
        ),
        pytest.param(
            "=AVERAGE('My Sheet'.A1.:.A10)",
            "np.mean(calc.numbers(np.asarray(calc.trimrange(data, 3, 3), dtype='object')))",
            ["'My Sheet'.A1:A10"],
            True,
            id="quoted_sheet",
        ),
        pytest.param(
            "=AVERAGE($A$1:.$A$10)",
            "np.mean(calc.numbers(np.asarray(calc.trimrange(data, 2, 2), dtype='object')))",
            ["$A$1:$A$10"],
            True,
            id="dollar_cell",
        ),
        pytest.param(
            "=ROWS(A1:.A10)",
            "np.float64(np.asarray(np.asarray(calc.trimrange(data, 2, 2), dtype='object')).shape[0])",
            ["A1:A10"],
            True,
            id="rows_dynamic",
        ),
        pytest.param(
            "=COLUMNS(A1.:C10)",
            "np.float64(np.asarray(np.asarray(calc.trimrange(data, 1, 1), dtype='object')).shape[1])",
            ["A1:C10"],
            True,
            id="columns_dynamic",
        ),
        pytest.param(
            "=AVERAGE(A1:.A10)+AVERAGE(A1:A10)",
            "(np.mean(calc.numbers(np.asarray(calc.trimrange(data, 2, 2), dtype='object'))) + np.mean(calc.numbers(data)))",
            ["A1:A10"],
            True,
            id="dedupe_with_plain",
        ),
    ],
)
def test_translate_trim_references(formula, expected_code, expected_ranges, expected_has_function):
    res = translate_formula(formula, "B1")
    assert res.ok, f"{formula} failed: {res.reason}"
    assert res.code == expected_code
    assert res.data_ranges == expected_ranges
    assert res.has_function is expected_has_function


def test_translate_trim_reference_exec():
    res_vstack = translate_formula("=VSTACK(A1:.A5;B1:B2)", "C1")
    assert res_vstack.ok
    assert exec_result(res_vstack, [[[1], [2], [3], [None], [None]], [[7], [8]]]) == [[1], [2], [3], [7], [8]]

    res_avg = translate_formula("=AVERAGE(A1.:A5)", "B1")
    assert res_avg.ok
    assert exec_result(res_avg, [None, None, 3, 4, 5]) == 4.0

    res_count = translate_formula("=COUNT(A1.:.A5)", "B1")
    assert res_count.ok
    assert exec_result(res_count, [None, 2, None, 4, None]) == 2

    res_trim = translate_formula("=TRIMRANGE(A1:.A5)", "B1")
    assert res_trim.ok
    assert exec_result(res_trim, [[None], [2], [3], [None], [None]]) == [[2], [3]]

    res_rows = translate_formula("=ROWS(A1:.A5)", "B1")
    assert res_rows.ok
    assert exec_result(res_rows, [[1], [2], [3], [None], [None]]) == 3.0

    res_abs = translate_formula("=ABS(A1:.A5*2)", "B1")
    assert res_abs.ok
    assert exec_result(res_abs, [[1], [2], [3], [None], [None]]).tolist() == [[2], [4], [6]]

    res_rows_op = translate_formula("=ROWS(A1:.A5*2)", "B1")
    assert res_rows_op.ok
    assert exec_result(res_rows_op, [[1], [2], [3], [None], [None]]) == 3.0

    res_if = translate_formula("=IF(A1:.A3>1;1;0)", "B1")
    assert res_if.ok
    assert exec_result(res_if, [[5], [None], [None]]) == 1

    res_header_avg = translate_formula("=AVERAGE(A1:.A5)", "B1")
    assert res_header_avg.ok
    assert exec_result(res_header_avg, [["Sales"], [10], [20], [None], [None]]) == 15.0

    res_header_bare = translate_formula("=A1:.A5", "B1")
    assert res_header_bare.ok
    assert exec_result(res_header_bare, [["Sales"], [10], [20], [None], [None]]).tolist() == [["Sales"], [10], [20]]


@pytest.mark.parametrize(
    "formula",
    [
        "=AVERAGE(A1:..A10)",
        "=AVERAGE(.A1:.A10)",
        "=AVERAGE(A1.:.A10.)",
        "=AVERAGE(A1:.Sheet2.A10)",
        "=AVERAGE(Sheet1.A1:.Sheet1.A10)",
        "=ROW(A1:.A10)",
        "=COLUMN(A1:.A10)",
    ],
)
def test_translate_trim_reference_odd_forms_stay_native(formula):
    res = translate_formula(formula, "B1")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"


def test_translate_trim_reference_whole_axis_clips():
    from plugin.calc.spreadsheet_import.emit import emit_py_formula

    bounds = {"SHEET1": (2, 9)}
    res_col = translate_formula("=AVERAGE(a:.a)", "B1")
    assert res_col.ok
    assert emit_py_formula(res_col.code, res_col.data_ranges, sheet_bounds=bounds, current_sheet="Sheet1") == (
        '=PY("np.mean(calc.numbers(np.asarray(calc.trimrange(data, 2, 2), dtype=\'object\')))";A$1:A$10)'
    )

    res_row = translate_formula("=AVERAGE(1.:.3)", "B1")
    assert res_row.ok
    assert emit_py_formula(res_row.code, res_row.data_ranges, sheet_bounds=bounds, current_sheet="Sheet1") == (
        '=PY("np.mean(calc.numbers(np.asarray(calc.trimrange(data, 3, 3), dtype=\'object\')))";$A1:$C3)'
    )


def test_translate_added_comparisons_count_true_conditions():
    # NumPy bool + bool is a logical OR, so two true comparisons summed to True (1), not 2.
    res = translate_formula("=IF((ABS(A1-B1)<0.1)+(ABS(C1-D1)<0.1)=2;1;0)", "E1")
    assert res.ok
    one = CalcRange([[1.0]])
    assert exec_result(res, [one, one, CalcRange([[2.0]]), CalcRange([[2.0]])]) == 1

    res = translate_formula("=SUMPRODUCT((A1:A3>1)+(B1:B3>1))", "C1")
    assert res.ok
    assert exec_result(res, [CalcRange([[2.0], [2.0], [0.0]]), CalcRange([[2.0], [0.0], [0.0]])]) == 3.0


def test_translate_double_minus_turns_conditions_into_numbers():
    # Unary minus on a NumPy bool array raises TypeError (#VALUE!); Calc gives -1/0.
    res = translate_formula("=SUMPRODUCT(--(A1:A3<=0))", "B1")
    assert res.ok
    assert exec_result(res, CalcRange([[1.0], [-1.0], [0.0]])) == 2.0

    res = translate_formula("=SUMPRODUCT(--ISNUMBER(A1:A3);B1:B3)", "C1")
    assert res.ok


def test_translate_and_or_over_ranges():
    # all([data]) asked for the truth value of the whole range and raised (#VALUE!).
    res = translate_formula("=AND(A1:A3)", "B1")
    assert res.ok
    assert exec_result(res, CalcRange([[1.0], [None], ["note"]])) is True
    assert exec_result(res, CalcRange([[1.0], [0.0], [None]])) is False
    assert exec_result(res, CalcRange([[None], ["note"]])) == "#VALUE!"

    res = translate_formula("=OR(A1:A2;B1)", "C1")
    assert res.ok
    assert exec_result(res, [CalcRange([[0.0], [None]]), CalcRange([[1.0]])]) is True
    assert exec_result(res, [CalcRange([[0.0], ["#DIV/0!"]]), CalcRange([[1.0]])]) == "#DIV/0!"


def test_translate_logical_error_reaches_if_and_iferror():
    # and_ returns #VALUE! for a range with no numbers; IF must not read the token as true.
    res = translate_formula("=IFERROR(IF(AND(A1:A2);1;0);99)", "B1")
    assert res.ok
    assert exec_result(res, CalcRange([["note"], [None]])) == 99
    assert exec_result(res, CalcRange([[1.0], [None]])) == 1

    # At the top of the formula the error value is the cell's result and stays as it is.
    res = translate_formula("=AND(A1:A2)", "B1")
    assert exec_result(res, CalcRange([["note"], [None]])) == "#VALUE!"


def test_translate_logical_error_keeps_its_error_code():
    # A nested #N/A stays #N/A: IFNA catches it, and IFNA lets other errors through.
    res = translate_formula("=IFNA(AND(NA())+1;7)", "B1")
    assert res.ok
    assert exec_result(res, []) == 7
    from plugin.scripting.venv.calc_functions_util import DIV0_NAN, CalcErrorValue

    # A #DIV/0! that a nested helper returned (DIV0_NAN stands in for it) is not caught.
    res = translate_formula("=IFNA(AND(A1)+1;7)", "B1")
    assert res.ok
    with pytest.raises(CalcErrorValue) as excinfo:
        exec_result(res, DIV0_NAN)
    assert excinfo.value.token == "#DIV/0!"


@pytest.mark.parametrize(
    "formula",
    [
        "=ISTEXT(Company_Name)",
        "=ISNONTEXT(Company_Name)",
        "=COUNTBLANK(Company_Name)",
        '="x"&Company_Name',
        '=IF(Company_Name="";"Company not specified";Company_Name)&" | CHF m"',
    ],
)
def test_translate_single_cell_blank_tests_stay_native(formula):
    # A name may cover one cell or a range, so a blank test on it keeps the native formula.
    res = translate_formula(formula, "B1")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"


# How one cell reaches =PY(): passed as A1 an empty cell is 0 and ="" is None; passed as the
# one-cell range A1:A1 both are None. Calc's ISBLANK(A1) is passed only where the formula itself
# uses ISBLANK. Expected values are from LibreOffice 26.8, for an empty cell, ="", 0 and "x".
_ONE_CELL = {"blank": BLANK, "empty_text": "", "zero": 0, "text": "x"}


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ('=IF(A1="";1;2)', {"blank": 1, "empty_text": 1, "zero": 2, "text": 2}),
        ('=IF(""<>A1;1;2)', {"blank": 2, "empty_text": 2, "zero": 1, "text": 1}),
        ("=ISNUMBER(Sheet1.A1)", {"blank": False, "empty_text": False, "zero": True, "text": False}),
        ('=A1&" units"', {"blank": " units", "empty_text": " units", "zero": "0 units", "text": "x units"}),
        ("=LEN(A1)", {"blank": 0, "empty_text": 0, "zero": 1, "text": 1}),
        ("=IF(ISBLANK(A1);0;LEN(A1))", {"blank": 0, "empty_text": 0, "zero": 1, "text": 1}),
        ('=IF(ISBLANK(A1);"none";A1*2)', {"blank": "none", "zero": 0, "text": None}),
        ('=IF(A1="";0;A1*2)', {"blank": 0, "empty_text": 0, "zero": 0}),
    ],
)
def test_translate_single_cell_blank_tests(formula, expected):
    res = translate_formula(formula, "B1")
    assert res.ok, res.reason
    # Only a formula that uses ISBLANK itself passes Calc's ISBLANK(A1).
    assert any(name.startswith("ISBLANK(") for name in res.data_ranges) == ("ISBLANK" in formula)
    for case, want in expected.items():
        if want is None:
            continue
        locs = {"data": cell_data(res, {"A1": _ONE_CELL[case]}), "np": np, "calc": calc, "math": math, "dt": dt}
        exec(f"result = {res.code}", locs)
        got = locs["result"]
        got = got.values[0][0] if isinstance(got, CalcRange) else got
        assert got == want, (case, got)


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("=SUM($A$1:$A$3)", ["$A$1:$A$3"]),
        ("=VLOOKUP(A2;$H$2:$J$9;3;0)", ["A2:A2", "$H$2:$J$9"]),
        ("=ROUND(B$2*$C3;2)", ["B$2", "$C3"]),
        ("=SUM($Sheet2.$A$1:B2)", ["Sheet2.$A$1:B2"]),
        ("=ABS(A1)+ABS($A$1)", ["A1", "$A$1"]),  # they part when the formula is copied
        ("=ABS($A$1)+ROUND($A$1;0)", ["$A$1"]),
        ('=IF(ISBLANK($A$1);0;B1)', ["B1", "ISBLANK($A$1)"]),
    ],
)
def test_translate_keeps_the_dollar_signs(formula, expected):
    assert translate_formula(formula, "E2").data_ranges == expected


def test_translate_one_cell_is_passed_as_a_one_cell_range():
    # =LEN(A1) reads A1:A1, whose empty cell arrives as None, so no ISBLANK argument is needed.
    res = translate_formula("=LEN(A1)", "B1")
    assert res.ok
    assert res.data_ranges == ["A1:A1"]
    assert "ISBLANK" not in res.code
    res = translate_formula("=CONCAT(Sheet2.$B$3;C1)", "B1")
    assert res.data_ranges == ["Sheet2.$B$3:$B$3", "C1:C1"]


@pytest.mark.parametrize("formula", ["=ISTEXT(A1)", "=ISNONTEXT(A1)", "=ISBLANK(A1)"])
def test_translate_one_cell_type_tests_that_stay_native(formula):
    # ISTEXT of a ="" cell is TRUE, but that cell arrives as None like an empty one; =ISBLANK(A1)
    # alone would only pass Calc's own answer through Python.
    res = translate_formula(formula, "B1")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"


def test_translate_caps_isblank_arguments():
    # Up to three ISBLANK tests of single cells convert; more keep the native formula, so =PY() stays readable.
    assert translate_formula("=IF(ISBLANK(A1);1;0)+IF(ISBLANK(B1);1;0)+IF(ISBLANK(C1);1;0)", "Z1").ok
    res = translate_formula("=IF(ISBLANK(A1);1;0)+IF(ISBLANK(B1);1;0)+IF(ISBLANK(C1);1;0)+IF(ISBLANK(D1);1;0)", "Z1")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"
    # Joins of single cells need no ISBLANK argument, so they have no cap.
    assert translate_formula("=CONCAT(A1;B1;C1;D1)", "Z1").ok


@pytest.mark.parametrize("formula", ['=IF(A1="x";1;2)', "=IF(A1>5;1;2)", "=LEN(A1)", '=SUMPRODUCT(--(A1:A3=""))'])
def test_translate_blank_rule_keeps_other_shapes(formula):
    assert translate_formula(formula, "B1").ok


def test_translate_range_blanks_follow_calc():
    def run(formula, data):
        res = translate_formula(formula, "Z1")
        assert res.ok, formula
        return exec_result(res, data)

    col = CalcRange([[1.0], [None], [-1.0], [None], [2.0]])
    # A blank compares as 0 next to a number and as "" next to text.
    assert run("=SUMPRODUCT(--(A1:A5<=0))", col) == 3.0
    assert run('=SUMPRODUCT(--(A1:A3=""))', CalcRange([["x"], [None], [""]])) == 2.0
    # Text compares without case, and any text is greater than any number.
    assert run('=SUMPRODUCT(--(A1:A2="abc"))', CalcRange([["ABC"], ["x"]])) == 1.0
    assert run("=SUMPRODUCT(--(A1:A2>5))", CalcRange([["a"], [1.0]])) == 1.0
    # A blank in arithmetic is 0, so the sum of the row is not lost.
    assert run("=SUMPRODUCT(A1:A3+B1:B3)", [CalcRange([[1.0], [None], [3.0]]), CalcRange([[1.0], [1.0], [None]])]) == 6.0
    # ISNUMBER of a range inside SUMPRODUCT is one result per cell.
    data = [CalcRange([[1.0], [None], ["t"], [2.0]]), CalcRange([[1.0], [1.0], [1.0], [-1.0]])]
    assert run("=SUMPRODUCT(ISNUMBER(A1:A4)*(B1:B4>0))", data) == 1.0
    # MIN and MAX skip blanks and text and are 0 when no number is left.
    assert run("=MIN(F49:L49)", CalcRange([[None, None, None]])) == 0.0
    assert run("=MAX(A1:A4)", CalcRange([[1.0], ["note"], [None], [7.0]])) == 7.0
    # A trimmed reference keeps an interior blank as None; arithmetic still counts it as 0.
    assert run("=SUMPRODUCT(A1:.A3+1)", CalcRange([[1.0], [None], [3.0]])) == 7.0
    # Text is #VALUE! in range arithmetic, also through ^ (IEEE pow makes NaN ** 0 one).
    res = run("=SUMPRODUCT(A1:A2^0)", CalcRange([[3.0], ["x"]]))
    assert nan_error_code(res) == 519
    assert run("=SUMPRODUCT(A1:A2^2)", CalcRange([[3.0], [None]])) == 9.0


@pytest.mark.parametrize(
    ("formula", "cell", "ranges"),
    [
        # A row range gives the cell in the formula's column, a column range the one in its row.
        ("=ABS(K9:N9)", "N96", ["N9"]),
        ("=ACOS(L102:L105)", "O104", ["L104"]),
        ("=ROUND($Inputs.$E$26:$I$26;0)", "F30", ["Inputs.F$26"]),
        # Through IF the argument is still one value; other ranges keep their place in data.
        ("=IF(A1>0;ROUND(B1:B5;2);0)", "C3", ["A1", "B3"]),
        ("=A1+ABS(A2:A4)*A1", "B3", ["A1", "A3"]),
    ],
)
def test_translate_one_value_function_uses_implicit_intersection(formula, cell, ranges):
    res = translate_formula(formula, cell)
    assert res.ok, formula
    assert res.data_ranges == ranges


def test_translate_implicit_intersection_limits():
    # No cell on the formula's row or column (Calc shows #VALUE!), or a 2-D range: stays native.
    assert not translate_formula("=ABS(K9:N9)", "A1").ok
    assert not translate_formula("=ACOSH(N9:O10)", "O108").ok
    # Inside SUMPRODUCT the argument is an array, so the whole range is passed.
    res = translate_formula("=SUMPRODUCT(ABS(A1:A3))", "B2")
    assert res.ok and res.data_ranges == ["A1:A3"]
    assert exec_result(res, CalcRange([[-1.0], [2.0], [-3.0]])) == 6.0
    res = translate_formula("=ABS(K9:N9)", "N96")
    assert exec_result(res, -5.0) == 5.0
    # A range read whole elsewhere keeps data[0]; the intersected cell is added as data[1].
    res = translate_formula("=SUMPRODUCT(A1:A3)+ABS(A1:A3)", "B2")
    assert res.data_ranges == ["A1:A3", "A2"]
    assert exec_result(res, [CalcRange([[1.0], [-2.0], [3.0]]), -2.0]) == 4.0
    # ROWS/COLUMNS read the whole array, so the range inside is not intersected.
    assert translate_formula("=ROWS(ABS(A1:A3))", "B2").data_ranges == ["A1:A3"]
    assert translate_formula("=COLUMNS(ABS(A1:C1))", "B2").data_ranges == ["A1:C1"]


def test_translate_year_month_day_use_the_helpers():
    assert translate_formula("=YEAR(A1)", "Z1").code == "calc.year(data)"
    assert exec_result(translate_formula("=MONTH(A1)", "Z1"), CalcRange([["6/30/1999"]])) == 6.0
    assert exec_result(translate_formula("=DATE(98;9;2)", "Z1"), []) == 36040.0


def test_translate_runs_text_matching_under_the_document_search_settings():
    res = translate_formula("=VLOOKUP(P2;L2:M8;2;0)", "Z1", search_mode="r")
    assert res.ok
    assert res.code == "calc.searching('r', lambda: calc.vlookup(data[0], data[1], 2, 0))"
    keys = np.array([["DD", 2], ["E.F", 4]], dtype=object)
    assert exec_result(res, ["D.", keys]) == 2
    assert translate_formula('=COUNTIF(A1:A5;"a")', "Z1", search_mode="p").code.startswith("calc.searching('p', ")


def test_translate_leaves_code_alone_under_default_search_settings():
    assert translate_formula("=VLOOKUP(P2;L2:M8;2;0)", "Z1").code == "calc.vlookup(data[0], data[1], 2, 0)"
    assert translate_formula("=ABS(A1)", "Z1", search_mode="r").code.startswith("np.abs(")


def _run(formula, data):
    res = translate_formula(formula, "Z1")
    assert res.ok, res.reason
    locs = {"np": np, "calc": calc, "math": math, "dt": dt, "data": data}
    exec(f"result = {res.code}", locs)
    return locs["result"]


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        pytest.param('=ABS("-1")', None, 1.0, id="abs_text_literal"),
        pytest.param("=ABS(A1)", "-3", 3.0, id="abs_numeric_text_cell"),
        pytest.param("=COS(A1)", True, math.cos(1.0), id="cos_true_cell"),
        pytest.param("=LOG10(A1)", "100", 2.0, id="log10_numeric_text_cell"),
        pytest.param('=MOD("23";"3")', None, 2.0, id="mod_text_literals"),
        pytest.param("=EVEN(A1)", CalcRange([["1.1"]]), 2.0, id="even_text_cell_as_calc_sends_it"),
        pytest.param("=FACT(A1)", CalcRange([[True]]), 1.0, id="fact_true_cell_as_calc_sends_it"),
        pytest.param("=ROUNDDOWN(A1;B1)", ["2.567", "1"], 2.5, id="rounddown_text_cells"),
        pytest.param("=SQRT(A1:A1)", CalcRange([[0]]), 0.0, id="sqrt_blank_one_cell_range"),
    ],
)
def test_translate_numeric_function_converts_text_and_logical_arguments(formula, data, expected):
    assert float(np.asarray(_run(formula, data)).ravel()[0]) == pytest.approx(expected)


def test_translate_numeric_function_of_non_numeric_text_is_value_error():
    from plugin.scripting.venv.calc_functions_util import VALUE_NAN, nan_error_code

    assert nan_error_code(float(_run("=ABS(A1)", "abc"))) == nan_error_code(VALUE_NAN)


def test_translate_numeric_function_leaves_number_arguments_alone():
    assert translate_formula("=SQRT(16)", "Z1").code == "np.sqrt(16)"
    assert translate_formula("=ABS(A1*2)", "Z1").code == "np.abs((data * 2))"


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        pytest.param('=FALSE()>"TRUE"', False, id="logical_vs_text_text_is_greater"),
        pytest.param('=1<"a"', True, id="number_vs_text_number_is_smaller"),
        pytest.param('="a"="A"', True, id="text_compare_ignores_case"),
    ],
)
def test_translate_comparison_with_text_literal_uses_calc_ordering(formula, expected):
    assert bool(_run(formula, None)) is expected


def test_translate_percentile_skips_text_and_blanks_in_the_range():
    result = _run("=PERCENTILE(A1:A5;0.5)", [[1.0], ["x"], [None], [3.0], [5.0]])
    assert float(result) == 3.0


def test_translate_numeric_function_of_empty_text_cell_is_value_error():
    from plugin.scripting.venv.calc_functions_util import VALUE_NAN, nan_error_code

    # A1 holds ="": the add-in sends it as None (a blank one-cell reference arrives as 0).
    assert nan_error_code(float(_run("=ABS(A1)", CalcRange([[None]])))) == nan_error_code(VALUE_NAN)


def test_translate_numeric_function_in_sumproduct_keeps_a_one_cell_range_shaped():
    result = _run("=SUMPRODUCT(K1:K1;INT(J1:J1))", [CalcRange([[0.0]]), CalcRange([[0.0]])])
    assert float(result) == 0.0


@pytest.mark.parametrize("formula", ['=POWER("abc";0)', '=POWER(1;"abc")'])
def test_translate_power_keeps_a_value_error(formula):
    from plugin.scripting.venv.calc_functions_util import VALUE_NAN, nan_error_code

    assert nan_error_code(float(_run(formula, None))) == nan_error_code(VALUE_NAN)


def test_translate_comparison_with_error_spelled_text_stays_text():
    assert _run('=IF("#N/A"="x";1;0)', None) == 0
    assert _run('=IF("#N/A"="#n/a";1;0)', None) == 1
    cells = CalcRange([["#n/a"], ["x"]])
    assert np.asarray(_run('=A1:A2="#N/A"', cells)).ravel().tolist() == [True, False]


def test_translate_numeric_function_of_an_intersected_cell_uses_its_value():
    from plugin.scripting.venv.calc_functions_util import VALUE_NAN, nan_error_code

    # In B2, ABS(A1:A3) reads A2, which =PY() gets as a one-cell reference of its own.
    res = translate_formula("=ABS(A1:A3)", "B2")
    assert res.data_ranges == ["A2"]
    assert res.code == "np.abs(calc.num(data, 1))"
    assert nan_error_code(float(exec_result(res, CalcRange([[None]])))) == nan_error_code(VALUE_NAN)
    assert float(exec_result(res, CalcRange([[-4.0]]))) == 4.0


@pytest.mark.parametrize(
    "formula",
    ["=ISERROR(A62)", "=ISERR(A1)", "=NOT(ISNA(A1))", "=IFERROR(J8;K8)", "=IFNA(J9;K9)", "=SUMPRODUCT(--ISERROR(A1:A3))"],
)
def test_translate_error_test_of_a_reference_stays_native(formula):
    # An error in a referenced cell makes =PY() return it before ISERROR or IFERROR runs.
    res = translate_formula(formula, "Z1")
    assert not res.ok
    assert res.reason == "UNSUPPORTED_FUNCTION"


def test_translate_error_test_of_a_computed_value_converts():
    res = translate_formula("=IFERROR(A1/B1;0)", "Z1")
    assert res.ok
    assert exec_result(res, [1.0, 0.0]) == 0
    assert translate_formula('=IFERROR(VLOOKUP(A1;B1:C9;2;0);"")', "Z1").ok
    # An error raised while the argument is computed reaches ISERROR, ISERR and ISNA too.
    assert exec_result(translate_formula("=ISERROR(A1/0)", "Z1"), 1.0) is True
    assert exec_result(translate_formula("=ISERR(1/0)", "Z1"), []) is True
    assert exec_result(translate_formula("=ISNA(1/0)", "Z1"), []) is False
    assert exec_result(translate_formula("=ISNA(NA()*1)", "Z1"), []) is True
    # A computed #N/A raised inside AND, OR or XOR keeps its kind.
    for fn in ("AND", "OR", "XOR"):
        assert exec_result(translate_formula(f"=ISNA({fn}(NA()))", "Z1"), []) is True
        assert exec_result(translate_formula(f"=ISERR({fn}(NA()))", "Z1"), []) is False
        assert exec_result(translate_formula(f"=ISERROR({fn}(NA()))", "Z1"), []) is True
    assert exec_result(translate_formula("=ISERR(AND(1/0))", "Z1"), []) is True
    assert exec_result(translate_formula('=IF(ISERROR(A1/B1);"error detected")', "Z1"), [1.0, 0.0]) == "error detected"
    # The fallback may be a reference; only the tested value matters.
    assert translate_formula("=IFERROR(A1*2;B1)", "Z1").ok


def test_translate_long_code_converts():
    long_text = "a" * 1200
    res = translate_formula(f'=IF(LEN(A2)>0;"{long_text}";B2)', "Z1")
    assert res.ok and res.code is not None
    assert exec_result(res, ["hi", "fallback"]) == long_text


def test_translate_refuses_too_many_nested_parentheses():
    ok_formula = "=ROUND(B1;2)+" + "+".join(f"C{i}" for i in range(1, 151))
    assert translate_formula(ok_formula, "Z1").ok

    too_deep = "=ROUND(B1;2)+" + "+".join(f"C{i}" for i in range(1, 200))
    res = translate_formula(too_deep, "Z1")
    assert res.ok is False
    assert res.reason == "PARSE_ERROR"


def test_an_argument_of_only_spaces_is_empty():
    # IPMT(...;8000; ;1) has an empty fv, read as 0; dropping it would make 1 the fv instead of the type.
    res = translate_formula("=IPMT(0.06/52; 30; 4*52; 8000; ;1)", "Z1")
    assert res.ok and res.code is not None
    assert res.code.endswith("8000, 0, 1)")
    assert translate_formula("=PMT(0.01; 12; 100)", "Z1").ok


def test_npv_skips_an_empty_single_cell_without_a_period():
    # NPV(0.5;F1;F2;F3;F4) with F2 and F4 empty is 1/1.5 + 3/1.5^2 in Calc: an empty cell is no period.
    res = translate_formula("=NPV(0.5;F1;F2;F3;F4)", "A4")
    assert res.ok
    assert res.data_ranges == ["F1:F1", "F2:F2", "F3:F3", "F4:F4"]
    data = [CalcRange([[1]]), CalcRange([[None]]), CalcRange([[3]]), CalcRange([[None]])]
    got = eval(res.code, {"calc": calc, "np": np, "math": math, "data": data})
    assert got == pytest.approx(1 / 1.5 + 3 / 1.5**2)


def test_npv_skips_the_blanks_of_a_large_range():
    # A blank in a range of 100 or more numbers arrives as a plain NaN, which is not an error.
    values = CalcRange([[1.0], [float("nan")], [2.0]] + [[None]] * 100)
    assert calc.npv(0.1, values) == pytest.approx(1 / 1.1 + 2 / 1.1**2)


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        # An empty single cell is skipped (LibreOffice 26.8): VAR(1;2;3;E20) with E20 empty is 1.
        ("=VAR(1;2;3;E20)", CalcRange([[None]]), 1.0),
        ("=AVERAGE(A1;B1)", [CalcRange([[4]]), CalcRange([[None]])], 4.0),
        ("=MIN(A1;B1)", [CalcRange([[4]]), CalcRange([[None]])], 4.0),
        # The text TRUE in a cell arrives as a logical and is text: skipped. A direct TRUE counts.
        ("=AVERAGE(A1:A2)", CalcRange([[True], [4]]), 4.0),
        ("=AVERAGE(TRUE();3)", None, 2.0),
    ],
)
def test_number_aggregates_skip_empty_cells_and_text(formula, data, expected):
    res = translate_formula(formula, "Z9")
    assert res.ok
    assert eval(res.code, {"calc": calc, "np": np, "math": math, "data": data}) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        # LibreOffice 26.8: a quoted error is text, and a logical is a number.
        ('=ISERROR("#N/A")', False),
        ('=ISNA("#N/A")', False),
        ('=ISERR("#DIV/0!")', False),
        ("=TYPE(TRUE())", 1.0),
        ("=TYPE(1=1)", 1.0),
    ],
)
def test_quoted_errors_are_text_and_logicals_are_numbers(formula, expected):
    res = translate_formula(formula, "A1")
    assert res.ok
    assert eval(res.code, {"calc": calc, "np": np, "math": math}) == expected


@pytest.mark.parametrize(
    ("spaced", "plain"),
    [
        pytest.param("=SUM( A1:A3 )", "=SUM(A1:A3)", id="inside_parentheses"),
        pytest.param("=A1 + B1", "=A1+B1", id="around_operator"),
        pytest.param("=(A1 )*2", "=(A1)*2", id="before_close"),
        pytest.param("=SUMPRODUCT($K$4:$K$9 * $J$4:$J$9;$L$4:$L$9=L4)", "=SUMPRODUCT($K$4:$K$9*$J$4:$J$9;$L$4:$L$9=L4)", id="range_product"),
        pytest.param("=IPMT(0.06/52; 30; 4*52; 8000; 0 ;1)", "=IPMT(0.06/52;30;4*52;8000;0;1)", id="before_separator"),
        pytest.param('=COUNTIFS(AF2:AF7; "<" & AF6;AG2:AG7;"<" & AG4)', '=COUNTIFS(AF2:AF7;"<"&AF6;AG2:AG7;"<"&AG4)', id="around_concat"),
        pytest.param('=TEXT(4.34 ;"0.0")', '=TEXT(4.34;"0.0")', id="number_then_separator"),
        pytest.param('=SWITCH( I2; 1; "Amy"; "x" )', '=SWITCH(I2;1;"Amy";"x")', id="function_padding"),
    ],
)
def test_spaces_in_a_formula_are_ignored(spaced, plain):
    # The tokenizer peeked past a space with next(), which moved on and lost tokens.
    res = translate_formula(spaced, "Z1")
    assert res.ok, res.reason
    assert res == translate_formula(plain, "Z1")


def test_space_between_two_ranges_stays_native():
    # A space between two references is an intersection, which is not translated.
    res = translate_formula("=SUM(A1:A3 B2:B5)", "Z1")
    assert not res.ok
    assert res.reason == "PARSE_ERROR"


@pytest.mark.parametrize(
    ("formula", "cell", "ranges"),
    [
        # Outside an array formula Calc reads a range criterion as its cell on the formula's
        # column or row (poi-formula-eval-test-data: COUNTIF(G7:K7;E8:G8) in F304 uses F8).
        pytest.param("=COUNTIF(G7:K7;E8:G8)", "F304", ["G7:K7", "F8"], id="countif_row_range"),
        pytest.param("=SUMIFS(A1:A9;B1:B9;C1:C9)", "D4", ["A1:A9", "B1:B9", "C4"], id="sumifs_column_range"),
        pytest.param("=SUMPRODUCT(COUNTIF(A1:A9;B1:B9))", "D4", ["A1:A9", "B1:B9"], id="array_context_keeps_range"),
    ],
)
def test_range_criterion_is_its_cell_on_the_formula_line(formula, cell, ranges):
    res = translate_formula(formula, cell)
    assert res.ok
    assert res.data_ranges == ranges


def test_range_criterion_off_the_formula_line_stays_native():
    assert not translate_formula("=COUNTIF(G7:K7;E8:G8)", "Z304").ok


@pytest.mark.parametrize(
    ("formula", "code"),
    [
        # A row or column of 0 picks a whole line, which Calc intersects with the formula's own cell. That
        # cell depends on where the formula stands, also after it is moved, so the formula stays native.
        pytest.param("=INDEX(A1:C3;0;2)", None, id="whole_column"),
        pytest.param("=INDEX(A1:C3;2;0)", None, id="whole_row"),
        pytest.param("=INDEX(A1:C3;2)", None, id="row_only_of_2d_range"),
        pytest.param("=IF(E1>0;INDEX(A1:C3;0;2);0)", None, id="in_an_if_branch"),
        pytest.param("=INDEX(A1:C1;0;E1)", "calc.index(data[0], 0, data[1])", id="row_0_of_one_row"),
        pytest.param("=INDEX(A1:C1;E1)", "calc.index(data[0], data[1])", id="position_in_one_row"),
        pytest.param("=INDEX(A1:C3;E1;F1)", "calc.index(data[0], data[1], data[2])", id="cell_positions"),
        pytest.param("=INDEX(A1:C3;2;3)", "calc.index(data, 2, 3)", id="fixed_positions"),
        pytest.param("=SUM(INDEX(A1:C3;0;2))", "calc.sum_(calc.index(data, 0, 2))", id="whole_column_summed"),
    ],
)
def test_index_of_a_whole_line_stays_native_where_one_value_is_needed(formula, code):
    assert translate_formula(formula, "D3").code == code


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        # ROW of a column range is a column, so each cell pairs with its own row (6, not 18).
        pytest.param("=SUMPRODUCT((A1:A3>0)*ROW(A1:A3))", [[[1], [2], [3]]], 6.0, id="row_pairs_with_column"),
        pytest.param("=SUMPRODUCT((A1:C1>0)*COLUMN(A1:C1))", [[[1, 2, 3]]], 6.0, id="column_pairs_with_row"),
        # pycel-excelcompiler: INDEX(COLUMN(A1:B1);1;2) is 2.
        pytest.param("=INDEX(COLUMN(A1:B1);1;2)", [], 2.0, id="index_of_column_numbers"),
        # FREQUENCY is a column too: 1*1 + 2*2 + 3*0.
        pytest.param("=SUMPRODUCT(ROW(A1:A3)*FREQUENCY(B1:B3;C1:C2))", [[[1], [2], [2]], [[1], [2]]], 5.0, id="row_pairs_with_frequency"),
        # TREND has the shape of its x values: 1*2 + 2*4 + 3*6.
        pytest.param("=SUMPRODUCT(ROW(A1:A3)*TREND(B1:B3;A1:A3))", [[[1], [2], [3]], [[2], [4], [6]]], 28.0, id="row_pairs_with_trend"),
    ],
)
def test_row_and_column_numbers_have_the_range_shape(formula, data, expected):
    assert exec_result(translate_formula(formula, "E1"), data) == expected


@pytest.mark.parametrize(
    ("formula", "ok"),
    [
        # The statistics rows of LINEST and LOGEST are not ported (lo-spreadsheet-index:
        # INDEX(LOGEST(...;TRUE();TRUE());2;1) is a standard error, not a coefficient).
        pytest.param("=INDEX(LOGEST(K11:O11;K12:O12;TRUE();TRUE());2;1)", False, id="logest_stats"),
        pytest.param("=LINEST(A1:A5;B1:B5;TRUE();FALSE())", True, id="linest_no_stats"),
        pytest.param("=LINEST(A1:A5;B1:B5)", True, id="linest_default"),
    ],
)
def test_regression_statistics_stay_native(formula, ok):
    assert translate_formula(formula, "Z1").ok is ok


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        # A quoted error is text, also when an IF branch gives it to ISNA or TYPE.
        pytest.param('=ISNA(IF(TRUE();"#N/A";"x"))', False, id="isna_of_branch"),
        pytest.param('=TYPE("#N/A")', 2.0, id="type_of_literal"),
        pytest.param('=TYPE(IF(TRUE();"#N/A";1))', 2.0, id="type_of_branch"),
    ],
)
def test_quoted_error_text_in_a_branch_stays_text(formula, expected):
    assert exec_result(translate_formula(formula, "Z1"), []) == expected


@pytest.mark.parametrize(
    ("formula", "cell", "expected"),
    [
        # A cell holding the text FALSE stays text at the bridge; as a condition Calc reads it as FALSE.
        pytest.param("=IF(A1;1;2)", "FALSE", 2, id="if_text_false"),
        pytest.param("=IF(A1;1;2)", "TRUE", 1, id="if_text_true"),
        pytest.param("=IF(A1;1;2)", 0.0, 2, id="if_zero"),
        pytest.param("=NOT(A1)", "FALSE", True, id="not_text_false"),
    ],
)
def test_cell_condition_reads_text_logicals(formula, cell, expected):
    res = translate_formula(formula, "Z1")
    assert eval(res.code, {"calc": calc, "np": np, "math": math, "data": CalcRange([[cell]])}) == expected


@pytest.mark.parametrize(
    ("formula", "cell", "expected"),
    [
        # Each result is LibreOffice 26.8's for a cell holding this text.
        pytest.param("=ABS(A1*2)", "5", 10, id="times"),
        pytest.param("=ABS(A1+A1)", "5", 10, id="plus"),
        pytest.param("=ABS(-A1)", "5", 5, id="sign"),
        pytest.param("=ABS(A1^2)", "5", 25, id="power"),
        pytest.param("=ABS(A1%)", "5", 0.05, id="percent"),
        pytest.param("=ABS(A1+1)", "TRUE", 2, id="logical_text"),
        pytest.param("=ABS(A1*2)", "2001-01-02", 73786, id="date_text"),
        pytest.param('=ABS("5"*2)', "x", 10, id="literal"),
        pytest.param("=IF(TRUE();--LEFT(A1;2)*2;0)", "12ab", 24, id="text_function"),
        pytest.param('=REGEX(A1;"[0-9]+")*2', "a5", 10, id="regex"),
        pytest.param('=TEXTBEFORE(A1;"-")*2', "7-x", 14, id="text_before"),
        pytest.param('=TEXTAFTER(A1;"-")*2', "x-7", 14, id="text_after"),
        pytest.param("=ASC(A1)*2", "5", 10, id="asc"),
        pytest.param("=ENCODEURL(A1)*2", "5", 10, id="encode_url"),
        pytest.param("=BASE(5;2)*2", "x", 202, id="base"),
        pytest.param("=DEC2BIN(5)*2", "x", 202, id="dec2bin"),
        pytest.param('=HEX2BIN("5")+1', "x", 102, id="hex2bin"),
        pytest.param('=ABS((A1&"0")*2)', "5", 100, id="joined"),
        pytest.param("=ABS(IF(TRUE();A1;0)*2)", "5", 10, id="if_branch"),
    ],
)
def test_arithmetic_reads_the_number_in_a_text(formula, cell, expected):
    res = translate_formula(formula, "Z1", text_cells={"A1"})
    assert eval(res.code, {"calc": calc, "np": np, "math": math, "data": CalcRange([[cell]])}) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("formula", "values", "text_cells", "expected"),
    [
        pytest.param('=IF(A1<B1;"less";"no")', [5.0, "X"], {"B1"}, "less", id="number_below_text"),
        pytest.param('=IF(A1=B1;"same";"no")', ["abc", "ABC"], {"A1", "B1"}, "same", id="case_insensitive_text"),
        pytest.param("=IF(LEFT(A1;1)=B1;1;0)", ["abc", "A"], set(), 1, id="text_function_vs_cell"),
    ],
)
def test_comparison_with_text_uses_calc_rules(formula, values, text_cells, expected):
    res = translate_formula(formula, "Z1", text_cells=text_cells)
    assert res.ok
    assert exec_result(res, values) == expected


@pytest.mark.parametrize(
    ("formula", "values", "text_cells", "expected"),
    [
        pytest.param('=IF(TRUE();"#N/A";"ok")=IF(TRUE();"#N/A";"ok")', [], set(), True, id="quoted_if_branches"),
        pytest.param('=IF(IF(A1>0;"#N/A";"ok")=B1;1;0)', [1.0, "ok"], {"B1"}, 0, id="quoted_if_branch_vs_cell"),
        pytest.param('=(A1&"/A")=B1', ["#N", "#N/A"], {"A1", "B1"}, True, id="joined_text_vs_cell"),
        pytest.param("=A1=B1", ["#N/A", "#N/A"], {"A1", "B1"}, True, id="two_error_spelled_cells"),
        pytest.param("=IF(A1=B1;1;0)", ["#N/A", "x"], {"A1", "B1"}, 0, id="error_spelled_cell_in_if"),
    ],
)
def test_comparison_reads_error_spelled_text_as_text(formula, values, text_cells, expected):
    res = translate_formula(formula, "Z1", text_cells=text_cells)
    assert res.ok
    # Cells arrive as one-cell CalcRange values, matching how =PY() receives them from Calc.
    cells = [CalcRange([[v]]) for v in values]
    assert exec_result(res, cells) == expected


@pytest.mark.parametrize(
    "formula",
    [
        pytest.param('=IF(VLOOKUP("q";A1:B2;2;0)=C1;1;0)', id="if"),
        pytest.param('=NOT(VLOOKUP("q";A1:B2;2;0)=C1)', id="not"),
        pytest.param('=IFS(LEFT(VLOOKUP("q";A1:B2;2;0);1)=C1;1;TRUE();0)', id="ifs"),
    ],
)
def test_error_in_a_compared_side_is_the_result_of_the_condition(formula):
    res = translate_formula(formula, "Z1", text_cells={"C1"})
    assert res.ok
    with pytest.raises(CalcErrorValue, match="#N/A"):
        exec_result(res, [CalcRange([["a", "x"], ["b", "y"]]), CalcRange([["x"]])])


def test_comparison_intersects_branch_range_on_formula_row():
    res = translate_formula("=IF(C2>0;ABS(A1:A3);0)=5", "B2")
    assert res.ok
    assert res.data_ranges == ["C2", "A2"]


def test_comparison_of_two_number_cells_stays_plain():
    res = translate_formula('=IF(A1<B1;"less";"no")', "Z1")
    assert res.ok
    assert res.code == "('less' if (data[0] < data[1]) else 'no')"


def test_arithmetic_on_text_that_is_no_number_is_an_error():
    # lo-logical-iferror A15: a NaN would compare as false and pick a branch of the IF.
    assert exec_result(translate_formula('=IFERROR(IF("foo"+1<=1;0;1);"bad")', "Z1"), []) == "bad"


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("=ISNUMBER(A1*1)", False), ("=ISNUMBER(--A1)", False), ("=IF(ISNUMBER(A1*1);A1*1;0)", 0),
        ("=ISTEXT(A1*1)", False), ("=ISNONTEXT(A1*1)", True), ("=ISLOGICAL(A1*1)", False), ("=TYPE(A1*1)", 16),
        ("=ISLOGICAL(A1+1<2)", False), ("=TYPE(2>A1+1)", 16), ("=ISNUMBER(A1+1=2)", False),
    ],
)
def test_type_test_of_arithmetic_on_text(formula, expected):
    # The usual test for a typed number, with "abc" in A1. Each result is LibreOffice 26.8's.
    res = translate_formula(formula, "Z1", text_cells={"A1"})
    assert eval(res.code, {"calc": calc, "np": np, "math": math, "data": CalcRange([["abc"]])}) == expected


def test_arithmetic_on_a_number_cell_stays_plain():
    assert translate_formula("=ABS(A1*2)", "Z1").code == "np.abs((data * 2))"


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        # Each result is LibreOffice 26.8's.
        pytest.param("=SUM(A1:A3;)", 16, id="sum"),
        pytest.param("=COUNT(3;)", 2, id="count"),
        pytest.param("=MAX(-3;)", 0, id="max"),
        pytest.param("=AVERAGE(3;)", 1.5, id="average"),
        pytest.param("=MATCH(3;A1:A3;)", 2, id="match_exact"),
        pytest.param("=ROUND(2.567;)", 3, id="round"),
        pytest.param("=PMT(0.01;12;100;;1)", -8.796909770132842, id="pmt"),
    ],
)
def test_left_out_argument_is_zero(formula, expected):
    assert exec_result(translate_formula(formula, "Z1"), [[[5], [3], [8]]]) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("formula", "ok"),
    [
        # SUBTOTAL leaves out filtered rows and other SUBTOTAL cells in its range: with 1, =SUBTOTAL(9;A1:A1)
        # and 5 in A1:A3, =SUBTOTAL(9;A1:A3) is 6 and =SUM(A1:A3) is 7.
        pytest.param("=SUBTOTAL(9;A1:A5)", False, id="subtotal"),
        pytest.param("=AGGREGATE(9;0;A1:A3)", False, id="aggregate_skips_subtotals"),
        pytest.param("=AGGREGATE(9;5;A1:A3)", False, id="aggregate_skips_hidden_rows"),
        pytest.param("=AGGREGATE(9;4;A1:A3)", True, id="aggregate_skips_nothing"),
        pytest.param("=AGGREGATE(9;6;A1:A3)", True, id="aggregate_skips_errors"),
    ],
)
def test_totals_that_depend_on_the_sheet_stay_native(formula, ok):
    assert translate_formula(formula, "Z1").ok is ok


def test_sheet_name_keeps_its_outer_spaces():
    # enron-32: the sheet is named 'TCO Stg  ', and 'TCO Stg' is #NAME?.
    res = translate_formula("=SUM($'TCO Stg  '.C8:E8)", "F8")
    assert res.ok and res.data_ranges == ["'TCO Stg  '.C8:E8"]


def test_left_out_text_argument_stays_native():
    # Calc reads it as "", not 0: =LEFT(;1) is "", while the left-out count in =LEFT("abc";) is 0.
    assert not translate_formula("=LEFT(;1)", "Z1").ok
    assert not translate_formula("=RIGHT(;1)", "Z1").ok
    assert exec_result(translate_formula('=LEFT("abc";)', "Z1"), []) == ""


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        # B: named comparison helpers and is_empty
        pytest.param('=IF(A1="Yes";1;0)', "1 if calc.eq(data, 'Yes') else 0", id="eq"),
        pytest.param('=IF(A1<>"Yes";1;0)', "1 if calc.ne(data, 'Yes') else 0", id="ne"),
        pytest.param('=IF(A1<"m";1;0)', "1 if calc.lt(data, 'm') else 0", id="lt"),
        pytest.param('=IF(A1<="m";1;0)', "1 if calc.le(data, 'm') else 0", id="le"),
        pytest.param('=IF(A1>"m";1;0)', "1 if calc.gt(data, 'm') else 0", id="gt"),
        pytest.param('=IF(A1>="m";1;0)', "1 if calc.ge(data, 'm') else 0", id="ge"),
        pytest.param('=IF(A1="";0;B1)', "0 if calc.is_empty(data[0]) else data[1]", id="is_empty_rhs"),
        pytest.param('=IF(""=A1;0;B1)', "0 if calc.is_empty(data[0]) else data[1]", id="is_empty_lhs"),
        pytest.param('=IF(A1<>"";B1;0)', "data[1] if not calc.is_empty(data[0]) else 0", id="not_is_empty"),
        pytest.param('=IF(A1:A3="";1;0)', "1 if calc.eq(data, '') else 0", id="range_against_empty_keeps_eq"),
        # C: one calc.join for & runs and CONCATENATE
        pytest.param('=LEFT(A1;3)&"-"&B1', "calc.join(calc.left(data[0], 3), '-', data[1])", id="join_run"),
        pytest.param('=A1&(B1&" ")&C1', "calc.join(data[0], data[1], ' ', data[2])", id="join_nested_brackets"),
        pytest.param('=CONCATENATE(A1;"-";B1)', "calc.join(data[0], '-', data[1])", id="concatenate_uses_join"),
        # E: plain AND/OR use Python's and/or; anything else keeps calc.and_/or_
        pytest.param('=IF(AND(A1>0;B1<5;C1<>"");1;0)', "1 if data[0] > 0 and data[1] < 5 and not calc.is_empty(data[2]) else 0", id="plain_and"),
        pytest.param("=IF(OR(A1=0;B1>=10%);1;0)", "1 if data[0] == 0 or data[1] >= 0.1 else 0", id="plain_or_with_percent"),
        pytest.param("=IF(AND(B1<>0;A1/B1>2);1;0)", "1 if calc.logical(calc.and_(data[0] != 0, data[1] / data[0] > 2)) else 0", id="computed_and_stays_helper"),
        pytest.param("=IF(AND(A1:A3>0);1;0)", "1 if calc.logical(calc.and_(calc.gt(data, 0))) else 0", id="range_and_stays_helper"),
        pytest.param('=IF(AND(A1="Yes";B1>0);1;0)', "1 if calc.logical(calc.and_(calc.eq(data[0], 'Yes'), data[1] > 0)) else 0", id="text_test_and_stays_helper"),
        pytest.param('=IF(AND(LEFT(A1;1)="";B1>0);1;0)', "1 if calc.logical(calc.and_(calc.eq(calc.left(data[0], 1), ''), data[1] > 0)) else 0", id="computed_against_empty_and_stays_helper"),
        pytest.param('=IF(AND(A1>="";B1>0);1;0)', "1 if calc.logical(calc.and_(calc.ge(data[0], ''), data[1] > 0)) else 0", id="ordered_against_empty_and_stays_helper"),
        # F: IF(ISERROR(x);y;x) becomes calc.iferror; ISNA stays
        pytest.param('=IF(ISERROR(A1/B1);"";A1/B1)', "calc.iferror(lambda: data[0] / data[1], '')", id="if_iserror_to_iferror"),
        pytest.param("=IF(ISERROR(A1/B1);C1/D1;A1/B1)", "calc.iferror(lambda: data[0] / data[1], lambda: data[2] / data[3])", id="if_iserror_lazy_alt"),
        pytest.param("=IF(ISERROR(A1/B1);0;A1/C1)", "0 if calc.iserror_raised(lambda: calc.iserror(data[0] / data[1]), 'iserror') else data[0] / data[2]", id="if_iserror_of_another_value_stays"),
        pytest.param("=IF(ISNA(A1/B1);0;A1/B1)", "0 if calc.iserror_raised(lambda: calc.isna(data[0] / data[1]), 'isna') else data[0] / data[1]", id="if_isna_stays"),
        # G: percent literals and known row/column counts fold to plain numbers
        pytest.param("=A1*15%+ROWS(A1:A4)+COLUMNS(A1:C1)", "data * 0.15 + 4 + 3", id="percent_and_dim_counts"),
        pytest.param("=ROW()+COLUMN()+ROW($B$5)+COLUMN($C$2)", "7 + 4 + 5 + 3", id="row_and_column_numbers"),
    ],
)
def test_converted_code_is_short_to_read(formula, expected):
    res = translate_formula(formula, "D7")
    assert res.ok and res.code is not None
    assert readable_code(res.code, statements=False) == expected


@pytest.mark.parametrize(
    ("formula", "cells", "expected"),
    [
        # Calc's answers, read from LibreOffice 26.8.
        pytest.param("=IF(A1<57%;1;0)", {"A1": 0.57}, 0, id="percent_divides_by_100"),
        pytest.param("=IF(A1=(50+7)%;1;0)", {"A1": 0.57}, 1, id="expr_percent_divides_by_100"),
        pytest.param('=IF(A1="";0;5)', {"A1": "#N/A"}, 5, id="text_that_spells_an_error_is_not_empty"),
        pytest.param("=A1&B1&C1", {"A1": "#N/A", "B1": BLANK, "C1": "x"}, "#N/Ax", id="joined_text_may_spell_an_error"),
        pytest.param("=IF(AND(A1>0;B1<5);1;0)", {"A1": -1.0, "B1": "abc"}, 0, id="and_stops_at_the_first_false_test"),
        pytest.param("=SQRT(ROWS(A1:A2)^64)", {}, 4294967296, id="sqrt_rows_power_64"),
        pytest.param("=SQRT(200%^64)", {}, 4294967296, id="sqrt_percent_power_64"),
        pytest.param("=SQRT(2^64)", {}, 4294967296, id="sqrt_int_power_64"),
        pytest.param("=SQRT(A1^4)", {"A1": 100000}, 1e10, id="sqrt_cell_power_4"),
        pytest.param("=INT(A1*100)", {"A1": 0.57}, 57, id="int_matches_calc_rounding"),
        pytest.param("=TRUNC(A1*100)", {"A1": 0.57}, 57, id="trunc_matches_calc_rounding"),
        pytest.param("=TRUNC(-A1*100)", {"A1": 0.57}, -57, id="trunc_negative_matches_calc_rounding"),
        pytest.param("=INT(A1)", {"A1": -1.5}, -2, id="int_negative_floors"),
        pytest.param("=INT(A1%*100)", {"A1": 57}, 57, id="int_of_cell_percent_times_100"),
        pytest.param('=IFNA(NA()&(1/A1);"caught")', {"A1": 0}, "caught", id="join_leftmost_na_wins"),
    ],
)
def test_shorter_code_gives_calcs_answer(formula, cells, expected):
    res = translate_formula(formula, "D7")
    assert res.ok and res.code is not None
    locs = {"data": cell_data(res, cells), "np": np, "calc": calc, "math": math, "dt": dt}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == expected


def test_join_leftmost_div0_is_not_caught_by_ifna():
    res = translate_formula('=IFNA((1/A1)&NA();"caught")', "D7")
    assert res.ok and res.code is not None
    locs = {"data": cell_data(res, {"A1": 0}), "np": np, "calc": calc, "math": math, "dt": dt}
    with pytest.raises(ZeroDivisionError):
        exec(f"result = {res.code}", locs)


@pytest.mark.parametrize(
    ("formula", "expected_ranges", "cell_val", "expected"),
    [
        ("=COUNTBLANK(A1)", ["A1:A1"], BLANK, 1),
        ("=COUNTBLANK(A1)", ["A1:A1"], "", 1),
        ("=COUNTBLANK(A1)", ["A1:A1"], 0, 0),
        ("=COUNTBLANK(Sheet1.A1)", ["Sheet1.A1:A1"], BLANK, 1),
    ],
)
def test_countblank_single_cell_passes_one_cell_range(formula, expected_ranges, cell_val, expected):
    res = translate_formula(formula, "B1")
    assert res.ok and res.code is not None
    assert res.data_ranges == expected_ranges
    locs = {"data": cell_data(res, {"A1": cell_val}), "np": np, "calc": calc, "math": math, "dt": dt}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == expected


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ('=HOUR("14:30:00")', 14.0),
        ('=MINUTE("14:30:45")', 30.0),
        ('=SECOND("14:30:59")', 59.0),
    ],
)
def test_hour_minute_second_parse_text_times(formula, expected):
    res = translate_formula(formula, "B1")
    assert res.ok and res.code is not None
    assert exec_result(res, []) == expected


def test_holds_text_matches_self_sheet_prefix_only():
    same = translate_formula("=Sheet1.B1+1", "C1", text_cells={"B1"}, sheet_name="Sheet1")
    assert same.ok and same.code == "(calc.number(data) + 1)"
    lower = translate_formula("=sheet1.$B$1+1", "C1", text_cells={"B1"}, sheet_name="Sheet1")
    assert lower.ok and lower.code == "(calc.number(data) + 1)"
    other = translate_formula("=Sheet2.B1+1", "C1", text_cells={"B1"}, sheet_name="Sheet1")
    assert other.ok and other.code == "(data + 1)"
    branch = translate_formula("=IF(A1=1;Sheet1.B1;0)+1", "C1", text_cells={"B1"}, sheet_name="Sheet1")
    assert branch.ok and "calc.number(" in branch.code
