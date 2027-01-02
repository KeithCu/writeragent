# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Cell address processing helper functions.

Pure utility functions with no UNO dependency.
"""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

from plugin.framework.deal_shim import DEAL_MAX_CELL_REF, DEAL_MAX_COL_INDEX, DEAL_MAX_COL_LETTERS, DEAL_MAX_ROW_INDEX, ascii_bounded, deal, inverse_ensure
from plugin.framework.errors import CalcError

# Calc grid limits (0-based: col 0..16383 is A..XFD, row 0..1048575 is 1..1048576).
# These are physical Calc sheet limits, not the reduced bounds in deal_shim.
MAX_COL = 16383
MAX_ROW = 1_048_575

# Scans cell tokens in formulas (optional $). The boundaries skip function names
# like LOG10(, named ranges like SALES2024 and Q1_Sales, names with a Unicode
# letter before the cell-shaped tail (Año2, Größe1), and the Sheet1 of Sheet1.A1.
# Not a validator.
A1_CELL_RE = re.compile(
    r"(?<![\w$])\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})(?![\w(.!])",
    re.IGNORECASE,
)

_A1_RE = re.compile(r"^\$?([A-Z]+)\$?([0-9]+)$")


# Pre must cap the int: `index >= 0` with no max lets CrossHair feed a giant
# value into `while index > 0: divmod(..., 26)`, and deep check never returns.
@deal.pre(lambda index: isinstance(index, int) and 0 <= index <= DEAL_MAX_COL_INDEX)
@deal.post(lambda result: isinstance(result, str) and 1 <= len(result) <= DEAL_MAX_COL_LETTERS)
def index_to_column(index: int) -> str:
    """Convert 0-based column index to column letter.

    Args:
        index: 0-based column index.

    Returns:
        Column letter (e.g. "A", "AB").
    """
    # crosshair: off
    result = []
    index += 1
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        result.append(chr(ord("A") + remainder))
    return "".join(reversed(result))


# Cap letters so CrossHair cannot chase an unbounded inverse. Nested
# index_to_column is skipped under CrossHair (import-time inverse_ensure
# no-op); cheap @deal.post still runs so the function is analyzed.
@deal.pre(lambda col_str: ascii_bounded(col_str, DEAL_MAX_COL_LETTERS, min_len=1) and col_str.isalpha())
@deal.post(lambda result: isinstance(result, int) and result >= 0)
@inverse_ensure(lambda col_str, result: index_to_column(result) == col_str.upper())
def column_to_index(col_str: str) -> int:
    """Convert column letter to 0-based index.

    Args:
        col_str: Column letter (e.g. "A", "AB"); at most 3 letters (Excel/Calc max).

    Returns:
        0-based column index.
    """
    result = 0
    for char in col_str.upper():
        result = result * 26 + (ord(char) - ord("A") + 1)
    return result - 1


# A reference may name its sheet: Sheet1.A1, 'Sheet One'.A1:C5, Sheet1!A1.
# LibreOffice writes the dot form, Excel the bang; both are accepted, and a
# quoted name may contain spaces and dots. An apostrophe inside the name is
# doubled ('O''Brien'.A1), the same escape Calc and Excel use.
_SHEET_PREFIX = re.compile(
    r"""^\s*
        (?:\$?'(?P<quoted>(?:[^']|'')+)'  # 'Sheet One', $'Sheet One'
          |(?P<bare>[^.!'\s][^.!']*?))  # Sheet1
        \s*[.!]\s*
        (?P<rest>.+)$""",
    re.VERBOSE,
)


def split_sheet_prefix(ref: str) -> tuple[str | None, str]:
    """Split a reference into ``(sheet_name, address)``.

    Returns ``(None, ref)`` when there is no prefix. The sheet name keeps
    its original case — only the address part is normalised later, so a
    sheet called ``Summary`` is not reported back as ``SUMMARY``.

    >>> split_sheet_prefix("Sheet1.A1:C5")
    ('Sheet1', 'A1:C5')
    >>> split_sheet_prefix("'Data Sheet'!B2")
    ('Data Sheet', 'B2')
    >>> split_sheet_prefix("'O''Brien'.A1")
    ("O'Brien", 'A1')
    >>> split_sheet_prefix("'Total '.A1")
    ('Total ', 'A1')
    >>> split_sheet_prefix("A1:C5")
    (None, 'A1:C5')
    """
    # crosshair: off
    if not ref:
        return None, ref
    match = _SHEET_PREFIX.match(ref)
    if not match:
        return None, ref.strip()
    # A quoted sheet name can hold a doubled apostrophe. '' is one
    # apostrophe in Calc/Excel, so unescape after the match. Otherwise
    # 'O''Brien'.C5:D6 does not match and the sheet is dropped.
    quoted = match.group("quoted")
    if quoted is not None:
        # A sheet name can begin or end with a space ('Total ' is another sheet than 'Total').
        name = quoted.replace("''", "'")
    else:
        name = match.group("bare").strip()
        # Calc prefixes absolute sheets with $ before the name ($Sheet1.$A$1); strip that marker, not a literal $ in the name.
        if name.startswith("$"):
            name = name[1:]
    return name, match.group("rest").strip()


def match_known_sheet_prefix(ref: str, sheet_names: Sequence[str]) -> tuple[str, str] | None:
    """Return ``(sheet, rest)`` when *ref* starts with a document sheet name then ``.`` or ``!``.

    Used when :func:`split_sheet_prefix` cannot read the text, typically because
    the sheet name contains an apostrophe written without doubling
    (``Bob's list.B1``, ``'Bob's list'.B1``). Accepts an optional leading ``$``
    and optional outer quotes. The longest matching sheet name wins. A cell or
    database-range name that equals a sheet name (``Q1``, ``Sales``) has no
    separator after the name, so it is not treated as a prefix.
    """
    s = ref.strip()
    if not s:
        return None
    ranked = sorted(sheet_names, key=len, reverse=True)
    for name in ranked:
        quoted = f"'{name}'"
        for spelling in (f"${quoted}", quoted, f"${name}", name):
            n = len(spelling)
            if len(s) < n or s[:n].casefold() != spelling.casefold():
                continue
            rest = s[n:].lstrip()
            # A bare name that equals the sheet is not a prefix, so a separator and some text after it are required.
            if not rest or rest[0] not in ".!" or not rest[1:].strip():
                continue
            return name, rest[1:].lstrip()
    return None


def _drop_repeated_end_sheet(sheet: str, rest: str, sheet_names: Sequence[str]) -> str:
    """Drop a repeated sheet prefix on a range's end cell (``A1:Sheet1.B5``)."""
    start, sep, end = rest.partition(":")
    if not sep or not end.strip():
        return rest
    end_text = end.strip()
    # Known names first, same order as the start cell, so ``v1.2.B5`` is not
    # read as sheet ``v1`` by the regex.
    end_sheet, end_cell = match_known_sheet_prefix(end_text, sheet_names) or split_sheet_prefix(end_text)
    if end_sheet is None or end_sheet.casefold() != sheet.casefold():
        return rest
    return f"{start}:{end_cell}"


def split_sheet_prefix_with_names(ref: str, sheet_names: Sequence[str]) -> tuple[str | None, str]:
    """Split *ref* into ``(sheet, rest)``, preferring a document sheet name.

    A known name is tried first so an apostrophe written without doubling
    (``Bob's list.B1``) and an unquoted dotted name (``v1.2.B1``) resolve
    when those sheets exist. :func:`split_sheet_prefix` still reads a quoted
    or identifier prefix whose sheet is not in *sheet_names*. A range that
    repeats the same sheet on the end cell (``Sheet1.A1:Sheet1.B5``) drops
    that second prefix.
    """
    if "." not in ref and "!" not in ref:
        return split_sheet_prefix(ref)
    hit = match_known_sheet_prefix(ref, sheet_names)
    if hit is not None:
        sheet, rest = hit
        return sheet, _drop_repeated_end_sheet(sheet, rest, sheet_names)
    prefix, rest = split_sheet_prefix(ref)
    if prefix is not None:
        rest = _drop_repeated_end_sheet(prefix, rest, sheet_names)
    return prefix, rest


def unreadable_range_message(ref: str, sheet_names: Sequence[str], reason: str | None = None) -> str:
    """Error text when a range string cannot be parsed, with a quoted sheet example.

    *sheet_names* is already the agent-visible list. The example always uses
    ``B1`` so a mistyped tail is not repeated as the suggested spelling.
    """
    example_sheet = next((n for n in sheet_names if quote_sheet_name(n) != n), None)
    if example_sheet is None:
        # Every sheet can be an internal one, so the agent-visible list can be empty.
        example_sheet = sheet_names[0] if sheet_names else "Sheet1"
    example = qualify_a1(example_sheet, "B1")
    if reason:
        return "Could not read range %s: %s. A sheet name is written like %s." % (ref, reason, example)
    return "Could not read range %s. A sheet name is written like %s." % (ref, example)


def _is_bare_sheet_name(name: str) -> bool:
    first = name[0]
    return (first == "_" or first.isalpha()) and all(
        ch == "_" or ch.isalnum() or unicodedata.category(ch) in ("Mn", "Mc") for ch in name[1:]
    )


def quote_sheet_name(name: str) -> str:
    """Quote *name* with Calc's formula rule so bare names are always valid identifiers.

    Calc leaves a sheet name bare only when it parses as a single identifier
    (``sc/source/core/tool/compiler.cxx:ScCompiler::CheckTabQuotes`` and
    ``i18npool/source/characterclassification/cclass_unicode_parser.cxx:cclass_Unicode::getFlagsExtended``).
    Otherwise a bare reference like ``Q1-2026.B2`` is read as ``Q1 - 2026.B2``
    and yields ``#NAME?``. Leading ``$``, spaces, ``.``, ``!``, and ``'`` are
    all non-identifier characters and remain quoted. This rule also quotes a
    few rare punctuation characters Calc allows (``·``, ``’``, CJK brackets)
    and leaves cell-shaped/boolean names (``Q1``, ``FY24``, ``TRUE``) bare;
    newer LibreOffice quotes those, though Calc still parses them bare.
    """
    if not name or _is_bare_sheet_name(name):
        return name
    return "'" + name.replace("'", "''") + "'"


def qualify_a1(sheet_name: str, a1: str) -> str:
    """Qualify an A1 address or range with a properly quoted sheet name."""
    return f"{quote_sheet_name(sheet_name)}.{a1}"


def _parse_a1(text: str, label: str) -> tuple[int, int]:
    cleaned = text.strip().upper()
    match = _A1_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid {label}: '{cleaned}'")
    row_num = int(match.group(2))
    if row_num < 1:
        raise ValueError(f"Invalid row number in {label}: {row_num}")
    if row_num - 1 > MAX_ROW:
        raise ValueError(f"Row {row_num} in {label} is past Calc's last row ({MAX_ROW + 1})")
    return column_to_index(match.group(1)), row_num - 1


def split_sheet_and_name(ref: str, sheet_name: str | None) -> tuple[str, str | None]:
    """Return ``(address, sheet)``. A prefix on *ref* wins over *sheet_name*."""
    prefix, address = split_sheet_prefix(ref)
    if prefix is not None and sheet_name and prefix.casefold() != sheet_name.casefold():
        raise ValueError(
            "Reference names sheet '%s' but sheet_name says '%s' — pass one or the other."
            % (prefix, sheet_name)
        )
    return address, (prefix or sheet_name)


def _reject_sheet_prefix(ref: str, kind: str) -> str:
    # _SHEET_PREFIX hangs under deep check (same as the callers).
    # crosshair: off
    # Reject prefixes here so callers that need the sheet go through
    # split_sheet_prefix / CalcBridge.resolve instead of silently dropping it.
    sheet, rest = split_sheet_prefix(ref)
    if sheet is not None:
        raise ValueError(f"{kind} '{sheet}.{rest}' names a sheet, but this operation resolves the sheet separately. Pass the sheet via sheet_name, or drop the prefix.")
    return rest


@deal.pre(lambda address: ascii_bounded(address, DEAL_MAX_CELL_REF, min_len=1))
@deal.post(lambda result: isinstance(result, tuple) and len(result) == 2 and result[0] >= 0 and result[1] >= 0)
@deal.raises(ValueError)
def parse_address(address: str) -> tuple[int, int]:
    """Convert cell address to column and row indices.

    Args:
        address: Cell address (e.g. "A1", "AB10"), without a sheet prefix —
            use :func:`split_sheet_prefix` first when the reference may name one.

    Returns:
        (column_index, row_index) tuple (0-based).

    Raises:
        ValueError: Invalid cell address, or a sheet prefix was left on.
    """
    # Sheet-prefix + A1 regex hang under deep check.
    # crosshair: off
    return _parse_a1(_reject_sheet_prefix(address, "Cell address"), "cell address")


@deal.pre(lambda range_str: ascii_bounded(range_str, DEAL_MAX_CELL_REF, min_len=1))
@deal.post(lambda result: isinstance(result, tuple) and len(result) == 2 and all(isinstance(p, tuple) and len(p) == 2 and p[0] >= 0 and p[1] >= 0 for p in result))
@deal.raises(ValueError)
def parse_range_string(range_str: str) -> tuple[tuple[int, int], tuple[int, int]]:
    """Convert cell range string to column/row indices.

    Args:
        range_str: Range string in "A1:D10" or "A1" format, without a
            sheet prefix — use :func:`split_sheet_prefix` first when the
            reference may name one.

    Returns:
        ((start_col, start_row), (end_col, end_row)) tuple.
        Both tuples are the same for a single cell.

    Raises:
        ValueError: Invalid range format, or a sheet prefix was left on.
    """
    # Sheet-prefix + A1 regex hang under deep check.
    # crosshair: off
    range_str = _reject_sheet_prefix(range_str, "Range")
    cleaned = range_str.strip().upper()
    start_str, has_sep, end_str = cleaned.partition(":")
    if not has_sep:
        pt = _parse_a1(start_str, "cell address")
        return pt, pt

    start_pt = _parse_a1(start_str, "start cell address")
    end_pt = _parse_a1(end_str, "end cell address")
    if start_pt[0] > end_pt[0] or start_pt[1] > end_pt[1]:
        raise ValueError(f"Invalid cell range: start cell must be top-left and end cell bottom-right: '{range_str}'")
    return start_pt, end_pt


# Nested parse_address is skipped under CrossHair (import-time inverse_ensure
# no-op); cheap @deal.post still runs so the function is analyzed.
@deal.pre(lambda col, row: isinstance(col, int) and 0 <= col <= DEAL_MAX_COL_INDEX and isinstance(row, int) and 0 <= row <= DEAL_MAX_ROW_INDEX)
@deal.post(lambda result: isinstance(result, str) and bool(result) and result[0].isalpha() and result.isascii() and result[-1].isdigit())
@inverse_ensure(lambda col, row, result: parse_address(result) == (col, row))
def format_address(col: int, row: int) -> str:
    """Create cell address from column and row indices.

    Args:
        col: 0-based column index.
        row: 0-based row index.

    Returns:
        Cell address (e.g. "A1", "AB10").
    """
    return f"{index_to_column(col)}{row + 1}"


def format_range(start_col: int, start_row: int, end_col: int, end_row: int, *, collapse_single: bool = False) -> str:
    """Create cell range string from column and row indices.

    Args:
        start_col: 0-based start column index.
        start_row: 0-based start row index.
        end_col: 0-based end column index.
        end_row: 0-based end row index.
        collapse_single: When True and start == end, return "A1" instead of "A1:A1".

    Returns:
        Range string (e.g. "A1:B3" or "A1:A1" / "A1").
    """
    start = format_address(start_col, start_row)
    end = format_address(end_col, end_row)
    if collapse_single and start == end:
        return start
    return f"{start}:{end}"


def format_range_address(addr: Any, *, collapse_single: bool = False) -> str:
    """Format a UNO CellRangeAddress into an A1 range string."""
    return format_range(
        addr.StartColumn,
        addr.StartRow,
        addr.EndColumn,
        addr.EndRow,
        collapse_single=collapse_single,
    )


def _canonical(ref: str, *, casefold_sheet: bool = False, keep_absolute: bool = False) -> str:
    s = ref.strip()
    if not s:
        return ""
    sheet, cell = split_sheet_prefix(s)
    cell_part = (cell if keep_absolute else cell.replace("$", "")).upper()
    if sheet is None:
        return cell_part
    sep = "!" if "!" in s else "."
    target_sheet = sheet.casefold() if casefold_sheet else sheet
    sheet_part = quote_sheet_name(target_sheet)
    # A name the input quoted keeps its quotes even when quote_sheet_name would leave it bare;
    # such a name has no apostrophe, so wrapping it needs no doubling.
    if s.lstrip("$").startswith("'") and not sheet_part.startswith("'"):
        sheet_part = f"'{sheet_part}'"
    return f"{sheet_part}{sep}{cell_part}"


def canonical_absolute(ref: str) -> str:
    """Like :func:`canonical`, but the ``$`` of the column and row stay, so a copied formula still points right.

    >>> canonical_absolute("$Sheet1.$a$1:b2")
    'Sheet1.$A$1:B2'
    """
    # crosshair: off
    return _canonical(ref, keep_absolute=True)


def canonical(ref: str) -> str:
    """Canonicalize a cell or range address: strip $, uppercase cell part, preserve sheet case and quotes.

    >>> canonical("a1")
    'A1'
    >>> canonical("$A$1")
    'A1'
    >>> canonical("$a$1:$b$2")
    'A1:B2'
    >>> canonical("Sheet1.$a$1")
    'Sheet1.A1'
    >>> canonical("'My Sheet'!$A$1")
    \"'My Sheet'!A1\"
    >>> canonical("'O''Brien'.a1")
    \"'O''Brien'.A1\"
    """
    return _canonical(ref, casefold_sheet=False)


def canonical_key(ref: str) -> str:
    """Canonical deduplication/lookup key: cell uppercased, sheet name casefolded.

    LibreOffice sheet names are case-insensitive, so addresses referring to
    the same cell with different sheet casing ('Sheet1.A1' vs 'SHEET1.A1')
    must produce the same key for deduplication and dictionary lookups,
    while display/emitted addresses preserve the original/first-seen casing.
    Quoted sheet names keep quotes and casefold their contents.

    >>> canonical_key("Sheet1.A1")
    'sheet1.A1'
    >>> canonical_key("SHEET1.A1")
    'sheet1.A1'
    >>> canonical_key("'My Sheet'.A1")
    \"'my sheet'.A1\"
    >>> canonical_key("'MY SHEET'.A1")
    \"'my sheet'.A1\"
    """
    return _canonical(ref, casefold_sheet=True)


_CELL_TOKEN_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?([0-9]{1,7})$")


def is_cell_token(s: str) -> bool:
    """True when *s* is a single A1 cell reference token (optional $, col A..XFD, row 1..1048576)."""
    if not s:
        return False
    m = _CELL_TOKEN_RE.match(s.strip())
    if not m:
        return False
    row_num = int(m.group(2))
    if row_num < 1 or row_num > MAX_ROW + 1:
        return False
    return column_to_index(m.group(1)) <= MAX_COL


def local_a1(address: str) -> str:
    """Return local cell/range address without sheet prefix: 'Sheet1.$A$1' -> 'A1'."""
    _sheet, rest = split_sheet_prefix(address)
    return canonical(rest)


def parse_local(address: str) -> tuple[int, int] | None:
    """Parse cell address ignoring any sheet prefix, returning 0-based (col, row) or None."""
    try:
        _sheet, rest = split_sheet_prefix(address)
        return parse_address(rest)
    except (ValueError, TypeError):
        return None


def split_axis(address: str) -> tuple[str, str, str] | None:
    """Split whole column or row range (e.g. 'A:B' or '1:10') into ('col'|'row', start, end) or None."""
    address = address.replace("$", "")
    start, has_sep, end = address.partition(":")
    if not has_sep or not start or not end:
        return None
    if not (start.isascii() and end.isascii()):
        return None
    if start.isalpha() and end.isalpha():
        return "col", start.upper(), end.upper()
    if start.isdigit() and end.isdigit():
        return "row", start, end
    return None


def axis_range_bounds(address: str) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """Return ``((c0, r0), (c1, r1))`` bounds for a whole-column or whole-row range, or None."""
    axis = split_axis(address)
    if axis is None:
        return None
    kind, start, end = axis
    if kind == "col":
        if len(start) <= 3 and len(end) <= 3:
            c0, c1 = column_to_index(start), column_to_index(end)
            if c0 <= MAX_COL and c1 <= MAX_COL:
                return (c0, 0), (c1, MAX_ROW)
        return None
    r0, r1 = int(start) - 1, int(end) - 1
    if 0 <= r0 <= MAX_ROW and 0 <= r1 <= MAX_ROW:
        return (0, r0), (MAX_COL, r1)
    return None


def check_sheet_bounds(start_col: int, start_row: int, rows: int, cols: int) -> None:
    """Refuse a rectangle whose bottom-right cell is past Calc's last column or row."""
    if start_col + cols - 1 > MAX_COL:
        raise CalcError(
            f"{cols} column(s) starting at column {index_to_column(start_col)} passes Calc's last column ({index_to_column(MAX_COL)}).",
            code="INVALID_PARAM",
        )
    if start_row + rows - 1 > MAX_ROW:
        raise CalcError(
            f"{rows} row(s) starting at row {start_row + 1} passes Calc's last row ({MAX_ROW + 1}).",
            code="INVALID_PARAM",
        )
