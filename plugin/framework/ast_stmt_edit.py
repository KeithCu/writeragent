# SPDX-License-Identifier: GPL-3.0-or-later
"""AST line-start, UTF-8 byte-to-character offset, and node-span helpers.

Used by runtime Excel/Python conversion modules to map ``ast`` node positions
onto source strings.

Python 3.10+ compatible. Stdlib ``re`` only.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import ast


# ast_source_offset splits lines on \r\n, \r, or \n, matching
# Python AST line numbering. str.splitlines() also splits on form
# feed (\x0c), vertical tab (\x0b), U+2028, U+2029, and other
# Unicode breaks the lexer does not. Line-start offsets are
# precomputed for O(1) random-access lookups.
_AST_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")


def line_starts_exact(src: str) -> list[int]:
    """Find line start character offsets splitting only on \\r\\n, \\r, or \\n."""
    starts = [0]
    for m in _AST_LINE_BREAK_RE.finditer(src):
        starts.append(m.end())
    return starts


def ast_source_offset(
    src: str,
    lineno: int,
    col: int,
    *,
    line_starts: list[int] | None = None,
) -> int:
    """Map AST ``(lineno, col_offset)`` to an absolute character index in *src*.

    On Python 3.8+, ``col_offset`` / ``end_col_offset`` are UTF-8 *byte* offsets
    within the line — not Unicode character indices. Convert before slicing *src*
    so a non-ASCII prefix cannot shift the rewrite window.
    """
    if lineno < 1 or col < 0:
        return -1
    if line_starts is None:
        line_starts = line_starts_exact(src)
    if lineno > len(line_starts):
        return -1
    line_start = line_starts[lineno - 1]
    line_end = line_starts[lineno] if lineno < len(line_starts) else len(src)
    line = src[line_start:line_end]
    raw = line.encode("utf-8")
    if col > len(raw):
        return -1
    # If *col* landed mid-codepoint, back up to a valid UTF-8 boundary.
    while col > 0 and col < len(raw) and (raw[col] & 0xC0) == 0x80:
        col -= 1
    return line_start + len(raw[:col].decode("utf-8"))


def node_span(node: ast.AST, src: str, line_starts: list[int]) -> tuple[int, int]:
    """Map an AST node's position to [start, end) character offsets in *src*."""
    lineno = getattr(node, "lineno", None)
    col = getattr(node, "col_offset", None)
    end_lineno = getattr(node, "end_lineno", lineno)
    end_col = getattr(node, "end_col_offset", col)
    if lineno is None or col is None or end_lineno is None or end_col is None:
        return -1, -1
    start = ast_source_offset(src, lineno, col, line_starts=line_starts)
    end = ast_source_offset(src, end_lineno, end_col, line_starts=line_starts)
    return start, end
