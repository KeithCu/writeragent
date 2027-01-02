# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Translate Excel-dialect formula text to LibreOffice Calc's API grammar.

Calc's UNO write entry points (``ScCellObj::setFormula``, ``setArrayFormula``,
``setFormulaArray`` in ``sc/source/ui/unoobj/cellsuno.cxx``, named-range
content in ``nameuno.cxx``, and conditional-format entries in ``fmtuno.cxx``)
all compile with ``GRAM_API`` (English function names, ``;`` argument
separator, ``Sheet.A1`` dot sheet references, ``{1;2|3;4}`` inline arrays).

``FormulaDialects.to_api`` (and the module-level ``to_api`` helper) parses incoming
formula text with Calc's own ``com.sun.star.sheet.FormulaParser`` across four
grammars in order and keeps the first that parses cleanly:

1. Calc API grammar (``FormulaLanguage.API``, ``CONV_OOO``) as written —
   returned verbatim so anything already valid in Calc is untouched.
2. Excel English (``FormulaLanguage.XL_ENGLISH``, ``CONV_XL_A1``) after
   stripping ``_xlfn.`` / ``_xlws.`` prefixes — handles commas, ``Sheet!A1``,
   and ``{1,2;3,4}`` arrays.
3. English names with ``CONV_XL_A1`` and no custom ``OpCodeMap`` — handles
   mixed Calc punctuation with Excel sheet references such as
   ``=SUM(Orders!A1:A5;B1)``.
4. Excel English (``FormulaLanguage.XL_ENGLISH``, ``CONV_OOO``) after
   stripping ``_xlfn.`` / ``_xlws.`` prefixes — handles comma separators with
   Calc dot sheet references such as ``=SUM(Orders.A1:A2,B1)``.

Note on Calc's ``FormulaParser`` quirks (see ``sc/source/ui/unoobj/tokenuno.cxx``
``ScFormulaParserObj::SetCompilerFlags`` and ``sc/source/core/tool/compiler.cxx``
``ScCompiler::ParseOpCode``):
- A custom ``OpCodeMap`` compiles under ``GRAM_EXTERNAL``, where ``;`` outside
  ``{...}`` is tokenized as ``ocArrayRowSep`` instead of ``ocBad``; ``accepted``
  rejects array separators when no ``{`` token is present.
- ``printFormula`` drops the leading ``=``, so ``to_api`` re-prepends ``=``
  when the input started with one.
- Both ``parseFormula`` and ``printFormula`` must share the same reference
  ``CellAddress`` so relative references stay position-independent.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

import uno

from plugin.calc.address_utils import quote_sheet_name, split_sheet_prefix
from plugin.calc.array_formula import CellRect
from plugin.calc.bridge import filter_agent_sheet_names
from plugin.calc.python.formula_edit import split_long_py_code
from plugin.framework.i18n import _

if TYPE_CHECKING:
    from collections.abc import Sequence

log = logging.getLogger(__name__)

XL_ENGLISH = 4  # com.sun.star.sheet.FormulaLanguage.XL_ENGLISH
API_LANGUAGE = 6  # com.sun.star.sheet.FormulaLanguage.API (LibreOffice 5.3+)
CONV_OOO = 0  # com.sun.star.sheet.AddressConvention.OOO
CONV_XL_A1 = 1  # com.sun.star.sheet.AddressConvention.XL_A1
CONV_XL_R1C1 = 2  # com.sun.star.sheet.AddressConvention.XL_R1C1
GROUP_SPECIAL = 0  # com.sun.star.sheet.FormulaMapGroup.SPECIAL
GROUP_ARRAY_SEPARATORS = 2  # com.sun.star.sheet.FormulaMapGroup.ARRAY_SEPARATORS
GROUP_FUNCTIONS = 16  # com.sun.star.sheet.FormulaMapGroup.FUNCTIONS
GROUP_ALL_EXCEPT_SPECIAL = 0x7FFFFFFF  # com.sun.star.sheet.FormulaMapGroup.ALL_EXCEPT_SPECIAL
SPECIAL_BAD = 7  # com.sun.star.sheet.FormulaMapGroupSpecialOffset.BAD
# com.sun.star.sheet.ReferenceFlags (offapi/com/sun/star/sheet/ReferenceFlags.idl).
REF_SHEET_RELATIVE = 16
REF_SHEET_DELETED = 32
REF_SHEET_3D = 64

_XLFN_RE = re.compile(r"_xlfn\.(?:_xlws\.)?|_xlws\.", re.IGNORECASE)


def needs_dialect_check(text: str) -> bool:
    """Return True when *text* may contain Excel-only syntax.

    Every Excel-only construct (comma argument/array separators, ``Sheet!A1``
    sheet prefixes, or ``_xlfn.``/``_xlws.`` prefixes) contains ``,``, ``!``,
    or ``_xl`` (case-insensitive). Anything else is already Calc grammar (or a
    plain literal) and skips UNO parser calls.
    """
    return "," in text or "!" in text or "_xl" in text.lower()


def strip_xlfn(text: str) -> str:
    """Strip ``_xlfn.``, ``_xlfn._xlws.``, and ``_xlws.`` prefixes."""
    return _XLFN_RE.sub("", text)


def accepted(
    opcodes: Sequence[int],
    bad: int,
    array_open: int | None,
    array_seps: frozenset[int],
) -> bool:
    """Return True when *opcodes* has no bad token and no stray array separator."""
    if bad in opcodes:
        return False
    if array_open is None or array_open not in opcodes:
        if any(op in array_seps for op in opcodes):
            return False
    return True


def make_cell_address(sheet: int = 0, column: int = 0, row: int = 0) -> Any:
    """Create a ``com.sun.star.table.CellAddress`` UNO struct."""
    return uno.createUnoStruct("com.sun.star.table.CellAddress", Sheet=sheet, Column=column, Row=row)


def make_formula_parser(doc: Any, *, english: bool) -> Any:
    """Create a ``FormulaParser`` for English API grammar (*english=True*) or the document's native grammar.

    ``ScConditionEntryObj`` compiles and returns formulas in ``GetDocument().GetGrammar()``
    (``sc/source/ui/unoobj/condformatuno.cxx:716-718``). Setting ``FormulaConvention``
    explicitly to the document's own convention makes ``ScCompiler::GetSetupTabNames``
    (``sc/source/core/tool/compiler.cxx:486``) quote sheet names with apostrophes properly
    in Calc A1, Excel A1, and Excel R1C1.
    """
    parser = doc.createInstance("com.sun.star.sheet.FormulaParser")
    if english:
        parser.FormulaConvention = CONV_OOO
    else:
        ref = uno.createUnoStruct("com.sun.star.sheet.SingleReference", Flags=REF_SHEET_3D)
        tok = uno.createUnoStruct("com.sun.star.sheet.FormulaToken", OpCode=0, Data=ref)
        text = str(parser.printFormula((tok,), make_cell_address()))
        parser.FormulaConvention = (
            CONV_OOO if text.endswith(".$A$1") else CONV_XL_A1 if text.endswith("!$A$1") else CONV_XL_R1C1
        )
    parser.CompileEnglish = english
    return parser


class FormulaDialects:
    """Per-document ``FormulaParser`` cascade for accepting Excel-dialect formulas."""

    def __init__(self, doc: Any) -> None:
        self._doc: Any = doc
        self._initialized: bool = False
        self._bad: int = 0
        self._array_open: int | None = None
        self._array_seps: frozenset[int] = frozenset()
        self._api: Any = None
        self._excel: Any = None
        self._excel_refs: Any = None
        self._excel_ooo: Any = None
        self._read_parser: Any = None
        self._default_pos: Any = None

    def _ensure_parsers(self) -> None:
        if self._initialized:
            return
        mapper = self._doc.createInstance("com.sun.star.sheet.FormulaOpCodeMapper")
        self._bad = int(mapper.getAvailableMappings(XL_ENGLISH, GROUP_SPECIAL)[SPECIAL_BAD].Token.OpCode)
        seps = {
            str(entry.Name): int(entry.Token.OpCode)
            for entry in mapper.getAvailableMappings(XL_ENGLISH, GROUP_ARRAY_SEPARATORS)
        }
        self._array_open = seps.get("{")
        self._array_seps = frozenset(v for k, v in seps.items() if k in (";", ","))

        api_map = mapper.getAvailableMappings(API_LANGUAGE, GROUP_ALL_EXCEPT_SPECIAL)
        xl_map = mapper.getAvailableMappings(XL_ENGLISH, GROUP_ALL_EXCEPT_SPECIAL)
        self._api = self._make_parser(self._doc, CONV_OOO, api_map)
        self._excel = self._make_parser(self._doc, CONV_XL_A1, xl_map)
        self._excel_refs = self._make_parser(self._doc, CONV_XL_A1, None)
        self._excel_ooo = self._make_parser(self._doc, CONV_OOO, xl_map)
        self._initialized = True

    @staticmethod
    def _make_parser(doc: Any, conv: int, opmap: Any) -> Any:
        parser = doc.createInstance("com.sun.star.sheet.FormulaParser")
        parser.CompileEnglish = True
        parser.FormulaConvention = conv
        if opmap is not None:
            parser.OpCodeMap = opmap
        return parser

    def print_api(self, tokens: Any, pos: Any) -> str:
        """Format *tokens* in Calc's API grammar at *pos* (without a leading ``=``)."""
        self._ensure_parsers()
        return str(self._api.printFormula(tokens, pos))

    def unreadable_parts(self, text: str, pos: Any = None) -> list[str]:
        """Parts of *text* that Calc's formula parser stores as bad tokens.

        Uses a parser with no custom ``OpCodeMap``. ``_api`` compiles under
        ``GRAM_EXTERNAL``, where ``[`` in a table reference such as ``Tbl[Amt]``
        is a bad token (``ScFormulaParserObj::SetCompilerFlags``,
        ``sc/source/ui/unoobj/tokenuno.cxx``). Named-range content is compiled
        with ``GRAM_API`` (``ScNamedRangeObj``, ``sc/source/ui/unoobj/nameuno.cxx``).
        """
        self._ensure_parsers()
        if pos is None:
            if self._default_pos is None:
                self._default_pos = make_cell_address()
            pos = self._default_pos
        if self._read_parser is None:
            self._read_parser = self._make_parser(self._doc, CONV_OOO, None)
        return [
            str(token.Data)
            for token in self._read_parser.parseFormula(text, pos)
            if int(token.OpCode) == self._bad
        ]

    def _clean(self, parser: Any, text: str, pos: Any) -> bool:
        tokens = parser.parseFormula(text, pos)
        return accepted([int(t.OpCode) for t in tokens], self._bad, self._array_open, self._array_seps)

    def to_api(self, text: str, pos: Any = None) -> str:
        """Return *text* in Calc's API grammar if an Excel dialect parses cleanly.

        Over-long ``=PY`` code comes back as joined literals. Returns *text*
        otherwise unchanged if it already parses in Calc API grammar, does not
        need a dialect check, or fails to parse cleanly in every fallback
        grammar (so Calc reports its normal cell error on write).

        *pos* (a ``CellAddress``) sets the reference scope used for
        sheet-local named ranges.
        """
        # The parsers below reject a string literal over 1,022 UTF-16 units
        # (Err:513, ScCompiler::NextSymbol, case ssGetString, sc/source/core/tool/compiler.cxx),
        # which would leave an Excel-dialect =PY untranslated, so long code is split first.
        text = split_long_py_code(text)
        if not needs_dialect_check(text):
            return text
        self._ensure_parsers()
        if pos is not None:
            ref_pos = pos
        else:
            if self._default_pos is None:
                self._default_pos = make_cell_address()
            ref_pos = self._default_pos
        if self._clean(self._api, text, ref_pos):
            return text
        for parser, candidate in (
            (self._excel, strip_xlfn(text)),
            (self._excel_refs, text),
            (self._excel_ooo, strip_xlfn(text)),
        ):
            tokens = parser.parseFormula(candidate, ref_pos)
            if not accepted([int(t.OpCode) for t in tokens], self._bad, self._array_open, self._array_seps):
                continue
            out = ("=" if text.startswith("=") else "") + str(self._api.printFormula(tokens, ref_pos))
            if self._clean(self._api, out, ref_pos):
                log.debug("Translated formula dialect: %r -> %r", text, out)
                return out
        return text

    def references(self, text: str, sheet: int) -> list[CellRect]:
        """Areas on *sheet* that *text* names directly; defined names, table references, and INDIRECT/OFFSET results are not seen.

        Parsed at A1, so a relative part's offset is its index (lcl_SingleRefToApi, sc/source/ui/unoobj/tokenuno.cxx:
        a relative part fills only RelativeX, an absolute one only X).
        """
        self._ensure_parsers()
        areas: list[CellRect] = []
        for token in self._api.parseFormula(text, make_cell_address(sheet)):
            data = token.Data
            if hasattr(data, "Reference1"):  # ComplexReference
                ends = (data.Reference1, data.Reference2)
            elif hasattr(data, "RelativeRow"):  # SingleReference
                ends = (data, data)
            else:
                continue
            cols = sorted(r.Column + r.RelativeColumn for r in ends)
            rows = sorted(r.Row + r.RelativeRow for r in ends)
            sheets = sorted(r.Sheet + r.RelativeSheet + (sheet if r.Flags & REF_SHEET_RELATIVE else 0) for r in ends)
            if sheets[0] <= sheet <= sheets[1]:
                areas.append(CellRect(cols[0], rows[0], cols[1], rows[1]))
        return areas


def to_api(doc: Any, text: str, pos: Any = None) -> str:
    """Translate *text* to Calc's API grammar when an Excel dialect parses cleanly."""
    return FormulaDialects(doc).to_api(text, pos)


def _part_begins_like_sheet_name(part: str) -> bool:
    """True when an unread formula part looks like it was meant as a sheet prefix."""
    text = part.strip()
    # ``_xlfn.`` / ``_xlws.`` is Excel's function prefix, not a sheet name.
    if _XLFN_RE.match(text):
        return False
    if split_sheet_prefix(text)[0] is not None:
        return True
    body = text[1:] if text.startswith("$") else text
    # A part closed by its own apostrophe is single-quoted text; only an unclosed quote is a broken sheet prefix.
    if body.startswith("'") and not (body.endswith("'") and len(body) >= 2):
        return True
    # ``$bob`` is an absolute sheet marker plus a name. ``$a$3x`` is a broken cell.
    return bool(text.startswith("$") and body[:1].isalpha() and "$" not in body and not any(ch.isdigit() for ch in body))


def _unread_part_followed_by_bang(part: str, content: str) -> bool:
    """True when *part* is used as an Excel-style ``Sheet!`` prefix in *content*.

    The parser returns unread parts in lower case, so the search ignores case.
    """
    haystack = content.lower()
    needle = part.lower()
    start = 0
    while needle:
        idx = haystack.find(needle, start)
        if idx < 0:
            return False
        end = idx + len(needle)
        if end < len(haystack) and haystack[end] == "!":
            return True
        start = idx + 1
    return False


def _quoted_sheet_spelling(content: str, sheets: list[str]) -> str | None:
    """Rewrite *content* so every sheet name that needs quotes is quoted.

    Longer names run first so ``Q1 Data 2`` is not rewritten as ``Q1 Data``.
    A sheet name is replaced only where a reference can start, so a missing
    sheet such as ``Q9 Data 2`` is not rewritten as a join of a cell and
    ``Data 2``, and a sheet name inside a string literal is left alone.
    """
    rewritten = content
    for sheet in sorted(sheets, key=len, reverse=True):
        quoted = quote_sheet_name(sheet)
        if quoted == sheet:
            continue
        def _quote_match(match: re.Match[str], quoted: str = quoted) -> str:
            return match.group(1) + quoted

        rewritten = re.sub(
            r"(^|[$=(;,:+\-*/^&<>~{|]\s*)" + re.escape(sheet) + r"(?=[.!])",
            _quote_match,
            rewritten,
        )
    if rewritten == content:
        return None
    return rewritten


def unreadable_content_error(
    doc: Any,
    content: str,
    parts: list[str],
    pos: Any,
    *,
    where: str,
    suggest_quotes: bool = False,
) -> tuple[str, dict[str, Any]]:
    """INVALID_PARAM text and details for unreadable formula tokens in *where*."""
    named = ", ".join('"%s"' % part for part in parts)
    message = _("Could not read %s in %s.") % (named, where)
    details: dict[str, Any] = {}
    if any(_part_begins_like_sheet_name(part) or _unread_part_followed_by_bang(part, content) for part in parts):
        available = filter_agent_sheet_names(doc.getSheets().getElementNames())
        message += " " + _("Available: %s.") % ", ".join(available)
        spelling = _quoted_sheet_spelling(content, available)
        if spelling is not None:
            api_spelling = to_api(doc, spelling, pos)
            if not FormulaDialects(doc).unreadable_parts(api_spelling, pos):
                message += " " + _("Use %s.") % spelling
        details["available"] = available
    elif suggest_quotes:
        message += " " + _('If this is text, write it in double quotes, for example "Done".')
    return message, details
