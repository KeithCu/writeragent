# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for reading and caching a Calc document's settings block (plugin.calc.python.doc_settings)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from plugin.calc.python.doc_settings import _format_locale, calc_settings_for, document_search_mode, read_calc_settings
from plugin.calc.python.workbook_state import WorkbookState


class _SettingsDoc:
    """A Calc document model that answers the setting reads and counts them."""

    def __init__(self, **props: Any) -> None:
        self.props = {
            "Wildcards": True,
            "RegularExpressions": False,
            "IgnoreCase": True,
            "MatchWholeCell": True,
            "CalcAsShown": False,
            "CharLocale": SimpleNamespace(Language="it", Country="IT", Variant=""),
            **props,
        }
        self.reads = 0

    def getPropertyValue(self, name: str) -> Any:
        self.reads += 1
        return self.props[name]

    def getNumberFormatSettings(self) -> Any:
        return SimpleNamespace(getPropertyValue=lambda _name: SimpleNamespace(Year=1904, Month=1, Day=1))


class _LocaleData:
    def getLocaleItem(self, locale: Any) -> Any:
        assert (locale.Language, locale.Country) == ("de", "DE")
        return SimpleNamespace(
            decimalSeparator=",", thousandSeparator=".", dateSeparator=".", timeSeparator=":", time100SecSeparator=",", LongDateDayOfWeekSeparator=", ", timeAM="AM", timePM="PM"
        )

    def getReservedWord(self, _locale: Any) -> tuple[str, ...]:
        return ("wahr", "falsch", "1. Quartal", "2. Quartal", "3. Quartal", "4. Quartal", "oben", "unten", "Q1", "Q2", "Q3", "Q4")

    def getAllFormats(self, _locale: Any) -> tuple[Any, ...]:
        return (SimpleNamespace(formatIndex=1, formatCode="0"), SimpleNamespace(formatIndex=0, formatCode="Standard"))

    def getDateAcceptancePatterns(self, _locale: Any) -> tuple[str, ...]:
        return ("D.M.", "D.M.Y")

    def getAllCalendars2(self, _locale: Any) -> tuple[Any, ...]:
        month = SimpleNamespace(FullName="Januar", AbbrevName="Jan", NarrowName="J")
        partitive = SimpleNamespace(FullName="Januars", AbbrevName="Jan", NarrowName="J")
        days = (SimpleNamespace(ID="sun", FullName="Sonntag", AbbrevName="So"), SimpleNamespace(ID="mon", FullName="Montag", AbbrevName="Mo"))
        return (
            SimpleNamespace(
                Default=True, Name="gregorian", Months=(month,), GenitiveMonths=(month,), PartitiveMonths=(partitive,), Days=days, StartOfWeek="mon", MinimumNumberOfDaysForFirstWeek=4
            ),
        )

    def getAllCurrencies2(self, _locale: Any) -> tuple[Any, ...]:
        return (
            SimpleNamespace(Default=False, Symbol="DM", BankSymbol="DEM", UsedInCompatibleFormatCodes=True),
            SimpleNamespace(Default=True, Symbol="€", BankSymbol="EUR", UsedInCompatibleFormatCodes=False),
        )


class _Configuration:
    """The two configuration nodes the locale setting is read from."""

    def __init__(self, setting: str = "de-DE", system: str = "fr-FR") -> None:
        self.values = {"ooSetupSystemLocale": setting, "SystemLocale": system}

    def createInstanceWithArguments(self, _name: str, _args: Any) -> Any:
        return SimpleNamespace(getPropertyValue=self.values.__getitem__)


def _ctx(locale_data: Any, configuration: _Configuration | None = None) -> Any:
    def create(name: str, _ctx: Any) -> Any:
        if name == "com.sun.star.configuration.ConfigurationProvider":
            return configuration or _Configuration()
        if isinstance(locale_data, Exception):
            raise locale_data
        return locale_data

    return SimpleNamespace(getServiceManager=lambda: SimpleNamespace(createInstanceWithContext=create))


@pytest.mark.parametrize(
    ("props", "expected"),
    [
        pytest.param({}, "", id="calc_default"),
        pytest.param({"Wildcards": False, "RegularExpressions": True, "IgnoreCase": False}, "r", id="regex_case_sensitive"),
        pytest.param({"Wildcards": False}, "p", id="plain"),
        pytest.param({"MatchWholeCell": False}, "wx", id="part_of_cell"),
    ],
)
def test_document_search_mode_reads_the_document_settings(props, expected):
    assert document_search_mode(_SettingsDoc(**props)) == expected


def test_read_calc_settings_reads_options_and_locale_data():
    block = read_calc_settings(_ctx(_LocaleData()), _SettingsDoc(IgnoreCase=False, MatchWholeCell=False))
    assert block == {
        "null_date": [1904, 1, 1],
        "search": "wx",
        "ignore_case": False,
        "calc_as_shown": False,
        "locale": "de-DE",
        "decimal_sep": ",",
        "group_sep": ".",
        "date_sep": ".",
        "time_sep": ":",
        "second_sep": ",",
        "day_name_sep": ", ",
        "am": "AM",
        "pm": "PM",
        "date_order": "DMY",
        "true_word": "wahr",
        "false_word": "falsch",
        "quarters": ["1. Quartal", "2. Quartal", "3. Quartal", "4. Quartal"],
        "quarters_abbr": ["Q1", "Q2", "Q3", "Q4"],
        "general": "Standard",
        "calendar": "gregorian",
        "months": ["Januar"],
        "months_abbr": ["Jan"],
        "months_narrow": ["J"],
        "months_partitive": ["Januars"],
        "months_partitive_abbr": ["Jan"],
        "days": ["Sonntag", "Montag"],
        "days_abbr": ["So", "Mo"],
        "week_start": 1,
        "week_min_days": 4,
        "currency": "€",
        "format_currency": "DM",
        "format_currency_code": "DEM",
    }


def test_format_locale_falls_back_to_the_system_locale():
    assert _tag(_format_locale(_ctx(None, _Configuration(setting="")))) == ("fr", "FR", "")
    assert _tag(_format_locale(_ctx(None, _Configuration(setting="", system="")))) == ("en", "US", "")
    assert _tag(_format_locale(_ctx(None, _Configuration(setting="sr-Latn-RS")))) == ("qlt", "", "sr-Latn-RS")


@pytest.mark.parametrize("tag", ["es-419", "zh-Hant"])
def test_format_locale_keeps_a_numeric_region_or_script_out_of_country(tag):
    assert _tag(_format_locale(_ctx(None, _Configuration(setting=tag)))) == ("qlt", "", tag)


def _tag(locale: Any) -> tuple[str, str, str]:
    return (locale.Language, locale.Country, locale.Variant)


def test_read_calc_settings_keeps_the_options_when_locale_data_fails():
    block = read_calc_settings(_ctx(RuntimeError("no i18n")), _SettingsDoc())
    assert block == {"null_date": [1904, 1, 1], "search": "w", "ignore_case": True, "calc_as_shown": False, "locale": "de-DE"}


def test_calc_settings_for_reads_the_document_once():
    doc = _SettingsDoc()
    state = WorkbookState(key="doc-settings")
    first = calc_settings_for(_ctx(_LocaleData()), doc, state)
    reads = doc.reads
    assert calc_settings_for(_ctx(_LocaleData()), doc, state) is first
    assert doc.reads == reads
