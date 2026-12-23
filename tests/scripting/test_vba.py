# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the rules that VBA and Python do differently. Expected values are what Microsoft documents."""

from __future__ import annotations

import struct

import pytest

from plugin.scripting import vba
from plugin.scripting.calc_range import CalcRange

NAN = float("nan")
_RANGE = vba.cells(CalcRange([[1, "b"], [2, None]]))


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        # Conversions
        (vba.number(None), 0),
        (vba.number(True), -1),
        (vba.number(" 1,234.5 "), 1234.5),
        (vba.number("1D3"), 1000),
        (vba.number("&HFF"), 255),
        (vba.long(2.5), 2),
        (vba.long(3.5), 4),
        (vba.long("-2.5"), -2),
        (vba.single(715.52), 715.52001953125),
        (vba.boolean("TRUE"), True),
        (vba.boolean(0.5), True),
        (vba.boolean(None), False),
        (vba.date("2024-02-29"), 45351),
        (vba.text(None), ""),
        (vba.text(5.0), "5"),
        (vba.text(0.1 + 0.2), "0.3"),
        (vba.text(-1234.5), "-1234.5"),
        (vba.text(1e20), "1E+20"),
        (vba.text(vba.single(0.1), 7), "0.1"),
        (vba.text(False), "False"),
        (vba.result(None), 0),
        (vba.result(""), ""),
        # Operators
        (vba.idiv(-7, 2), -3),
        (vba.idiv(7.5, 2), 4),
        (vba.mod(-7, 3), -1),
        (vba.mod(7.6, 3), 2),
        (vba.power(2, 0.5), 2**0.5),
        (vba.add("3", "4"), "34"),
        (vba.add("3", 4), 7),
        (vba.add(None, "a"), "a"),
        (vba.add(None, None), 0),
        (vba.compare(None, 0), 0),
        (vba.compare(None, ""), 0),
        (vba.compare("a", "B"), 1),
        (vba.compare(5, "Blue"), -1),
        (vba.sgn(-0.5), -1),
        # Ranges
        (_RANGE.cell(2), "b"),
        (_RANGE.cell(3), 2),
        (_RANGE.cell(2, "2"), None),
        ((_RANGE.rows, _RANGE.columns, _RANGE.count), (2, 2, 4)),
        (list(vba.cells(_RANGE)), [1, "b", 2, None]),
        (vba.cells(CalcRange([[5]])).value, 5),
        # Text
        (vba.left("abc", 5), "abc"),
        (vba.right("abc", 0), ""),
        (vba.mid("abcdef", 3, 2), "cd"),
        (vba.mid("abc", 9), ""),
        (vba.instr(1, "abcabc", "c"), 3),
        (vba.instr(4, "abcabc", "C", 1), 6),
        (vba.instr(1, "abc", "x"), 0),
        (vba.instr(2, "abc", ""), 2),
        (vba.instrrev("abcabc", "b"), 5),
        (vba.instrrev("abcabc", "bc", 5), 2),
        (vba.instrrev("abc", ""), 3),
        (vba.replace("aXbXc", "X", "-", 3, 1), "b-c"),
        (vba.string(3, "xy"), "xxx"),
        (vba.string(2, 65), "AA"),
        (vba.chr(150), "\u2013"),
        (vba.chr(129) + vba.chr(157), "\x81\x9d"),
        (vba.asc("\x81"), 129),
        (vba.ascw("A"), 65),
        (vba.ascw("\u8000"), -32768),
        (vba.ascw("\U0001f600"), -10179),
        (vba.chrw(-1), "\uffff"),
        (vba.upper("Straße é"), "STRAßE É"),
        (vba.lower("ÄİX"), "äİx"),
        (vba.instr(1, "İab", "B", 1), 3),
        (vba.asc("€uro"), 128),
        (vba.val(" 1 2.5e1kg"), 125),
        (vba.val("kg"), 0),
        (vba.val("\u0663"), 0),  # a digit in Arabic, not in VBA
        (vba.val("50 %"), 50),
        (vba.val("&HFFFF"), -1),
        (vba.isnumeric("-1.5E3"), True),
        (vba.isnumeric("abc"), False),
        (vba.isnumeric("D10"), False),
        (vba.isnumeric("-e3"), False),
        (vba.isnumeric(".5"), True),
        (vba.compare("D10", "a"), -1),
        (vba.proper("hELLO big-world"), "Hello Big-world"),
        (vba.proper("ßETA"), "ßeta"),
        (vba.like("F-16", "[A-Z]-##"), True),
        (vba.like("a]", "[!b-d]]"), True),
        (vba.like("a^b", "?[^]?"), True),
        (vba.like("ab", "a"), False),
        (vba.like("[", "[[]"), True),
        # Dates: 45351 is 2024-02-29
        (vba.year(45351.75), 2024),
        (vba.month(45351.75), 2),
        (vba.day(45351.75), 29),
        ((vba.hour(45351.75), vba.minute(45351.5104), vba.second(0.00012)), (18, 14, 10)),
        (vba.hour(-1.25), 6),
        (vba.weekday(45351), 5),
        (vba.weekday(45351, 2), 4),
        (vba.dateserial(2024, 14, 0), 45688),
        (vba.dateserial(29, 1, 1), 47119),
        (vba.dateserial(30, 1, 1), 10959),
        (vba.timeserial(6, 0, 0), 0.25),
        (vba.dateadd("m", 1, vba.dateserial(2024, 1, 31)), 45351),
        (vba.dateadd("yyyy", -1, 45351.5), 44985.5),
        (vba.dateadd("ww", 2, 45351), 45365),
        (vba.dateadd("h", 12, 45351), 45351.5),
        (vba.hour(vba.dateadd("h", 1, -1.25)), 7),  # -1.25 is 6:00 on the day before day 0
        (vba.dateadd("d", 2, -1.25), 1.25),
        (vba.dateadd("m", -1, 1.25), -30.25),
        (vba.datediff("yyyy", vba.dateserial(2023, 12, 31), vba.dateserial(2024, 1, 1)), 1),
        (vba.datediff("q", vba.dateserial(2024, 3, 31), vba.dateserial(2024, 1, 1)), 0),
        (vba.datediff("m", 45351, 45292), -1),
        (vba.datediff("w", 45351, 45364), 1),
        (vba.datediff("ww", 45353, 45354), 1),
        (vba.datediff("h", 45351.49, 45351.51), 1),
    ],
)
def test_answers(answer, expected):
    assert answer == expected
    assert isinstance(answer, str) == isinstance(expected, str)
    assert isinstance(answer, bool) == isinstance(expected, bool)


@pytest.mark.parametrize(
    "call",
    [
        lambda: vba.number("12 apples"),
        lambda: vba.number("5", text=False),
        lambda: vba.number(NAN),
        lambda: vba.integer(32768),
        lambda: vba.long(2**31),
        lambda: vba.date("1/2/2024"),
        lambda: vba.text(0.00001),
        lambda: vba.mod(5, 0.4),
        lambda: vba.power(-8, 1 / 3),
        lambda: vba.power(10, 400),
        lambda: vba.add("a", 1),
        lambda: vba.compare("5", 5),
        lambda: vba.left("abc", -1),
        lambda: vba.mid("abc", 0),
        lambda: vba.instr(0, "abc", "a"),
        lambda: vba.asc(""),
        lambda: vba.isnumeric("$5"),
        # VBA would read the cells beside the range, which =PY() does not get.
        lambda: _RANGE.cell(5),
        lambda: _RANGE.cell(0),
        lambda: _RANGE.cell(1, 3),
        lambda: _RANGE.cell(1.5),
        lambda: _RANGE.cell(1, None),
        lambda: _RANGE.value,
        lambda: list(vba.cells(CalcRange([[NAN]]))),
        lambda: vba.weekday(45351, 0),
        lambda: vba.dateadd("d", 1.5, 45351),
        lambda: vba.array(1, 3, 0)[0],
        lambda: vba.array(0, 3, 0)[-1],
        lambda: vba.redim(vba.array(0, 1), 1, 2),
        lambda: vba.redim(vba.array(1, 3), 1, -1),
        lambda: vba.array(1, 0),
        lambda: vba.val("50.5%"),
        lambda: vba.val("40000%"),
        lambda: vba.like("[", "["),
        lambda: vba.date(2958466),
        lambda: vba.dateserial(100, 1, 0),
        lambda: vba.dateadd("d", 1, 2958465),
        lambda: vba.value(CalcRange([[1, 2]])),
        lambda: vba.val("&HFFFFFFFFF"),
    ],
)
def test_an_error_where_vba_gives_one_or_its_answer_is_not_known(call):
    with pytest.raises((ValueError, TypeError, OverflowError, ZeroDivisionError, IndexError)):
        call()


def test_a_one_cell_range_is_its_value():
    assert vba.number(CalcRange([[2.0]])) == 2
    assert vba.text(CalcRange([[None]])) == ""


def test_a_plain_nan_in_a_multi_cell_range_is_blank_but_a_coded_error_nan_raises():
    r = vba.cells(CalcRange([[1], [NAN]]))
    assert list(r) == [1, None]
    assert r.cell(2) is None
    coded_div0 = struct.unpack("d", struct.pack("Q", 0x7FF8000000000000 | 532))[0]
    with pytest.raises(ValueError, match="error"):
        list(vba.cells(CalcRange([[1], [coded_div0]])))
    with pytest.raises(ValueError, match="error"):
        vba.cells(CalcRange([[1], [coded_div0]])).cell(2)


def test_arrays_keep_their_bounds():
    a = vba.array(1, 3, 0)
    a[3] = 7
    b = a.copy()
    b[1] = 5
    assert (list(a), list(b)) == ([0, 0, 7], [5, 0, 7])
    assert (vba.lbound(b), vba.ubound(b)) == (1, 3)
    assert list(vba.redim(a, 1, 4, 0)) == [0, 0, 7, 0]
    assert list(vba.redim(a, 1, 2, 0)) == [0, 0]
    assert vba.join(vba.split("a,b", ","), "+") == "a+b"
    assert vba.ubound(vba.split("", ",")) == -1
