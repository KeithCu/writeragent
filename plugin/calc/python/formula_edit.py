# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Parse, repair, and rebuild ``=PY()`` / ``=PYTHON()`` formula strings.

Calc registers both English tokens (programmatic names ``py`` / ``python``). New formulas
use the shorter ``PY``; existing ``PYTHON`` cells keep their prefix when edited in place.
Code over 1,022 UTF-16 units is written and read as string literals joined by ``&``.
Also repairs literal ``\\n`` escapes in model-written ``=PY()`` code at write time.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

from plugin.framework.deal_shim import (
    DEAL_MAX_CELL_REF,
    DEAL_MAX_SHAPE_DIM,
    DEAL_MAX_SOURCE,
    ascii_bounded,
    deal,
    inverse_ensure,
    str_bounded,
)
from plugin.calc.address_utils import is_cell_token, parse_address, quote_sheet_name, split_axis, split_sheet_prefix

# Under pytest this is str_bounded (Unicode); under CrossHair it is ascii_bounded.
_DEAL_ASCII_STR = str_bounded


def _deal_range_addr_ok(s: object) -> bool:
    """Data-arg range strings; LibreOffice sheet names allow Unicode except :\\/?*[] (ScDocument::ValidTabName).

    The CrossHair runner swaps in a closed ASCII alphabet.
    """
    return str_bounded(s, DEAL_MAX_CELL_REF)


def _deal_data_args_ok(data_args: object) -> bool:
    """CrossHair domain for =PY() data-arg lists."""
    return (
        isinstance(data_args, list)
        and len(data_args) <= DEAL_MAX_SHAPE_DIM
        and all(_deal_range_addr_ok(x) for x in data_args)
    )


def _quoted_parse_result_ok(s: str, start: int, result: tuple[str, int] | None) -> bool:
    # crosshair: off
    """Postcondition check for double-quoted string parser."""
    if result is None:
        return True
    code, end = result
    return isinstance(code, str) and isinstance(end, int) and 0 <= start < end <= len(s)


def _parts_result_ok(result: Any) -> bool:
    # crosshair: off
    """Postcondition check for PyFormula parser."""
    if result is None:
        return True
    prefix = getattr(result, "prefix", None)
    code = getattr(result, "code", None)
    data_suffix = getattr(result, "data_suffix", None)
    return (
        isinstance(prefix, str)
        and prefix.endswith("(")
        and isinstance(code, str)
        and isinstance(data_suffix, str)
        and data_suffix.endswith(")")
    )


# Preferred display name for newly built formulas; PYTHON remains a backward-compatible alias.
CALC_PYTHON_FN = "PY"
# getFormula() stores add-ins as OriginalName (service.method), not the
# Function Wizard token. Without these, follow-ref save cannot parse live cells.
# Longest first so PYTHON is not parsed as PY + "THON".
_PY_CALLS: tuple[tuple[str, str], ...] = (
    ("ORG.COLLABORAOFFICE.SHEET.ADDIN.PYTHONCOMPUTEFUNCTIONS.GETPYTHON", "getpython"),
    ("ORG.COLLABORAOFFICE.SHEET.ADDIN.PYTHONCOMPUTEFUNCTIONS.GETPY", "getpy"),
    ("ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PYTHON", "python"),
    ("ORG.EXTENSION.LIBREPY.PYTHONFUNCTION.PYTHON", "python"),
    ("ORG.EXTENSION.WRITERAGENT.PYTHONFUNCTION.PY", "py"),
    ("ORG.EXTENSION.LIBREPY.PYTHONFUNCTION.PY", "py"),
    ("PYTHON", "python"),
    ("PY", "py"),
)
_MAX_PY_ALIAS_LEN = max(len(alias) for alias, _unused in _PY_CALLS)
# Curly/smart quotes Calc sometimes stores in localized formulas.
_QUOTE_NORMALIZE = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"})
# Calc keeps a string literal and its two quotes in ScCompiler::cSymbol[MAXSTRLEN + 1]
# (MAXSTRLEN 1024, sc/inc/compiler.hxx; ScCompiler::NextSymbol, case ssGetString,
# sc/source/core/tool/compiler.cxx), and stores a doubled quote once. A literal with more
# than 1,022 UTF-16 units of text shows Err:513, so longer code is written as "…"&"…".
MAX_LITERAL_UNITS = 1022


def match_py_alias(raw: str, *, require_equals: bool) -> tuple[int, str] | None:
    """The one alias recogniser, used by ``PyFormula`` and ``collabora_formula``."""
    # crosshair: off
    i = 0
    n = len(raw)
    if require_equals:
        if i >= n or raw[i] != "=":
            return None
        i += 1
        while i < n and raw[i].isspace():
            i += 1
    head = raw[i : i + _MAX_PY_ALIAS_LEN].upper()
    match = next(((name, spelling) for name, spelling in _PY_CALLS if head.startswith(name)), None)
    if match is None:
        return None
    alias, spelling = match
    i += len(alias)
    while i < n and raw[i].isspace():
        i += 1
    if i < n and raw[i] == "(":
        return i + 1, spelling
    return None


def _skip_quoted(s: str, i: int, quote: str) -> int | None:
    """Index after the closing quote, or None. ``i < 0`` must not wrap (CrossHair ``start=-1``)."""
    # crosshair: off
    if i < 0 or i >= len(s) or s[i] != quote:
        return None
    j = i + 1
    n = len(s)
    while j < n:
        if s[j] == quote:
            if j + 1 < n and s[j + 1] == quote:
                j += 2
                continue
            return j + 1
        j += 1
    return None


# Cap start to len(s): `start >= 0` alone lets CrossHair feed a giant int.
# Nested end-bounds ensure (~2m deep) is skipped under CrossHair; cheap post stays.
@deal.pre(lambda s, start: str_bounded(s, DEAL_MAX_SOURCE) and isinstance(start, int) and 0 <= start <= len(s))
@deal.post(lambda result: result is None or (isinstance(result, tuple) and len(result) == 2))
@inverse_ensure(lambda s, start, result: _quoted_parse_result_ok(s, start, result))
def _parse_quoted_string(s: str, start: int) -> tuple[str, int] | None:
    """Parse a Calc double-quoted string starting at *start* (must point to ``"``)."""
    end = _skip_quoted(s, start, '"')
    if end is None:
        return None
    return s[start + 1 : end - 1].replace('""', '"'), end


def _parse_joined_strings(s: str, start: int) -> tuple[str, int] | None:
    """Parse ``"…"`` or ``"…"&"…"`` at *start*: the joined text and the index after the last literal."""
    parsed = _parse_quoted_string(s, start)
    if parsed is None:
        return None
    text, end = parsed
    while True:
        i = end
        while i < len(s) and s[i].isspace():
            i += 1
        if i >= len(s) or s[i] != "&":
            return text, end
        i += 1
        while i < len(s) and s[i].isspace():
            i += 1
        parsed = _parse_quoted_string(s, i) if i < len(s) else None
        if parsed is None:
            return text, end
        text += parsed[0]
        end = parsed[1]


@deal.pre(lambda inner_body: _DEAL_ASCII_STR(inner_body, DEAL_MAX_SOURCE))
@deal.post(lambda result: result is None or (isinstance(result, str) and not result.startswith('"')))
def _parse_unquoted_code_arg(inner_body: str) -> str | None:
    """Parse ``=PY(sp.prime(100))`` when Calc omits string quotes around code."""
    s = inner_body.strip()
    if not s or s.startswith('"'):
        return None
    depth = 0
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == '"':
            parsed = _parse_quoted_string(s, i)
            if parsed is None:
                return None
            i = parsed[1]
            continue
        if ch == "'":
            end = _skip_quoted(s, i, "'")
            if end is not None:
                i = end
                continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                return s[:i].strip()
            depth -= 1
        elif ch in (";", ",") and depth == 0:
            return s[:i].strip()
        i += 1
    return s


@deal.pre(lambda formula: str_bounded(formula, DEAL_MAX_SOURCE))
@deal.post(lambda result: isinstance(result, str))
def normalize_formula_string(formula: str) -> str:
    """Normalize LibreOffice ``getFormula()`` / ``FormulaLocal`` variants for parsing."""
    raw = (formula or "").strip()
    if raw.startswith("{") and raw.endswith("}"):
        raw = raw[1:-1].strip()
    if raw and not raw.startswith("=") and match_py_alias(raw, require_equals=False) is not None:
        raw = "=" + raw
    matched = match_py_alias(raw, require_equals=True)
    if matched is None:
        return raw.translate(_QUOTE_NORMALIZE)
    start = matched[0]
    i = start
    while i < len(raw) and raw[i].isspace():
        i += 1
    # Keep the whole run of code literals verbatim; curly quotes inside the
    # Python source (print(“hi”)) must survive a load→save round trip.
    if i < len(raw) and raw[i] == '"':
        parsed = _parse_joined_strings(raw, i)
        if parsed is not None:
            end = parsed[1]
            return raw[:i].translate(_QUOTE_NORMALIZE) + raw[i:end] + raw[end:].translate(_QUOTE_NORMALIZE)
    elif i < len(raw) and raw[i] == "\u201c":
        close = raw.rfind("\u201d", i + 1)
        if close > i:
            return raw[:i].translate(_QUOTE_NORMALIZE) + '"' + raw[i + 1 : close] + '"' + raw[close + 1 :].translate(_QUOTE_NORMALIZE)
    return raw.translate(_QUOTE_NORMALIZE)


def _split_data_binding_tokens(raw: str) -> list[str]:
    """Split on ``,``/``;`` outside single-quoted sheet names and double-quoted strings.

    Returns stripped tokens. An empty one is ``""``, which ``parse_data_binding_text`` drops and
    ``PyFormula.data_args`` keeps.
    """
    tokens: list[str] = []
    start = 0
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch in ("'", '"'):
            end = _skip_quoted(raw, i, ch)
            if end is None:
                break
            i = end
            continue
        if ch in (",", ";"):
            tokens.append(raw[start:i])
            start = i + 1
        i += 1
    tokens.append(raw[start:])
    return [t.strip() for t in tokens]


@deal.pre(lambda code: str_bounded(code, DEAL_MAX_SOURCE + 256))
@deal.post(lambda result: isinstance(result, str))
@deal.ensure(lambda code, result: result == (code or "").replace('"', '""'))
def escape_code_for_formula(code: str) -> str:
    """Escape Python source for embedding in a Calc string literal by doubling quotes.

    ASCII-quoted Calc strings are opaque to the formula lexer, so hand-written
    code is preserved verbatim without unwanted rewrites.
    """
    # crosshair: off
    return (code or "").replace('"', '""')


def _literal_pieces(code: str) -> list[str]:
    # crosshair: off
    """*code* cut into pieces of at most MAX_LITERAL_UNITS UTF-16 units, after a line break where one is in reach."""
    # A character is at most two units, so short code is one piece without counting.
    if len(code) <= MAX_LITERAL_UNITS // 2:
        return [code]
    pieces: list[str] = []
    start = units = line_end = line_units = 0
    for i, ch in enumerate(code):
        width = 2 if ch > "\uffff" else 1
        while units + width > MAX_LITERAL_UNITS:
            if line_end > start:
                cut, units = line_end, units - line_units
            else:
                cut, units = i, 0
            pieces.append(code[start:cut])
            start = cut
        units += width
        if ch == "\n":
            line_end, line_units = i + 1, units
    pieces.append(code[start:])
    return pieces


def quote_code_for_formula(code: str) -> str:
    # crosshair: off
    """Return *code* as one Calc string literal, or several joined by ``&`` when over MAX_LITERAL_UNITS."""
    return "&".join(f'"{escape_code_for_formula(piece)}"' for piece in _literal_pieces(code))


def assemble_python_formula(prefix: str, token: str, suffix: str, *, quoted: bool) -> str:
    """Assemble a PY formula from *prefix*, *token*, and *suffix*.

    With *quoted* true, *token* is raw Python code written as one or more joined
    string literals; otherwise it is a cell reference or expression written as is.
    """
    if quoted:
        return f"{prefix}{quote_code_for_formula(token)}{suffix}"
    return f"{prefix}{token}{suffix}"


def unquoted_paren_excess(text: str) -> int:
    """Closing minus opening parentheses in ``text``, outside 'quoted names' and "strings"."""
    # crosshair: off
    excess = 0
    quote = ""
    for ch in text:
        if quote:
            # A doubled quote ('O''Brien') closes and reopens, which leaves the count alone.
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            excess -= 1
        elif ch == ")":
            excess += 1
    return excess


# CrossHair keeps ASCII here (runner sets ``_DEAL_ASCII_STR = ascii_bounded``)
# because Unicode strip/split blows up its search; pytest accepts Unicode sheet names.
# See formal-verification.md (format_data_binding_display bullet).
@deal.pre(lambda data_suffix: _DEAL_ASCII_STR(data_suffix, DEAL_MAX_SOURCE))
@deal.post(lambda result: isinstance(result, str))
@deal.ensure(lambda data_suffix, result: not result or (not result.startswith(";") and not result.startswith(",") and (not result.endswith(")") or unquoted_paren_excess(result) <= 0)))
def format_data_binding_display(data_suffix: str) -> str:
    """Human-readable range/index args from ``data_suffix`` (e.g. ``;A1:B10)`` → ``A1:B10``)."""
    # crosshair: off
    s = data_suffix or ""
    while True:
        prev = s
        s = s.strip().lstrip(";,")
        # Drop the call's closing parenthesis, but keep one that closes a data argument such as
        # ISBLANK(A1). Parentheses in a quoted sheet name ('Open ('.A1) do not count.
        if s.endswith(")") and unquoted_paren_excess(s) > 0:
            s = s[:-1]
        if s == prev:
            break
    return s


# CrossHair keeps ASCII here (runner sets ``_DEAL_ASCII_STR = ascii_bounded``)
# because Unicode re.split/parsing blows up its search; pytest accepts Unicode sheet names.
# See formal-verification.md (format_data_binding_display bullet).
@deal.pre(lambda text: _DEAL_ASCII_STR(text, DEAL_MAX_SOURCE))
@deal.post(lambda result: isinstance(result, list) and all(isinstance(x, str) for x in result))
def parse_data_binding_text(text: str) -> list[str]:
    """Parse editor textbox content into formula data arguments."""
    # crosshair: off
    raw = (text or "").strip()
    if not raw:
        return []
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1].strip()
    return [t for t in _split_data_binding_tokens(raw) if t]


@deal.pre(lambda *args, **kwargs: bool(args) and _deal_data_args_ok(args[0]))
@deal.post(lambda result: isinstance(result, str))
def format_data_binding_text(data_args: list[str]) -> str:
    # crosshair: off
    """Format data args for the editor textbox (comma-separated)."""
    cleaned = [stripped for arg in data_args if (stripped := arg.strip())]
    return ", ".join(cleaned)


@deal.pre(lambda c: isinstance(c, str) and len(c) == 1)
def is_ascii_letter(c: str) -> bool:
    return "A" <= c <= "Z" or "a" <= c <= "z"


@deal.pre(lambda s: _deal_range_addr_ok(s))
def _is_sheet_identifier(s: str) -> bool:
    """``[A-Za-z_][A-Za-z0-9_]*`` without regex."""
    if not s:
        return False
    first = s[0]
    if not (first == "_" or is_ascii_letter(first)):
        return False
    for c in s[1:]:
        if not (c == "_" or "0" <= c <= "9" or is_ascii_letter(c)):
            return False
    return True


# Operators no sheet name can hold (sc/source/core/data/document.cxx, ScDocument::ValidTabName).
_NEVER_IN_SHEET_NAME = frozenset("*/:")
# Operators a sheet name can hold, such as the & of P&L.
_SHEET_NAME_OPERATORS = frozenset("+-&=<>^~")


def _top_level_operators(text: str) -> list[int]:
    """Positions of ``_SHEET_NAME_OPERATORS`` in *text* outside parentheses, 'quoted names' and "strings"."""
    # crosshair: off
    positions: list[int] = []
    depth = 0
    quote = ""
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and ch in _SHEET_NAME_OPERATORS:
            positions.append(i)
    return positions


def _reads_as_expression(sheet: str) -> bool:
    """True when Calc reads the text before the ``.`` as an operand, an operator and a sheet name.

    ``A1-Code`` and ``-'My Sheet'`` are expressions; ``P&L``, ``Q1-2026`` and ``2024-Budget`` are
    sheet names typed without quotes. A cell-shaped left side with a name on the right
    (``Q1-Budget``) fits both readings and is taken as an expression, as Calc takes it.
    """
    # crosshair: off
    if not _NEVER_IN_SHEET_NAME.isdisjoint(sheet):
        return True
    operators = _top_level_operators(sheet)
    if not operators:
        return False
    left = sheet[: operators[0]].strip()
    if left and not is_cell_token(left) and not left.endswith((")", '"')):
        return False
    right = sheet[operators[-1] + 1 :].strip().removeprefix("$")
    # quote_sheet_name returns a name unchanged when Calc reads it without quotes.
    return right.startswith("'") or (bool(right) and quote_sheet_name(right) == right)


def _is_unquoted_sheet_ref(sheet: str, rest: str) -> bool:
    """True when unquoted ``sheet.rest`` is one whole reference, not a number or part of an expression.

    Arguments are split at every ``;``, so *sheet* can be ``INDEX(Code`` and *rest* can end with
    the call's ``)``.
    """
    # crosshair: off
    if unquoted_paren_excess(sheet) or _reads_as_expression(sheet):
        return False
    rest = rest.rstrip(")")
    corners = rest.split(":")
    is_range = len(corners) <= 2 and all(is_cell_token(corner) for corner in corners)
    # quote_sheet_name returns a name unchanged when Calc reads it without quotes.
    is_name = bool(rest) and quote_sheet_name(rest) == rest
    return is_range or split_axis(rest) is not None or is_name


def _format_qualified_range(range_addr: str, *, separator: str) -> str:
    addr = str(range_addr).strip()
    if addr.upper().startswith("ISBLANK(") and addr.endswith(")"):
        # A spreadsheet import passes Calc's ISBLANK of one cell; quote the cell inside it.
        return f"ISBLANK({_format_qualified_range(addr[8:-1], separator=separator)})"
    sheet, rest = split_sheet_prefix(addr)
    quoted = sheet is not None and addr.lstrip("$").startswith("'")
    if sheet is None and addr.startswith("!"):
        sheet, rest = "", addr[1:].strip()
    elif sheet is None and "!" in addr:
        sheet, _unused, rest = addr.partition("!")
        sheet = sheet.strip("'\"")
    elif sheet is None and "." in addr:
        cand_sheet, _unused, cand_rest = addr.partition(".")
        if cand_sheet and cand_rest and not is_cell_token(cand_sheet.replace("$", "")):
            sheet, rest = cand_sheet.strip("'\""), cand_rest
    if sheet is None or is_cell_token(sheet.replace("$", "")):
        return addr
    # The sheet text as typed: *sheet* has lost a quote that belongs to "x"&'My Sheet'.
    typed_sheet = addr[: len(addr) - len(rest)].rstrip()[:-1]
    if not quoted and not _is_unquoted_sheet_ref(typed_sheet, rest):
        return addr
    needs_quotes = not _is_sheet_identifier(sheet) if separator == "." else (bool(sheet) and not _is_sheet_identifier(sheet))
    dollar = "$" if addr.startswith("$") else ""
    if needs_quotes:
        s = sheet.replace("''", "'").replace("'", "''")
        return f"{dollar}'{s}'{separator}{rest}"
    return f"{dollar}{sheet}{separator}{rest}"


@deal.pre(lambda range_addr: _deal_range_addr_ok(range_addr))
@deal.post(lambda result: isinstance(result, str))
def format_py_data_range(range_addr: str) -> str:
    """Format a range for ``=PY()`` data args (quote sheet names with spaces/special chars)."""
    return _format_qualified_range(range_addr, separator=".")


@deal.pre(lambda range_addr: _deal_range_addr_ok(range_addr))
@deal.post(lambda result: isinstance(result, str))
def format_excel_data_range(range_addr: str) -> str:
    """Format a range for Excel OOXML ``=PY()`` data args (``Sheet!A1`` style)."""
    return _format_qualified_range(range_addr, separator="!")


def _data_range_formatter(separator: str) -> Callable[[str], str]:
    # crosshair: off
    return format_excel_data_range if separator == "," else format_py_data_range


# Defaulted kwargs: deal only forwards provided args + result= (see framework/formal-verification.md §8.1 A).
@deal.pre(lambda data_args, *_unused, **__: _deal_data_args_ok(data_args))
@deal.ensure(lambda *args, result=None, **kwargs: isinstance(result, str) and result.endswith(")"))
def build_data_suffix(data_args: list[str], *, separator: str = ";") -> str:
    """Build the ``data_suffix`` fragment from parsed range/index tokens.

    *separator* is ``;`` for Calc formulas and ``,`` for Excel OOXML formulas. An empty
    argument is written as one, because the code reads the others by position (``data[1]``).
    """
    # crosshair: off
    if not data_args:
        return ")"
    fmt = _data_range_formatter(separator)
    return f"{separator}{separator.join(fmt(a) for a in data_args)})"


def py_code_arg_is_cell_ref(code: str) -> bool:
    """True when ``=PY``'s first argument is a single cell address, not Python.

    ``=PY($A$1; data)`` / ``=PY(Sheet.A1)`` store source in that cell. Ranges
    (``A1:B10``) and unquoted Python (``sp.prime(100)``) return False.
    """
    # crosshair: off
    s = code.strip()
    if not s or ":" in s or "\n" in s:
        return False

    _sheet, rest = split_sheet_prefix(s)
    bare = rest.replace("$", "").strip()
    if not bare:
        return False
    # Probe only: long =PY source must not trip parse_address @deal.pre (DEAL_MAX_CELL_REF).
    if not ascii_bounded(bare, DEAL_MAX_CELL_REF, min_len=1):
        return False
    try:
        parse_address(bare)
    except Exception:
        return False
    return True


@dataclass(frozen=True)
class PyFormula:
    """Decomposed ``=PY(code; data…)`` or ``=PYTHON(code; data…)`` formula."""

    prefix: str  # normalized text through "(", including case and spaces
    code: str
    code_is_ref: bool = False
    data_suffix: str = ")"
    spelling: str = "py"
    code_was_quoted: bool = True

    def data_args(self) -> list[str]:
        """The data arguments in order; an empty one (``=PY("d";;A1)``) is ``""``."""
        if self.data_suffix == ")":
            return []
        return _split_data_binding_tokens(self.data_suffix[1:-1])

    @staticmethod
    def open_end(raw: str, *, require_equals: bool) -> int | None:
        """Return index after the opening ``(`` of a PY/PYTHON call, or None."""
        # crosshair: off
        matched = match_py_alias(raw, require_equals=require_equals)
        return None if matched is None else matched[0]

    @staticmethod
    @deal.pre(lambda formula: str_bounded(formula, DEAL_MAX_SOURCE))
    @deal.post(lambda result: result is None or isinstance(result, PyFormula))
    @inverse_ensure(lambda formula, result: _parts_result_ok(result))
    def parse(formula: str) -> PyFormula | None:
        raw = normalize_formula_string(formula)
        matched = match_py_alias(raw, require_equals=True)
        if matched is None:
            return None
        inner_start, spelling = matched
        inner = raw[inner_start:]
        if not inner.endswith(")"):
            return None
        inner_body = inner[:-1].strip()
        prefix = raw[:inner_start]
        if not inner_body.startswith('"'):
            code = _parse_unquoted_code_arg(inner_body)
            if code is None:
                return None
            rest = inner_body[len(code) :].strip()
            code_is_ref = py_code_arg_is_cell_ref(code)
            code_was_quoted = False
        else:
            code_parsed = _parse_joined_strings(inner_body, 0)
            if code_parsed is None:
                return None
            code, end = code_parsed
            rest = inner_body[end:].strip()
            code_is_ref = False
            code_was_quoted = True

        if rest[:1] in (";", ","):
            data_suffix = rest + ")"
        elif rest == "":
            data_suffix = ")"
        else:
            return None
        return PyFormula(
            prefix=prefix,
            code=code,
            code_is_ref=code_is_ref,
            data_suffix=data_suffix,
            spelling=spelling,
            code_was_quoted=code_was_quoted,
        )

    @deal.pre(
        lambda self, code, *, data_args=None, **__: isinstance(self, PyFormula)
        and str_bounded(code, DEAL_MAX_SOURCE + 256)
        and (data_args is None or _deal_data_args_ok(data_args))
    )
    @deal.post(lambda result: isinstance(result, str))
    @deal.ensure(
        lambda self, code, *args, result=None, data_args=None, **kwargs: isinstance(result, str)
        and (data_args is not None or self.data_suffix in result)
        and result.startswith(f'{self.prefix}"')
    )
    def render(self, code: str, *, data_args: list[str] | None = None, separator: str = ";") -> str:
        # crosshair: off
        suffix = self.data_suffix if data_args is None else build_data_suffix(data_args, separator=separator)
        return assemble_python_formula(self.prefix, code, suffix, quoted=True)

    @staticmethod
    @deal.pre(
        lambda code, data_args=None, *args, **kw: str_bounded(code, DEAL_MAX_SOURCE + 256)
        and (data_args is None or _deal_data_args_ok(data_args))
    )
    @deal.ensure(lambda *args, result=None, **kwargs: isinstance(result, str) and result.endswith(")"))
    def compose(
        code: str,
        data_args: list[str] | None = None,
        *,
        prefix: str | None = None,
        code_is_ref: bool = False,
        separator: str = ";",
    ) -> str:
        # crosshair: off
        pfx = prefix if prefix is not None else f"={CALC_PYTHON_FN}("
        suffix = build_data_suffix([] if data_args is None else data_args, separator=separator)
        if code_is_ref:
            fmt = _data_range_formatter(separator)
            ref = fmt(code.strip())
            return assemble_python_formula(pfx, ref, suffix, quoted=False)
        return assemble_python_formula(pfx, code, suffix, quoted=True)


def py_formula_or_none(formula: str) -> PyFormula | None:
    """Parse *formula* as ``=PY(...)`` or return None for non-PY formulas."""
    # Every alias in ``_PY_CALLS`` contains "PY", so the substring test
    # skips the parser for the ordinary formulas a sheet is mostly made of.
    if "PY" not in formula.upper():
        return None
    return PyFormula.parse(formula)


def split_long_py_code(formula: str) -> str:
    # crosshair: off
    """Re-render over-long ``=PY`` code as joined literals; other text is returned unchanged.

    When split, the result is rendered from the ``normalize_formula_string`` form
    (leading ``=``, no array braces, straightened outer quotes).
    """
    parts = py_formula_or_none(formula)
    if parts is None or not parts.code_was_quoted or len(_literal_pieces(parts.code)) == 1:
        return formula
    return parts.render(parts.code)


def data_args_from_binding_text(parts: PyFormula | None, data_binding_text: str) -> list[str]:
    """Data arguments for the editor's Data text.

    Text the user left alone keeps the formula's own arguments, including empty ones, which the
    Data box does not show.
    """
    if parts is not None and data_binding_text.strip() == format_data_binding_display(parts.data_suffix):
        return parts.data_args()
    return parse_data_binding_text(data_binding_text)


def build_editor_formula_save(
    *,
    parsed_parts: PyFormula | None,
    new_code: str,
    data_binding_text: str | None = None,
) -> str:
    """Build ``=PY("…")`` for formula-mode save."""
    data_args = None if data_binding_text is None else data_args_from_binding_text(parsed_parts, data_binding_text)
    if parsed_parts is not None:
        return parsed_parts.render(new_code, data_args=data_args)
    return PyFormula.compose(new_code, data_args)


def _python_parses(code: str) -> bool:
    # crosshair: off
    """Return True when *code* is valid Python syntax."""
    try:
        ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return False
    return True


def _is_comment_break_escape(code: str, idx: int) -> bool:
    """Return True when a comment has a break ``\\n`` at *idx* (not ``C:\\n...``)."""
    return code.startswith("\\n", idx) and (idx == 0 or code[idx - 1] != ":")


def _newline_escapes_to_breaks(code: str) -> str:
    # crosshair: off
    """Convert literal ``\\n`` outside Python string literals into real newlines.

    Scans three states:
    - Outside strings/comments: any literal ``\\n`` becomes a real newline.
    - Comments (``#``): copied verbatim until a real newline or the next ``\\n``
      not preceded by ``:`` (preserving Windows drive paths like ``C:\\names``).
    - String literals (single or triple quoted): copied verbatim so Python escapes
      such as ``"a\\nb"`` and paths like ``"C:\\notes"`` stay intact.
    """
    out: list[str] = []
    i, n = 0, len(code)
    while i < n:
        ch = code[i]
        if code.startswith("\\n", i):
            # Outside strings and comments a literal backslash-n is always a line break.
            out.append("\n")
            i += 2
            continue
        if ch == "#":
            # A comment ends at a real newline or at the next break escape.
            j = i
            while j < n and code[j] != "\n" and not _is_comment_break_escape(code, j):
                j += 1
            out.append(code[i:j])
            i = j
            continue
        if ch in "'\"":
            # Copy a string literal unchanged; its backslash-n is a Python escape.
            quote = ch * 3 if code.startswith(ch * 3, i) else ch
            j = i + len(quote)
            while j < n:
                if code[j] == "\\":
                    j += 2
                    continue
                if code.startswith(quote, j):
                    j += len(quote)
                    break
                if len(quote) == 1 and code[j] == "\n":
                    break
                j += 1
            out.append(code[i:j])
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def repair_py_code_newlines(formula: str) -> str:
    # crosshair: off
    """Repair literal ``\\n`` line breaks in model-written ``=PY()`` / ``=PYTHON()`` formulas.

    Tool-call JSON often carries ``\\\\n`` (a literal backslash followed by ``n``).
    Because Calc string literals have no backslash escapes (only ``""`` escapes a
    quote; see ``sc/source/core/tool/compiler.cxx`` ``ScCompiler::NextSymbol``,
    ``ssGetString``), Calc stores those two characters verbatim. Python then sees
    a single line and either fails with ``Err:519`` or, when the first line is a
    ``#`` comment, silently produces an empty cell.

    String literals are skipped so Python escapes such as ``"a\\nb"`` are not
    turned into unterminated multiline strings. The rewrite is applied only when
    the resulting code parses with ``ast.parse`` and the original either fails
    to parse or has no real newlines.
    """
    if "\\n" not in formula:
        return formula
    parts = py_formula_or_none(formula)
    if parts is None or parts.code_is_ref:
        return formula
    if not normalize_formula_string(formula)[len(parts.prefix) :].lstrip().startswith('"'):
        return formula
    code = parts.code
    fixed = _newline_escapes_to_breaks(code)
    if fixed == code or not _python_parses(fixed):
        return formula
    if "\n" in code and _python_parses(code):
        return formula
    return parts.render(fixed)
