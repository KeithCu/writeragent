# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""VBA's own rules, for functions translated from VBA: ``import writeragent.scripting.vba as vba``.

Translated code uses plain Python where Python gives VBA's answer. The helpers here are for the
places where a plain operator would quietly give another one: ``-7 Mod 3`` is -1 in VBA and 2 in
Python. The rules are in docs/calc/vba-functions-to-python.md, "Where VBA and Python differ quietly".

Dates are Calc's serial numbers, blanks are ``None``, and a bad value raises: the cell shows an error,
as it does in Excel.

Standard library only, because this runs in LibrePy, in Collabora's compute service and in tests.
"""

from __future__ import annotations

import builtins
import datetime
from decimal import Decimal
import math
import re
import struct
from typing import TYPE_CHECKING, Any, final

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

_EPOCH = datetime.datetime(1899, 12, 30)
_NUMBER_RE = re.compile(r"[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+)(?:[ED][+-]?\d+)?", re.IGNORECASE | re.ASCII)
_LEADING_NUMBER_RE = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[ED][+-]?\d+)?", re.IGNORECASE | re.ASCII)
_NOT_IN_1252 = (0x81, 0x8D, 0x8F, 0x90, 0x9D)  # codes that Windows passes on as they are
_BASED_NUMBER_RE = re.compile(r"&(?:H(?P<hex>[0-9A-F]+)|O(?P<octal>[0-7]+))&?", re.IGNORECASE)


# --- Values that come in from cells, and conversions ---


def value(x: Any) -> Any:
    """The value of a one-cell argument; a blank is ``None``. An error in the cell raises."""
    cells = getattr(x, "values", None)
    if isinstance(cells, list):
        if len(cells) != 1 or len(cells[0]) != 1:
            raise TypeError("the function takes one cell here, not a range")
        x = cells[0][0]
    if isinstance(x, float) and x != x:
        raise ValueError("an argument holds an error")
    return x


def _parse(text: str) -> float:
    text = text.strip()
    based = _BASED_NUMBER_RE.fullmatch(text)
    if based is not None:
        return int(based["hex"], 16) if based["hex"] else int(based["octal"], 8)
    if not any(c.isdigit() for c in text) or _NUMBER_RE.fullmatch(text) is None:
        raise TypeError(f"{text!r} is not a number")
    return float(text.replace(",", "").upper().replace("D", "E"))


def number(x: Any, text: bool = True) -> Any:
    """``CDbl``: a blank is 0, ``True`` is -1, and text must look like a number.

    ``text=False`` refuses all text. It is used for an argument without a type that is compared with
    or added to another one, where VBA would compare or join text.
    """
    x = value(x)
    if x is None:
        return 0
    if isinstance(x, bool):
        return -1 if x else 0
    if isinstance(x, str):
        if not text:
            raise TypeError("the function compares or adds its arguments, and one of them is text")
        x = _parse(x)
    if not math.isfinite(x):
        raise OverflowError("the number is too large")
    # Whole numbers as int, so that they can count, slice and be written without ".0".
    return int(x) if isinstance(x, float) and x.is_integer() and abs(x) < 2**53 else x


def _whole(x: Any, low: int, high: int) -> int:
    rounded = round(number(x))  # halves go to the even number, in VBA and in Python
    if not low <= rounded <= high:
        raise OverflowError(f"{rounded} does not fit the declared type")
    return rounded


def byte(x: Any) -> int:
    return _whole(x, 0, 255)


def integer(x: Any) -> int:
    return _whole(x, -(2**15), 2**15 - 1)


def long(x: Any) -> int:
    return _whole(x, -(2**31), 2**31 - 1)


def single(x: Any) -> float:
    """The nearest number with about 7 digits, as ``As Single`` stores it."""
    return struct.unpack("f", struct.pack("f", number(x)))[0]


def boolean(x: Any) -> bool:
    x = value(x)
    if isinstance(x, str) and x.lower() in ("true", "false"):
        return x.lower() == "true"
    return number(x) != 0


def date(x: Any) -> Any:
    """A date as a serial number. Text is read only as 2024-12-31, because other forms depend on the region."""
    x = value(x)
    if isinstance(x, str):
        return _in_range((datetime.datetime.strptime(x.strip(), "%Y-%m-%d") - _EPOCH).days)
    return _in_range(number(x))


def _in_range(serial: Any) -> Any:
    if not -657434 <= math.trunc(serial) <= 2958465:
        raise OverflowError("a date is in the years 100 to 9999")
    return serial


def text(x: Any, digits: int = 15) -> str:
    """``CStr`` and ``&``: a number has 15 digits at most, or 7 when it is a Single."""
    x = value(x)
    if x is None:
        return ""
    if isinstance(x, (str, bool)):
        return str(x)
    if x == 0:
        return "0"
    mantissa, _e, exponent_text = f"{x:.{digits - 1}E}".partition("E")
    mantissa = mantissa.rstrip("0").rstrip(".")
    exponent = int(exponent_text)
    if exponent >= digits:
        return f"{mantissa}E{exponent:+03d}"
    if exponent < -4:
        raise ValueError(f"how VBA writes {x!r} as text is not known")
    return format(Decimal(f"{mantissa}E{exponent}"), "f")


def result(x: Any) -> Any:
    """The answer of a function without a type: Excel shows 0 when it is Empty."""
    return 0 if x is None else x


# --- Operators ---


def idiv(a: Any, b: Any) -> int:
    r"""``a \ b``: rounds both sides to whole numbers, then cuts toward zero."""
    a, b = round(number(a)), round(number(b))
    quotient = abs(a) // abs(b)
    return quotient if (a < 0) == (b < 0) else -quotient


def mod(a: Any, b: Any) -> int:
    """``a Mod b``: rounds both sides to whole numbers; the sign is that of *a*."""
    a, b = round(number(a)), round(number(b))
    remainder = abs(a) % abs(b)
    return -remainder if a < 0 else remainder


def power(a: Any, b: Any) -> Any:
    """``a ^ b``: a negative number to a fraction is an error, not a complex number."""
    answer = float(number(a)) ** number(b)
    if isinstance(answer, complex):
        raise ValueError(f"{a} ^ {b} has no answer")
    return number(answer)


def add(a: Any, b: Any) -> Any:
    """``a + b`` when the types are not known: joins two texts, and adds anything else."""
    if (isinstance(a, str) or a is None) and (isinstance(b, str) or b is None) and not (a is None and b is None):
        return (a or "") + (b or "")
    return number(a) + number(b)


def compare(a: Any, b: Any) -> int:
    """-1, 0 or 1 for two values of unknown type.

    A blank equals both 0 and "". A number stands before any text, but text that looks like a number
    is an error: whether VBA converts it depends on how each side was declared.
    """
    if a is None and isinstance(b, str):
        a = ""
    elif b is None and isinstance(a, str):
        b = ""
    if isinstance(a, str) and isinstance(b, str):
        return (a > b) - (a < b)
    for words, answer in ((a, 1), (b, -1)):
        if isinstance(words, str):
            if any(c.isdigit() for c in words) and _NUMBER_RE.fullmatch(words.strip()):
                raise TypeError(f"a number is compared with the text {words!r}")
            return answer
    a, b = number(a), number(b)
    return (a > b) - (a < b)


def sgn(x: Any) -> int:
    x = number(x)
    return (x > 0) - (x < 0)


# --- Text ---


def left(s: str, count: int) -> str:
    if count < 0:
        raise ValueError(f"Left cannot take {count} characters")
    return s[:count]


def right(s: str, count: int) -> str:
    if count < 0:
        raise ValueError(f"Right cannot take {count} characters")
    return s[max(0, len(s) - count) :]


def mid(s: str, start: int, count: int | None = None) -> str:
    if start < 1 or (count is not None and count < 0):
        raise ValueError(f"Mid cannot start at {start} or take {count} characters")
    return s[start - 1 :] if count is None else s[start - 1 : start - 1 + count]


def instr(start: int, s: str, find: str, compare_text: int = 0) -> int:
    """The position of *find* in *s*, counted from 1; 0 when it is not there."""
    if start < 1:
        raise ValueError(f"InStr cannot start at {start}")
    if not s or start > len(s):
        return 0
    if compare_text:
        s, find = lower(s), lower(find)
    return s.find(find, start - 1) + 1


def instrrev(s: str, find: str, start: int = -1, compare_text: int = 0) -> int:
    """The last position of *find* that ends at or before *start*."""
    if start == 0 or start < -1:
        raise ValueError(f"InStrRev cannot start at {start}")
    if not s or start > len(s):
        return 0
    if start == -1:
        start = len(s)
    if not find:
        return start
    if compare_text:
        s, find = lower(s), lower(find)
    return s.rfind(find, 0, start) + 1


def replace(s: str, find: str, new: str, start: int = 1, count: int = -1) -> str:
    """The text from *start* on, with *find* replaced: what stands before *start* is dropped."""
    if start < 1 or count < -1:
        raise ValueError(f"Replace cannot start at {start} or make {count} replacements")
    s = s[start - 1 :]
    return s.replace(find, new, count) if find else s


def string(count: int, character: Any) -> str:
    """*count* times the first character of a text, or the character with that code."""
    if count < 0:
        raise ValueError(f"String cannot repeat {count} times")
    first = character[0] if isinstance(character, str) else chr(long(character) % 256)
    return first * count


def chr(code: int) -> str:
    """``Chr``: the character with a code from 0 to 255 in the Windows code page 1252."""
    return bytes([code]).decode("cp1252") if code not in _NOT_IN_1252 else builtins.chr(code)


def asc(s: str) -> int:
    """``Asc``: the Windows code of the first character; an error for one the code page does not have."""
    return s[0].encode("cp1252")[0] if ord(s[0]) not in _NOT_IN_1252 else ord(s[0])


def chrw(code: int) -> str:
    """``ChrW``: the character with a code from -32768 to 65535, where -1 is 65535."""
    if not -0x8000 <= code <= 0xFFFF or 0xD800 <= code & 0xFFFF < 0xE000:
        raise ValueError(f"ChrW({code}) is not a character")
    return builtins.chr(code & 0xFFFF)


def ascw(s: str) -> int:
    """``AscW``: the first 16 bits of the text as an Integer, so negative from U+8000 on."""
    return int.from_bytes(s[0].encode("utf-16-le")[:2], "little", signed=True)


def upper(s: str) -> str:
    """``UCase``: one character for one, so the ``ß`` that Python writes as ``SS`` stays."""
    return "".join(up if len(up := c.upper()) == 1 else c for c in s)


def lower(s: str) -> str:
    """``LCase``."""
    return "".join(low if len(low := c.lower()) == 1 else c for c in s)


def val(s: str) -> Any:
    """The number at the start of a text; blanks are skipped, and 0 stands for none."""
    s = re.sub(r"[ \t\n]", "", s)
    based = _BASED_NUMBER_RE.match(s)
    if based is not None:  # Val("&HFFFF") is -1, as an Integer with these bits is
        bits = _parse(based.group())
        if bits >= 2**32:
            raise OverflowError(f"{based.group()} has more than 32 bits")
        size = 16 if bits < 2**16 and not based.group().endswith("&") else 32
        return bits - 2**size if bits >= 2 ** (size - 1) else bits
    match = _LEADING_NUMBER_RE.match(s)
    if match is None:
        return 0
    found = number(_parse(match.group()))
    limit = {"%": 2**15, "&": 2**31}.get(s[match.end() : match.end() + 1])  # 5% is an Integer and 5& a Long
    if limit is not None and (not match.group().lstrip("+-").isdigit() or abs(found) >= limit):
        raise TypeError(f"Val cannot read {s!r}")
    return found


def isnumeric(x: Any) -> bool:
    x = value(x)
    if not isinstance(x, str):
        return True
    if not any(c.isdigit() for c in x) or re.fullmatch(r"\s*[+-]?\.?[ED][+-]?\d+\s*", x, re.IGNORECASE):  # "E5" is no number
        return False
    if _NUMBER_RE.fullmatch(x.strip()) is None:  # "$5", "5%", "(5)", "&H10" and dates depend on the region
        raise ValueError(f"whether VBA takes {x!r} for a number is not known")
    return True


def proper(s: str) -> str:
    """``StrConv(s, vbProperCase)``: a capital after each blank, small letters elsewhere."""
    return re.sub(r"[^\s\0]+", lambda word: upper(word.group()[0]) + lower(word.group()[1:]), s)


def like(s: str, pattern: str) -> bool:
    """``s Like pattern``: ``*``, ``?``, ``#`` for a digit, and ``[a-c]`` or ``[!a-c]``."""
    regex = ""
    rest = pattern
    while rest:
        group = re.match(r"\[(!?)([^\]]*)\]", rest)
        if group is not None:
            members = re.sub(r"([\\\[^&~|])", r"\\\1", group[2])
            regex += f"[{'^' if group[1] else ''}{members}]" if members else "!" if group[1] else ""
            rest = rest[group.end() :]
            continue
        if rest[0] == "[":
            raise ValueError(f"[ has no ] in the pattern {pattern!r}")
        regex += {"*": ".*", "?": ".", "#": "[0-9]"}.get(rest[0]) or re.escape(rest[0])
        rest = rest[1:]
    return re.fullmatch(regex, s, re.DOTALL) is not None


# --- Dates, as serial numbers ---


def _elapsed(d: Any) -> Any:
    """The days since day 0. -1.25 is 6:00 on the day before, so -0.75: the time counts forward on negative days too."""
    serial = date(d)
    return math.trunc(serial) + abs(serial - math.trunc(serial))


def _serial(elapsed: Any) -> Any:
    """The date that is *elapsed* days after day 0."""
    days = math.floor(elapsed)
    return _in_range(number(elapsed if elapsed >= 0 else days - (elapsed - days)))


def _moment(d: Any) -> datetime.datetime:
    elapsed = _elapsed(d)
    days = math.floor(elapsed)
    return _EPOCH + datetime.timedelta(days=days, seconds=round((elapsed - days) * 86400))


def year(d: Any) -> int:
    return _moment(d).year


def month(d: Any) -> int:
    return _moment(d).month


def day(d: Any) -> int:
    return _moment(d).day


def hour(d: Any) -> int:
    return _moment(d).hour


def minute(d: Any) -> int:
    return _moment(d).minute


def second(d: Any) -> int:
    return _moment(d).second


def weekday(d: Any, first: int = 1) -> int:
    """1 for the day *first* (1 is Sunday, 2 is Monday) to 7."""
    if not 1 <= first <= 7:
        raise ValueError("the first day of the week depends on the system's settings")
    return (_moment(d).isoweekday() % 7 - (first - 1)) % 7 + 1


def dateserial(year_: Any, month_: Any, day_: Any) -> int:
    """Months and days may run over: day 0 is the last day of the month before."""
    year_, month_, day_ = integer(year_), integer(month_), integer(day_)
    if 0 <= year_ < 100:
        year_ += 2000 if year_ < 30 else 1900
    months = year_ * 12 + month_ - 1
    return _in_range((datetime.datetime(months // 12, months % 12 + 1, 1) - _EPOCH).days + day_ - 1)


def timeserial(hour_: Any, minute_: Any, second_: Any) -> float:
    return (integer(hour_) * 3600 + integer(minute_) * 60 + integer(second_)) / 86400


_DAYS = {"d": 1.0, "y": 1.0, "w": 1.0, "ww": 7.0, "h": 1 / 24, "n": 1 / 1440, "s": 1 / 86400}
_MONTHS = {"yyyy": 12, "q": 3, "m": 1}


def dateadd(interval: str, count: Any, d: Any) -> Any:
    """Adding months keeps the day, or takes the last one of a shorter month."""
    interval, count, d = interval.lower(), number(count), _elapsed(d)
    if not isinstance(count, int):
        raise ValueError(f"DateAdd needs a whole number, not {count}")
    if interval in _DAYS:
        return _serial(d + count * _DAYS[interval])
    start = _EPOCH + datetime.timedelta(days=math.floor(d))
    months = start.year * 12 + start.month - 1 + count * _MONTHS[interval]
    last_day = _EPOCH + datetime.timedelta(days=dateserial(months // 12, months % 12 + 2, 0))
    return _serial(dateserial(months // 12, months % 12 + 1, min(start.day, last_day.day)) + d - math.floor(d))


def datediff(interval: str, d1: Any, d2: Any) -> int:
    """How many interval borders lie between two dates: Dec 31 to Jan 1 is one year."""
    interval = interval.lower()
    a, b = _moment(d1), _moment(d2)
    if interval in _MONTHS:
        size = _MONTHS[interval]
        return (b.year * 12 + b.month - 1) // size - (a.year * 12 + a.month - 1) // size
    days = (b.date() - a.date()).days
    if interval in ("d", "y"):
        return days
    if interval == "w":
        return idiv(days, 7)
    if interval == "ww":  # Sundays passed
        return (days + a.isoweekday() % 7) // 7
    size = {"h": 3600, "n": 60, "s": 1}[interval]
    return int((b - _EPOCH).total_seconds() // size - (a - _EPOCH).total_seconds() // size)


# --- Arrays ---


@final
class Array(list[Any]):  # pyright: ignore[reportUninitializedInstanceVariable]
    """A VBA array of one dimension: any lower bound, and an index outside it is an error."""

    def __init__(self, items: Iterable[Any] = (), low: int = 0) -> None:
        super().__init__(items)
        self.low = low

    def _position(self, index: Any) -> int:
        position = long(index) - self.low
        if not 0 <= position < len(self):
            raise IndexError(f"{index} is outside the array")
        return position

    def __getitem__(self, index: Any) -> Any:
        return super().__getitem__(self._position(index))

    def __setitem__(self, index: Any, item: Any) -> None:
        super().__setitem__(self._position(index), item)

    def copy(self) -> Array:
        return Array(self, self.low)


@final
class Range:
    """A range argument: ``rng.Cells(row, column)`` is ``rng.cell(row, column)``. The first cell is 1."""

    def __init__(self, cells: list[list[Any]]) -> None:
        self._cells = cells
        self.rows = len(cells)
        self.columns = len(cells[0])
        self.count = self.rows * self.columns

    def _cell(self, x: Any) -> Any:
        if isinstance(x, float) and x != x:
            # In a range of more than one cell, a plain NaN (low 32 bits 0) is a blank from a packed float block;
            # a NaN carrying a Calc error code still raises. Matches nan_error_code in calc_functions_util.py.
            if self.count > 1 and not struct.unpack("Q", struct.pack("d", x))[0] & 0xFFFFFFFF:
                return None
            raise ValueError("an argument holds an error")
        return value(x)

    def cell(self, *place: Any) -> Any:
        """``cell(row, column)``, or ``cell(5)``, which counts along the first row, then along the next one."""
        first, *column = (number(x) - 1 for x in place)
        if not all(isinstance(x, int) for x in (first, *column)):
            raise ValueError("how Excel rounds a cell number with decimals is not known")
        down, across = (first, *column) if column else divmod(first, self.columns)
        if not (0 <= down < self.rows and 0 <= across < self.columns):
            raise IndexError("the function reads a cell outside the range it was given")
        return self._cell(self._cells[down][across])

    @property
    def value(self) -> Any:
        if self.count != 1:
            raise TypeError("the function takes one cell here, not a range")
        return self.cell(1)

    def __iter__(self) -> Iterator[Any]:
        return (self._cell(x) for row in self._cells for x in row)


def cells(x: Any) -> Range:
    """The range that a cell, or another function, passes."""
    return x if isinstance(x, Range) else Range(x.values)


def array(low: int, high: int, fill: Any = None) -> Array:
    """``Dim a(low To high)``."""
    return Array([fill] * _size(low, high), low)


def _size(low: int, high: int) -> int:
    if high < low:
        raise IndexError(f"an array cannot go from {low} to {high}")
    return high - low + 1


def redim(old: Array, low: int, high: int, fill: Any = None) -> Array:
    """``ReDim Preserve a(low To high)``."""
    if old and low != old.low:
        raise IndexError("ReDim Preserve cannot change the lower bound")
    size = _size(low, high)
    return Array([*old, *[fill] * (size - len(old))][:size], low)


def lbound(a: Array) -> int:
    return a.low


def ubound(a: Array) -> int:
    return a.low + len(a) - 1


def split(s: str, separator: str = " ") -> Array:
    if not s:
        return Array()
    return Array(s.split(separator) if separator else [s])


def join(a: Array, separator: str = " ") -> str:
    return separator.join(text(item) for item in a)
