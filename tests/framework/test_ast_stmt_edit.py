# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for AST line-start, byte-to-char offset, and node-span helpers."""

from __future__ import annotations

import ast

from plugin.framework.ast_stmt_edit import ast_source_offset, line_starts_exact, node_span


def test_ast_source_offset_with_form_feed_and_u2028() -> None:
    src_ff = 's = "hello\x0cworld"\ny = xl(%P2%)\n'
    src_u2028 = 's = "hello\u2028world"\ny = xl(%P2%)\n'

    assert ast_source_offset(src_ff, 2, 4) == len('s = "hello\x0cworld"\n') + 4
    assert ast_source_offset(src_u2028, 2, 4) == len('s = "hello\u2028world"\n') + 4


def test_node_span_valid_and_missing_positions() -> None:
    src = "a = 1\nb = foo(x)\n"
    tree = ast.parse(src)
    starts = line_starts_exact(src)

    # First stmt: "a = 1"
    start, end = node_span(tree.body[0], src, starts)
    assert src[start:end] == "a = 1"

    # Second stmt: "b = foo(x)"
    start, end = node_span(tree.body[1], src, starts)
    assert src[start:end] == "b = foo(x)"

    # Node missing position attributes returns (-1, -1)
    empty_node = ast.Constant(value=42)
    assert node_span(empty_node, src, starts) == (-1, -1)
