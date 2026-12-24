# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Lay out converted =PY() code so a person can read it.

The translator writes one expression with parentheses around every operation. Here the
redundant parentheses go, an IF that gives the cell's value becomes an if/elif/else block
(and an IF directly in one of its branches is a nested block when it fits, else
``x if test else y``), and an IF inside a larger expression stays ``x if test else y``, one
branch per line when long. Long and/or chains, sums, and calls also break one part per line.
When the inputs have names, a first line unpacks ``data`` into them and the code uses those
names. Each indent level is one tab. The result is the same Python: the block parses back to
the same expression.
"""

from __future__ import annotations

import ast
from functools import cache
from typing import TYPE_CHECKING

from plugin.framework.text_tokens import utf16_units

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

LINE_WIDTH = 100
# One tab per indent level: one character of the 1,022 a =PY("...") string may hold, where four
# spaces took four. Calc keeps a tab in a string literal (ScCompiler::NextSymbol, case ssGetString,
# sc/source/core/tool/compiler.cxx) and in saved .ods and .xlsx files; a formula-bar edit turns
# each tab into one space (lcl_RemoveTabs, sc/source/ui/app/inputhdl.cxx), which is still valid
# Python because the indentation is tabs only.
_INDENT = "\t"
# The columns a tab takes in the Edit Python editors (the default tab size of CodeMirror and
# Monaco), so a line is measured as it is shown there.
_TAB_WIDTH = 4

# Python's own precedence, lowest first (ast._Precedence in the standard library).
_LAMBDA, _IFEXP, _OR, _AND, _NOT, _CMP, _BOR, _BXOR, _BAND, _SHIFT, _ARITH, _TERM, _FACTOR, _POWER, _ATOM = range(15)
_BINOP_PRECEDENCE: dict[type[ast.operator], int] = {
    ast.BitOr: _BOR, ast.BitXor: _BXOR, ast.BitAnd: _BAND, ast.LShift: _SHIFT, ast.RShift: _SHIFT,
    ast.Add: _ARITH, ast.Sub: _ARITH,
    ast.Mult: _TERM, ast.MatMult: _TERM, ast.Div: _TERM, ast.FloorDiv: _TERM, ast.Mod: _TERM,
    ast.Pow: _POWER,
}
_BINOP_TEXT: dict[type[ast.operator], str] = {
    ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.MatMult: "@", ast.Div: "/", ast.FloorDiv: "//",
    ast.Mod: "%", ast.Pow: "**", ast.BitOr: "|", ast.BitXor: "^", ast.BitAnd: "&",
    ast.LShift: "<<", ast.RShift: ">>",
}


_CMP_TEXT: dict[type[ast.cmpop], str] = {
    ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
    ast.Is: "is", ast.IsNot: "is not", ast.In: "in", ast.NotIn: "not in",
}


def _precedence(node: ast.expr) -> int:
    if isinstance(node, ast.Lambda):
        return _LAMBDA
    if isinstance(node, ast.IfExp):
        return _IFEXP
    if isinstance(node, ast.BoolOp):
        return _OR if isinstance(node.op, ast.Or) else _AND
    if isinstance(node, ast.UnaryOp):
        return _NOT if isinstance(node.op, ast.Not) else _FACTOR
    if isinstance(node, ast.Compare):
        return _CMP
    if isinstance(node, ast.BinOp):
        return _BINOP_PRECEDENCE[type(node.op)]
    return _ATOM


def _bool_word(node: ast.BoolOp) -> str:
    return "or" if isinstance(node.op, ast.Or) else "and"


def _inline(node: ast.expr, minimum: int) -> str:
    """The node on one line, in parentheses when its precedence is below *minimum*."""
    text = ast.unparse(node)
    for test in ast.walk(node):
        if isinstance(test, ast.BoolOp):
            # ast.unparse raises the precedence with every operand of an and/or (visit_BoolOp in
            # CPython's Lib/ast.py), so it writes a and b and (c < 3): write the operands here.
            tests = f" {_bool_word(test)} ".join(_inline(value, _precedence(test) + 1) for value in test.values)
            text = text.replace(ast.unparse(test), tests)
    return f"({text})" if _precedence(node) < minimum else text


def _chain(node: ast.BinOp) -> tuple[list[ast.expr], list[ast.operator]]:
    """Operands and operators of a left-to-right run such as a + b - c."""
    level = _BINOP_PRECEDENCE[type(node.op)]
    operands: list[ast.expr] = [node.right]
    ops: list[ast.operator] = [node.op]
    left = node.left
    while level != _POWER and isinstance(left, ast.BinOp) and _BINOP_PRECEDENCE[type(left.op)] == level:
        operands.append(left.right)
        ops.append(left.op)
        left = left.left
    operands.append(left)
    return operands[::-1], ops[::-1]


def _width(line: str) -> int:
    """The columns *line* takes on screen. Only its indentation holds tabs: ast.unparse writes
    a tab inside a string as \\t."""
    return len(line.expandtabs(_TAB_WIDTH))


def _fits(text: str, column: int) -> bool:
    """Every line of *text* fits: the first one starts at *column*, the others carry their own indentation."""
    first, *rest = text.split("\n")
    return column + len(first) <= LINE_WIDTH and all(_width(line) <= LINE_WIDTH for line in rest)


def _after(text: str, column: int) -> int:
    """The column where the next text goes once *text* is written at *column*."""
    return column + len(text) if "\n" not in text else _width(text.rsplit("\n", 1)[1])


def _line(pieces: list[tuple[str, ast.expr, int]], indent: str, column: int) -> str:
    """Pieces written one after another on a line; an operand breaks only where it does not fit."""
    text = ""
    for prefix, node, minimum in pieces:
        text += prefix
        text += _render(node, indent, minimum, _after(text, column))
    return text


def _hug(pieces: list[tuple[str, ast.expr, int]], indent: str, column: int, close: str) -> str | None:
    """The pieces on one line when only the last one breaks and every line fits, else None.

    That keeps a short start such as a * (1 + ( or calc.searching('r', lambda: ( on the line
    where the long part opens.
    """
    text = ""
    for i, (prefix, node, minimum) in enumerate(pieces):
        text += prefix
        if i < len(pieces) - 1:
            # Only the last piece may break, so an earlier one needs no layout of its own.
            text += _inline(node, minimum)
            if not _fits(text, column):
                return None
        else:
            text += _render(node, indent, minimum, column + len(text))
    text += close
    lines = text.split("\n")
    if len(lines) > 1 and not (lines[0].endswith("(") and lines[-1].strip().strip(")") == ""):
        return None
    return text if _fits(text, column) else None


@cache  # A last operand that does not hug is laid out again, at every level of nesting.
def _render(node: ast.expr, indent: str, minimum: int, column: int | None = None) -> str:
    """The node starting at *column* (the end of *indent* by default); a line after the first
    carries its own indentation, *indent* or deeper."""
    col = _width(indent) if column is None else column
    flat = _inline(node, minimum)
    if _fits(flat, col):
        return flat
    inner = indent + _INDENT
    if isinstance(node, ast.IfExp):
        # One line per branch: "x if test", then "else y if test2", then "else z".
        lines: list[str] = []
        branch: ast.expr = node
        while isinstance(branch, ast.IfExp):
            lead = "else " if lines else ""
            lines.append(_line([(lead, branch.body, _IFEXP + 1), (" if ", branch.test, _IFEXP + 1)], inner, _width(inner)))
            branch = branch.orelse
        lines.append(_line([("else ", branch, _IFEXP)], inner, _width(inner)))
        return "(\n" + "".join(f"{inner}{line}\n" for line in lines) + f"{indent})"
    if isinstance(node, ast.BinOp):
        operands, ops = _chain(node)
        level = _BINOP_PRECEDENCE[type(node.op)]
        # A left operand at the same level is already in the chain; a right one needs parentheses.
        left_min, right_min = level + (level == _POWER), level + (level != _POWER)
        wrap = level < minimum
        # Kept on one line when only one operand is long: a * (1 + (... if ... else ...)).
        pieces = [("(" if wrap else "", operands[0], left_min)]
        pieces += [(f" {_BINOP_TEXT[type(op)]} ", operand, right_min) for op, operand in zip(ops, operands[1:])]
        hugged = _hug(pieces, indent, col, ")" if wrap else "")
        if hugged is not None:
            return hugged
        first = _render(operands[0], inner, left_min)
        rest = [_line([(f"{_BINOP_TEXT[type(op)]} ", operand, right_min)], inner, _width(inner)) for op, operand in zip(ops, operands[1:])]
        return "(\n" + "".join(f"{inner}{line}\n" for line in [first, *rest]) + f"{indent})"
    if isinstance(node, ast.BoolOp):
        # One test per line, each after the first led by its and/or.
        level = _precedence(node)
        first = _render(node.values[0], inner, level + 1)
        rest = [_line([(f"{_bool_word(node)} ", value, level + 1)], inner, _width(inner)) for value in node.values[1:]]
        return "(\n" + "".join(f"{inner}{line}\n" for line in [first, *rest]) + f"{indent})"
    if isinstance(node, ast.Compare):
        # The operands may break; the comparison stays between them.
        pieces = [("(" if _CMP < minimum else "", node.left, _CMP + 1)]
        pieces += [(f" {_CMP_TEXT[type(op)]} ", right, _CMP + 1) for op, right in zip(node.ops, node.comparators)]
        return _line(pieces, indent, col) + (")" if _CMP < minimum else "")
    if isinstance(node, ast.Call) and (node.args or node.keywords):
        func = _inline(node.func, _ATOM)
        values = [(None, arg) for arg in node.args] + [(kw.arg, kw.value) for kw in node.keywords]
        pieces = [((f"{func}(" if i == 0 else ", ") + (f"{name}=" if name else ""), value, _LAMBDA) for i, (name, value) in enumerate(values)]
        # Only a one-argument call or a last lambda keeps its start on the line: calc.logical(calc.or_(
        # or calc.searching('r', lambda: (. Other arguments go one per line.
        hugged = _hug(pieces, indent, col, ")") if len(values) == 1 or isinstance(values[-1][1], ast.Lambda) else None
        if hugged is not None:
            return hugged
        args = [(f"{name}=" if name else "") + _render(value, inner, _LAMBDA) for name, value in values]
        return f"{func}(\n" + ",\n".join(f"{inner}{arg}" for arg in args) + f"\n{indent})"
    if isinstance(node, ast.Lambda) and not node.args.args:
        return _line([("lambda: ", node.body, _LAMBDA)], indent, col)
    return flat


def _block(node: ast.IfExp, indent: str, broken: bool, *, nested: bool = True) -> list[str]:
    """The lines of *node* as an if/elif/else block at *indent*.

    With *nested* true, an IF directly in one of its branches is also a nested block; with
    *nested* false, each branch stays one expression. Expressions break over lines when
    *broken* and they are too long.
    """

    def text(part: ast.expr, at: str, column: int) -> str:
        return _render(part, at, _LAMBDA, column) if broken else _inline(part, _LAMBDA)

    def branch(part: ast.expr) -> list[str]:
        inner = indent + _INDENT
        if nested and isinstance(part, ast.IfExp):
            return _block(part, inner, broken, nested=True)
        return [inner + text(part, inner, _width(inner))]

    lines: list[str] = []
    word = "if"
    cur: ast.expr = node
    while isinstance(cur, ast.IfExp):
        # The column counts the colon too, so the line with it still fits.
        lines.append(f"{indent}{word} {text(cur.test, indent, _width(indent) + len(word) + 2)}:")
        lines += branch(cur.body)
        word, cur = "elif", cur.orelse
    return [*lines, f"{indent}else:", *branch(cur)]


def _value(body: list[ast.stmt]) -> ast.expr:
    """The expression that the statements written by _block stand for."""
    (statement,) = body
    if isinstance(statement, ast.If):
        return ast.IfExp(test=statement.test, body=_value(statement.body), orelse=_value(statement.orelse))
    if not isinstance(statement, ast.Expr):
        raise ValueError("not an expression statement")
    return statement.value


def readable_code(code: str, max_chars: int | None = None, *, statements: bool = True) -> str | None:
    """*code* without redundant parentheses, broken over lines when one line is too long.

    An IF that gives the cell its value is written as an if/elif/else block (with nested
    blocks for branch IFs when they fit, else one expression per branch); with *statements*
    false it stays one expression. When a broken layout is longer than *max_chars* (in UTF-16
    units), each expression stays on one line. None when even the compact flat-branch if block
    is too long. Code that does not parse as one expression is returned as it is.
    """
    try:
        tree = ast.parse(code, mode="eval").body
        if statements and isinstance(tree, ast.IfExp):
            texts: Iterable[str] = (
                "\n".join(_block(tree, "", broken, nested=nested))
                for nested in (True, False)
                for broken in (True, False)
            )
        else:
            texts = (_render(tree, "", _LAMBDA), ast.unparse(tree))
        for text in texts:
            if max_chars is not None and utf16_units(text) > max_chars:
                continue
            if ast.dump(_value(ast.parse(text).body)) == ast.dump(tree):
                return text
        if statements and isinstance(tree, ast.IfExp):
            return None
    except (SyntaxError, ValueError, RecursionError):
        pass
    finally:
        _render.cache_clear()
    return code


class _Named(ast.NodeTransformer):
    """Writes data[i] as the name of input i."""

    def __init__(self, names: Sequence[str | None]) -> None:
        self.names: Sequence[str | None] = names

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        index = node.slice.value if isinstance(node.slice, ast.Constant) else None
        if isinstance(node.value, ast.Name) and node.value.id == "data" and type(index) is int and 0 <= index < len(self.names):
            name = self.names[index]
            if name:
                return ast.copy_location(ast.Name(name, ast.Load()), node)
        return self.generic_visit(node)


def named_code(code: str, names: Sequence[str | None], max_chars: int, *, statements: bool = True) -> str | None:
    """*code* laid out to read, with its inputs named on a first line: price, qty = data.

    None when no input has a name, when a name is one the code already uses, or when the
    result (or the if block after the names) is longer than *max_chars* (in UTF-16 units);
    the caller then keeps data[i].
    """
    named = [(i, name) for i, name in enumerate(names) if name]
    if not named:
        return None
    try:
        tree = ast.parse(code, mode="eval")
        used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} | {node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)}
        if used.intersection(name for _i, name in named):
            return None
        body = ast.unparse(_Named(names).visit(tree).body)
    except (SyntaxError, ValueError, RecursionError):
        return None
    values = "data" if len(named) == len(names) else ", ".join(f"data[{i}]" for i, _name in named)
    first = f"{', '.join(name for _i, name in named)} = {values}"
    if len(first) > LINE_WIDTH:
        first = "(\n" + "".join(f"{_INDENT}{name},\n" for _i, name in named) + f") = {values}"
    layout = readable_code(body, max_chars - len(first) - 1, statements=statements)
    if layout is None:
        return None
    text = f"{first}\n{layout}"
    return text if utf16_units(text) <= max_chars else None
