# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Write a table's this-row references as plain cells before a formula is translated.

An Excel table formula names the cell it reads by its column: Sales[[#This Row];[Price]]
is the Price cell in the formula's own row. Row 5 of a table whose Price column is C reads
C5, and =PY() can be passed that like any other cell. Only a formula inside the table is changed:
it moves together with its row when rows are inserted or sorted, and one beside the table or on
another sheet does not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from plugin.calc.address_utils import format_address, parse_address


@dataclass(frozen=True)
class TableArea:
    """A document table (a named database range with a header row), by 0-based position."""

    sheet: str
    start_col: int
    start_row: int  # the header row
    end_row: int
    columns: tuple[str, ...]  # header texts, upper case


# A column name writes [ ] # and ' with an apostrophe in front.
_COLUMN = r"\[(?P<{0}>(?:'.|[^'\[\]])*)\]"
# Text, a quoted sheet name and a plain column, as in Sales[Order '#], where an apostrophe opens nothing.
_SKIP = r"""(?P<skip>"(?:[^"]|"")*"|'(?:[^']|'')*'|\[(?:'.|[^'\[\]])*\])"""
_THIS_ROW_RE = re.compile(
    _SKIP + r"|(?<![\w.\\?])(?P<table>(?:[^\W\d]|\\)[\w.\\?]*)\[\[\#This\ Row\];"
    + _COLUMN.format("first") + "(?::" + _COLUMN.format("last") + r")?\]",
    re.IGNORECASE,
)
# Any other reference with an item and a column, such as Sales[[#Headers];[Price]].
_OTHER_ITEM_RE = re.compile(_SKIP + r"|\[\[\#")


def resolve_this_row(formula: str, cell_addr: str, sheet: str, tables: dict[str, TableArea]) -> str:
    """*formula* with each this-row table reference written as the cell or range it means.

    A reference to an unknown table or column, or from a cell outside the table, is left as it is.
    """
    if "[[#" not in formula:
        return formula
    col, row = parse_address(cell_addr)

    def cell_of(match: re.Match[str]) -> str:
        if match["skip"] is not None:
            return match[0]
        area = tables.get(match["table"].upper())
        if area is None or area.sheet != sheet or not area.start_row < row <= area.end_row:
            return match[0]
        if not area.start_col <= col < area.start_col + len(area.columns):
            return match[0]
        cells = []
        for name in (match["first"], match["last"]):
            if name is None:
                continue
            key = re.sub(r"'(.)", r"\1", name).upper()
            if key not in area.columns:
                return match[0]
            cells.append(format_address(area.start_col + area.columns.index(key), row))
        return ":".join(cells)

    return _THIS_ROW_RE.sub(cell_of, formula)


def has_table_item(formula: str) -> bool:
    """True when the formula still holds a reference such as Sales[[#Headers];[Price]]."""
    return any(m["skip"] is None for m in _OTHER_ITEM_RE.finditer(formula))
