# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later AND MPL-2.0
#
# The parser and the output code are a Python port of LibreOffice's number formatter:
# svl/source/numbers/zforscan.cxx (ImpSvNumberformatScan) and zformat.cxx (SvNumberformat), with
# the number text of sal/rtl/math.cxx and strtmpl.hxx and tools::Time::GetClock (ttime.cxx).
# Those files are subject to the terms of the Mozilla Public License, v. 2.0
# (http://mozilla.org/MPL/2.0/) and incorporate work licensed by the Apache Software Foundation
# under the Apache License, Version 2.0 (http://www.apache.org/licenses/LICENSE-2.0).
"""Calc's number formatter in Python: a value and a format code give the text TEXT() shows.

``=PY()`` runs where there is no office, so ``calc.fmt`` cannot ask Calc to format. A code goes
through the same three passes as in LibreOffice: split into symbols (``Symbol_Division``), find
its type (``ScanType``), and settle each symbol's meaning (``FinalScan``). ``NumberFormat`` then
picks the ``;`` section for a value and writes it.

Names and separators come from a ``FormatLocale``, built from the document settings block.
``UnsupportedFormat`` is raised for what needs data that is not here: native numerals
(``[NatNum1]``, ``[DBNum1]``), other calendars and eras, and the names of a third language.

Standard library only: the spreadsheet import also loads this inside the office's own Python.
See docs/calc/spreadsheet-to-python-import.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from enum import IntEnum
import functools
import itertools
import locale as _stdlib_locale
import math
import re
from typing import TYPE_CHECKING, Any, final

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

ERROR_TEXT = "#FMT"  # ImpSvNumberformatScan::sErrStr, shown for a value outside the format's range
_FIGURE_SPACE = "\u2007"  # stands in for an unused "?" digit
_NO_BREAK_SPACES = ("\u00a0", "\u202f")
_MAX_SYMBOLS = 100  # NF_MAX_FORMAT_SYMBOLS
_MAX_SECOND_DECIMALS = 20  # MaxCntPost
_GENERAL_IN_CODE = 999  # FLAG_STANDARD_IN_FORMAT
_ALL_DECIMALS = 0x7FFFFFFF  # rtl_math_DecimalPlaces_Max
_ISO_T_OFFSET = 6  # symbols from the "T" of YYYY-MM-DD"T"HH:MM:SS to the separator after SS


class UnsupportedFormat(ValueError):
    """The code is valid in Calc but needs data this port does not carry."""


class _BadFormat(ValueError):
    """Calc rejects the code (TEXT() gives Err:502)."""


# --------------------------------------------------------------------------- symbols


class Key(IntEnum):
    """Keywords, in the order of NfKeywordIndex: a search from the end finds the longest first."""

    E = 1
    AMPM = 2
    AP = 3
    MI = 4  # minute
    MMI = 5
    M = 6  # month
    MM = 7
    MMM = 8
    MMMM = 9
    MMMMM = 10
    H = 11
    HH = 12
    S = 13
    SS = 14
    Q = 15
    QQ = 16
    D = 17
    DD = 18
    DDD = 19
    DDDD = 20
    YY = 21
    YYYY = 22
    NN = 23
    NNN = 24
    NNNN = 25
    AAA = 26
    AAAA = 27
    EC = 28
    EEC = 29
    G = 30
    GG = 31
    GGG = 32
    R = 33
    RR = 34
    WW = 35
    THAI_T = 36
    CCC = 37
    BOOLEAN = 38
    GENERAL = 39


class Sym(IntEnum):
    """What a symbol that is not a keyword stands for (svt::NfSymbolType)."""

    STRING = -1
    DEL = -2  # one special character, not settled yet
    BLANK = -3  # _x
    STAR = -4  # *x
    DIGIT = -5
    DECSEP = -6
    THSEP = -7
    EXP = -8
    FRAC = -9
    EMPTY = -10  # merged into another symbol
    FRACBLANK = -11
    CURRENCY = -12
    CURRDEL = -13
    CURREXT = -14
    DATESEP = -17
    TIMESEP = -18
    TIME100SEP = -19
    PERCENT = -20
    FRAC_FDIV = -21  # digit of a fixed denominator


_ENGLISH: dict[int, str] = {
    Key.E: "E", Key.AMPM: "AM/PM", Key.AP: "A/P", Key.MI: "M", Key.MMI: "MM", Key.M: "M", Key.MM: "MM",
    Key.MMM: "MMM", Key.MMMM: "MMMM", Key.MMMMM: "MMMMM", Key.H: "H", Key.HH: "HH", Key.S: "S", Key.SS: "SS",
    Key.Q: "Q", Key.QQ: "QQ", Key.D: "D", Key.DD: "DD", Key.DDD: "DDD", Key.DDDD: "DDDD", Key.YY: "YY",
    Key.YYYY: "YYYY", Key.NN: "NN", Key.NNN: "NNN", Key.NNNN: "NNNN", Key.AAA: "AAA", Key.AAAA: "AAAA",
    Key.EC: "E", Key.EEC: "EE", Key.G: "G", Key.GG: "GG", Key.GGG: "GGG", Key.R: "R", Key.RR: "RR",
    Key.WW: "WW", Key.THAI_T: "t", Key.CCC: "CCC", Key.BOOLEAN: "BOOLEAN", Key.GENERAL: "GENERAL",
}  # fmt: skip


def _letters(letter: str, *keys: Key) -> dict[int, str]:
    """Each key written with *letter* as often as its English keyword is long."""
    return {k: letter * len(_ENGLISH[k]) for k in keys}


_DAY = (Key.D, Key.DD, Key.DDD, Key.DDDD)
_MONTH = (Key.M, Key.MM, Key.MMM, Key.MMMM, Key.MMMMM)
_YEAR = (Key.YY, Key.YYYY)
_HOUR = (Key.H, Key.HH)
_TIME_KEYS = frozenset({Key.AMPM, Key.AP, Key.MI, Key.MMI, *_HOUR, Key.S, Key.SS})
_DATE_KEYS = frozenset({*_DAY, *_MONTH, *_YEAR, Key.Q, Key.QQ, Key.NN, Key.NNN, Key.NNNN, Key.WW})
_ERA = (Key.G, Key.GG, Key.GGG)
_ROMANCE_YEAR = _letters("A", *_YEAR) | {Key.AAA: "OOO", Key.AAAA: "OOOO"}
_NORDIC = _letters("T", *_HOUR)

# Keywords that differ from English (ImpSvNumberformatScan::SetDependentKeywords). Every other
# language uses the English ones.
_LOCAL_KEYWORDS: dict[str, dict[int, str]] = {
    "de": _letters("T", *_DAY) | _letters("J", *_YEAR) | {Key.BOOLEAN: "LOGISCH"},
    "it": _letters("G", *_DAY) | _letters("X", *_ERA) | _ROMANCE_YEAR,
    "fr": _letters("J", *_DAY) | _ROMANCE_YEAR,
    "fi": _letters("P", *_DAY) | _letters("K", *_MONTH) | _letters("V", *_YEAR) | _NORDIC,
    "pt": _ROMANCE_YEAR,
    "es": _ROMANCE_YEAR,
    "nl": _letters("J", *_YEAR) | _letters("U", *_HOUR),
    "sv": _NORDIC,
    "da": _NORDIC,
    "no": _NORDIC,
    "nb": _NORDIC,
    "nn": _NORDIC,
}

_COLORS = ("BLACK", "BLUE", "GREEN", "CYAN", "RED", "MAGENTA", "BROWN", "GREY", "YELLOW", "WHITE")
_GERMAN_COLORS = ("SCHWARZ", "BLAU", "GRÜN", "CYAN", "ROT", "MAGENTA", "BRAUN", "GRAU", "GELB", "WEISS")

# Keywords that show an era or switch to the locale's second calendar (Jewish in en-US).
_UNPORTED_KEYS = frozenset({Key.AAA, Key.AAAA, Key.EC, Key.EEC, Key.G, Key.GG, Key.GGG, Key.R, Key.RR, Key.THAI_T})


def _upper(text: str) -> str:
    """Upper case that keeps every position (one character stays one character)."""
    return "".join(u if len(u := ch.upper()) == 1 else ch for ch in text)


# --------------------------------------------------------------------------- locale


@dataclass(frozen=True)
class FormatLocale:
    """The locale data a format needs. The defaults are LibreOffice's en-US (i18npool en_US.xml)."""

    tag: str = "en-US"
    decimal_sep: str = "."
    group_sep: str = ","
    date_sep: str = "/"
    time_sep: str = ":"
    second_sep: str = "."  # between the seconds and their fraction
    day_name_sep: str = ", "  # after the day name of NNNN
    grouping: tuple[int, ...] = (3,)
    general: str = "General"
    true_word: str = "true"
    false_word: str = "false"
    am: str = "AM"
    pm: str = "PM"
    currency: str = "$"
    currency_code: str = "USD"
    months: tuple[str, ...] = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")  # fmt: skip
    months_abbr: tuple[str, ...] = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    months_narrow: tuple[str, ...] = ("J", "F", "M", "A", "M", "J", "J", "A", "S", "O", "N", "D")
    # The month's name beside a day number, where the language has one ("1. ledna", "leden").
    # Empty when the names above are used everywhere.
    months_genitive: tuple[str, ...] = ()
    months_genitive_abbr: tuple[str, ...] = ()
    months_partitive: tuple[str, ...] = ()
    months_partitive_abbr: tuple[str, ...] = ()
    days: tuple[str, ...] = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
    days_abbr: tuple[str, ...] = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
    quarters: tuple[str, ...] = ("1st quarter", "2nd quarter", "3rd quarter", "4th quarter")
    quarters_abbr: tuple[str, ...] = ("Q1", "Q2", "Q3", "Q4")
    week_start: int = 0  # Sunday
    week_min_days: int = 1
    calendar: str = "gregorian"

    @staticmethod
    def from_wire(raw: dict[str, Any]) -> FormatLocale:
        """The locale in the settings block the office sends (plugin/calc/python/doc_settings.py).

        A key that is missing or malformed keeps the en-US value.
        """
        values: dict[str, Any] = {}
        for name, default in _LOCALE_DEFAULTS.items():
            value = raw.get(_WIRE_NAMES.get(name, name), default)
            if isinstance(default, tuple):
                size = len(default) or 12  # the case forms of the months are empty by default
                if not (isinstance(value, (list, tuple)) and len(value) == size and all(isinstance(v, str) for v in value)):
                    continue
                value = tuple(value)
            elif type(value) is not type(default):
                continue
            values[name] = value
        country = values["tag"].rpartition("-")[2] if "tag" in values else ""
        # LocaleDataWrapper::loadDigitGrouping (unotools): lakh and crore in India and Bhutan.
        return FormatLocale(**values, grouping=(3, 2) if country in ("IN", "BT") else (3,))

    @functools.cached_property
    def language(self) -> str:
        return self.tag.split("-")[0]

    @functools.cached_property
    def keywords(self) -> dict[int, str]:
        words = _ENGLISH | _LOCAL_KEYWORDS.get(self.language, {})
        words[Key.GENERAL] = _upper(self.general)
        return words

    @functools.cached_property
    def colors(self) -> tuple[str, ...]:
        return _GERMAN_COLORS if self.language == "de" else _COLORS

    @functools.cached_property
    def color_word(self) -> str:
        return "FARBE" if self.language == "de" else "COLOR"

    def group_edges(self) -> Iterator[int]:
        """Digit counts from the right after which a group separator goes (DigitGroupingIterator)."""
        sizes = [n for n in self.grouping if n > 0] or [3]
        return itertools.accumulate(itertools.chain(sizes, itertools.repeat(sizes[-1])))


EN_US = FormatLocale()
_LOCALE_DEFAULTS = {f.name: f.default for f in fields(FormatLocale) if f.name != "grouping"}
_WIRE_NAMES = {"tag": "locale", "currency": "format_currency", "currency_code": "format_currency_code"}


# --------------------------------------------------------------------------- number text (sal/rtl)


def _approx_value(x: float) -> float:
    """rtl_math_approxValue: round to 15 significant digits unless x has few fraction bits."""
    if x == 0.0 or not math.isfinite(x) or x > 2.0**41:
        return x
    a = abs(x)
    if float(a).is_integer() or float(a * 2048).is_integer():
        return x
    exp = 14 - math.floor(math.log10(a))
    factor = float(f"1e{abs(exp)}") if abs(exp) <= 308 else 10.0 ** min(abs(exp), 308) * 10.0 ** (abs(exp) - 308)
    scaled = a / factor if exp < 0 else a * factor
    if not math.isfinite(scaled):
        return x
    whole = math.floor(scaled + 0.5) if scaled < 2.0**52 else scaled
    out = whole * factor if exp < 0 else whole / factor
    return math.copysign(out, x) if math.isfinite(out) else x


def _approx_floor(x: float) -> float:
    return float(math.floor(_approx_value(x)))


def _round(x: float, places: int) -> float:
    """rtl_math_round with RoundingMode_Corrected, for places >= 0."""
    a = abs(x)
    if not math.isfinite(x) or a >= 2.0**52 or float(a).is_integer():
        return x
    places = min(places, 52 - (math.frexp(a)[1] - 1))
    factor = float(f"1e{places}")
    scaled = a * factor
    if not math.isfinite(factor) or not math.isfinite(scaled):
        return x
    if scaled < 2.0**52:
        scaled = _approx_floor(scaled + 0.5)
    return math.copysign(scaled / factor, x)


def _decimal_parts(x: float) -> tuple[int, int]:
    """Shortest digits and exponent with x == digits * 10**exponent (what dragonbox gives)."""
    mantissa, _sep, exp = f"{x!r}".lower().partition("e")
    whole, _sep, frac = mantissa.partition(".")
    if frac == "0":
        frac = ""
    return int(whole + frac), int(exp or 0) - len(frac)


def _round_digits(digits: int, count: int, keep: int) -> int:
    """*digits*, which has *count* places, with those after the first *keep* rounded half up to 0."""
    unit = 10 ** (count - keep)
    return (digits + unit // 2) // unit * unit


def _fixed(x: float, places: int, *, erase_zeros: bool = False) -> str:
    """rtl doubleToString with StringFormat_F: at most 15 significant digits, unless x is a whole number."""
    if not math.isfinite(x):
        return "NaN" if math.isnan(x) else "-INF" if x < 0 else "INF"
    sign = "-" if math.copysign(1.0, x) < 0 else ""
    digits, exp10 = _decimal_parts(abs(x))
    count = len(str(digits))
    exp = count + exp10 - 1
    keep = 15
    if exp10 >= 0 and abs(x) < 2.0**53:
        places = 0 if places == _ALL_DECIMALS or erase_zeros else min(places, 15)
        keep = count
    places = min(places, 309)
    keep = min(places + 1 + exp, keep)
    if keep < 0:
        digits = 0
    elif count > keep:
        digits = _round_digits(digits, count, keep)
    if exp10 >= 0:
        whole, frac = str(digits * 10**exp10), ""
    else:
        text = str(digits).rjust(1 - exp10, "0")
        whole, frac = text[:exp10], text[exp10:]
    frac = frac[:places].ljust(places, "0")
    if erase_zeros:
        frac = frac.rstrip("0")
    return f"{sign}{whole}.{frac}" if frac else sign + whole


def _scientific(x: float, places: int, *, exp_digits: int, erase_zeros: bool = False) -> str:
    """rtl doubleToString with StringFormat_E (three exponent digits) or _E2 (two)."""
    if not math.isfinite(x):
        return _fixed(x, 0)
    sign = "-" if math.copysign(1.0, x) < 0 else ""
    digits, exp10 = _decimal_parts(abs(x))
    count = len(str(digits))
    exp = count + exp10 - 1
    keep = min(places + 1, 15)
    if keep < 0:
        digits = 0
    elif count > keep:
        digits = _round_digits(digits, count, keep)
        if digits == 10**count:
            digits, exp = 10 ** (count - 1), exp + 1
    text = str(digits).ljust(places + 1, "0")[: places + 1]
    head, frac = text[:1] or "1", text[1:]
    if erase_zeros:
        frac = frac.rstrip("0")
    return f"{sign}{head}{'.' if frac else ''}{frac}E{exp:+0{exp_digits + 1}d}"


def _general_text(x: float, dec: str) -> str:
    """A number for the word General in a code (ImpGetOutputStandard at Calc's unlimited precision)."""
    if abs(x) > 1.0e15:
        out = _scientific(x, 14, exp_digits=2)
    else:
        out = _fixed(x, 300, erase_zeros=True)
        if out.startswith("-") and not out[1:].strip("0"):
            out = out[1:]
    return out.replace(".", dec)


# --------------------------------------------------------------------------- the parsed code


@dataclass
class _Section:
    """One ``;`` section of a code (ImpSvNumberformatInfo)."""

    kind: str = ""  # "" when the code has no such section, "empty" for ";;"
    symbols: list[tuple[int, str]] = field(default_factory=list)
    grouped: bool = False  # #,##0, or [H] in a time
    thousands: int = 0  # commas that divide by 1000; in a time, 1 for [H], 2 for [M], 3 for [S]
    before: int = 0  # digit places before the decimal separator
    after: int = 0
    exp: int = 0  # exponent or denominator digits; 1 in a time with AM/PM
    unported: str = ""  # an era or other-calendar keyword

    def denominator(self) -> str:
        """The digit places or fixed digits of a fraction's denominator (lcl_GetDenominatorString)."""
        i = self._find(Sym.FRAC)
        rest = itertools.dropwhile(lambda s: s[0] not in (Sym.FRAC_FDIV, Sym.DIGIT), self.symbols[i + 1 :])
        return "".join(text for _kind, text in itertools.takewhile(lambda s: s[0] in (Sym.FRAC_FDIV, Sym.DIGIT), rest))

    def digits_before(self, stop: Sym, *kinds: Sym) -> str:
        """The symbols of *kinds* that lead up to *stop*."""
        i = self._find(stop)
        run = itertools.takewhile(lambda s: s[0] in kinds, reversed(self.symbols[:i]))
        return "".join(reversed([text for _kind, text in run]))

    def _find(self, kind: Sym) -> int:
        return next((i for i, s in enumerate(self.symbols) if s[0] == kind), 0)


def _strip_quotes(text: str) -> str:
    if len(text) > 1:
        if text[0] == '"' == text[-1]:
            return text[1:-1]
        if text[0] == "\\":
            return text[1:]
    return text


@final
class _Scanner:
    """Parses one section (ImpSvNumberformatScan).

    ``source`` is the locale the code is written in and ``target`` the one it is turned into; they
    differ only while ``_guess`` tries an English code in a document of another language. ``text``
    is the code as Calc would store it, in the target's words and separators.
    """

    def __init__(self, source: FormatLocale, target: FormatLocale, *, allow_english: bool) -> None:
        self.source = source
        self.target = target
        # An English keyword counts beside the local ones, except where the code is read strictly.
        self.allow_english = allow_english and source.language in _LOCAL_KEYWORDS
        self.cur = _upper(source.currency)
        self.cur_pos = -1  # where the currency symbol stands in the code
        self.types: list[int] = []
        self.texts: list[str] = []
        self.kind = ""
        self.text = ""
        self.decimals_seen = False
        self._bracket = self._skip = False  # what _symbol_kind asks _find_kind to jump over
        # What _find_kind has met so far: an hour, a minute, General, the separator before a second's fraction.
        self._time_seen = self._minute_seen = self._general_seen = self._separator_seen = False

    # -- lexical pass

    def _keyword(self, code: str, pos: int) -> tuple[int, str]:
        """The keyword that starts at *pos* and its spelling, or (0, "")."""
        rest = _upper(code[pos : pos + 24])
        tables = [self.source.keywords] + ([_ENGLISH] if self.allow_english else [])
        for words in tables:
            if rest.startswith(words[Key.GENERAL]):
                return Key.GENERAL, words[Key.GENERAL]
        for words in tables:
            for key in reversed(Key):
                if rest.startswith(words[key]):
                    return key, words[key]
        return 0, ""

    def _next_symbol(self, code: str, pos: int) -> tuple[int, str, int]:
        """Type, text and end of the symbol at *pos* (Next_Symbol)."""
        loc = self.source
        ch = code[pos]
        if self.cur_pos >= 0 and len(self.cur) > 1 and (pos == 0 or code[pos - 1] != "["):
            if _upper(code[pos : pos + len(self.cur)]) == self.cur:
                return Sym.STRING, code[pos : pos + len(self.cur)], pos + len(self.cur)
        if ch in "#0?%@[],./' :-":
            return Sym.DEL, ch, pos + 1
        if ch in "*_":
            return (Sym.STAR if ch == "*" else Sym.BLANK), code[pos : pos + 2], pos + 2
        if ch == '"':
            end = code.find('"', pos + 1)
            end = len(code) if end < 0 else end + 1
            return Sym.STRING, code[pos:end], end
        if ch == "\\":
            return Sym.STRING, code[pos : pos + 2], pos + 2
        if ch in "$+()":
            return Sym.STRING, ch, pos + 1
        if ch in (loc.decimal_sep, loc.group_sep, loc.date_sep, loc.time_sep, loc.second_sep):
            return Sym.DEL, ch, pos + 1
        if not ch.isalpha():
            return Sym.STRING, ch, pos + 1
        key, word = self._keyword(code, pos)
        if key and not (self.cur_pos >= 0 and self.cur.startswith(word) and _upper(code[pos : pos + len(self.cur)]) == self.cur):
            end = pos + len(word)
            text = code[pos:end]
            if key in (Key.E, Key.EC) and end < len(code):
                if code[end] in "+-":
                    return Key.E, text + code[end], end + 1
                if code[end] in "0#":
                    return Key.E, text, end
            return key, text, end
        # A word that is no keyword runs to the next keyword or non-letter, taking in "AM/P".
        end = pos + 1
        while end < len(code):
            if code[end].isalpha():
                if self._keyword(code, end)[0]:
                    break
            elif not (code[end] == "/" and _upper(code[end + 1 : end + 2]) == "P" and (_upper(code[pos:end]) == "A" or (_upper(code[pos:end]) == "AM" and _upper(code[end + 2 : end + 3]) == "M"))):
                break
            end += 1
        return Sym.STRING, code[pos:end], end

    def _split(self, code: str) -> int:
        """Fill ``types`` and ``texts``; an error position, or 0 (Symbol_Division)."""
        self.cur_pos = _currency_position(_upper(code), self.cur)
        self.types, self.texts = [], []
        pos = 0
        star = False
        while pos < len(code) and len(self.types) < _MAX_SYMBOLS:
            kind, text, pos = self._next_symbol(code, pos)
            if kind == Sym.STAR:
                if star or len(text) < 2:
                    return pos
                star = True
            self.types.append(kind)
            self.texts.append(text)
        return 0

    # -- looking around

    _FILLERS = (Sym.STRING, Sym.BLANK, Sym.STAR)

    def _previous_keyword(self, i: int) -> int:
        return next((t for t in reversed(self.types[:i]) if t > 0), 0)

    def _next_keyword(self, i: int) -> int:
        return next((t for t in self.types[i + 1 :] if t > 0), 0)

    def _previous_char(self, i: int) -> str:
        if i <= 0:
            return " "
        j = next((j for j in range(i - 1, 0, -1) if self.types[j] not in (Sym.EMPTY, *self._FILLERS)), 0)
        return self.texts[j][-1:] or " "

    def _next_char(self, i: int) -> str:
        last = len(self.types) - 1
        if i >= last:
            return " "
        j = next((j for j in range(i + 1, last) if self.types[j] not in (Sym.EMPTY, *self._FILLERS)), last)
        return self.texts[j][:1] or " "

    def _previous_type(self, i: int) -> int:
        return next((t for t in reversed(self.types[:i]) if t != Sym.EMPTY), 0)

    def _last_blank_before_fraction(self, i: int) -> bool:
        for j in range(i + 2, len(self.types)):
            if self.types[j] == Sym.DEL and self.texts[j] == "/":
                return True
            if self.types[j] == Sym.STRING or (self.types[j] == Sym.DEL and self.texts[j] == " "):
                # The C++ loop goes on looking for "/", but the answer is already no.
                return False
        return False

    def _is_second_fraction(self, i: int, had_separator: bool) -> bool:
        """Whether the 0 at *i* is a digit after S or SS (Is100SecZero)."""
        return self._previous_keyword(i) in (Key.S, Key.SS) and (had_separator or (i > 0 and self.types[i - 1] == Sym.STRING))

    # -- type pass

    def _symbol_kind(self, i: int) -> str | None:
        """The kind of format symbol *i* asks for, "" for no say, None for an error (part of ScanType)."""
        key = self.types[i]
        if key > 0:
            if key == Key.E:
                return "scientific"
            if key in (Key.H, Key.HH):
                self._time_seen = True
                return "time"
            if key in (Key.S, Key.SS):
                self._time_seen = self._time_seen or not self._minute_seen
                return "time"
            if key in (Key.AMPM, Key.AP):
                return "time"
            if key in (Key.M, Key.MM, Key.MI, Key.MMI):
                if self._previous_keyword(i) in _HOUR or self._next_keyword(i) in (Key.S, Key.SS) or self._time_seen or self._previous_char(i) == "[":
                    if key in (Key.M, Key.MM):
                        self.types[i] = Key.MI if key == Key.M else Key.MMI
                    self._time_seen = False
                    self._minute_seen = True
                    return "time"
                if key in (Key.MI, Key.MMI):
                    self.types[i] = Key.M if key == Key.MI else Key.MM
                return "date"
            if key == Key.CCC:
                return "currency"
            if key == Key.BOOLEAN:
                return "logical"
            if key == Key.GENERAL:
                self._general_seen = True
                return "number"
            if key == Key.THAI_T:
                return ""
            self._time_seen = False
            return "date"
        ch = self.texts[i][:1]
        if ch in "#?":
            return "number"
        if ch == "0":
            if self.kind not in ("time", "datetime"):
                return "number"
            if not self._is_second_fraction(i, self._separator_seen):
                return None
            self._separator_seen = True
            return "time"
        if ch == "%":
            return "percent"
        if ch == "/":
            return "fraction"
        if ch == "@":
            return "text"
        if ch == "[":
            if i < len(self.types) - 1 and self.types[i + 1] == Sym.STRING and self.texts[i + 1][:1] in ("$", "~"):
                self._bracket = True
                return "currency" if self.texts[i + 1][0] == "$" else "date"
            return "time" if self._next_keyword(i) in (Key.H, Key.HH, Key.M, Key.MM, Key.S, Key.SS) else None
        return self._check_second_separator(i)

    def _check_second_separator(self, i: int) -> str | None:
        if self.kind not in ("time", "datetime") or i == 0 or self.types[i - 1] not in (Key.S, Key.SS):
            return ""
        sep = self.source.second_sep
        if self._is_iso_datetime(i):
            if self.texts[i] not in (",", "."):
                return None
            self._separator_seen = True
        elif self.texts[i] == sep:
            self._separator_seen = True
        elif self.texts[i][:1] == "]" and i < len(self.types) - 1 and self.texts[i + 1] == sep:
            self._separator_seen = True
            self._skip = True
        return ""

    def _is_iso_datetime(self, i: int) -> bool:
        """Whether symbol *i* follows YYYY-MM-DD"T"HH:MM:SS and a 0: both , and . are fine there."""
        t = i - _ISO_T_OFFSET
        return (
            self.kind == "datetime"
            and t >= 5
            and i < len(self.types) - 1
            and self.types[t] == Sym.STRING
            and self.texts[t] in ('"T"', "\\T", "T")
            and self.types[t - 5] == Key.YYYY
            and self.types[t - 3] in (Key.M, Key.MM)
            and self.types[t - 1] in (Key.D, Key.DD)
            and self.types[t + 1] in _HOUR
            and self.types[t + 3] in (Key.MI, Key.MMI)
            and self.types[i + 1] == Sym.DEL
            and self.texts[i + 1] == "0"
        )

    def _combine(self, new: str, text: str) -> bool:
        """Merge a symbol's kind into the section's; False for an error."""
        old = self.kind
        if not old:
            self.kind = new
        elif "text" in (old, new):
            self.kind = "text"
        elif new in ("", old):
            pass
        elif old in ("date", "time", "datetime"):
            if new in ("date", "time"):
                self.kind = "datetime"
            elif new == "fraction":
                pass
            elif self.cur_pos >= 0:
                self.kind = ""
            else:
                seps = {"date": (self.source.date_sep,), "time": (self.source.time_sep,)}
                return text in seps.get(old, (self.source.date_sep, self.source.time_sep))
        elif old in ("percent", "scientific", "fraction"):
            return new == "number"
        elif old == "number":
            if new in ("scientific", "percent", "fraction", "currency"):
                self.kind = new
            elif self.cur_pos >= 0:
                self.kind = ""
            else:
                return False
        return True

    def _skip_fillers(self, i: int, pos: int) -> tuple[int, int]:
        while i < len(self.types) and self.types[i] in self._FILLERS:
            pos += len(self.texts[i])
            i += 1
        return i, pos

    def _find_kind(self) -> int:
        """Set ``kind``; an error position, or 0 (ScanType)."""
        self.kind = ""
        self._time_seen = self._minute_seen = self._general_seen = self._separator_seen = False
        i, pos = self._skip_fillers(0, 0)
        while i < len(self.types):
            self._bracket = self._skip = False
            new = self._symbol_kind(i)
            if new is None:
                return pos
            if self._skip:
                i += 1
            if not self._combine(new, self.texts[i]):
                return pos
            pos += len(self.texts[i])
            i += 1
            if self._bracket:
                # Inside [$...] everything is text.
                while i < len(self.types) and not (self.types[i] == Sym.DEL and self.texts[i] == "]"):
                    self.types[i] = Sym.STRING
                    pos += len(self.texts[i])
                    i += 1
                if i == len(self.types):
                    return pos
                pos += 1
                i += 1
            i, pos = self._skip_fillers(i, pos)
        if self.kind in ("number", "") and self.cur_pos >= 0 and not self._general_seen:
            self.kind = "currency"
        self.kind = self.kind or "defined"
        return 0

    # -- final pass

    def scan(self, code: str) -> _Section:
        """Parse *code* and set ``text``; raises _BadFormat when Calc rejects it (ScanFormat)."""
        if self._split(code) or self._find_kind():
            raise _BadFormat(code)
        info = _Section(self.kind)
        self.decimals_seen = False
        if self.kind in ("text", "defined"):
            self._settle_text()
        elif self.kind in ("number", "percent", "currency", "scientific", "fraction"):
            self._settle_number(info)
        elif self.kind in ("date", "time", "datetime"):
            self._settle_datetime(info)
        if self.kind == "scientific" and (info.before + info.after == 0 or info.exp == 0):
            raise _BadFormat(code)
        if self.kind == "fraction" and not 0 < info.exp <= 8:
            raise _BadFormat(code)
        self._merge_strings()
        info.symbols = [(t, s) for t, s in zip(self.types, self.texts) if t != Sym.EMPTY]
        if not info.symbols:
            raise _BadFormat(code)
        return info

    def _settle_text(self) -> None:
        for i, kind in enumerate(self.types):
            if kind not in (Sym.BLANK, Sym.STAR, Key.GENERAL) and not (kind == Sym.DEL and self.texts[i] == "@"):
                self.types[i] = Sym.STRING

    def _absorb(self, i: int, j: int) -> int:
        """Merge symbols i+1 up to j into symbol i; returns j."""
        self.texts[i] = "".join(self.texts[i:j])
        for n in range(i + 1, j):
            self.types[n] = Sym.EMPTY
        return j

    def _run(self, i: int, same: Callable[[str], bool]) -> int:
        """The end of the symbols from *i* on whose text passes *same*."""
        while i < len(self.types) and same(self.texts[i]):
            i += 1
        return i

    def _settle_number(self, info: _Section) -> None:
        src, out = self.source, self.target
        # A code writes a no-break group separator (French) as a plain space.
        group = " " if src.group_sep in _NO_BREAK_SPACES else src.group_sep
        count = 0  # digit places since the last landmark
        decimal_at = exp_at = blank_at = -1
        has_exp = has_blank = has_frac = past_denominator = False
        types, texts = self.types, self.texts
        i = 0
        while i < len(types):
            kind, text = types[i], texts[i]
            if self.kind == "fraction" and kind == Sym.DEL and group == " " == text and not has_frac and self._last_blank_before_fraction(i):
                kind = types[i] = Sym.STRING
            if kind in (Sym.BLANK, Sym.STAR, Key.CCC, Key.GENERAL):
                if kind == Key.GENERAL:
                    info.thousands = _GENERAL_IN_CODE
                    texts[i] = out.general
                i += 1
            elif kind == Sym.STRING or kind > 0:
                if self.kind == "scientific" and kind == Key.E:
                    if has_exp:
                        raise _BadFormat(text)
                    has_exp, exp_at = True, i
                    if self.decimals_seen:
                        info.after = count
                    else:
                        info.before = count
                    count = 0
                    types[i] = Sym.EXP
                elif self.kind == "fraction" and (text[:1] == " " or (kind == Sym.STRING and not "0" <= text[:1] <= "9")):
                    if not has_blank and not has_frac:
                        if self.decimals_seen and count > 0:
                            raise _BadFormat(text)
                        if text[:1] == " " or count > 0:
                            has_blank, blank_at = True, i
                            info.before, count = count, 0
                            types[i] = Sym.FRACBLANK
                    elif text[:1] == " ":
                        types[i] = Sym.FRACBLANK
                    elif has_frac and count > 0:
                        past_denominator = True
                elif "0" <= text[:1] <= "9" and not past_denominator:
                    j = self._run(i, lambda s: "0" <= s[:1] <= "9")
                    digits = "".join(texts[i:j])
                    if digits[0] != "0" and int(digits) <= 0x7FFFFFFF:
                        types[i:j] = [Sym.FRAC_FDIV] * (j - i)
                        i = j - 1
                        count = info.after or info.before or count
                        if self.kind != "fraction" and not info.before:
                            info.before = 1
                        past_denominator = past_denominator or has_frac
                else:
                    if has_frac and count > 0:
                        past_denominator = True
                    types[i] = Sym.STRING
                i += 1
            elif text in "#0?":
                if info.thousands > 0:
                    raise _BadFormat(text)
                if past_denominator:
                    types[i] = Sym.STRING
                    i += 1
                else:
                    j = self._run(i, lambda s: s[:1] in ("#", "0", "?"))
                    types[i:j] = [Sym.DIGIT] * (j - i)
                    count += j - i
                    i = j
            elif text == "-":
                if self.decimals_seen and decimal_at + 1 == i and types[decimal_at] == Sym.DECSEP:
                    j = self._run(i, lambda s: s[:1] == "-")  # 0.--
                    if self.kind == "currency" and j - i > 2:
                        j -= 1  # the last dash of a longer run is a minus sign
                    count += j - i
                    types[i] = Sym.DIGIT
                    i = self._absorb(i, j)
                else:
                    types[i] = Sym.STRING
                    i += 1
            elif text == group and text in (".", ",", "'", " ", src.group_sep, src.decimal_sep):
                near = self._previous_char(i) in "#0?"
                if has_exp or has_blank or has_frac:
                    if group != " ":
                        types[i] = Sym.EMPTY
                        i += 1
                    else:
                        types[i] = Sym.STRING  # settled by the string branch on the next turn
                        past_denominator = past_denominator or (has_frac and count > 0)
                elif 0 < i < len(types) - 1 and near and self._next_char(i) in "#0?":
                    # #,# asks for grouping; the separators are put back at the right places below.
                    info.grouped = True
                    types[i] = Sym.EMPTY
                    i += 1
                elif i > 0 and near and self._previous_type(i) == Sym.DIGIT and info.thousands < _GENERAL_IN_CODE:
                    i = self._settle_scaling(i, group, info)
                else:
                    types[i] = Sym.STRING
                    i = self._absorb(i, self._run(i, lambda s: s == group))
            elif text == src.decimal_sep:
                if has_blank or has_frac:
                    raise _BadFormat(text)
                if has_exp:
                    types[i] = Sym.EMPTY
                    i += 1
                elif self.decimals_seen:
                    types[i] = Sym.STRING
                    i = self._absorb(i, self._run(i, lambda s: s == src.decimal_sep))
                else:
                    types[i] = Sym.DECSEP
                    texts[i] = out.decimal_sep
                    self.decimals_seen, decimal_at = True, i
                    info.before, count = count, 0
                    i += 1
            elif text in ".,' ":
                if text == " " and self.kind == "fraction":
                    if not has_blank and not has_frac:
                        if self.decimals_seen and count > 0:
                            raise _BadFormat(text)
                        has_blank, blank_at = True, i
                        info.before, count = count, 0
                    past_denominator = past_denominator or (has_frac and count > 0)
                    types[i] = Sym.STRING  # settled by the string branch on the next turn
                else:
                    past_denominator = past_denominator or (has_frac and count > 0)
                    types[i] = Sym.STRING
                    i = self._absorb(i, self._run(i, text.__eq__))
            elif text == "/" and self.kind == "fraction":
                if i == 0 or types[i - 1] not in (Sym.DIGIT, Sym.EMPTY) or (has_frac and not (self.decimals_seen and count > 0)):
                    raise _BadFormat(text)
                has_frac = True
                info.after, count = count, 0
                types[i] = Sym.FRAC
                i += 1
            elif text == "[" and self.kind == "currency" and i < len(types) - 1 and types[i + 1] == Sym.STRING and texts[i + 1][:1] == "$":
                i = self._settle_currency(i)
            else:
                types[i] = Sym.PERCENT if self.kind == "percent" and text == "%" else Sym.STRING
                i += 1

        if has_exp or has_frac:
            info.exp = count
        elif has_blank or (self.decimals_seen and self.kind != "fraction"):
            info.after = count
        else:
            info.before = count
        if info.grouped:
            if has_frac:
                end = blank_at if has_blank else 0
            elif self.decimals_seen:
                end = decimal_at
            else:
                end = exp_at if has_exp else len(types)
            self._place_group_separators(end)
        for i, kind in enumerate(types):
            if kind == Sym.DIGIT:
                j = i + 1
                while j < len(types) and types[j] == Sym.DIGIT:
                    j += 1
                self._absorb(i, j)

    def _settle_scaling(self, i: int, group: str, info: _Section) -> int:
        """Separators after the last digit place (#,##0,,): each divides by 1000."""
        types, texts, sep = self.types, self.texts, self.target.group_sep
        if group != " ":
            j = self._run(i, lambda s: s == group)
            types[i:j] = [Sym.THSEP] * (j - i)
            texts[i:j] = [sep] * (j - i)
            info.thousands += j - i
            return j
        first = i
        while i < len(types) and texts[i] == group == self._next_char(i):
            types[i] = Sym.THSEP if i == first else Sym.EMPTY
            info.thousands += 1
            i += 1
        if i < len(types) - 1 and texts[i] == group:
            # A last space before a currency symbol is a space; before anything else it divides.
            if types[i + 1] == Key.CCC or (texts[i + 1][:1] == "[" and texts[i + 2 : i + 3] == ["$"]) or self._holds_currency(i + 1):
                types[i] = Sym.STRING
            else:
                types[i] = Sym.THSEP if i == first else Sym.EMPTY
                info.thousands += 1
            i += 1
        if types[first] == Sym.THSEP:
            texts[first] = sep * info.thousands
        return i

    def _holds_currency(self, i: int) -> bool:
        start = sum(len(t) for t in self.texts[:i])
        return start <= self.cur_pos < start + len(self.texts[i])

    def _settle_currency(self, i: int) -> int:
        """[$symbol-LCID]: the symbol is shown, the LCID is not."""
        types, texts = self.types, self.texts
        types[i] = Sym.CURRDEL
        i = self._absorb(i, i + 2)
        end = next((j for j in range(i, len(types)) if texts[j][:1] == "]"), len(types))
        if i >= end:
            raise _BadFormat("[$")
        dash = next((j for j in range(i + 1, end) if texts[j][:1] == "-"), end)
        types[i] = Sym.CURRENCY
        self._absorb(i, dash)
        if dash < end:
            types[dash] = Sym.CURREXT
            self._absorb(dash, end)
        types[end] = Sym.CURRDEL
        return end + 1

    def _place_group_separators(self, end: int) -> None:
        types, texts, sep = self.types, self.texts, self.target.group_sep
        edges = self.target.group_edges()
        edge = next(edges)
        count = 0
        first_digit = first_group = end
        i = end
        while i > 0:
            i -= 1
            if types[i] != Sym.DIGIT:
                continue
            first_digit = i
            count += 1
            if i > 0 and count >= edge:
                if types[i - 1] == Sym.EMPTY:
                    i -= 1
                    types[i], texts[i] = Sym.THSEP, sep
                else:
                    if len(types) >= _MAX_SYMBOLS - 1:
                        raise _BadFormat("too long")
                    types.insert(i, Sym.THSEP)
                    texts.insert(i, sep)
                first_digit, first_group = i + 1, i
                edge = next(edges)
        if first_group < first_digit:
            types[first_group] = Sym.EMPTY  # "text",000 has no separator before its first digit

    def _settle_datetime(self, info: _Section) -> None:
        src, out = self.source, self.target
        types, texts = self.types, self.texts
        in_time = self.kind == "time"
        allowed = {"date": _DATE_KEYS, "time": _TIME_KEYS}.get(self.kind, _DATE_KEYS | _TIME_KEYS)
        i = 0
        while i < len(types):
            kind, text = types[i], texts[i]
            if kind in self._FILLERS:
                i += 1
            elif kind == Sym.DEL:
                if self.kind == "date" and text != src.date_sep:
                    if text == "[" and self._calendar_follows(i):
                        raise UnsupportedFormat("calendar")
                    types[i] = Sym.STRING
                    i += 1
                elif text == "0" and self.kind != "date":
                    if not in_time or not self._is_second_fraction(i, self.decimals_seen):
                        raise _BadFormat(text)
                    self.decimals_seen = True
                    j = self._run(i, lambda s: s[:1] == "0")
                    if self.kind == "datetime":
                        j = min(j, i + _MAX_SECOND_DECIMALS - info.after)
                        if j == i:
                            raise _BadFormat(text)
                    types[i] = Sym.DIGIT
                    info.after += j - i
                    i = self._absorb(i, j)
                elif text in "#?":
                    raise _BadFormat(text)
                elif text == "[" and self.kind == "time":
                    letter = _upper(self._next_char(i))
                    letters = [src.keywords[k][0] for k in (Key.H, Key.MI, Key.S)]
                    if info.grouped or letter not in letters:
                        raise _BadFormat(text)
                    info.grouped = True
                    info.thousands = letters.index(letter) + 1
                    i += 1
                elif text == "]" and self.kind == "time":
                    if not info.grouped:
                        raise _BadFormat(text)
                    i += 1
                else:
                    if self.kind == "datetime" and text == "[" and self._calendar_follows(i):
                        raise UnsupportedFormat("calendar")
                    if in_time and text == src.time_sep:
                        types[i], texts[i] = Sym.TIMESEP, out.time_sep
                    elif in_time and text == src.second_sep:
                        self.decimals_seen = True
                        types[i], texts[i] = Sym.TIME100SEP, out.second_sep
                    elif not in_time and text == src.date_sep:
                        types[i], texts[i] = Sym.DATESEP, out.date_sep
                    else:
                        types[i] = Sym.STRING
                    i += 1
            elif kind in _UNPORTED_KEYS:
                info.unported = text
                i += 1
            elif kind not in allowed:
                types[i] = Sym.STRING
                i += 1
            else:
                if kind in (Key.AMPM, Key.AP):
                    info.exp = 1
                in_time = kind in _TIME_KEYS
                texts[i] = out.keywords[kind]
                i += 1

    def _calendar_follows(self, i: int) -> bool:
        return i < len(self.types) - 1 and self.types[i + 1] == Sym.STRING and self.texts[i + 1][:1] == "~"

    def _merge_strings(self) -> None:
        """Join neighbouring strings, drop their quotes, and write ``text``."""
        types, texts = self.types, self.texts
        parts: list[str] = []
        i = 0
        while i < len(types):
            if types[i] == Sym.CURRENCY:
                parts.append(texts[i])
                texts[i] = _strip_quotes(texts[i])
            elif types[i] in (Sym.STRING, Sym.FRACBLANK):
                j = i + 1
                while j < len(types) and types[j] == Sym.STRING:
                    j += 1
                parts.extend(self._stored(s) for s in texts[i:j])
                texts[i:j] = [_strip_quotes(s) for s in texts[i:j]]
                self._absorb(i, j)
                if self.kind == "currency":
                    texts[i] = self._currency_case(texts[i])
                i = j
                continue
            elif types[i] != Sym.EMPTY:
                parts.append(texts[i])
            i += 1
        self.text = "".join(parts)

    def _stored(self, text: str) -> str:
        """A literal as the stored code writes it: quoted when it holds a keyword's letters."""
        if text[:1] != '"' and any((j == 0 or text[j - 1] != "\\") and self._target_keyword(text, j) for j in range(len(text))):
            return f'"{text}"'
        if len(text) == 2 and text[0] == "\\":
            ch, loc = text[1], self.target
            if ch in "+-":
                return ch
            if ch in " ./":
                group = " " if loc.group_sep in _NO_BREAK_SPACES else loc.group_sep
                special = {
                    "date": (loc.date_sep,),
                    "datetime": (loc.date_sep, loc.time_sep, loc.second_sep),
                    "time": (group, loc.decimal_sep, loc.time_sep, loc.second_sep),
                }.get(self.kind, (group, loc.decimal_sep))
                return text if ch in special or self.kind == "fraction" else ch
        return text

    def _target_keyword(self, text: str, pos: int) -> bool:
        rest = _upper(text[pos : pos + 24])
        return any(rest.startswith(word) for word in self.target.keywords.values())

    def _currency_case(self, text: str) -> str:
        """The currency symbol inside a literal, in its own upper and lower case."""
        at = _upper(text).find(self.cur) if self.cur else -1
        return text if at < 0 else text[:at] + self.source.currency + text[at + len(self.cur) :]


def _in_quotes(text: str, pos: int) -> bool:
    quoted = False
    for i in range(pos + 1):
        if text[i] == '"' and (i == 0 or text[i - 1] != "\\" or quoted):
            quoted = not quoted
    return quoted


def _currency_position(code: str, symbol: str) -> int:
    """Where the locale's currency symbol stands outside quotes, or -1."""
    pos = code.find(symbol) if symbol else -1
    while pos >= 0:
        if _in_quotes(code, pos):
            end = code.find('"', pos)
            pos = code.find(symbol, end + 1) if end >= 0 else -1
        elif pos == 0 or code[pos - 1] not in '"\\':
            return pos
        else:
            pos = code.find(symbol, pos + 1)
    return -1


# --------------------------------------------------------------------------- the whole code


@dataclass(frozen=True)
class _Condition:
    op: str = ""  # "" for no condition
    limit: float = 0.0

    def holds(self, x: float) -> bool:
        """Whether *x* belongs to the section; a section with no condition takes everything."""
        return {
            "": True, "=": x == self.limit, "<>": x != self.limit, "<": x < self.limit,
            "<=": x <= self.limit, ">": x > self.limit, ">=": x >= self.limit,
        }[self.op]  # fmt: skip


_NO_CONDITION = _Condition()
_SCIENTIFIC_BUILTINS = ("0.00E+000", "0.00E+00", "##0.00E+00")
# The en-US codes Calc has from the start (i18npool en_US.xml, SvNFFormatData::ImpGenerateFormats).
# Calc takes them as English in every document, also where a locale could read them as its own.
_ENGLISH_BUILTINS = frozenset(_SCIENTIFIC_BUILTINS) | {
    "0.00", "#,##0", "#,##0.00", "#,###.00", "#,##0_);(#,##0)", "#,##0.00_);(#,##0.00)", "#,##0.00 CCC", "0.00%", "MM:SS.00", "[HH]:MM:SS.00",
    "M/D/YY", "MM/DD/YY", "MM/DD/YYYY", "MM/DD/YY HH:MM AM/PM", "MM/DD/YYYY HH:MM AM/PM", "MM/DD/YYYY HH:MM:SS", "MM/YY", "MM-DD", "YY-MM-DD",
    "YYYY-MM-DD", "YYYY-MM-DD HH:MM:SS", "YYYY-MM-DD HH:MM:SS.000", 'YYYY-MM-DD"T"HH:MM:SS', 'YYYY-MM-DD"T"HH:MM:SS.000', "NN DD/MMM YY",
    "D. MMM. YYYY", "D. MMMM YYYY", "MMM D, YY", "MMM D, YYYY", "MMMM D, YYYY", "NN, MMM D, YY", "NN, MMMM D, YYYY", "NNNNMMMM D, YYYY",
}  # fmt: skip
_CALENDAR_IDS = (0x03, 0x05, 0x06, 0x07, 0x08, 0x17)  # those of an extended LCID that change the calendar
_LCID = re.compile(r"\$-([0-9A-Fa-f]{1,8})")
_NATIVE_DIGITS = re.compile(r"(NATNUM|DBNUM)\d", re.IGNORECASE)

# Width in blanks of the character after "_", for the ASCII characters from the space on (cCharWidths).
_BLANK_WIDTHS = (
    "1112232111121111"
    "2222222222112222"
    "3222222321222333"
    "2322222322211122"
    "1222221221121322"
    "2212122222211121"
)


def _blanks(symbol: str) -> str:
    if len(symbol) < 2 or symbol[1] < " ":
        return ""
    return " " * (int(_BLANK_WIDTHS[ord(symbol[1]) - 32]) if symbol[1] <= "\x7f" else 2)


@final
class NumberFormat:
    """A parsed format code (SvNumberformat): up to three sections for numbers and one for text.

    ``code`` is the text Calc would store for it, which ``_guess`` compares with the original.
    """

    def __init__(self, code: str, source: FormatLocale = EN_US, target: FormatLocale | None = None, *, allow_english: bool = True) -> None:
        self.loc = target or source
        self._converts = target is not None
        if source.group_sep in _NO_BREAK_SPACES:
            code = code.replace(source.group_sep, " ")
        self.sections = [_Section() for _unused in range(4)]
        self.conditions = [_NO_CONDITION, _NO_CONDITION]
        self._source = source
        self._allow_english = allow_english
        self._code = code
        self._pos = 0
        self._stored: list[str] = []
        self.kind = "defined"
        self.unported = ""  # what the code needs that is not here; no matter while only its text is compared
        self._parse()
        self.code = "".join(self._stored)

    # -- reading the sections

    def _parse(self) -> None:
        any_condition = False
        n = 0
        while True:
            condition = self._read_prefixes(n)
            if condition is not None:
                if n > 1 or (n == 0) == any_condition:
                    raise _BadFormat(self._code)
                any_condition = True
                self.conditions[n] = condition
            body, closed = self._read_body()
            if n == 1 and not self.conditions[0].op:
                self.conditions[0] = _Condition(">")
            elif n == 2 and not self.conditions[1].op:
                self.conditions[1] = _Condition("<")
            if not body:
                self.sections[n].kind = "empty"
            else:
                scanner = self._scanner()
                self.sections[n] = scanner.scan(body)
                self._stored.append(scanner.text)
            last = self._pos >= len(self._code)
            if last and n > 0 and self.sections[n].kind == "text":
                # 0;@ has a number section and a text section.
                self.sections[n], self.sections[3] = _Section(), self.sections[n]
                if n < 3:
                    self.conditions[n - 1] = _NO_CONDITION
                n = 3
            if closed:
                self._stored.append(";")
            if n == 3 and self.sections[3].kind != "empty":
                self.sections[3].kind = "text"
            if last or n == 3:
                break
            n += 1
        if closed and n < 3:
            # A trailing ";" adds an empty section.
            if n < 2 and not self.conditions[n].op:
                self.conditions[n] = _Condition("<" if n else ">")
            self.sections[n + 1].kind = "text" if n == 2 else "empty"
        # What the sections share, as far as the code spells them out (SvNumberformat::eType).
        kinds = [s.kind for s in self.sections[:3] if s.symbols]
        shared = bool(self.sections[0].symbols) and len(set(kinds)) == 1
        self.kind = kinds[0] if shared else "defined"
        self._fill_missing(n, any_condition, closed)
        if not self.sections[2].symbols and self.conditions == [_Condition(">"), _NO_CONDITION]:
            self.conditions[0] = _Condition(">=")  # two sections: zero goes to the first

    def _scanner(self) -> _Scanner:
        return _Scanner(self._source, self.loc if self._converts else self._source, allow_english=self._allow_english)

    def _fill_missing(self, n: int, any_condition: bool, closed: bool) -> None:
        """A condition with no code after it, and the rest of the numbers after [<1]0, use General."""
        if not any_condition or closed:
            return
        symbols = self.sections[n].symbols
        if n == 0 and symbols:
            if len(symbols) == 1 and symbols[0][0] == Key.GENERAL:
                return
            n = 1
        elif n == 1 and self.conditions[1].op:
            n = 2
        elif n > 0:
            return
        scanner = _Scanner(self.loc, self.loc, allow_english=False)
        self.sections[n] = scanner.scan(self.loc.general)
        self._stored.append((";" if n else "") + scanner.text)

    def _read_prefixes(self, n: int) -> _Condition | None:
        """The [..] parts before a section: a condition, a color, a locale."""
        condition: _Condition | None = None
        color = False
        local = False
        while True:
            while self._code[self._pos : self._pos + 1] == " ":
                self._pos += 1
            if self._code[self._pos : self._pos + 1] == "]":
                raise _BadFormat(self._code)
            if self._code[self._pos : self._pos + 1] != "[":
                return condition
            end = self._code.find("]", self._pos)
            inner = self._code[self._pos + 1 : end if end >= 0 else None].lstrip(" ")
            if inner[:1] in ("<", ">", "="):
                if condition is not None or end < 0:
                    raise _BadFormat(self._code)
                condition = self._read_condition(inner)
            elif inner[:1] == "$" and inner[1:2] != "-":
                return condition  # a currency symbol belongs to the section itself
            elif inner[:1] == "~":
                raise UnsupportedFormat(inner)
            elif _NATIVE_DIGITS.match(inner):
                raise UnsupportedFormat(inner)
            elif inner[:1] == "$":
                if local or end < 0:
                    raise _BadFormat(self._code)
                local = True
                self._read_locale(inner, n)
            elif self._is_elapsed_time(inner):
                return condition
            else:
                if color:
                    raise _BadFormat(self._code)
                color = True
                self._stored.append(f"[{self._color_name(inner)}]")
            self._pos = end + 1 if end >= 0 else len(self._code)

    def _is_elapsed_time(self, inner: str) -> bool:
        """[H], [MM], [SS]: the time letters once or twice."""
        words = [self._source.keywords[k] for k in (Key.H, Key.MI, Key.S)]
        return any(_upper(inner) in (word, word * 2) for word in words) and len(set(inner)) == 1

    def _read_condition(self, inner: str) -> _Condition:
        inner = inner.replace(" ", "")
        op = next(op for op in ("<=", ">=", "<>", "<", ">", "=") if inner.startswith(op))
        text = inner[len(op) :]
        if text[:1] in ("<", ">", "="):
            raise _BadFormat(self._code)
        loc = self._source
        whole, point, rest = text.partition(loc.decimal_sep)
        if re.fullmatch(rf"[+-]?\d{{1,3}}({re.escape(loc.group_sep)}\d{{3}})+", whole):
            whole = whole.replace(loc.group_sep, "")
        number = "" if "." in whole + rest else whole + ("." if point else "") + rest
        if re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", number):
            limit = float(number)
            text = text.replace(loc.decimal_sep, self.loc.decimal_sep)
        else:
            limit, text = 0.0, "0"  # Calc reads any other text as 0
        self._stored.append(f"[{op}{text}]")
        return _Condition(op, limit)

    def _read_locale(self, inner: str, n: int) -> None:
        """[$-409]: the first section's locale is the whole code's; its names and separators apply."""
        m = _LCID.fullmatch(inner)
        if m is None:
            raise _BadFormat(self._code)
        lcid = int(m[1], 16)
        if lcid >> 24 & 0x7F > 1 or lcid >> 16 & 0x7F in _CALENDAR_IDS:
            self.unported = inner
        lcid &= 0xFFFF
        tag = _stdlib_locale.windows_locale.get(lcid, "").replace("_", "-")
        if n > 0:
            self._stored.append(f"[$-{lcid:X}]")
        elif tag == EN_US.tag:
            self.loc = EN_US
        elif not tag or tag != self.loc.tag:
            self.unported = inner

    def _color_name(self, inner: str) -> str:
        name = _upper(inner)
        target = self.loc if self._converts else self._source
        accepted = [self._source, EN_US] if self._allow_english else [self._source]
        if self._converts and self._source.language == "de" and name not in _GERMAN_COLORS and not name.startswith("FARBE"):
            # Calc does not find [Red] unchanged when it reads a code back from German, so it
            # takes the code as a German one, where [Red] is an error.
            return ""
        for loc in accepted:
            if name in loc.colors:
                return target.colors[loc.colors.index(name)]
        for word in [loc.color_word for loc in accepted]:
            if name.startswith(word):
                number = name[len(word) :].strip(" ")
                if number.isascii() and number.isdigit() and 1 <= int(number) <= 64:
                    return target.color_word + number
        raise _BadFormat(self._code)

    def _read_body(self) -> tuple[str, bool]:
        """The section's code up to a ``;`` outside quotes, and whether there was one."""
        start = i = self._pos
        code = self._code
        while i < len(code):
            if code[i] == '"':
                end = code.find('"', i + 1)
                i = len(code) if end < 0 else end + 1
                continue
            if code[i] == ";" and not _is_escaped(code, start, i):
                self._pos = i + 1
                return code[start:i], True
            i += 1
        self._pos = len(code)
        return code[start:], False

    # -- writing a value

    def check_ported(self) -> None:
        missing = self.unported or next((s.unported for s in self.sections if s.unported), "")
        if missing:
            raise UnsupportedFormat(missing)

    def is_text(self) -> bool:
        """Whether text goes through the code; other codes leave text as it is."""
        return self.kind == "text" or self.sections[3].kind == "text"

    def format_text(self, text: str) -> str:
        """The code's text section with *text* for each @ (GetOutputString for a string)."""
        section = self.sections[0] if self.kind == "text" else self.sections[3]
        if section.kind != "text":
            return ""
        out = []
        for kind, symbol in section.symbols:
            if kind == Sym.BLANK:
                out.append(_blanks(symbol))
            elif kind in (Sym.DEL, Key.GENERAL):
                out.append(text)
            elif kind != Sym.STAR:
                out.append(symbol)
        return "".join(out)

    def _negative_section(self, n: int) -> bool:
        """Whether section *n* is the one for negative numbers, which then drops the minus sign."""
        first, second = self.conditions
        if first.limit or second.limit:
            return False
        if n == 0:
            return (first.op, second.op) in {("<", ">"), ("<", "="), ("<", ">="), ("<", ""), ("<=", ""), ("<=", ">")}
        return (first.op, second.op) in {(">=", ""), (">", "<"), ("", "")}

    def format_number(self, x: float, loc: FormatLocale, null_day: int) -> str:
        """*x* as the code shows it. *null_day* is the proleptic ordinal of day 0 (date.toordinal)."""
        if self.kind == "text":
            return _general_text(x, loc.decimal_sep)
        n = 0 if self.conditions[0].holds(x) else 1 if self.conditions[1].holds(x) else 2
        if x < 0.0 and n < 2 and self._negative_section(n):
            x = -x
        section = self.sections[n]
        if not section.symbols:
            return "" if section.kind == "empty" else _general_text(x, loc.decimal_sep)
        if section.kind in ("text", "defined"):
            return _write_literals(section)
        if section.kind == "logical":
            word = loc.true_word if x else loc.false_word
            return "".join(_upper(word) if k == Key.BOOLEAN else s if k == Sym.STRING else "" for k, s in section.symbols)
        if section.kind in ("date", "datetime", "time"):
            return _write_datetime(section, x, loc, null_day, first=n == 0)
        writer = _NumberWriter(section, x, loc, first=n == 0)
        if section.kind == "fraction":
            return writer.fraction()
        return writer.scientific() if section.kind == "scientific" else writer.number()


def _is_escaped(code: str, start: int, i: int) -> bool:
    """Whether the character at *i* belongs to a \\, * or _ before it (IsCombiningSymbol)."""
    run = 0
    while i - run - 1 >= start and code[i - run - 1] in "*\\_":
        run += 1
    return run % 2 == 1


def _write_literals(section: _Section) -> str:
    out = []
    for kind, symbol in section.symbols:
        if kind == Sym.BLANK:
            out.append(_blanks(symbol))
        elif kind == Sym.STRING:
            out.append(symbol)
    return "".join(out)


# --------------------------------------------------------------------------- numbers


@final
class _NumberWriter:
    """Writes a number, percent, currency, scientific or fraction section.

    As in zformat.cxx the digits come first and the code's symbols are then put into them from the
    right, so ``text`` is the output so far and ``at`` the place of the next symbol in it.
    """

    def __init__(self, section: _Section, x: float, loc: FormatLocale, *, first: bool) -> None:
        self.section = section
        self.symbols = section.symbols
        self.loc = loc
        # Only the first section writes a minus sign; the others stand for negative numbers.
        self.minus = x < 0 and first
        self.x = abs(x)
        self.text = ""
        self.at = 0
        # Integer digits written, and the counts at which a group separator goes.
        self.count = 0
        self.edges = loc.group_edges()
        self.edge = next(self.edges)

    def _insert(self, symbol: str, at: int | None = None) -> None:
        at = self.at if at is None else at
        self.text = self.text[:at] + symbol + self.text[at:]

    def number(self) -> str:
        """ImpGetNumberOutput."""
        info = self.section
        if info.kind == "percent":
            if self.x >= 1.7e306:
                return ERROR_TEXT
            self.x *= 100.0
        whole = False
        point = -1
        if info.thousands != _GENERAL_IN_CODE:
            for _i in range(info.thousands):
                self.x = self.x / 1000.0 if self.x > 2.3e-305 else 0.0
            magnitude = _integer_places(self.x) if self.x > 0.0 else 0
            self.x = _round(self.x, info.after)
            if info.after:
                places = info.after
                if places + magnitude > 15 and magnitude < 15:
                    places = 15 - magnitude
                self.text = _fixed(self.x, places) + "0" * (info.after - places)
                self.text = self.text.lstrip("0")
                point = self.text.find(".")
                if point >= 0:
                    whole = not self.text[point + 1 :].strip("0")
                    self.text = self.text[:point] + self.text[point + 1 :]
            elif self.x != 0.0:
                self.text = _fixed(self.x, 0).lstrip("0")
            if not self.text.strip("0"):
                self.minus = False  # no minus sign on 0.00
        self._fill_decimals(point, len(self.symbols) - 1, whole=whole)
        return ("-" if self.minus else "") + self.text

    def scientific(self) -> str:
        """ImpGetScientificOutput."""
        info = self.section
        mantissa, exp = _split_exponent(_scientific(self.x, info.before + info.after - 1, exp_digits=3))
        if info.before != 1:
            # Engineering notation: the exponent is a multiple of the integer places.
            shift = exp % info.before if info.before else -1
            exp -= shift
            leading = mantissa[0]
            mantissa = _split_exponent(_scientific(self.x, shift + info.after, exp_digits=3))[0]
            if mantissa[0] == "1" and leading != "1":
                mantissa += "0"
        digits = str(abs(exp))
        negative = exp < 0
        j = len(self.symbols) - 1
        self.text = digits
        self.at = len(digits)
        j = self._fill_digits(j, Sym.EXP)
        body = True
        if self.symbols[j][0] == Sym.EXP:
            letter = self.symbols[j][1]
            sign = "-" if negative else "+" if letter[1:2] == "+" else ""
            self.text = letter[0] + sign + self.text
            body = j > 0
            j -= 1
        tail = self.text
        self.text = ""
        if body:
            point = mantissa.find(".")
            self.text = mantissa.replace(".", "")
            self._fill_decimals(point, j, whole=False)
        return ("-" if self.minus else "") + self.text + tail

    def fraction(self) -> str:
        """ImpGetFractionOutput."""
        info = self.section
        if math.floor(self.x) > 0xFFFFFFFF:
            return ERROR_TEXT
        integer_code = info.digits_before(Sym.FRACBLANK, Sym.DIGIT, Sym.THSEP)
        top_code = info.digits_before(Sym.FRAC, Sym.DIGIT)
        bottom_code = info.denominator()
        whole, top, bottom = _best_fraction(self.x, bottom_code, info.exp)
        integer = ""
        if info.before == 0:
            if whole * bottom + top > 2**53 - 1:
                return ERROR_TEXT
            top += whole * bottom
        elif whole or not top:
            integer = str(whole)
        # 5 with "# ?/?" shows no fraction, unless a 0 in the code asks for one.
        hidden = info.before > 0 and top == 0 and "0" not in top_code and ("0" not in bottom_code or _leading_number(bottom_code) > 0)
        j = len(self.symbols) - 1

        self.text = "" if hidden else str(bottom)
        j = self._fill_digits(j, Sym.FRAC, left_aligned=True)
        if self.symbols[j][0] == Sym.FRAC:
            if not hidden:
                self.text = self.symbols[j][1][0] + self.text
            elif "?" in top_code or "?" in bottom_code:
                self.text = " " + self.text
            more = j > 0
            j = max(j - 1, 0)
        else:
            more = True
        bottom_text = self.text

        top_text = ""
        has_integer = False
        if more:
            self.text = "" if hidden else str(top)
            j = self._fill_digits(j, Sym.FRACBLANK)
            if self.symbols[j][0] == Sym.FRACBLANK:
                gap = self.symbols[j][1]
                if j > 0:
                    if hidden:
                        shown = " " * len(gap) if "?" in integer_code + top_code + bottom_code else ""
                    elif whole or "0" in integer_code:
                        shown = gap
                    else:
                        shown = " " * len(gap) if "?" in integer_code + top_code else ""
                    self.text = shown + self.text
                    j -= 1
                    has_integer = True
                else:
                    self.text = gap + self.text
            top_text = self.text

        self.text = ""
        if has_integer:
            self.text = integer
            self.at = len(integer)
            self._fill_integer(j, add_point=False)
        sign = "-" if self.minus and (top or whole) else ""
        return sign + self.text + top_text + bottom_text

    # -- putting the symbols in

    def _general(self) -> str:
        return _general_text(self.x, self.loc.decimal_sep).lstrip("-")

    def _fill_decimals(self, point: int, j: int, *, whole: bool) -> None:
        """The part after the decimal separator, then the rest (ImpDecimalFill)."""
        info = self.section
        filled = False
        self.at = len(self.text)
        if info.after > 0:
            trailing = True
            while j > 0 and self.symbols[j][0] != Sym.DECSEP:
                kind, symbol = self.symbols[j]
                if kind == Sym.BLANK:
                    self._insert(_blanks(symbol))
                elif kind in (Sym.STRING, Sym.CURRENCY, Sym.PERCENT) or (kind == Sym.THSEP and info.thousands == 0):
                    self._insert(symbol)
                elif kind == Key.CCC:
                    self._insert(self.loc.currency_code)
                elif kind == Key.GENERAL:
                    self._insert(self._general())
                elif kind == Sym.DIGIT:
                    if 0 <= point <= self.at:
                        missing = max(len(symbol) - (self.at - point), 0)
                        self._insert("0" * missing)
                        self.at += missing
                    for ch in reversed(symbol):
                        if self.at == 0:
                            break
                        self.at -= 1
                        if self.text[self.at] != "0":
                            trailing = False
                            filled = True
                        if not trailing:
                            continue
                        if ch == "#":
                            if not filled:
                                self.text = self.text[: self.at] + self.text[self.at + 1 :]
                            continue
                        filled = True
                        if ch == "?" or (ch == "-" and whole):
                            shown = _FIGURE_SPACE if ch == "?" else "-"
                            self.text = self.text[: self.at] + shown + self.text[self.at + 1 :]
                j -= 1
        self._fill_integer(j, add_point=filled)

    def _fill_integer(self, j: int, *, add_point: bool) -> None:
        """The integer digits with group separators (ImpNumberFillWithThousands)."""
        info = self.section
        places = info.before
        leading = 0  # characters of strings put before the number
        divided = info.thousands == 0
        for n in range(j, -1, -1):
            kind, symbol = self.symbols[n]
            if kind in (Sym.DECSEP, Sym.STRING, Sym.CURRENCY, Sym.PERCENT):
                if kind == Sym.STRING and places == 0:
                    self.at = 0  # .00 with no digit place: the text goes before the number
                if kind != Sym.DECSEP or add_point:
                    self._insert(symbol)
                if self.at == 0:
                    leading += len(symbol)
            elif kind == Sym.BLANK:
                self._insert(_blanks(symbol))
            elif kind == Sym.THSEP:
                divided = divided or self._is_grouping(n)
                if divided:
                    if self.at > 0:
                        self._insert(symbol)
                    elif self.count < places:
                        leader = self.symbols[n - 1][1][-1:] if n > 0 and self.symbols[n - 1][0] == Sym.DIGIT else ""
                        if leader != "#":
                            self._insert(" " if leader == "?" else symbol)
                    self.edge = next(self.edges)
            elif kind == Sym.DIGIT:
                for ch in reversed(symbol):
                    self.count += 1
                    if self.at > 0:
                        self.at -= 1
                    elif ch in "0?":
                        self._insert("0" if ch == "0" else _FIGURE_SPACE, 0)
                    if self.count == places and self.at > 0:
                        self._group_rest(0)  # more digits than places
            elif kind == Key.CCC:
                self._insert(self.loc.currency_code)
            elif kind == Key.GENERAL:
                self._insert(self._general())
        self.at += leading
        if self.at > leading:
            self._group_rest(leading)

    def _is_grouping(self, n: int) -> bool:
        """Whether the separator at *n* is shown beside separators that divide by 1000."""
        if n >= len(self.symbols) - 1:
            return False
        return n == 0 or self.symbols[n - 1][0] not in (Sym.DIGIT, Sym.THSEP) or self.symbols[n + 1][0] == Sym.DIGIT

    def _group_rest(self, start: int) -> None:
        """Group the digits left of ``at`` that have no place in the code (ImpDigitFill)."""
        if self.section.grouped:
            while self.at > start:
                if self.count == self.edge:
                    self._insert(self.loc.group_sep)
                    self.edge = next(self.edges)
                self.count += 1
                self.at -= 1
        self.at = start

    def _fill_digits(self, j: int, stop: Sym, *, left_aligned: bool = False) -> int:
        """The symbols of an exponent, numerator or denominator from *j* down to *stop* (ImpNumberFill)."""
        divided = self.section.thousands == 0
        found = False
        self.at = len(self.text)
        while self.symbols[j][0] != stop:
            kind, symbol = self.symbols[j]
            if kind == Sym.THSEP:
                divided = divided or self._is_grouping(j)
                if divided and self.at > 0:
                    self._insert(symbol)
            elif kind == Sym.DIGIT:
                found = True
                blank_at = self.at if left_aligned else 0
                for ch in reversed(symbol):
                    if self.at > 0:
                        self.at -= 1
                    elif ch in "0?":
                        self._insert("0" if ch == "0" else _FIGURE_SPACE, 0 if ch == "0" else blank_at)
            elif kind == Key.CCC:
                self._insert(self.loc.currency_code)
            elif kind == Key.GENERAL:
                found = True
                self._insert(self._general())
            elif kind == Sym.FRAC_FDIV:
                self.at = max(self.at - 1, 0)
            elif kind != Sym.STAR:
                if found and stop != Sym.EXP:
                    self.at = 0  # text left of a number goes before all its digits
                if kind == Sym.BLANK:
                    blanks = _blanks(symbol)
                    self._insert(blanks)
                    self.at += len(blanks)
                else:
                    self._insert(symbol)
            if j == 0:
                break
            j -= 1
        return j


def _integer_places(x: float) -> int:
    """How many digits *x* has before its decimal separator; 0 or less for a small fraction (GetPrecExp)."""
    if x < 1e-7 or x > 1e7:
        return math.floor(math.log10(x)) + 1
    places = 1
    while x < 1:
        x *= 10
        places -= 1
    while x >= 10:
        x /= 10
        places += 1
    return places


def _split_exponent(text: str) -> tuple[str, int]:
    mantissa, _sep, exp = text.partition("E")
    return mantissa, int(exp or 0)


def _leading_number(text: str) -> int:
    m = re.match(r"\d+", text)
    return int(m[0]) if m else 0


def _best_fraction(x: float, bottom_code: str, places: int) -> tuple[int, int, int]:
    """Whole part, numerator and denominator for *x* (ImpGetFractionElements).

    The denominator is the code's own (# ?/8), or the best one with at most *places* digits, found
    with a continued fraction.
    """
    whole = math.floor(x)
    rest = x - whole
    fixed = _leading_number(bottom_code)
    if fixed > 0:
        bottom = fixed
        top = math.floor(rest * bottom)
        if rest - top / bottom > (top + 1) / bottom - rest:
            top += 1
    else:
        top, bottom, top_before, bottom_before = 0, 1, 1, 0
        limit = 10**places - 1
        remainder = rest
        while remainder > 0.0:
            inverse = 1.0 / remainder
            part = min(math.floor(inverse), 2**63 - 1) if math.isfinite(inverse) else 2**63 - 1
            remainder = inverse - part
            if part * bottom + bottom_before <= limit:
                top, top_before = part * top + top_before, top
                bottom, bottom_before = part * bottom + bottom_before, bottom
                continue
            fit = (limit - bottom_before) // bottom
            if 2 * fit >= part:
                top_try = fit * top + top_before
                bottom_try = fit * bottom + bottom_before
                sign = 1.0 if top > rest * bottom else -1.0
                if sign * (float(top * bottom_try + bottom * top_try) - 2.0 * float(bottom * bottom_try) * rest) > 0.0:
                    top, bottom = top_try, bottom_try
            break
    if top >= bottom:
        return whole + 1, 0, fixed if fixed > 0 else 1
    return whole, top, bottom


# --------------------------------------------------------------------------- dates and times

_UNIX_DAY = 719163  # date(1970, 1, 1).toordinal()
_FIRST_GREGORIAN_DAY = 577736  # 15 October 1582
_LAST_JULIAN_YEAR = 1582
_MIN_DAY, _MAX_DAY = -11968265, 11967900  # 1 January -32768 and 31 December 32767, counted from 1 January 1


def _is_leap(year: int) -> bool:
    return year % 4 == 0 and (year <= _LAST_JULIAN_YEAR or year % 100 != 0 or year % 400 == 0)


def _civil(ordinal: int) -> tuple[int, int, int, int]:
    """Year (0 is 1 BC), month, day and day of the year; Julian up to 4 October 1582, as in ICU."""
    if ordinal < _FIRST_GREGORIAN_DAY:
        cycle, n = divmod(ordinal + 1, 1461)
        year = cycle * 4 + 1
    else:
        cycle, n = divmod(ordinal - 1, 146097)
        century = min(n // 36524, 3)
        n -= century * 36524
        leap = n // 1461
        n -= leap * 1461
        year = cycle * 400 + century * 100 + leap * 4 + 1
    single = min(n // 365, 3)
    n -= single * 365
    year += single
    day_of_year = n + 1
    month = 1
    for length in (31, 29 if _is_leap(year) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31):
        if n < length:
            break
        n -= length
        month += 1
    return year, month, n + 1, day_of_year


def _week_of_year(ordinal: int, year: int, day_of_year: int, loc: FormatLocale) -> int:
    """Week number by the locale's first weekday and minimal first week (ICU Calendar)."""

    def weeks_until(day: int, weekday_jan1: int) -> int:
        return (day - 1 + weekday_jan1) // 7 + (1 if 7 - weekday_jan1 >= loc.week_min_days else 0)

    def length(y: int) -> int:
        return 366 if _is_leap(y) else 365

    weekday = (ordinal - loc.week_start) % 7  # 0 is the locale's first day of the week
    jan1 = (weekday - day_of_year + 1) % 7
    week = weeks_until(day_of_year, jan1)
    if week == 0:
        previous = length(year - 1)
        return weeks_until(day_of_year + previous, (jan1 - previous) % 7)
    last = (jan1 + length(year) - 1) % 7  # weekday of 31 December
    if 6 - last >= loc.week_min_days and day_of_year + 7 - weekday > length(year):
        return 1
    return week


def _clock(days: float, places: int) -> tuple[int, int, int, float]:
    """Hour, minute, second and fraction of a second (tools::Time::GetClock)."""
    part = days - _approx_floor(days)
    if part <= 0.0 or part >= 1.0:
        return 0, 0, 0, 0.0
    raw = part * 86400.0
    keep = 9
    if abs(days) >= 1.0:
        keep = min(max(10 - math.ceil(math.log10(abs(days))), 2), 9)
    seconds = _round(raw, keep)
    if seconds >= 86400.0:
        seconds = raw
    hour = int(seconds / 3600.0)
    seconds -= hour * 3600.0
    minute = int(seconds / 60.0)
    seconds -= minute * 60.0
    second = int(seconds)
    fraction = seconds - second
    if places > 0:
        rounded = _round(fraction, places)
        fraction = math.trunc(fraction * 10.0**places) * 10.0**-places if rounded >= 1.0 else rounded
    return hour, minute, second, fraction


def _fraction_digits(fraction: float, places: int, *, one_more: bool) -> str:
    """The digits after the seconds (ImpGetFractionOfSecondString)."""
    if not places:
        return ""
    text = _fixed(fraction, places + 1 if one_more else places)
    return text.lstrip("0").lstrip(".")[:places]


def _write_datetime(section: _Section, x: float, loc: FormatLocale, null_day: int, *, first: bool) -> str:
    """ImpGetDateOutput, ImpGetTimeOutput and ImpGetDateTimeOutput."""
    info = section
    minus = False
    names: dict[int, str] = {}
    hour = minute = second = 0
    fraction = ""
    if info.kind != "time":
        if loc.calendar != "gregorian":
            raise UnsupportedFormat(loc.calendar)
        if not _MIN_DAY <= null_day - 1 + x <= _MAX_DAY + 1:
            return ERROR_TEXT
        x += null_day - _UNIX_DAY
    if info.kind == "datetime":
        seconds = _round((x - math.floor(x)) * 86400.0, 7)
        if seconds >= 86400.0:
            x = float(math.floor(x + 0.5))
    if info.kind != "date":
        if not info.grouped:
            hour, minute, second, rest = _clock(x, info.after)
            fraction = _fraction_digits(rest, info.after, one_more=True)
        else:  # [H], [M] or [S]: hours, minutes or seconds that do not start again
            seconds = _round(abs(x) * 86400.0, info.after)
            minus = x < 0.0 and first and seconds != 0.0
            if seconds > 0xFFFFFFFF:
                return ERROR_TEXT
            total = int(seconds)
            fraction = _fraction_digits(seconds - total, info.after, one_more=False)
            minute, second = divmod(total, 60) if info.thousands < 3 else (0, total)
            if info.thousands == 1:
                hour, minute = divmod(minute, 60)
    morning = hour < 12
    if info.exp:
        hour = (hour - 1) % 12 + 1 if hour <= 24 else hour - 12
    if info.kind != "time":
        names = _date_names(section, math.floor(_whole_ms(x * 86400000.0) / 86400000), loc)
    names |= {
        Key.AMPM: loc.am if morning else loc.pm, Key.AP: "a" if morning else "p",
        Key.H: str(hour), Key.HH: f"{hour:02d}", Key.MI: str(minute), Key.MMI: f"{minute:02d}",
        Key.S: str(second), Key.SS: f"{second:02d}",
    }  # fmt: skip
    out = []
    for kind, symbol in section.symbols:
        if kind in names:
            out.append(names[kind])
        elif kind == Sym.BLANK:
            out.append(_blanks(symbol))
        elif kind in (Sym.STRING, Sym.DATESEP, Sym.TIMESEP, Sym.TIME100SEP):
            out.append(symbol)
        elif kind == Sym.DIGIT:
            out.append(fraction[: len(symbol)])
            fraction = fraction[len(symbol) :]
    return ("-" if minus else "") + "".join(out)


def _whole_ms(ms: float) -> int:
    return math.floor(_round(ms, 0) if abs(ms) < 2.0**52 else ms)


def _date_names(section: _Section, unix_day: int, loc: FormatLocale) -> dict[int, str]:
    """The text of every date keyword for one day."""
    ordinal = unix_day + _UNIX_DAY
    year, month, day, day_of_year = _civil(ordinal)
    era_year = year if year > 0 else 1 - year
    bc = "-" if year <= 0 else ""
    full, abbr = _month_names(section, loc)
    day_name, day_abbr = loc.days[ordinal % 7], loc.days_abbr[ordinal % 7]
    quarter = (month - 1) // 3
    return {
        Key.M: str(month), Key.MM: f"{month:02d}", Key.MMM: abbr[month - 1], Key.MMMM: full[month - 1],
        Key.MMMMM: loc.months_narrow[month - 1],
        Key.D: str(day), Key.DD: f"{day:02d}", Key.DDD: day_abbr, Key.DDDD: day_name,
        Key.NN: day_abbr, Key.NNN: day_name, Key.NNNN: day_name + loc.day_name_sep,
        Key.YY: bc + (f"{era_year % 100:02d}" if era_year >= 100 else str(era_year)), Key.YYYY: f"{bc}{era_year:04d}",
        Key.Q: loc.quarters_abbr[quarter], Key.QQ: loc.quarters[quarter],
        Key.WW: str(_week_of_year(ordinal, year, day_of_year, loc)),
    }  # fmt: skip


def _month_names(section: _Section, loc: FormatLocale) -> tuple[Sequence[str], Sequence[str]]:
    """Full and short month names in the case the code calls for (ImpUseMonthCase).

    Genitive when a day number follows the month, partitive when one precedes it.
    """
    symbols = section.symbols
    month_seen = day_seen = False
    for i, (kind, _text) in enumerate(symbols):
        if kind in (Key.D, Key.DD):
            if month_seen:
                return loc.months_genitive or loc.months, loc.months_genitive_abbr or loc.months_abbr
            day_seen = True
        elif kind in (Key.MMM, Key.MMMM, Key.MMMMM):
            after = symbols[i + 1] if i + 1 < len(symbols) else (Sym.EMPTY, "")
            before = symbols[i - 1] if i > 0 else (Sym.EMPTY, "")
            if (after[0] == Sym.STRING and after[1][:1] not in ("", " ", ",")) or (before[0] == Sym.STRING and before[1][-1:] not in ("", " ")):
                break  # letters stuck to the month write its case themselves
            if day_seen:
                return loc.months_partitive or loc.months_genitive or loc.months, loc.months_partitive_abbr or loc.months_genitive_abbr or loc.months_abbr
            month_seen = True
    return loc.months, loc.months_abbr


# --------------------------------------------------------------------------- TEXT()


@functools.lru_cache(maxsize=256)
def _guess(code: str, loc: FormatLocale) -> tuple[NumberFormat, FormatLocale]:
    """The format TEXT() uses for *code* and the locale it writes with (NFGetPreviewStringGuess).

    In a document of another language a code may be in English or in that language. Calc tries
    English first and keeps it unless the code also reads, differently, as a local one.
    ``_ENGLISH_BUILTINS`` are always English.
    """
    if loc.tag == EN_US.tag:
        fmt = NumberFormat(code, loc)
        return fmt, fmt.loc
    try:
        fmt = NumberFormat(code, EN_US, loc)
        if code.upper() in _ENGLISH_BUILTINS:
            return fmt, loc
        if fmt.code.casefold() != code.casefold():
            try:
                back = NumberFormat(code, loc, EN_US)
            except _BadFormat:
                return fmt, loc
            if back.code.casefold() == code.casefold():
                return fmt, loc
    except _BadFormat:
        pass
    fmt = NumberFormat(code, loc, allow_english=False)
    return fmt, fmt.loc


def format_value(value: float | str, code: str, loc: FormatLocale, null_day: int) -> str | None:
    """What ``TEXT(value; code)`` shows, or None when Calc rejects the code (ScInterpreter::ScText).

    *value* is a number, or text that is no number. *null_day* is ``date.toordinal()`` of the
    document's day 0. Raises ``UnsupportedFormat`` for a code this port leaves out.
    """
    if not code:
        return value if isinstance(value, str) else ""
    try:
        if isinstance(value, str):
            fmt = NumberFormat(code, loc)
            if not fmt.is_text():
                return value
            fmt.check_ported()
            return fmt.format_text(value)
        if code.upper().replace(loc.decimal_sep, ".") in _SCIENTIFIC_BUILTINS and (loc.decimal_sep == "." or "." not in code):
            code = code.upper()  # Calc looks a code up among its own ones in upper case first
        fmt, out_loc = _guess(code, loc)
        fmt.check_ported()
        return fmt.format_number(value, out_loc, null_day)
    except _BadFormat:
        return None
