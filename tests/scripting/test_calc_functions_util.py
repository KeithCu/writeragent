# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.scripting.venv.calc_functions_util."""

from __future__ import annotations

from decimal import Decimal
import datetime as dt
import math
import numpy as np
import pytest

import plugin.scripting.calc_functions as calc
from plugin.scripting.calc_range import CalcRange
from plugin.scripting.venv.calc_functions_a_c import (
    _int_bitwise,
    _int_shift,
)
from plugin.scripting.venv.calc_functions_d_h import _dollar_frac
from plugin.scripting.venv.calc_functions_t_z import _find_match_index
from plugin.scripting.venv.doc_settings import DocSettings, reset_doc_settings, set_doc_settings
from plugin.scripting.venv.calc_functions_util import (
    CalcErrorValue,
    CalcText,
    DIV0_NAN,
    ILLEGAL_ARGUMENT_NAN,
    NA_NAN,
    _approx_equal,
    approx_floor,
    approx_value,
    argument_error,
    as_nonzero,
    build_holiday_set,
    calc_function,
    cell_text,
    collect_a_values,
    criteria_reduce,
    criterion_error,
    extract_numeric_array,
    format_quantized,
    nan_error_code,
    sorted_lookup,
    parse_datetime_serial,
    propagate_errors,
    py_str,
    stack_grids,
    whole_number,
    match_criteria,
    npf_result,
    _orient_columns,
    parse_weekend,
    round_half_up,
    serial_to_date,
    compare_cells,
    date_to_serial,
    search_mode,
    with_search_mode,
    string_position,
    wildcard_fullmatch,
    clean_paired_arrays,
    coupon_schedule,
    is_calc_error,
    is_coded_error,
    multi_criteria_mask,
    number_text,
    pearson_covar,
)



def test_npf_result_valid_and_invalid():
    # PMT(0.05/12, 60, 10000) approx -188.71
    res = npf_result("pmt", 0.05 / 12, 60, 10000, 0, 0)
    assert abs(res - (-188.712336)) < 1e-2

    # Invalid input should return NaN, not raise exception
    assert math.isnan(npf_result("pmt", "invalid", 60, 10000, 0, 0))
    assert math.isnan(npf_result("unknown_func", 1, 2, 3))


def test_wildcard_fullmatch():
    assert wildcard_fullmatch("apple", "apple") is True
    assert wildcard_fullmatch("app*", "apple") is True
    assert wildcard_fullmatch("*ple", "apple") is True
    assert wildcard_fullmatch("a??le", "apple") is True
    assert wildcard_fullmatch("a?le", "apple") is False
    assert wildcard_fullmatch("*banana*", "green banana fruit") is True
    assert wildcard_fullmatch("*banana*", "apple") is False


def test_match_criteria_comparisons():
    # Numeric comparisons
    assert match_criteria(10, ">5") is True
    assert match_criteria(5, ">5") is False
    assert match_criteria(5, ">=5") is True
    assert match_criteria(4, "<=5") is True
    assert match_criteria(5, "<>5") is False
    assert match_criteria(6, "<>5") is True
    assert match_criteria(5, "=5") is True
    assert match_criteria(5, "5") is True

    # Numeric criterion vs text cell: Excel treats text as not matching numbers
    assert match_criteria("abc", ">5") is False
    assert match_criteria("abc", "<=5") is False
    assert match_criteria("abc", "<>5") is True
    assert match_criteria("text", ">0") is False
    assert match_criteria(None, ">0") is False
    assert match_criteria(0, ">0") is False
    assert match_criteria(float("inf"), ">0") is True

    # String comparison
    assert match_criteria("apple", "apple") is True
    assert match_criteria("apple", "=apple") is True
    assert match_criteria("orange", "<>apple") is True

    # Huge ints are not floats. They follow the text-cell rule instead of raising.
    huge = 10**400
    assert match_criteria(huge, ">5") is False
    assert match_criteria(huge, "<>5") is True
    assert match_criteria(huge, huge) is True
    # float("1" + 400 zeros) is inf, not OverflowError, so this is 5 > inf.
    assert match_criteria(5, ">" + str(huge)) is False

    # Operator prefixes still parse when the criterion text contains a line break.
    assert match_criteria("foo\nbar", "=foo\nbar") is True
    assert match_criteria("a\nb", "<>c\nd") is True
    assert match_criteria("a\nb", "<>a\nb") is False


def test_find_match_index():
    arr = ["apple", "banana", "cherry", "date"]

    # Exact match
    assert _find_match_index("cherry", arr, match_mode=0) == 2
    assert _find_match_index("pear", arr, match_mode=0) is None

    # Search mode -1 (last to first)
    arr_dup = ["a", "b", "c", "b", "d"]
    assert _find_match_index("b", arr_dup, match_mode=0, search_mode=1) == 1
    assert _find_match_index("b", arr_dup, match_mode=0, search_mode=-1) == 3

    # Numeric next smaller / larger
    num_arr = [10, 20, 30, 40]
    assert _find_match_index(25, num_arr, match_mode=-1) == 1  # 20
    assert _find_match_index(25, num_arr, match_mode=1) == 2   # 30

    # Wildcard
    assert _find_match_index("c*", arr, match_mode=2) == 2     # cherry
    assert _find_match_index("?ate", arr, match_mode=2) == 3   # date


def test_string_position_out_of_range_returns_minus_one():
    assert string_position(-5) == -1
    assert string_position(2**31) == -1
    assert string_position(float("inf")) == -1
    assert string_position(3.9) == 3


def test_cell_text_rejects_multicell_range():
    with pytest.raises(TypeError):
        cell_text(CalcRange([["a"], ["b"]]))


def test_extract_numeric_array():
    data = [1.0, "text", True, False, 2.5, None, float("nan"), 3.0]

    # Default ignores text and bool, keeps finite and nan
    arr = extract_numeric_array(data)
    assert len(arr) == 4
    assert np.allclose(arr[:2], [1.0, 2.5])
    assert math.isnan(arr[2])
    assert arr[3] == 3.0

    # Ignore NaN
    arr_no_nan = extract_numeric_array(data, propagate_nan=False)
    assert np.allclose(arr_no_nan, [1.0, 2.5, 3.0])

    # Allow booleans
    arr_with_bool = extract_numeric_array([10.0, True, False], ignore_bool=False)
    assert np.allclose(arr_with_bool, [10.0, 1.0, 0.0])


def test_collect_a_values():
    # None is skipped (blank cell), while "" and "text" evaluate to 0.0
    res = collect_a_values([1.0, 2.0], True, False, "text", "", None, [3.0, np.bool_(True)])
    assert isinstance(res, np.ndarray)
    assert np.allclose(res, [1.0, 2.0, 1.0, 0.0, 0.0, 0.0, 3.0, 1.0])
    empty_res = collect_a_values()
    assert len(empty_res) == 0
    assert list(collect_a_values(10**400)) == [0.0]
    assert list(collect_a_values(-(10**400))) == [0.0]


def test_serial_to_date():
    # 46181 corresponds to 2026-06-08 (46181 + 693594 = 739775)
    assert serial_to_date(46181) == dt.date(2026, 6, 8)
    assert serial_to_date("46181") == dt.date(2026, 6, 8)
    assert serial_to_date(46181.75) == dt.date(2026, 6, 8)

    # Invalid values should return None without raising
    assert serial_to_date("invalid") is None
    assert serial_to_date(None) is None
    assert serial_to_date(float("nan")) is None
    assert serial_to_date(float("inf")) is None
    assert serial_to_date(100_000_000) is None  # Exceeds max ordinal


def test_build_holiday_set():
    assert build_holiday_set(None) == set()
    assert build_holiday_set([]) == set()

    # Scalar and list of serials
    h1 = build_holiday_set(46181)
    assert h1 == {dt.date(2026, 6, 8)}

    h2 = build_holiday_set([46181, "46182", "", None, "invalid", 46181])
    assert h2 == {dt.date(2026, 6, 8), dt.date(2026, 6, 9)}


def test_parse_weekend():

    # Standard numeric weekend codes
    assert parse_weekend(1) == {5, 6}   # Sat, Sun
    assert parse_weekend(2) == {6, 0}   # Sun, Mon
    assert parse_weekend(11) == {6}     # Sun only
    assert parse_weekend(17) == {5}     # Sat only

    # String masks (7 chars: 1 = non-working, 0 = working, Monday-first)
    assert parse_weekend("0000011") == {5, 6}
    assert parse_weekend("1000000") == {0}
    assert parse_weekend("0000000") == set()
    assert parse_weekend("1111111") == {0, 1, 2, 3, 4, 5, 6}

    # A string must be exactly seven characters of 0 or 1.
    assert math.isnan(parse_weekend("abc"))
    assert math.isnan(parse_weekend("1"))
    assert math.isnan(parse_weekend("0000012"))
    assert math.isnan(parse_weekend("00000110"))

    # Invalid numeric codes must return NaN
    assert math.isnan(parse_weekend(0))
    assert math.isnan(parse_weekend(8))
    assert math.isnan(parse_weekend(18))

    # Invalid non-numeric input returns NaN
    assert math.isnan(parse_weekend(None))


def test_int_bitwise():
    import operator

    assert _int_bitwise(operator.and_, 5, 3) == 1.0
    assert _int_bitwise(operator.or_, 5, 3) == 7.0
    assert _int_bitwise(operator.xor, 5, 3) == 6.0
    assert _int_bitwise(operator.and_, "5", "3") == 1.0

    with pytest.raises(ValueError):
        _int_bitwise(operator.and_, "invalid", 1)
    with pytest.raises(TypeError):
        _int_bitwise(operator.and_, None, 1)
    assert math.isnan(_int_bitwise(operator.and_, float("inf"), 1))
    # Bitwise range 0 <= n < 2^48
    max_val = (1 << 48) - 1
    assert not math.isnan(_int_bitwise(operator.and_, max_val, 1))
    assert math.isnan(_int_bitwise(operator.and_, max_val + 1, 1))
    assert math.isnan(_int_bitwise(operator.and_, -1, 1))


def test_int_shift():
    assert _int_shift(5, 2, left=True) == 20.0
    assert _int_shift(20, 2, left=False) == 5.0
    assert _int_shift(10, 0, left=True) == 10.0
    assert _int_shift(10, 0, left=False) == 10.0

    # Negative shift swaps direction (Calc / ODFF semantics)
    assert _int_shift(8, -1, left=True) == 4.0
    assert _int_shift(8, -1, left=False) == 16.0

    # Invalid / inf inputs return NaN
    with pytest.raises(ValueError):
        _int_shift("invalid", 1, left=True)
    assert math.isnan(_int_shift(1, float("inf"), left=True))
    assert math.isnan(_int_shift(float("inf"), 1, left=False))
    # Shift is only limited by float64 overflow on left shifts; large right shifts become 0.
    assert _int_shift(1, 54, left=True) == 2.0**54
    assert _int_shift(1, -54, left=True) == 0.0
    assert math.isnan(_int_shift(1, 1024, left=True))


def test_criteria_reduce():
    # Same range for criteria and values
    assert criteria_reduce([10, 20, 30, 40], [([10, 20, 30, 40], ">20")], sum) == 70.0

    # Separate value range with text and NaN filtering
    cond = ["yes", "no", "yes", "yes"]
    vals = [10.0, 20.0, "bad", 30.0]
    assert criteria_reduce(vals, [(cond, "yes")], sum) == 40.0

    # No matches returns 0 for sum
    assert criteria_reduce([1, 2, 3], [([1, 2, 3], ">10")], sum) == 0.0
    # Numeric text is skipped; booleans count as 1 or 0.
    assert criteria_reduce(["5", True, 4.0], [(["yes", "yes", "yes"], "yes")], sum) == 5.0
    assert criteria_reduce([float("nan"), 4.0], [(["x", "x"], "x")], sum) == 4.0
    assert criteria_reduce([1, "#N/A"], [([1, 1], 1)], sum) == "#N/A"
    res = criteria_reduce([1, DIV0_NAN], [([1, 1], 1)], sum)
    assert isinstance(res, float) and math.isnan(res) and nan_error_code(res) == 532
    assert criteria_reduce([1, 2], [([1, 2, 3], 1)], sum) is None


def test_dollar_fraction_terms():
    assert math.isclose(_dollar_frac(1.02, 4, to_decimal=True), 1.05)
    assert math.isclose(_dollar_frac(-1.02, 4, to_decimal=True), -1.05)
    assert math.isclose(_dollar_frac(1.5, 4, to_decimal=False), 1.2)
    assert math.isnan(_dollar_frac(1.02, 0, to_decimal=True))
    assert math.isnan(_dollar_frac(1.02, -4, to_decimal=False))
    with pytest.raises(ValueError):
        _dollar_frac("invalid", 4, to_decimal=True)
    with pytest.raises(ValueError):
        _dollar_frac(1.02, "invalid", to_decimal=True)
    assert math.isnan(_dollar_frac(1.02, float("inf"), to_decimal=True))
    assert math.isnan(_dollar_frac(1.02, float("-inf"), to_decimal=False))
    assert math.isnan(_dollar_frac(float("inf"), 4, to_decimal=True))
    assert math.isnan(_dollar_frac(float("-inf"), 4, to_decimal=False))
    assert math.isnan(_dollar_frac(float("nan"), 4, to_decimal=True))
    assert math.isnan(_dollar_frac(10**400, 4, to_decimal=True))


def test_match_criteria_wildcards_and_case():
    # Case insensitivity
    assert match_criteria("Apple", "apple") is True
    assert match_criteria("apple", "Apple") is True
    assert match_criteria("Banana", "<>banana") is False

    # Wildcards: *, ?, and ~ escape
    assert match_criteria("apple", "*pp*") is True
    assert match_criteria("apple", "a??le") is True
    assert match_criteria("apple", "*x*") is False
    assert match_criteria("a*b", "a~*b") is True
    assert match_criteria("ab", "a~*b") is False
    assert match_criteria("a?b", "a~?b") is True
    assert match_criteria("acb", "a~?b") is False

    # Blank matching: "=" matches empty/None, "<>" matches non-blank
    assert match_criteria("", "=") is True
    assert match_criteria(None, "=") is True
    assert match_criteria("hello", "=") is False
    assert match_criteria("", "<>") is False
    assert match_criteria(None, "<>") is False
    assert match_criteria("hello", "<>") is True

    # Operator allowlist: invalid operators like "><" do not match
    assert match_criteria(5, "><5") is False
    assert match_criteria(5, "=>5") is False


def test_is_calc_error_helper():
    assert is_calc_error(float("nan")) is True
    assert is_calc_error(np.nan) is True
    assert is_calc_error("#VALUE!") is True
    assert is_calc_error("#N/A") is True
    assert is_calc_error("#REF!") is True
    assert is_calc_error("Err:502") is True
    assert is_calc_error("#n/a") is False
    assert is_calc_error("#hashtag") is False
    assert is_calc_error("#1") is False
    assert is_calc_error("hello") is False
    assert is_calc_error(123) is False
    assert is_calc_error(True) is False


def test_is_coded_error_keeps_calc_text():
    # Quoted formula text that spells an error stays text.
    assert is_coded_error(CalcText("#N/A")) is False
    assert is_coded_error("#N/A") is True
    assert is_coded_error(DIV0_NAN) is True


@pytest.mark.parametrize(
    ("val", "expected"),
    [
        (0.1 + 0.2, "0.3"),
        (1 / 3, "0.333333333333333"),
        (1e-5, "0.00001"),
        (1e-10, "0.0000000001"),
        (1.5e-20, "1.5E-020"),
        (1e15, "1000000000000000"),
        (1234567890123456.0, "1234567890123456"),
        (1e20, "1E+020"),
        (12345678901234567890.0, "1.23456789012346E+019"),
        (1e-100, "1E-100"),
        (5.0, "5"),
        (float("inf"), "inf"),
    ],
)
def test_number_text_calc_general(val, expected):
    assert number_text(val) == expected


def test_criteria_text_compares_numbers_and_booleans():
    from plugin.scripting.venv import calc_functions

    cells = ["apple", 5.0, True, "#DIV/0!", None, "12", 1.5]
    assert calc_functions.countif(cells, "*") == 6
    assert calc_functions.countif(cells, "<>*") == 1
    assert calc_functions.countif(cells, "*5") == 2
    assert calc_functions.countif(cells, "1*") == 2
    assert calc_functions.countif(cells, "<>1*") == 5
    assert calc_functions.countif(cells, "T*") == 1
    assert calc_functions.countif(cells, ">a") == 1
    assert math.isclose(calc_functions.sumif([5.0, True, 1.5, None], "*"), 7.5)
    assert calc_functions.countif([0.1 + 0.2], "?.?") == 1


def test_calc_sort_key():
    from plugin.scripting.venv.calc_functions_n_s import _calc_sort_key

    # Order: numbers < text (case-insensitive) < bools < blanks/errors
    k_num = _calc_sort_key(10)
    k_str = _calc_sort_key("apple")
    k_str_upper = _calc_sort_key("APPLE")
    k_bool = _calc_sort_key(True)
    k_blank = _calc_sort_key(None)
    k_err = _calc_sort_key("#VALUE!")
    k_nan = _calc_sort_key(float("nan"))

    assert k_num[0] == 0
    assert k_str[0] == 1
    assert k_bool[0] == 2
    assert k_blank[0] == 3
    assert k_err[0] == 3
    assert k_nan[0] == 3

    assert k_num < k_str < k_bool < k_blank
    assert k_str == k_str_upper


def test_clean_paired_arrays():
    # Clean paired extraction
    res = clean_paired_arrays([1, 2, np.nan, 4], [10, 20, 30, 40])
    assert res is not None
    y, x = res
    assert np.array_equal(y, [1.0, 2.0, 4.0])
    assert np.array_equal(x, [10.0, 20.0, 40.0])

    # Length mismatch returns None
    assert clean_paired_arrays([1, 2], [1, 2, 3]) is None

    # Text cells return None
    assert clean_paired_arrays(["a", "b"], [1, 2]) is None


def test_round_half_up():
    assert round_half_up(2.5, 0) == Decimal("3")
    assert round_half_up(-2.5, 0) == Decimal("-3")
    assert round_half_up(1.25, 1) == Decimal("1.3")
    assert round_half_up(-1.25, 1) == Decimal("-1.3")
    assert round_half_up(0.5, 40) == Decimal("0.5")

    with pytest.raises(ValueError):
        round_half_up(0.5, 10**20)
    with pytest.raises(ValueError):
        round_half_up(float("nan"), 0)
    with pytest.raises(ValueError):
        round_half_up(float("inf"), 0)


def test_eval_d_criteria():
    from plugin.scripting.venv.calc_functions_d_h import _eval_d_criteria

    db = [["Tree", "Height"], ["Apple", 10], ["Pear", 15]]
    # Match Pear
    crit = [["Tree"], ["Pear"]]
    vals = _eval_d_criteria(db, "Height", crit)
    assert vals == [15]

    # No match returns empty list []
    crit_none = [["Tree"], ["Orange"]]
    vals_none = _eval_d_criteria(db, "Height", crit_none)
    assert vals_none == []

    # Invalid db or field returns None
    assert _eval_d_criteria("invalid_db", "Height", crit) is None
    assert _eval_d_criteria(db, 99, crit) is None
    assert _eval_d_criteria(db, "Height", "invalid_crit") is None

    # Text is skipped, TRUE is 1, NaN is missing. An unknown header is an error.
    mixed = [["Name", "Score"], ["A", "5"], ["B", True], ["C", 2.0], ["D", float("nan")]]
    mixed_crit = [["Name"], ["A"], ["B"], ["C"], ["D"]]
    raw = _eval_d_criteria(mixed, "Score", mixed_crit)
    assert raw[:3] == ["5", True, 2.0]
    assert len(raw) == 4 and isinstance(raw[3], float) and math.isnan(raw[3])
    assert _eval_d_criteria(mixed, "Score", [["Nope"], ["A"]]) is None

    # Duplicate database headers: the name is the first column. Index 2 is the second.
    dup = [["A", "A"], [1.0, 10.0], [2.0, 20.0]]
    dup_crit = [["A"], [">0"]]
    assert _eval_d_criteria(dup, "A", dup_crit) == [1.0, 2.0]
    assert _eval_d_criteria(dup, 2, dup_crit) == [10.0, 20.0]


def test_multi_criteria_mask():
    # Matching lengths
    pairs = [([1, 2, 3], ">1"), (["a", "b", "c"], "<>a")]
    mask = multi_criteria_mask(pairs)
    assert mask is not None
    assert list(mask) == [False, True, True]

    # Mismatched lengths returns None
    pairs_bad = [([1, 2], ">0"), ([1, 2, 3], ">0")]
    assert multi_criteria_mask(pairs_bad) is None

    # Same cell count, different shape. 2x3 and 3x2 both ravel to 6.
    wide = [[1, 2, 3], [4, 5, 6]]
    tall = [[1, 4], [2, 5], [3, 6]]
    assert multi_criteria_mask([(wide, ">0"), (tall, ">0")]) is None
    assert multi_criteria_mask([(wide, ">0")], base_shape=(3, 2)) is None
    same = multi_criteria_mask([(wide, ">3")], base_shape=(2, 3))
    assert same is not None
    assert list(same) == [False, False, False, True, True, True]


def test_coupon_schedule_calendar_stepping():
    # 2020-01-01 to 2020-06-01, freq=2, basis=0 (30/360)
    p_ser, c_ser, days_in_per, k, a_days, dsc_days = coupon_schedule(43831, 43983, 2, 0)
    assert p_ser == 43800.0  # 2019-12-01
    assert c_ser == 43983.0  # 2020-06-01
    assert days_in_per == 180.0
    assert k == 1.0
    assert a_days == 30.0  # 2019-12-01 to 2020-01-01 under 30/360
    assert dsc_days == 150.0  # 2020-01-01 to 2020-06-01 under 30/360

    # Invalid frequency or basis raises ValueError
    with pytest.raises(ValueError):
        coupon_schedule(43831, 43983, 3, 0)
    with pytest.raises(ValueError):
        coupon_schedule(43831, 43983, 2, 5)

    # Settlement >= maturity raises ValueError
    with pytest.raises(ValueError):
        coupon_schedule(43983, 43831, 2, 0)


def test_calc_function():
    @calc_function
    def normal_fn(x):
        return x * 2

    assert normal_fn(5) == 10

    @calc_function
    def error_fn(kind):
        if kind == "value_err":
            raise ValueError("bad value")
        if kind == "type_err":
            raise TypeError("bad type")
        if kind == "overflow_err":
            raise OverflowError("overflow")
        if kind == "zero_div":
            raise ZeroDivisionError("zero")
        if kind == "index_err":
            raise IndexError("index")
        return "ok"

    assert math.isnan(error_fn("value_err"))
    assert math.isnan(error_fn("type_err"))
    assert math.isnan(error_fn("overflow_err"))

    with pytest.raises(ZeroDivisionError):
        error_fn("zero_div")
    with pytest.raises(IndexError):
        error_fn("index_err")
    assert error_fn("none") == "ok"


def test_round_half_up_decimal_input():
    assert round_half_up(Decimal("0.285") * 100, 0) == Decimal("29")
    assert round_half_up(Decimal("-2.5"), 0) == Decimal("-3")
    with pytest.raises(ValueError):
        round_half_up(Decimal("Infinity"), 0)
    with pytest.raises(ValueError):
        round_half_up(Decimal("NaN"), 0)
    assert round_half_up(2.675, 2) == Decimal("2.68")


def test_format_quantized():
    assert format_quantized(Decimal("-0.00"), 2, commas=False) == "0.00"
    assert format_quantized(Decimal("-1234.57"), 2, commas=True) == "-1,234.57"
    assert format_quantized(Decimal("12"), -1, commas=False) == "12"


def test_orient_columns():
    y_1d = np.zeros(3)
    # 1-D length 3 gives shape (3, 1)
    arr_1d = np.array([1, 2, 3])
    assert _orient_columns(arr_1d, y_1d, 3, axis=0).shape == (3, 1)

    # a (2, 3) block with size=3, axis=0 is transposed to (3, 2)
    arr_2x3 = np.zeros((2, 3))
    assert _orient_columns(arr_2x3, y_1d, 3, axis=0).shape == (3, 2)

    # a (3, 2) block with size=3, axis=0 is unchanged
    arr_3x2 = np.zeros((3, 2))
    assert _orient_columns(arr_3x2, y_1d, 3, axis=0).shape == (3, 2)

    # a (2, 1) block with size=2, axis=1 becomes (1, 2)
    arr_2x1 = np.zeros((2, 1))
    assert _orient_columns(arr_2x1, np.zeros(2), 2, axis=1).shape == (1, 2)

    # 2-D known_y fixes orientation: column y keeps arr, row y transposes it
    col_y = np.zeros((3, 1))
    row_y = np.zeros((1, 3))
    assert _orient_columns(arr_3x2, col_y, 3, axis=0).shape == (3, 2)
    assert _orient_columns(arr_2x3, col_y, 3, axis=0).shape == (2, 3)
    assert _orient_columns(arr_2x3, row_y, 3, axis=0).shape == (3, 2)
    assert _orient_columns(arr_3x2, row_y, 3, axis=0).shape == (2, 3)

    # a scalar (0-d) is one 1×1 sample on either axis
    arr_0d = np.array(5)
    assert _orient_columns(arr_0d, y_1d, 1, axis=0).shape == (1, 1)
    assert _orient_columns(arr_0d, y_1d, 1, axis=1).shape == (1, 1)


@pytest.mark.parametrize(
    ("val", "expected"),
    [
        (None, False),
        ("", False),
        (" FALSE", False),
        ("False", False),
        ("0", False),
        (0.0, False),
        ("TRUE", True),
        ("true", True),
        ("1", True),
        (2, True),
        (True, True),
    ],
)
def test_as_nonzero_reads_calc_getbool(val, expected):
    assert as_nonzero(val) is expected


@pytest.mark.parametrize("val", ["yes", "WAHR", "abc"])
def test_as_nonzero_other_text_raises(val):
    with pytest.raises(ValueError):
        as_nonzero(val)


def test_as_nonzero_unwraps_one_cell():
    assert as_nonzero(CalcRange([[None]])) is False
    assert as_nonzero(CalcRange([["FALSE"]])) is False
    assert as_nonzero(CalcRange([["TRUE"]])) is True
    assert as_nonzero(CalcRange([[0]])) is False
    assert as_nonzero(CalcRange([[1]])) is True


def test_argument_error_unwraps_one_cell_nan():
    plain = argument_error(CalcRange([[float("nan")]]))
    assert isinstance(plain, float) and math.isnan(plain)
    assert math.isnan(argument_error(float("nan")))
    assert argument_error(CalcRange([[1, float("nan")]])) is None
    assert argument_error(CalcRange([["#DIV/0!"]])) == "#DIV/0!"


@pytest.mark.parametrize(
    ("crit", "expected_count", "expected_sum"),
    [
        ("Err:502", 1, 1.0),
        ("#DIV/0!", 1, 2.0),
        ("=", 1, 4.0),
        ("", 1, 4.0),
        ("<>", 6, 123.0),
        ("<>Err:502", 6, 126.0),
        ("<>#DIV/0!", 6, 125.0),
        ("Err*", 1, 1.0),
        (">a", 1, 16.0),
        ("<z", 1, 16.0),
    ],
)
def test_criteria_compare_errors_as_text(crit: str, expected_count: int, expected_sum: float):
    """Calc compares error cells by displayed text (ScQueryEvaluator::isQueryByValueForCell, getCellString in sc/source/core/data/queryevaluator.cxx)."""
    from plugin.scripting.venv import calc_functions as calc

    data = ["Err:502", "#DIV/0!", None, 3, "x", "#N/A", "#NUM!"]
    weights = [1, 2, 4, 8, 16, 32, 64]
    assert calc.countif(data, crit) == expected_count
    assert calc.sumif(data, crit, weights) == expected_sum


@pytest.mark.parametrize(
    ("x", "expected"),
    [
        (0.29 * 100, 29),
        (-0.5, -1),
        (-1e-17, -1),
        (2.9999999999999996, 3),
        (2.9999999999, 2),
        (1234567890123.9995, 1234567890123),
        (9007199254740991.0, 9007199254740991),
    ],
)
def test_approx_floor(x: float, expected: int):
    assert approx_floor(x) == expected


def test_approx_floor_non_finite():
    with pytest.raises(OverflowError):
        approx_floor(float("inf"))
    with pytest.raises(ValueError):
        approx_floor(float("nan"))


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (0.1 + 0.2, 0.3, True),
        (0.3, 0.30001, False),
        (1e15, 1e15 + 1, False),
        (0.0, 1e-300, False),
        (5.0, float("inf"), False),
        (1.7e308, -1.7e308, False),
        (float("inf"), float("inf"), True),
    ],
)
def test_approx_equal(a: float, b: float, expected: bool):
    assert _approx_equal(a, b) is expected


@pytest.mark.parametrize(
    ("crit", "expected"),
    [
        ("0.3", 3),
        ("=0.3", 3),
        ("<>0.3", 12),
        ("<0.3", 2),
        ("<=0.3", 4),
        (">0.3", 2),
        (">=0.3", 4),
        ("0", 2),
        ("FALSE", 3),
        ("#N/A", 1),
        ("TRUE", 3),
        ("=TRUE", 3),
        ("true", 3),
        ("<>TRUE", 12),
        (">=TRUE", 2),
        (True, 2),
        (False, 2),
        ("1", 3),
        ("<>1", 12),
        ("<>0", 13),
        (">FALSE", 4),
        (">0", 4),
        ("<1", 4),
        (">=1", 2),
        ("<=0", 2),
        ("tru*", 2),
        ("<>tru*", 13),
        ("TRUE ", 2),
        ("=", 2),
        ("", 2),
        ("<>", 13),
        (1, 2),
        (0, 2),
    ],
)
def test_criteria_numbers_follow_calc(crit: object, expected: int):
    from plugin.scripting.venv import calc_functions as calc

    col = [0.1 + 0.2, 1, True, False, 0, "1", "TRUE", "text", "#N/A", 0.3, "#DIV/0!", None, None, "0.3", "FALSE"]
    assert calc.countif(col, crit) == expected


def test_criteria_approx_and_booleans():
    from plugin.scripting.venv import calc_functions as calc

    assert calc.countif([0.1 + 0.2], 0.3) == 1
    assert calc.countif([1, True, "TRUE"], True) == 2
    assert calc.countif([1, True], 1) == 2
    assert calc.sumifs([10, 20, 40], [1, True, 2], 1) == 30


def test_propagate_errors():
    @propagate_errors
    def _echo(*args: object, **kwargs: object) -> tuple[tuple[object, ...], dict[str, object]]:
        return args, kwargs

    assert _echo(" #DIV/0! ") == "#DIV/0!"
    coded = _echo(DIV0_NAN)
    assert isinstance(coded, float) and math.isnan(coded) and nan_error_code(coded) == 532
    plain = _echo(float("nan"))
    assert isinstance(plain, float) and math.isnan(plain) and nan_error_code(plain) == 0
    # Plain NaN in a range reaches the function; coded NaN in a range is returned.
    args, _ = _echo([1, float("nan"), 3])
    assert math.isnan(args[0][1])
    coded_range = _echo([1, DIV0_NAN, 3])
    assert isinstance(coded_range, float) and math.isnan(coded_range) and nan_error_code(coded_range) == 532
    assert _echo("#DIV/0!", "#N/A") == "#N/A"
    assert _echo("#DIV/0!", kw="#REF!") == "#REF!"
    assert _echo(CalcRange([["#DIV/0!"]])) == "#DIV/0!"
    unwrapped, _ = _echo(CalcRange([[42]]))
    assert unwrapped == (42,)


def test_criterion_error_whole_number_and_py_str():
    assert criterion_error(["#N/A"]) is None
    assert criterion_error([CalcRange([["#DIV/0!"]])]) == "#DIV/0!"
    assert criterion_error([DIV0_NAN, CalcRange([["#N/A"]])]) == "#N/A"
    coded = criterion_error(["#REF!", NA_NAN])
    assert isinstance(coded, float) and math.isnan(coded) and nan_error_code(coded) == 0x7FFF

    assert whole_number(1.9) == 1
    assert whole_number(-1.9) == -1
    assert whole_number(-0.5) == 0
    assert whole_number(None) == 0
    assert whole_number(CalcRange([[None]])) == 0

    assert py_str(None) == ""
    assert py_str(CalcRange([[None]])) == ""
    assert py_str(CalcRange([[7]])) == "7"


def test_cell_text_drops_the_point_zero_of_a_whole_number_float():
    assert cell_text(111.0) == "111"
    assert cell_text(CalcRange([[5.0]])) == "5"
    assert cell_text(1.5) == "1.5"
    with pytest.raises(CalcErrorValue) as exc_info:
        cell_text(float("nan"))
    assert exc_info.value.token == "#NUM!"
    assert cell_text(float("inf")) == "inf"
    assert cell_text(None) == ""
    assert cell_text(" 7 ") == " 7 "


@pytest.mark.parametrize(
    ("value", "expected_token"),
    [
        (float("nan"), "#NUM!"),
        (ILLEGAL_ARGUMENT_NAN, "Err:502"),
        (NA_NAN, "#N/A"),
        ("#REF!", "#REF!"),
        ("Err:502", "Err:502"),
        (CalcRange([[DIV0_NAN]]), "#DIV/0!"),
    ],
)
def test_py_str_raises_calc_error_value_on_errors(value, expected_token):
    with pytest.raises(CalcErrorValue) as exc_info:
        py_str(value)
    assert exc_info.value.token == expected_token


def test_py_str_keeps_literal_and_cell_error_spelled_text():
    assert py_str(CalcText("#N/A")) == "#N/A"
    assert py_str(CalcRange([["#N/A"]])) == "#N/A"


def test_stack_grids_empty():
    assert nan_error_code(stack_grids((), 0)) == 519
    assert nan_error_code(calc.vstack()) == 519
    assert nan_error_code(calc.hstack()) == 519


def test_approx_value_and_datetime_serial_helpers():
    assert approx_value(0.1 + 0.2) == 0.3
    assert parse_datetime_serial("01/15/2024 12:00:00") == 45306.5


@pytest.mark.parametrize(
    ("fn", "args", "expected"),
    [
        (calc.bin2dec, ("1100100",), 100.0),
        (calc.bin2dec, (1010.0,), 10.0),
        (calc.bin2dec, ("0111111111",), 511.0),
        (calc.bin2dec, ("",), 0.0),
        (calc.dec2bin, (511,), "111111111"),
        (calc.dec2bin, (None,), "0"),
        (calc.dec2hex, (None,), "0"),
        (calc.dec2hex, (549755813887,), "7FFFFFFFFF"),
        (calc.dec2oct, (536870911,), "3777777777"),
        (calc.hex2dec, ("A5",), 165.0),
        (calc.hex2dec, ("ff",), 255.0),
        (calc.hex2dec, (100.0,), 256.0),
        (calc.oct2dec, ("54",), 44.0),
        (calc.oct2dec, ("3777777777",), 536870911.0),
    ],
)
def test_base_conversions_positive(fn, args, expected):
    assert fn(*args) == expected


@pytest.mark.parametrize(
    ("fn", "args", "expected"),
    [
        (calc.bin2dec, ("1111111111",), -1.0),
        (calc.bin2dec, ("1000000000",), -512.0),
        (calc.dec2bin, (-1,), "1111111111"),
        (calc.dec2bin, (-100,), "1110011100"),
        (calc.dec2bin, (-512,), "1000000000"),
        (calc.dec2hex, (-54,), "FFFFFFFFCA"),
        (calc.dec2oct, (-100,), "7777777634"),
        (calc.hex2dec, ("FFFFFFFF5B",), -165.0),
        (calc.oct2dec, ("7777777533",), -165.0),
        (calc.oct2dec, ("4000000000",), -536870912.0),
        (calc.bin2hex, ("1111111111",), "FFFFFFFFFF"),
        (calc.hex2bin, ("FFFFFFFFFE",), "1111111110"),
        (calc.oct2hex, ("7777777777",), "FFFFFFFFFF"),
        # Negative fractional truncation (dec2bin/dec2oct use GetInt32, dec2hex floors)
        (calc.dec2bin, (-1.5,), "1111111111"),
        (calc.dec2oct, (-0.5,), "0"),
        (calc.dec2hex, (-1.5,), "FFFFFFFFFE"),
    ],
)
def test_base_conversions_negative(fn, args, expected):
    assert fn(*args) == expected


@pytest.mark.parametrize(
    ("fn", "args", "expected"),
    [
        (calc.bin2hex, ("11111011", 4), "00FB"),
        (calc.bin2oct, ("1001", 3), "011"),
        (calc.dec2bin, (9, 4), "1001"),
        (calc.dec2hex, (100, 4), "0064"),
        (calc.dec2oct, (58, 3), "072"),
        (calc.hex2bin, ("F", 8), "00001111"),
        (calc.hex2oct, ("F", 3), "017"),
        (calc.oct2bin, ("3", 3), "011"),
        (calc.oct2hex, ("100", 4), "0040"),
        (calc.dec2bin, (-1, 4), "1111111111"),
        (calc.bin2hex, ("1111111111", 2), "FFFFFFFFFF"),
        (calc.dec2bin, (5, ""), "101"),
        (calc.dec2bin, (5, "4"), "0101"),
    ],
)
def test_base_conversions_places(fn, args, expected):
    assert fn(*args) == expected


@pytest.mark.parametrize(
    ("fn", "args", "expected_code"),
    [
        (calc.dec2bin, (512,), 502),
        (calc.dec2bin, (-513,), 502),
        (calc.dec2hex, (549755813888,), 502),
        (calc.dec2oct, (536870912,), 502),
        (calc.dec2bin, (math.inf,), 0),
        (calc.dec2oct, (-math.inf,), 0),
        (calc.dec2hex, (math.inf,), 502),
        (calc.dec2bin, (5, math.inf), 502),
        (calc.dec2bin, ("abc",), 519),
        (calc.dec2hex, ("abc",), 519),
        (calc.dec2bin, (10, 3), 502),  # needs 4 bits
        (calc.dec2bin, (1, 0), 502),
        (calc.dec2bin, (1, 11), 502),
        (calc.dec2bin, (-1, 11), 502),
        (calc.dec2bin, (5, None), 502),
        (calc.dec2bin, (5, "abc"), 502),
        (calc.dec2bin, (5, np.array([[1, 2]])), 502),
        (calc.dec2bin, (5, 2.9999999999999996), 502),
        (calc.bin2dec, ("102",), 502),
        (calc.bin2dec, ("1_0",), 502),
        (calc.hex2dec, (" F",), 502),
        (calc.hex2dec, ("\ufb00",), 502),
        (calc.bin2dec, ("10101010101",), 502),
        (calc.hex2bin, ("200",), 502),  # 512 out of 10-bit signed bin range
        (calc.bin2dec, (DIV0_NAN,), 532),
        (calc.dec2bin, (5, NA_NAN), 0x7FFF),
    ],
)
def test_base_conversions_errors(fn, args, expected_code):
    result = fn(*args)
    assert math.isnan(result) and nan_error_code(result) == expected_code


def test_serials_count_from_the_document_null_date():
    # A 1904 workbook numbers days from 1904-01-01, 1462 days after Calc's default 1899-12-30.
    token = set_doc_settings(DocSettings(null_date=(1904, 1, 1)))
    try:
        assert serial_to_date(0) == dt.date(1904, 1, 1)
        assert date_to_serial(dt.date(2026, 6, 8)) == 46181 - 1462
    finally:
        reset_doc_settings(token)
    assert serial_to_date(0) == dt.date(1899, 12, 30)


def test_search_mode_follows_the_document_and_searching_overrides_it():
    token = set_doc_settings(DocSettings(search="r"))
    try:
        assert search_mode() == "r"
        assert with_search_mode("px", search_mode) == "px"
        assert search_mode() == "r"
    finally:
        reset_doc_settings(token)
    assert search_mode() == "w"


def test_text_compare_follows_the_document_case_setting():
    assert compare_cells("a", "A") == 0
    token = set_doc_settings(DocSettings(ignore_case=False))
    try:
        assert compare_cells("a", "A") == 1
    finally:
        reset_doc_settings(token)


def test_whole_number_reads_text_like_calc():
    # Calc's number scan reads an index typed as text (poi-lookup-test-cases VL-oddArgs B18).
    assert whole_number("TRUE") == 1
    assert whole_number(" false ") == 0
    assert whole_number("2") == 2
    with pytest.raises(ValueError):
        whole_number("two")


@pytest.mark.parametrize(
    ("query", "keys", "by_row", "expected"),
    [
        # Each expected row is what LibreOffice 26.8 returned for VLOOKUP (by_row) or HLOOKUP with sorted lookup on.
        pytest.param("ba", ["10", "côte", None, "ab", "a_b", "_b"], True, 0, id="text_first_key_above_skipped"),
        pytest.param(2, [None, 1, 10, 5, 2, 2], True, 1, id="unsorted_stops_at_first_larger"),
        pytest.param(3, [10, 10, 10, 0, -1, None, 2], True, None, id="first_key_larger_is_na"),
        pytest.param(4, ["B", 5, "ab", 4, "ba"], False, None, id="hlookup_stops_at_larger"),
        pytest.param(4, ["AB", None, 4, 5, -1], True, 2, id="number_skips_text"),
        pytest.param(4, [2, -1, -1, 1, 7, 1], False, 3, id="hlookup_walks_unsorted"),
        pytest.param("B", [7, "cat", "a", " a", "ab"], True, None, id="text_after_number_stops"),
        pytest.param(6, ["a b", -1, 10, 5, 2, 1], True, 1, id="binary_search_lands_early"),
        pytest.param("d", ["Côté", 2], True, None, id="text_cannot_end_on_number"),
        pytest.param(2, [0, 2, 7, 2, "c", 1], False, 1, id="equal_key_wins"),
        pytest.param("a-b", [0, "1x", None, 4, 4, None, 9], True, None, id="text_query_numbers_only"),
        pytest.param("-a", ["cat", 1, 7, 10, 4, -1, "_b", " a"], False, 7, id="icu_punctuation_order"),
    ],
)
def test_sorted_lookup_follows_calc(query, keys, by_row, expected):
    keys = [float(k) if isinstance(k, int) else k for k in keys]
    assert sorted_lookup(float(query) if isinstance(query, int) else query, keys, by_row=by_row) == expected


def test_sorted_lookup_with_a_wildcard_takes_the_matching_key():
    # poi-lookup-test-cases VL-basic B70: VLOOKUP("$not*";J38:K52;2;1) in a wildcard document is something13.
    keys = ["BLA16", "Got bugs?", "3*2=6", "$not beginning", "simple vector [2,3,4]"]
    assert calc.searching("w", lambda: sorted_lookup("$not*", keys)) == 3
    # Without a matching key the sorted answer stands.
    assert calc.searching("w", lambda: sorted_lookup("zz*", ["a", "b"])) == 1


def test_sorted_lookup_keeps_distinct_large_integers():
    # rtl_math_approxEqual (sal/rtl/math.cxx) treats distinct integers below 2**53 as unequal.
    assert sorted_lookup(10**15, [10**15, 10**15 + 3]) == 0
    assert sorted_lookup(CalcText("#N/A"), [CalcText("#N/A"), "z"]) == 0


def test_pearson_covar_large_values_and_computed_nan():
    assert pearson_covar([1e100, 2e100], [1e100, 2e100], correlation=True) == 1.0
    assert pearson_covar([1e-85, 2e-85], [1e-85, 2e-85], correlation=True) == 1.0
    assert math.isnan(pearson_covar([1e160, 2e160], [1, 2], correlation=True))
    computed = pearson_covar(np.array([math.nan, 2.0, 3.0]), np.array([1.0, 2.0, 3.0]), correlation=True)
    assert math.isnan(computed)
    blanks = pearson_covar(
        CalcRange([[math.nan], [2.0], [3.0]]),
        CalcRange([[1.0], [2.0], [3.0]]),
        correlation=True,
    )
    assert blanks == 1.0
    second_blank = pearson_covar(
        CalcRange([[1.0], [2.0], [3.0]]),
        CalcRange([[math.nan], [2.0], [3.0]]),
        correlation=True,
    )
    assert second_blank == 1.0


def test_reshaping_helpers_return_range_blanks_as_none():
    # A blank of a multi-cell numeric CalcRange arrives as a plain NaN; shaping helpers
    # must return it as None so QUOTIENT and PEARSON still treat it as a blank.
    r = CalcRange([[1.0, 2.0], [math.nan, 4.0], [3.0, 6.0]])
    assert calc.choosecols(r, 1)[1][0] is None
    assert calc.take(r, 3, 1)[1][0] is None
    filtered = calc.filter(r, CalcRange([[1.0], [1.0], [1.0]]))
    assert filtered[1][0] is None
    sorted_rows = calc.sort(r, 1)
    assert any(row[0] is None for row in sorted_rows)
    unique_rows = calc.unique(r)
    assert any(row[0] is None for row in unique_rows)
    assert calc.pearson(calc.choosecols(r, 1), calc.choosecols(r, 2)) == 1.0
    quotients = calc.quotient(calc.take(r, 3, 1), 1)
    assert quotients[1][0] == 0.0
