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
call reads it again. See docs/framework/calc-document-settings.md.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from plugin.calc.calc_utils import resolve_document_locale
from plugin.framework.errors import best_effort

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


def _locale_block(ctx: Any, locale: Any) -> dict[str, Any]:
    """Separators, date order, AM/PM, month and day names and currency of *locale* (i18n LocaleData).

    None of the helpers reads these yet; they travel now so a locale-aware VALUE, DATEVALUE
    or TEXT() needs no change on the office side.
    """
    data = ctx.getServiceManager().createInstanceWithContext("com.sun.star.i18n.LocaleData", ctx)
    item = data.getLocaleItem(locale)
    out: dict[str, Any] = {
        "decimal_sep": item.decimalSeparator,
        "group_sep": item.thousandSeparator,
        "date_sep": item.dateSeparator,
        "time_sep": item.timeSeparator,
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
    calendar = next((c for c in data.getAllCalendars2(locale) if c.Default), None)
    if calendar is not None:
        out["months"] = [m.FullName for m in calendar.Months]
        out["months_abbr"] = [m.AbbrevName for m in calendar.Months]
        out["days"] = [d.FullName for d in calendar.Days]  # Sunday first
        out["days_abbr"] = [d.AbbrevName for d in calendar.Days]
    currency = next((c for c in data.getAllCurrencies2(locale) if c.Default), None)
    if currency is not None:
        out["currency"] = currency.Symbol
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
        locale = resolve_document_locale(doc)
        out["locale"] = "-".join(p for p in (locale.Language, locale.Country) if p)
        out.update(_locale_block(ctx, locale))

    best_effort(_calc_options, "read Calc document options")
    best_effort(_locale, "read document locale data")
    return out


def calc_settings_for(ctx: Any, doc: Any, state: WorkbookState) -> dict[str, Any]:
    """*doc*'s settings block, read on the first call and kept on *state* after that."""
    if state.calc_settings is None:
        state.calc_settings = read_calc_settings(ctx, doc)
    return state.calc_settings
