# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read a Calc document's settings once and keep them for its ``=PY()`` calls.

The ``calc.*`` helpers run with no office, so each ``=PY()`` call sends the block built here
(``SandboxRequest.calc_settings``; the helper side is ``plugin.scripting.venv.doc_settings``).
The block is read through UNO once per document, normally from the open event, and kept on the
document's ``WorkbookState``, so a recalculation makes no UNO calls for it. Settings are assumed
not to change while the document is open; Reset Python Session drops the block so the next
call reads it again. See docs/calc/spreadsheet-to-python-import.md.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import uno

from plugin.framework.errors import best_effort
from plugin.framework.uno_context import create_property_value

if TYPE_CHECKING:
    from plugin.calc.python.workbook_state import WorkbookState


def document_search_mode(doc: Any) -> str:
    """The document's search settings as ``translate_formula`` takes them; "" for Calc's default.

    Reads the SpreadsheetDocumentSettings that criteria and exact lookups follow: Wildcards,
    RegularExpressions and MatchWholeCell. With both pattern kinds off, text is plain. IgnoreCase
    is not part of it: Calc's criteria and lookups ignore case even in a case-sensitive document
    (the LibreOffice VLOOKUP and SUMIF samples show it); the setting changes = and <> on text.
    """
    mode = "r" if doc.getPropertyValue("RegularExpressions") else ("w" if doc.getPropertyValue("Wildcards") else "p")
    if not doc.getPropertyValue("MatchWholeCell"):
        mode += "x"
    return "" if mode == "w" else mode


def _format_locale(ctx: Any) -> Any:
    """The locale setting of the office (Tools > Options > Languages and Locales).

    Calc's number formatter follows it, not the document's language (CharLocale): TEXT() uses the
    language of the cell's number format, which is the "system" one unless a format names another
    (ScInterpreter::ScText, ATTR_LANGUAGE_FORMAT). "Default" in the options is an empty
    ooSetupSystemLocale and means the operating system's locale (SvtSysLocaleOptions).
    """
    provider = ctx.getServiceManager().createInstanceWithContext("com.sun.star.configuration.ConfigurationProvider", ctx)

    def read(node: str, name: str) -> str:
        args = (create_property_value("nodepath", node),)
        return provider.createInstanceWithArguments("com.sun.star.configuration.ConfigurationAccess", args).getPropertyValue(name) or ""

    tag = read("/org.openoffice.Setup/L10N", "ooSetupSystemLocale") or read("/org.openoffice.System/L10N", "SystemLocale") or "en-US"
    language, _dash, country = tag.partition("-")
    if "-" in country:  # a tag with a script, like sr-Latn-RS, travels in Variant (LanguageTag, i18nlangtag)
        return uno.createUnoStruct("com.sun.star.lang.Locale", Language="qlt", Country=country.rpartition("-")[2], Variant=tag)
    return uno.createUnoStruct("com.sun.star.lang.Locale", Language=language, Country=country, Variant="")


def _locale_block(ctx: Any, locale: Any) -> dict[str, Any]:
    """Separators, date order, AM/PM, names and currency of *locale* (i18n LocaleData).

    TEXT() formats with these (``plugin.scripting.venv.number_format.FormatLocale``); the date
    order travels for a locale-aware DATEVALUE.
    """
    data = ctx.getServiceManager().createInstanceWithContext("com.sun.star.i18n.LocaleData", ctx)
    item = data.getLocaleItem(locale)
    out: dict[str, Any] = {
        "decimal_sep": item.decimalSeparator,
        "group_sep": item.thousandSeparator,
        "date_sep": item.dateSeparator,
        "time_sep": item.timeSeparator,
        "second_sep": item.time100SecSeparator,
        "day_name_sep": item.LongDateDayOfWeekSeparator,
        "am": item.timeAM,
        "pm": item.timePM,
    }
    # Acceptance patterns spell dates with Y, M and D whatever the locale's own keywords; the
    # first one with all three gives the order (en-US "M/D", "M/D/Y"; de-DE "D.M.", "D.M.Y";
    # i18npool/source/localedata/data). The list has no set order and may start with a short form.
    for pattern in data.getDateAcceptancePatterns(locale):
        order = "".join(ch for ch in pattern if ch in "DMY")
        if sorted(order) == ["D", "M", "Y"]:
            out["date_order"] = order
            break
    # true, false, four quarters, above, below, four short quarters (com.sun.star.i18n.reservedWords)
    words = data.getReservedWord(locale)
    out["true_word"], out["false_word"] = words[0], words[1]
    out["quarters"], out["quarters_abbr"] = list(words[2:6]), list(words[8:12])
    out["general"] = next((f.formatCode for f in data.getAllFormats(locale) if f.formatIndex == 0), "General")
    calendar = next((c for c in data.getAllCalendars2(locale) if c.Default), None)
    if calendar is not None:
        out["calendar"] = calendar.Name
        out["months"] = [m.FullName for m in calendar.Months]
        out["months_abbr"] = [m.AbbrevName for m in calendar.Months]
        out["months_narrow"] = [m.NarrowName for m in calendar.Months]
        # The case a month name takes beside a day number, for the languages that have one.
        for case, names in (("genitive", calendar.GenitiveMonths), ("partitive", calendar.PartitiveMonths)):
            if [m.FullName for m in names] != out["months"]:
                out[f"months_{case}"] = [m.FullName for m in names]
                out[f"months_{case}_abbr"] = [m.AbbrevName for m in names]
        out["days"] = [d.FullName for d in calendar.Days]  # Sunday first
        out["days_abbr"] = [d.AbbrevName for d in calendar.Days]
        out["week_start"] = next((i for i, d in enumerate(calendar.Days) if d.ID == calendar.StartOfWeek), 0)
        out["week_min_days"] = calendar.MinimumNumberOfDaysForFirstWeek
    for currency in data.getAllCurrencies2(locale):
        if currency.Default:
            out["currency"] = currency.Symbol
        # A bare symbol in a format code is read as this one ("DM" in de-DE, whose currency is "€").
        if currency.UsedInCompatibleFormatCodes:
            out["format_currency"], out["format_currency_code"] = currency.Symbol, currency.BankSymbol
    return out


def read_calc_settings(ctx: Any, doc: Any) -> dict[str, Any]:
    """The settings block of *doc* (UI thread; read-only UNO property reads).

    A part that cannot be read is left out, and the helpers use Calc's default for it.
    """
    out: dict[str, Any] = {}

    def _calc_options() -> None:
        nd = doc.getNumberFormatSettings().getPropertyValue("NullDate")
        out["null_date"] = [nd.Year, nd.Month, nd.Day]
        out["search"] = document_search_mode(doc) or "w"
        out["ignore_case"] = bool(doc.getPropertyValue("IgnoreCase"))
        out["calc_as_shown"] = bool(doc.getPropertyValue("CalcAsShown"))

    def _locale() -> None:
        locale = _format_locale(ctx)
        out["locale"] = locale.Variant or "-".join(p for p in (locale.Language, locale.Country) if p)
        out.update(_locale_block(ctx, locale))

    best_effort(_calc_options, "read Calc document options")
    best_effort(_locale, "read number format locale data")
    return out


def calc_settings_for(ctx: Any, doc: Any, state: WorkbookState) -> dict[str, Any]:
    """*doc*'s settings block, read on the first call and kept on *state* after that."""
    if state.calc_settings is None:
        state.calc_settings = read_calc_settings(ctx, doc)
    return state.calc_settings
