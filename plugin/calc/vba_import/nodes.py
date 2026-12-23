# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Syntax tree of a VBA module, as built by ``parser``.

Names keep the spelling of the source. VBA ignores case, so look them up by ``key``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


def key(name: str) -> str:
    """Form of *name* for lookups: VBA treats ``TaxBand`` and ``TAXBAND`` as one name."""
    return name.lower()


class Node:
    """Base of all expressions and statements."""


# --- Expressions ---


class Expr(Node):
    pass


@dataclass(frozen=True)
class Number(Expr):
    text: str  # as written: 1.5, 10&, &HFF


@dataclass(frozen=True)
class Text(Expr):
    value: str


@dataclass(frozen=True)
class DateLiteral(Expr):
    text: str  # between the # signs


@dataclass(frozen=True)
class Name(Expr):
    name: str


@dataclass(frozen=True)
class Member(Expr):
    base: Expr | None  # None inside a With block: .Value
    name: str


@dataclass(frozen=True)
class Call(Expr):
    """``f(x)`` or ``a(1)``: VBA writes calls and array elements the same way."""

    target: Expr
    args: tuple[Expr, ...]


@dataclass(frozen=True)
class Cell(Expr):
    """The value of a cell in a range argument: ``rng.Cells(i, 1).Value``. ranges.py makes these."""

    range: Name
    args: tuple[Expr, ...]  # none: the only cell
    is_range: bool = False  # written as the range itself, so that a function gets all of it


@dataclass(frozen=True)
class Size(Expr):
    """``rng.Rows.Count``."""

    range: Name
    what: str  # "rows", "columns" or "count"


@dataclass(frozen=True)
class Unary(Expr):
    op: str  # "-" or "not"
    operand: Expr


@dataclass(frozen=True)
class Binary(Expr):
    op: str  # lower case: "+", "mod", "<>", "and"
    left: Expr
    right: Expr


@dataclass(frozen=True)
class Omitted(Expr):
    """An argument left out between commas."""


@dataclass(frozen=True)
class NamedArg(Expr):
    name: str
    value: Expr


@dataclass(frozen=True)
class Span(Expr):
    """``low To high`` in a Case or an array's bounds."""

    low: Expr
    high: Expr


@dataclass(frozen=True)
class CaseIs(Expr):
    """``Case Is > 5``."""

    op: str
    value: Expr


@dataclass(frozen=True)
class ObjectExpr(Expr):
    """``New X``, ``TypeOf x Is Y``, ``AddressOf f``, ``a!b``, or a refused module constant: read, but never converted."""

    word: str
    operand: Expr


# --- Statements ---


@dataclass(frozen=True)
class Stmt(Node):
    line: int


Block = tuple[Stmt, ...]


@dataclass(frozen=True)
class Comment(Stmt):
    text: str
    is_trailing: bool = False  # stands behind a statement, on the same line


@dataclass(frozen=True)
class Assign(Stmt):
    target: Expr
    value: Expr
    is_set: bool = False


@dataclass(frozen=True)
class CallStmt(Stmt):
    target: Expr
    args: tuple[Expr, ...]


@dataclass(frozen=True)
class Variable(Node):
    name: str
    type: str | None  # lower case; None when the declaration names none
    bounds: tuple[Expr, ...] | None = None  # None: not an array; (): Dim a()
    value: Expr | None = None  # Const only


@dataclass(frozen=True)
class Declare(Stmt):
    word: str  # "dim", "static", "const", "redim" or "redim preserve"
    variables: tuple[Variable, ...]


@dataclass(frozen=True)
class Branch(Node):
    line: int
    test: Expr
    body: Block


@dataclass(frozen=True)
class If(Stmt):
    branches: tuple[Branch, ...]
    otherwise: Block | None


@dataclass(frozen=True)
class Case(Node):
    line: int
    tests: tuple[Expr, ...] | None  # None: Case Else
    body: Block


@dataclass(frozen=True)
class Select(Stmt):
    subject: Expr
    cases: tuple[Case, ...]


@dataclass(frozen=True)
class For(Stmt):
    counter: Expr
    start: Expr
    end: Expr
    step: Expr | None
    body: Block


@dataclass(frozen=True)
class ForEach(Stmt):
    variable: Expr
    items: Expr
    body: Block


@dataclass(frozen=True)
class LoopTest(Node):
    word: str  # "while" or "until"
    test: Expr


@dataclass(frozen=True)
class Do(Stmt):
    before: LoopTest | None
    after: LoopTest | None
    body: Block
    # While … Wend. Exit Do inside it leaves the Do around it: SbiParser::While opens no block
    # (basic/source/comp/loops.cxx), so SbiParser::Exit (basic/source/comp/parser.cxx) finds the Do.
    is_while: bool = False


@dataclass(frozen=True)
class With(Stmt):
    subject: Expr
    body: Block


@dataclass(frozen=True)
class Exit(Stmt):
    word: str  # "for", "do", "function", "sub" or "property"


@dataclass(frozen=True)
class Label(Stmt):
    name: str


@dataclass(frozen=True)
class GoTo(Stmt):
    label: str


@dataclass(frozen=True)
class OnError(Stmt):
    action: str  # "next" for Resume Next, "0" to switch off, or a label


@dataclass(frozen=True)
class OtherStmt(Stmt):
    """A statement that is read but never converted: file access, ``GoSub``, ``Resume``, ``Stop``."""

    word: str


# --- Procedures and modules ---


@dataclass(frozen=True)
class SyntaxProblem:
    line: int
    word: str  # the text the parser stopped at


@dataclass(frozen=True)
class Parameter:
    name: str
    type: str | None
    is_array: bool = False
    by_value: bool = False
    optional: bool = False
    is_rest: bool = False  # ParamArray
    default: Expr | None = None


@dataclass
class Procedure:
    kind: str  # "function", "sub" or "property"
    name: str
    line: int
    is_static: bool = False
    is_private: bool = False  # only code in its own module can call it
    params: tuple[Parameter, ...] = ()
    type: str | None = None
    returns_array: bool = False
    body: Block = ()
    problem: SyntaxProblem | None = None  # set when a line could not be read; the body is then empty


@dataclass
class Module:
    name: str
    compare_text: bool = False  # Option Compare Text
    lower_bound: int = 0  # Option Base
    def_type: str = ""  # DefInt and the like: a type for every name that starts with some letter
    constants: dict[str, Variable] = field(default_factory=dict)  # by key()
    private: set[str] = field(default_factory=set)  # key()s of the constants that other modules do not see
    variables: set[str] = field(default_factory=set)  # key()s of module variables
    dll_functions: set[str] = field(default_factory=set)  # key()s of Declare names
    procedures: list[Procedure] = field(default_factory=list)


def children(node: Node) -> Iterator[Node]:
    """The nodes directly inside *node*, in source order."""

    def nodes_in(value: Any) -> Iterator[Node]:
        if isinstance(value, Node):
            yield value
        elif isinstance(value, tuple):
            for item in value:
                yield from nodes_in(item)

    for value in vars(node).values():
        yield from nodes_in(value)


def walk(*nodes: Node) -> Iterator[Node]:
    """Every node in *nodes*, parents first, in source order."""
    for node in nodes:
        yield node
        yield from walk(*children(node))


def statements(block: Block) -> Iterator[Stmt]:
    """Every statement in *block* and in the blocks inside it."""

    def inside(node: Node) -> Iterator[Stmt]:
        if isinstance(node, Stmt):
            yield node
        if not isinstance(node, Expr):
            for child in children(node):
                yield from inside(child)

    for statement in block:
        yield from inside(statement)


def expressions(statement: Stmt) -> Iterator[Expr]:
    """The expressions of *statement* itself, without those of the statements inside it."""

    def outside_blocks(node: Node) -> Iterator[Expr]:
        for child in children(node):
            if isinstance(child, Expr):
                yield child
            elif not isinstance(child, Stmt):
                yield from outside_blocks(child)

    return outside_blocks(statement)
