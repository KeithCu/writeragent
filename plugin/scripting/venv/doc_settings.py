# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""The calling document's Calc settings, as the office sends them with each ``=PY()`` call.

The ``calc.*`` helpers run where there is no office (the venv child, the Collabora compute
service), so the office reads these settings once per document and sends them as a plain dict
(``SandboxRequest.calc_settings``). ``run_sandboxed_code`` puts them in a context variable for
the call. A key that is missing keeps Calc's default, so a sender that sends nothing behaves as
a default document. See docs/calc/spreadsheet-to-python-import.md.

Standard library only: plain scripts import this through the sandbox and must not load NumPy.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
import datetime as dt
import hashlib
from typing import Any

from plugin.scripting.venv.number_format import EN_US, FormatLocale


@dataclass(frozen=True)
class DocSettings:
    """The settings the helpers read. The defaults are what they assume with no block: Calc's
    defaults for an en-US document, except ``ignore_case``, which stays True as in Excel and in
    workbooks Calc imports from it (a new Calc document is case sensitive)."""

    # Tools > Options > LibreOffice Calc > Calculate > Date (ScDocOptions null date).
    null_date: tuple[int, int, int] = (1899, 12, 30)
    # Criteria, exact lookups and SEARCH: "w" wildcards, "r" regular expressions, "p" plain
    # text, then "x" when a criterion may match part of a cell (ScInterpreter::DetectSearchType,
    # sc/source/core/tool/interpr4.cxx). See plugin/calc/spreadsheet_import/pipeline.py
    # document_search_mode.
    search: str = "w"
    # "Case sensitive" unticked: = and <> on text ignore case (sc::CompareFunc, compare.cxx).
    ignore_case: bool = True
    # The office's locale setting as a BCP 47 tag; Calc's number formats follow it.
    locale: str = "en-US"
    # The separators, names and currency TEXT() formats with.
    format_locale: FormatLocale = EN_US
    # date.fromordinal(serial + serial_offset) is the date of a Calc serial number.
    serial_offset: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "serial_offset", dt.date(*self.null_date).toordinal())

    @staticmethod
    def from_wire(raw: Any) -> DocSettings:
        """Settings from the dict the office sent; unknown or malformed keys keep the default."""
        if not isinstance(raw, dict):
            return DEFAULTS
        out = DEFAULTS
        for f in fields(DocSettings):
            if not f.init or f.name == "format_locale" or f.name not in raw:
                continue
            value = raw[f.name]
            if f.name == "null_date" and isinstance(value, (list, tuple)):
                value = tuple(value)
            try:
                out = replace(out, **{f.name: value})
            except (TypeError, ValueError, OverflowError):
                continue
            if type(getattr(out, f.name)) is not type(getattr(DEFAULTS, f.name)):
                out = replace(out, **{f.name: getattr(DEFAULTS, f.name)})
        return replace(out, format_locale=FormatLocale.from_wire(raw))

    def init_digest(self, script_digest: str) -> str:
        """*script_digest* extended with these settings, so an init script run under other
        settings is not reused. Calc's defaults leave the digest unchanged."""
        if self == DEFAULTS:
            return script_digest
        settings = repr(tuple(getattr(self, f.name) for f in fields(self) if f.init))
        return hashlib.sha256(f"{script_digest}|{settings}".encode()).hexdigest()


DEFAULTS = DocSettings()

_DOC_SETTINGS: ContextVar[DocSettings] = ContextVar("calc_doc_settings", default=DEFAULTS)


def doc_settings() -> DocSettings:
    """The settings of the document whose ``=PY()`` call is running (Calc's defaults outside one)."""
    return _DOC_SETTINGS.get()


def set_doc_settings(settings: DocSettings) -> Any:
    """Put *settings* in force; returns the token for ``reset_doc_settings``."""
    return _DOC_SETTINGS.set(settings)


def reset_doc_settings(token: Any) -> None:
    _DOC_SETTINGS.reset(token)
