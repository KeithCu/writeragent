"""Text functions write numbers and logical values the way Calc does.

Calc writes a number in text in its General format: a whole number below 2**53 in full,
otherwise 15 significant digits with an exponent of at least three digits from 1E15 or
1E-15 on. A logical value inside a formula is the number 1 or 0, so LEFT(TRUE();2) is "1".
Expected values were checked in LibreOffice 26.8.
"""

from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.calc.spreadsheet_import.translate import translate_formula
from tests.calc.import_data import BLANK, cell_data, with_blank_flags
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_util import CalcErrorValue, NA_NAN, nan_error_code, py_str


def run(formula: str, data=None):
    res = translate_formula(formula, "Z1")
    assert res.ok, res.reason
    locs = {"data": with_blank_flags(res, [] if data is None else data), "np": np, "calc": calc, "math": math, "dt": dt}
    exec(f"result = {res.code}", locs)
    return locs["result"]


def err(value) -> int | None:
    return nan_error_code(value) if isinstance(value, float) and math.isnan(value) else None


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (2.0, "2"),
        (1.1, "1.1"),
        (1 / 3, "0.333333333333333"),
        (1e15, "1000000000000000"),
        (2.0**53, "9.00719925474099E+015"),
        (1e20, "1E+020"),
        (1e-7, "0.0000001"),
        (1e-15, "1E-015"),
        (0.1 + 0.2, "0.3"),
        (True, "TRUE"),
        (None, ""),
    ],
)
def test_py_str_writes_values_as_calc(value, text):
    assert py_str(value) == text


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        pytest.param("=LEFT(TRUE();2)", None, "1", id="left_logical_is_one"),
        pytest.param("=RIGHT(FALSE())", None, "0", id="right_logical_is_zero"),
        # Probed in LibreOffice 26.8: a computed logical is 1 or 0 as text too.
        pytest.param("=LEFT(IF(1>0;TRUE();FALSE());2)", None, "1", id="left_logical_if_is_one"),
        pytest.param("=LEFT(IF(1>2;TRUE());2)", None, "0", id="left_logical_if_omitted_else_is_zero"),
        pytest.param('=(1>0)&"x"', None, "1x", id="join_comparison_is_one"),
        pytest.param('="a"&FALSE()', None, "a0", id="join_false_is_zero"),
        pytest.param('=EXACT(TRUE();"TRUE")', None, False, id="exact_logical_is_a_number"),
        pytest.param("=LEN(1/3)", None, 17.0, id="len_of_a_fraction_uses_15_digits"),
        pytest.param("=UPPER(1E-20)", None, "1E-020", id="upper_of_a_small_number"),
        pytest.param("=LEN(A1)", CalcRange([[2.0]]), 1.0, id="len_of_a_whole_number_cell"),
        pytest.param("=CONCAT(A1:B2)", CalcRange([[2.0, 2.9999], [3.0, 3.5]]), "22.999933.5", id="concat_range_numbers"),
        pytest.param('=CONCAT(A1:B2;"-")', CalcRange([["A", None], ["C", 1.5]]), "AC1.5-", id="concat_range_blank_adds_nothing"),
        pytest.param('=CONCAT(1=1;"x")', None, "1x", id="concat_comparison_is_one"),
        pytest.param('=REPLACE("ABCDEF";"3.9";"40";"x")', None, "ABx", id="replace_text_start"),
        pytest.param('=REPLACE("ABCDEF";2.9;1.9;"x")', None, "AxCDEF", id="replace_truncates"),
        pytest.param('=REPLACE("ABCDEF";9;1;"x")', None, "ABCDEFx", id="replace_past_the_end"),
    ],
)
def test_text_functions_match_calc(formula, data, expected):
    result = run(formula, data)
    if isinstance(expected, bool):
        assert bool(result) is expected
    else:
        assert result == expected


@pytest.mark.parametrize(
    "formula",
    ['=REPLACE("ABCDEF";-3;4;"xx")', '=REPLACE("ABCDEF";0;1;"x")', '=REPLACE("ABCDEF";2;-1;"x")'],
)
def test_replace_bad_position_is_err502(formula):
    assert err(run(formula)) == 502


def test_concat_returns_the_error_inside_a_range():
    assert err(run("=CONCAT(A1:A2)", CalcRange([[1.0], [NA_NAN]]))) == nan_error_code(NA_NAN)


def test_concatenate_of_a_range_stays_native():
    assert not translate_formula("=CONCATENATE(A1:A3)", "Z1").ok


def test_joins_of_single_cells_tell_blank_from_zero():
    # Each cell is passed as A1:A1, so an empty cell joins as "" and a 0 as "0".
    res = translate_formula("=CONCAT(A1;B1)", "Z1")
    assert res.ok
    locs = {"data": cell_data(res, {"A1": BLANK, "B1": 0}), "np": np, "calc": calc, "math": math, "dt": dt}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == "0"
    res = translate_formula('=CONCATENATE(A1;"x")', "Z1")
    locs = {"data": cell_data(res, {"A1": ""}), "np": np, "calc": calc, "math": math, "dt": dt}
    exec(f"result = {res.code}", locs)
    assert locs["result"] == "x"


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ('="#N/A"&"x"', "#N/Ax"),
        ('="x"&" #N/A"', "x #N/A"),
        ('="err:502"&"x"', "err:502x"),
        ('=CONCATENATE("#N/A";"x")', "#N/Ax"),
        ('=CONCAT("#N/A";"x")', "#N/Ax"),
        ('=REPLACE("#N/A";2;1;"x")', "#x/A"),
        ('=LEN("#DIV/0!")', 7.0),
        ('=EXACT("#N/A";"#N/A")', True),
    ],
)
def test_quoted_error_text_is_text(formula, expected):
    assert run(formula) == expected


@pytest.mark.parametrize(
    ("formula", "data", "expected"),
    [
        pytest.param('=A1&"x"', CalcRange([["#N/A"]]), "#N/Ax", id="cell_error_text_in_join"),
        pytest.param('=CONCATENATE(A1;"x")', CalcRange([["#N/A"]]), "#N/Ax", id="cell_error_text_in_concatenate"),
        pytest.param("=LEN(A1)", CalcRange([["#N/A"]]), 4.0, id="cell_error_text_in_len"),
        pytest.param('=A1&" #N/A"', CalcRange([["ok"]]), "ok #N/A", id="leading_space_error_text_in_join"),
        pytest.param('="err:502"&A1', CalcRange([["ok"]]), "err:502ok", id="lowercase_err_text_in_join"),
        pytest.param(
            '=IFERROR(VLOOKUP("missing";A1:B2;2;0);"#N/A")&" (missing)"',
            CalcRange([["k", 1], ["m", 2]]),
            "#N/A (missing)",
            id="iferror_fallback_literal_in_join",
        ),
        pytest.param(
            '=LEN(IFERROR(VLOOKUP("missing";A1:B2;2;0);"#N/A"))',
            CalcRange([["k", 1], ["m", 2]]),
            4.0,
            id="iferror_fallback_literal_in_len",
        ),
        pytest.param('=IF(A1>0;"#N/A";"ok")&"!"', 1.0, "#N/A!", id="if_branch_literal_in_join"),
        pytest.param('=LEN(IF(A1>0;"#N/A";"ok"))', 1.0, 4.0, id="if_branch_literal_in_len"),
    ],
)
def test_cell_and_branch_error_spelled_text_stays_text(formula, data, expected):
    assert run(formula, data) == expected


@pytest.mark.parametrize(
    ("formula", "data", "expected_token"),
    [
        pytest.param('="0x"&DEC2HEX(A1)', 1e12, "Err:502", id="join_dec2hex_out_of_range"),
        pytest.param('=CONCATENATE("0x";DEC2HEX(A1))', 1e12, "Err:502", id="concatenate_dec2hex_out_of_range"),
        pytest.param('="0x"&NA()', None, "#N/A", id="join_na"),
        pytest.param('=CONCATENATE("0x";NA())', None, "#N/A", id="concatenate_na"),
        pytest.param('="0x"&VLOOKUP("missing";A1:B2;2;0)', CalcRange([["k", 1], ["m", 2]]), "#N/A", id="join_vlookup_miss"),
        pytest.param('=CONCATENATE("0x";VLOOKUP("missing";A1:B2;2;0))', CalcRange([["k", 1], ["m", 2]]), "#N/A", id="concatenate_vlookup_miss"),
        pytest.param("=LEN(DEC2HEX(A1))", 1e12, "Err:502", id="len_error"),
        pytest.param("=LOWER(DEC2HEX(A1))", 1e12, "Err:502", id="lower_error"),
        pytest.param("=UPPER(DEC2HEX(A1))", 1e12, "Err:502", id="upper_error"),
        pytest.param("=PROPER(DEC2HEX(A1))", 1e12, "Err:502", id="proper_error"),
        pytest.param('=EXACT("a";DEC2HEX(A1))', 1e12, "Err:502", id="exact_error"),
        pytest.param("=LEN(NA())", None, "#N/A", id="len_na"),
        pytest.param('=EXACT("a";NA())', None, "#N/A", id="exact_na"),
        pytest.param('=IF(A1>0;NA();"ok")&"!"', 1.0, "#N/A", id="real_na_in_if_branch_join"),
        pytest.param('=LEN(IF(A1>0;NA();"ok"))', 1.0, "#N/A", id="real_na_in_if_branch_len"),
    ],
)
def test_error_inside_join_and_text_functions_propagates(formula, data, expected_token):
    with pytest.raises(CalcErrorValue) as exc_info:
        run(formula, data)
    assert exc_info.value.token == expected_token


def test_error_inside_join_works_with_iferror_and_ifna():
    assert run('=IFERROR("0x"&DEC2HEX(A1);"bad")', 1e12) == "bad"
    assert run('=IFERROR(CONCATENATE("0x";DEC2HEX(A1));"bad")', 1e12) == "bad"
    assert run('=IFNA("0x"&NA();"bad")') == "bad"
    assert run('=IFNA(CONCATENATE("0x";NA());"bad")') == "bad"
    with pytest.raises(CalcErrorValue) as exc_info:
        run('=IFNA("0x"&DEC2HEX(A1);"bad")', 1e12)
    assert exc_info.value.token == "Err:502"


def test_concat_skips_a_plain_nan_blank_in_a_referenced_range():
    from plugin.scripting.calc_range import CalcRange

    # A blank in a large numeric range arrives as a plain NaN; CONCAT(D1:D3) is "13" in Calc.
    assert calc.concat(CalcRange([[1.0], [float("nan")], [3.0]])) == "13"
