# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""What the translator knows about VBA's types, constants and built-in functions."""

from __future__ import annotations

from enum import Enum
from typing import NamedTuple


class Kind(Enum):
    """What is known about a value before the function runs."""

    WHOLE = "whole"  # an int in Python
    NUMBER = "number"
    SINGLE = "single"  # a number with about 7 digits
    DATE = "date"  # a serial number
    TEXT = "text"
    FLAG = "flag"
    ANY = "any"
    ARRAY = "array"
    RANGE = "range"
    NUMBER_RANGE = "number range"  # its cells are only used as numbers, so a date may be one of them


NUMBERS = frozenset({Kind.WHOLE, Kind.NUMBER, Kind.SINGLE, Kind.DATE})


class Declared(NamedTuple):
    kind: Kind
    helper: str  # the function in plugin/scripting/vba.py that converts to this type


# Types that are converted. Currency, Decimal and LongLong wait until a real file needs them.
DECLARED: dict[str | None, Declared] = {
    "boolean": Declared(Kind.FLAG, "boolean"),
    "byte": Declared(Kind.WHOLE, "byte"),
    "date": Declared(Kind.DATE, "date"),
    "double": Declared(Kind.NUMBER, "number"),
    "integer": Declared(Kind.WHOLE, "integer"),
    "long": Declared(Kind.WHOLE, "long"),
    "single": Declared(Kind.SINGLE, "single"),
    "string": Declared(Kind.TEXT, "text"),
    "variant": Declared(Kind.ANY, "value"),
    None: Declared(Kind.ANY, "value"),
}

# What a variable holds before it is set.
EMPTY_VALUE = {Kind.WHOLE: "0", Kind.NUMBER: "0", Kind.SINGLE: "0", Kind.DATE: "0", Kind.TEXT: '""', Kind.FLAG: "False", Kind.ANY: "None", Kind.ARRAY: "vba.Array()"}


class Builtin(NamedTuple):
    """A VBA function: the kinds of its arguments, how many must be there, its result, and the Python.

    ``{0}`` in *python* is the first argument, ``{all}`` all of them.
    """

    args: tuple[Kind, ...]
    required: int
    result: Kind
    python: str


_W, _N, _D, _T, _F, _A = Kind.WHOLE, Kind.NUMBER, Kind.DATE, Kind.TEXT, Kind.FLAG, Kind.ARRAY

BUILTINS: dict[str, Builtin] = {
    # Numbers. Int and Fix give a NUMBER: the result can be too large for a Long.
    "abs": Builtin((_N,), 1, _N, "abs({0})"),
    "atn": Builtin((_N,), 1, _N, "math.atan({0})"),
    "cos": Builtin((_N,), 1, _N, "math.cos({0})"),
    "exp": Builtin((_N,), 1, _N, "math.exp({0})"),
    "fix": Builtin((_N,), 1, _N, "math.trunc({0})"),
    "int": Builtin((_N,), 1, _N, "math.floor({0})"),
    "log": Builtin((_N,), 1, _N, "math.log({0})"),
    "round": Builtin((_N,), 1, _N, "round({0})"),
    "sgn": Builtin((_N,), 1, _W, "vba.sgn({0})"),
    "sin": Builtin((_N,), 1, _N, "math.sin({0})"),
    "sqr": Builtin((_N,), 1, _N, "math.sqrt({0})"),
    "tan": Builtin((_N,), 1, _N, "math.tan({0})"),
    "val": Builtin((_T,), 1, _N, "vba.val({0})"),
    # Text
    "asc": Builtin((_T,), 1, _W, "vba.asc({0})"),
    "ascw": Builtin((_T,), 1, _W, "vba.ascw({0})"),
    "chr": Builtin((_W,), 1, _T, "vba.chr({0})"),
    "chrw": Builtin((_W,), 1, _T, "vba.chrw({0})"),
    "instr": Builtin((_W, _T, _T, _W), 3, _W, "vba.instr({all})"),
    "instrrev": Builtin((_T, _T, _W, _W), 2, _W, "vba.instrrev({all})"),
    "join": Builtin((_A, _T), 1, _T, "vba.join({all})"),
    "lcase": Builtin((_T,), 1, _T, "vba.lower({0})"),
    "left": Builtin((_T, _W), 2, _T, "vba.left({all})"),
    "len": Builtin((_T,), 1, _W, "len({0})"),
    "ltrim": Builtin((_T,), 1, _T, '{0}.lstrip(" ")'),
    "mid": Builtin((_T, _W, _W), 2, _T, "vba.mid({all})"),
    "replace": Builtin((_T, _T, _T, _W, _W), 3, _T, "vba.replace({all})"),
    "right": Builtin((_T, _W), 2, _T, "vba.right({all})"),
    "rtrim": Builtin((_T,), 1, _T, '{0}.rstrip(" ")'),
    "space": Builtin((_W,), 1, _T, 'vba.string({0}, " ")'),
    "split": Builtin((_T, _T), 1, _A, "vba.split({all})"),
    "string": Builtin((_W, Kind.ANY), 2, _T, "vba.string({all})"),
    "strreverse": Builtin((_T,), 1, _T, "{0}[::-1]"),
    "trim": Builtin((_T,), 1, _T, '{0}.strip(" ")'),
    "ucase": Builtin((_T,), 1, _T, "vba.upper({0})"),
    # Dates
    "dateadd": Builtin((_T, _N, _D), 3, _D, "vba.dateadd({all})"),
    "datediff": Builtin((_T, _D, _D), 3, _W, "vba.datediff({all})"),
    "dateserial": Builtin((_W, _W, _W), 3, _D, "vba.dateserial({all})"),
    "day": Builtin((_D,), 1, _W, "vba.day({0})"),
    "hour": Builtin((_D,), 1, _W, "vba.hour({0})"),
    "minute": Builtin((_D,), 1, _W, "vba.minute({0})"),
    "month": Builtin((_D,), 1, _W, "vba.month({0})"),
    "second": Builtin((_D,), 1, _W, "vba.second({0})"),
    "timeserial": Builtin((_W, _W, _W), 3, _D, "vba.timeserial({all})"),
    "weekday": Builtin((_D, _W), 1, _W, "vba.weekday({all})"),
    "year": Builtin((_D,), 1, _W, "vba.year({0})"),
    # Values and arrays
    "isnumeric": Builtin((Kind.ANY,), 1, _F, "vba.isnumeric({0})"),
    "lbound": Builtin((_A,), 1, _W, "vba.lbound({0})"),
    "ubound": Builtin((_A,), 1, _W, "vba.ubound({0})"),
    # Excel's worksheet functions, called as Application.Ln(x) or WorksheetFunction.Ln(x)
    "application.isnumber": Builtin((Kind.ANY,), 1, _F, "isinstance({0}, (int, float))"),
    "application.ln": Builtin((_N,), 1, _N, "math.log({0})"),
    "application.max": Builtin((_N,) * 30, 2, _N, "max({all})"),
    "application.normsdist": Builtin((_N,), 1, _N, "statistics.NormalDist().cdf({0})"),
}

# Functions with a typed result. The others give a Variant, but Left$(s, 1) gives a String.
TYPED_RESULTS = frozenset({"join", "replace", "strreverse", "val"})

# CInt(x) and the like: the type each one converts to.
CONVERSIONS: dict[str, str] = {"cbool": "boolean", "cbyte": "byte", "cdate": "date", "cdbl": "double", "cint": "integer", "clng": "long", "csng": "single", "cstr": "string", "cvdate": "date"}

# VBA's named constants, as Python.
CONSTANTS: dict[str, tuple[Kind, str]] = {
    "empty": (Kind.ANY, "None"),
    "false": (_F, "False"),
    "true": (_F, "True"),
    "vbbinarycompare": (_W, "0"),
    "vbcr": (_T, r'"\r"'),
    "vbcrlf": (_T, r'"\r\n"'),
    "vblf": (_T, r'"\n"'),
    "vbnewline": (_T, r'"\r\n"'),
    "vbnullchar": (_T, r'"\0"'),
    "vbnullstring": (_T, '""'),
    "vbtab": (_T, r'"\t"'),
    "vbtextcompare": (_W, "1"),
    "vbsunday": (_W, "1"),
    "vbmonday": (_W, "2"),
    "vbtuesday": (_W, "3"),
    "vbwednesday": (_W, "4"),
    "vbthursday": (_W, "5"),
    "vbfriday": (_W, "6"),
    "vbsaturday": (_W, "7"),
    "vbuppercase": (_W, "1"),
    "vblowercase": (_W, "2"),
    "vbpropercase": (_W, "3"),
}
