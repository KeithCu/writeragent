# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for reading and caching a Calc document's settings block (plugin.calc.python.doc_settings)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from plugin.calc.python.doc_settings import calc_settings_for, document_search_mode, read_calc_settings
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
            "CharLocale": SimpleNamespace(Language="de", Country="DE", Variant=""),
            **props,
        }
        self.reads = 0

    def getPropertyValue(self, name: str) -> Any:
        self.reads += 1
        return self.props[name]

    def getNumberFormatSettings(self) -> Any:
        return SimpleNamespace(getPropertyValue=lambda _name: SimpleNamespace(Year=1904, Month=1, Day=1))


class _LocaleData:
    def getLocaleItem(self, _locale: Any) -> Any:
        return SimpleNamespace(decimalSeparator=",", thousandSeparator=".", dateSeparator=".", timeSeparator=":", timeAM="AM", timePM="PM")

    def getDateAcceptancePatterns(self, _locale: Any) -> tuple[str, ...]:
        return ("D.M.", "D.M.Y")

    def getAllCalendars2(self, _locale: Any) -> tuple[Any, ...]:
        month = SimpleNamespace(FullName="Januar", AbbrevName="Jan")
        day = SimpleNamespace(FullName="Sonntag", AbbrevName="So")
        return (SimpleNamespace(Default=True, Months=(month,), Days=(day,)),)

    def getAllCurrencies2(self, _locale: Any) -> tuple[Any, ...]:
        return (SimpleNamespace(Default=False, Symbol="DM"), SimpleNamespace(Default=True, Symbol="€"))


def _ctx(locale_data: Any) -> Any:
    def create(_name: str, _ctx: Any) -> Any:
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
        "am": "AM",
        "pm": "PM",
        "date_order": "DMY",
        "months": ["Januar"],
        "months_abbr": ["Jan"],
        "days": ["Sonntag"],
        "days_abbr": ["So"],
        "currency": "€",
    }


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
