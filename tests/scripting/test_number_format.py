# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the port of Calc's number formatter (plugin.scripting.venv.number_format).

Every expected text is what LibreOffice 26.8 shows for ``=TEXT(value;code)`` with that locale
setting; None is Err:502.
"""

from __future__ import annotations

import datetime as dt
import math

import pytest

from plugin.scripting import calc_functions as calc
from plugin.scripting.venv.doc_settings import DocSettings, reset_doc_settings, set_doc_settings
from plugin.scripting.venv.number_format import EN_US, FormatLocale, UnsupportedFormat, format_value

_NULL_DAY = dt.date(1899, 12, 30).toordinal()
_FIG = "\u2007"  # the blank a "?" leaves

# The parts of the settings block that the office sends for these locales (doc_settings.py _locale_block).
_GERMAN = {
    "locale": "de-DE", "decimal_sep": ",", "group_sep": ".", "date_sep": ".", "second_sep": ",", "am": "vorm.", "pm": "nachm.", "general": "Standard",
    "months": ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"],
    "days": ["Sonntag", "Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag"],
    "week_start": 1, "week_min_days": 4, "currency": "€", "format_currency": "DM", "format_currency_code": "DEM",
}  # fmt: skip
_CZECH = {
    "locale": "cs-CZ", "decimal_sep": ",", "group_sep": "\u00a0", "date_sep": ".", "second_sep": ",", "am": "dop.", "pm": "odp.", "general": "Standard",
    "months": ["leden", "únor", "březen", "duben", "květen", "červen", "červenec", "srpen", "září", "říjen", "listopad", "prosinec"],
    "months_partitive": ["ledna", "února", "března", "dubna", "května", "června", "července", "srpna", "září", "října", "listopadu", "prosince"],
    "week_start": 1, "week_min_days": 4,
}  # fmt: skip
_HINDI = {"locale": "hi-IN", "general": "Standard"}


@pytest.mark.parametrize(
    ("value", "code", "expected"),
    [
        # numbers
        (12.34567, "000.00", "012.35"),
        (12.5, "###.##", "12.5"),
        (-0.4, "0", "0"),
        (0.285, "0%", "29%"),
        (-12.34567, "$#,##0.00", "-$12.35"),
        (1234.5, "$ #,##0.00 ;[RED]$ -#,##0.00", "$ 1,234.50 "),
        (1234.5, "[$€-407]#,##0.00", "€1,234.50"),
        (1234567, '0.0,,"M"', "1.2M"),
        (-1.5, r'0\";"n"', '-2";n'),  # the quote after a backslash still hides the ";"
        (1, "0.0.0", "1.0.0"),
        (12.34567, "General", "12.34567"),
        (12200000, "0.00E+00", "1.22E+07"),
        (12.34567, "# ?/?", "12 1/3"),
        (-0.5, "# ??/??", f"- {_FIG}1/2{_FIG}"),
        (0.5, "BOOLEAN", "TRUE"),
        # sections, conditions and literals
        (0, '0;-0;"zero"', "zero"),
        (-3, "0.00_);(0.00)", "(3.00)"),
        (1234567898, "[<=9999999]###-####;(###) ###-####", "(123) 456-7898"),
        (123456, "##0° 00' 00''", "12° 34' 56''"),
        ("abc", '@" x"', "abc x"),
        ("abc", '0;0;0;"<"@">"', "<abc>"),
        ("abc", "0", "abc"),
        ("abc", "", "abc"),
        (5, "", ""),
        # dates and times
        (45350.123456, "YYYY-MM-DD HH:MM:SS.00", "2024-02-28 02:57:46.60"),
        (45350.123456, "MMMM D, YYYY", "February 28, 2024"),
        (45350, "[$-409]mmm d, yyyy", "Feb 28, 2024"),
        (45350, "DDDD", "Wednesday"),
        (45350, "QQ YYYY", "1st quarter 2024"),
        (45350.75, "H:MM AM/PM", "6:00 PM"),
        (1.5, "[H]:MM", "36:00"),
        (-12.34567, "HH:MM:SS", "15:42:14"),
        (-115859, "YYYY-MM-DD", "1582-10-04"),  # Julian calendar before 15 October 1582
        (1e300, "YYYY", "#FMT"),
        # rejected
        (1, "0/", None),
        (1, "[Pink]0", None),
    ],
)
def test_format_value_matches_calc_in_english(value, code, expected) -> None:
    assert format_value(value if isinstance(value, str) else float(value), code, EN_US, _NULL_DAY) == expected


@pytest.mark.parametrize(
    ("block", "value", "code", "expected"),
    [
        # An English code is turned into the document's language ...
        (_GERMAN, 1234567.891, "#,##0.00", "1.234.567,89"),
        (_GERMAN, 45350, "D. MMMM YYYY", "28. Februar 2024"),
        (_GERMAN, 45350.123456, "H AM/PM", "2 vorm."),
        (_GERMAN, 45350.123456, "General", "45350,123456"),
        # ... and a local one is read as it stands.
        (_GERMAN, 1234567.891, "#.##0,00", "1.234.567,89"),
        (_GERMAN, 45350, "TT.MM.JJJJ", "28.02.2024"),
        (_GERMAN, 45350.123456, "[ROT]0,0", "45350,1"),
        (_GERMAN, 45350.123456, "[Red]0.0", None),
        (_GERMAN, 1, "WW", "52"),
        (_GERMAN, 1.5, "[$-409]0.0", "02"),  # [$-409] changes the names, not how the code is read
        # The month takes another case after a day number.
        (_CZECH, 45350, "D. MMMM YYYY", "28. února 2024"),
        (_CZECH, 45350, "MMMM YYYY", "únor 2024"),
        (_CZECH, 1234567.891, "# ##0,00", "1\u00a0234\u00a0567,89"),
        # Groups of two digits above the thousands.
        (_HINDI, 1234567.891, "#,##0.00", "12,34,567.89"),
    ],
)
def test_format_value_follows_the_locale_setting(block, value, code, expected) -> None:
    assert format_value(float(value), code, FormatLocale.from_wire(block), _NULL_DAY) == expected


@pytest.mark.parametrize("code", ["[NatNum1]0", "[DBNum1][$-404]General", "[~jewish]D MMMM YYYY", "GGG", "[$-407]MMMM"])
def test_codes_that_need_more_data_raise_unsupported(code) -> None:
    with pytest.raises(UnsupportedFormat):
        format_value(45350.0, code, EN_US, _NULL_DAY)


def test_format_locale_ignores_malformed_block_values() -> None:
    assert FormatLocale.from_wire({"months": ["Januar"], "decimal_sep": 1, "week_start": "1", "days": [1] * 7}) == EN_US


def test_text_reads_its_arguments_as_calc_does() -> None:
    assert calc.fmt(True, "0") == "1"
    assert calc.fmt("12", "0.0") == "12.0"
    assert calc.fmt("2024-01-05", "DDDD") == "Friday"
    assert calc.fmt(None, "0.00") == "0.00"
    assert calc.fmt(5, 0) == "5"
    assert calc.fmt(dt.datetime(2024, 2, 28, 12, 0), "YYYY-MM-DD HH:MM") == "2024-02-28 12:00"
    assert math.isnan(calc.fmt("1e999", "# ?/?"))
    assert math.isnan(calc.fmt(1, "0/"))
    assert math.isnan(calc.fmt(1, "[NatNum1]0"))


def test_text_uses_the_settings_block_of_the_document() -> None:
    token = set_doc_settings(DocSettings.from_wire({**_GERMAN, "null_date": [1904, 1, 1]}))
    try:
        assert calc.fmt(0, "D. MMMM YYYY") == "1. Januar 1904"
        assert calc.fmt(1234.5, "#,##0.00") == "1.234,50"
        # Text is a number when it is one with this locale's separators.
        assert calc.fmt("1,5", "0.00") == "1,50"
        assert calc.fmt("1.234,5", "0,00") == "1234,50"
        assert calc.fmt("1.5", "0.00") == "1.5"
    finally:
        reset_doc_settings(token)
