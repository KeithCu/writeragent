# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""How values move through a VBA function: which paths end in an answer, and what is read before it is set."""

from __future__ import annotations

from dataclasses import dataclass, replace
import itertools
from typing import TYPE_CHECKING

from plugin.calc.vba_import.nodes import Assign, Block, Call, Comment, Declare, Do, Exit, Expr, For, ForEach, If, Name, Select, Stmt, expressions, key, statements, walk
from plugin.calc.vba_import.parser import split_type_suffix

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator


@dataclass(frozen=True)
class Return(Stmt):
    """``F = value`` where the function ends right after it; None returns what F holds when it was never set."""

    value: Expr | None


def variable_key(node: Expr) -> str | None:
    """The ``key`` of a plain variable name, without its type mark; None for any other expression."""
    return key(split_type_suffix(node.name)[0]) if isinstance(node, Name) else None


def assigned_name(statement: Stmt) -> str | None:
    """The variable that *statement* sets as a whole."""
    if isinstance(statement, Assign):
        return variable_key(statement.target)
    if isinstance(statement, For):
        return variable_key(statement.counter)
    return variable_key(statement.variable) if isinstance(statement, ForEach) else None


def changed_names(body: Block) -> set[str]:
    """Every variable that is set, as a whole or in one of its elements."""
    changed = set()
    for statement in statements(body):
        target = statement.target if isinstance(statement, Assign) else None
        names = names_in(target) if target is not None else []
        name = assigned_name(statement) or (names[0] if names else None)
        if name is not None:
            changed.add(name)
    return changed


def read_expressions(statement: Stmt) -> Iterator[Expr]:
    """The expressions *statement* reads; a variable that it sets is not one of them."""
    skip = None
    if assigned_name(statement) is not None:
        skip = statement.target if isinstance(statement, Assign) else statement.counter if isinstance(statement, For) else statement.variable if isinstance(statement, ForEach) else None
    for expression in expressions(statement):
        if expression is not skip:
            yield expression


def names_in(*nodes: Expr) -> list[str]:
    return [name for node in walk(*nodes) if isinstance(node, Expr) and (name := variable_key(node))]


def _names_read(function: str, *nodes: Expr) -> list[str]:
    """The names in *nodes*, without *function* where it calls itself."""
    names = names_in(*nodes)
    for node in walk(*nodes):
        if isinstance(node, Call) and variable_key(node.target) == function:
            names.remove(function)
    return names


# --- Answers ---


class _KeepsResult(Exception):
    """The function goes on after an answer is set, so a variable has to hold it."""


def _ends(block: Block) -> bool:
    """True when nothing after *block* can run."""
    last = next((s for s in reversed(block) if not isinstance(s, Comment)), None)
    if isinstance(last, (Return, Exit)):
        return True
    if isinstance(last, If):
        return last.otherwise is not None and _ends(last.otherwise) and all(_ends(branch.body) for branch in last.branches)
    if isinstance(last, Select):
        return any(case.tests is None for case in last.cases) and all(_ends(case.body) for case in last.cases)
    return False


def with_returns(body: Block, function: str) -> Block | None:
    """*body* with ``Return`` for every ``F = x`` that ends the function.

    None when some path sets the answer and goes on, or reads it back.
    """
    for statement in statements(body):
        if function in _names_read(function, *read_expressions(statement)):
            return None

    def convert(block: Block, is_last: bool) -> Block:
        """*is_last*: the function ends after *block*."""
        out: list[Stmt] = []
        for index, statement in enumerate(block):
            following = [s for s in block[index + 1 :] if not isinstance(s, Comment)]
            leaves_next = bool(following) and following[0] == Exit(following[0].line, "function")
            ends_here = leaves_next or (is_last and not following)
            if isinstance(statement, Exit) and statement.word == "function":
                return (*out, Return(statement.line, None))
            if isinstance(statement, Assign) and assigned_name(statement) == function and not statement.is_set:
                if not ends_here:
                    raise _KeepsResult
                return (*out, Return(statement.line, statement.value), *itertools.takewhile(lambda s: isinstance(s, Comment), block[index + 1 :]))
            if isinstance(statement, If):
                branches = tuple(replace(b, body=convert(b.body, ends_here)) for b in statement.branches)
                statement = replace(statement, branches=branches, otherwise=None if statement.otherwise is None else convert(statement.otherwise, ends_here))
            elif isinstance(statement, Select):
                statement = replace(statement, cases=tuple(replace(c, body=convert(c.body, ends_here)) for c in statement.cases))
            elif isinstance(statement, (For, ForEach, Do)):
                statement = replace(statement, body=convert(statement.body, False))
            out.append(statement)
        return tuple(out)

    try:
        converted = convert(body, True)
    except _KeepsResult:
        return None
    return converted if _ends(converted) else (*converted, Return(0, None))


# --- Variables that are read before they are set ---


def read_before_set(body: Block, known: set[str], function: str, keeps_result: bool) -> list[str]:
    """The names that some path reads before it sets them, in the order they are met.

    *known* are the names that have a value from the start. With *keeps_result* a variable holds the
    answer of *function*: the end of the function and ``Exit Function`` read it.
    """
    found: list[str] = []

    def read(expressions_read: Iterable[Expr], have: frozenset[str]) -> None:
        note(_names_read(function, *expressions_read), have)

    def note(names: list[str], have: frozenset[str]) -> None:
        found.extend(name for name in dict.fromkeys(names) if name not in have and name not in found)

    def merge(before: frozenset[str], ends: list[tuple[Block, frozenset[str]]]) -> frozenset[str]:
        """What is set after the branches in *ends*, without those that leave the function or the loop."""
        reached = [names for block, names in ends if not _ends(block)]
        return frozenset.intersection(*reached) if reached else before

    def run(block: Block, have: frozenset[str]) -> frozenset[str]:
        for statement in block:
            if isinstance(statement, If):
                ends = []
                for branch in statement.branches:
                    read([branch.test], have)
                    ends.append((branch.body, run(branch.body, have)))
                ends.append((statement.otherwise or (), run(statement.otherwise or (), have)))
                have = merge(have, ends)
            elif isinstance(statement, Select):
                read(expressions(statement), have)
                ends = [(case.body, run(case.body, have)) for case in statement.cases]
                if all(case.tests is not None for case in statement.cases):
                    ends.append(((), have))
                have = merge(have, ends)
            elif isinstance(statement, Do):
                if statement.before is not None:
                    read([statement.before.test], have)
                inside = run(statement.body, have)
                if statement.after is not None:
                    read([statement.after.test], inside)
                    if not any(isinstance(s, Exit) for s in statements(statement.body)):
                        have = inside
            else:
                read(read_expressions(statement), have)
                if isinstance(statement, Exit) and statement.word == "function" and keeps_result:
                    note([function], have)
                if isinstance(statement, Declare) and statement.word.startswith("redim"):
                    names = [key(variable.name) for variable in statement.variables]
                    if statement.word == "redim preserve":
                        note(names, have)
                    have |= set(names)
                name = assigned_name(statement)
                if isinstance(statement, (For, ForEach)):
                    run(statement.body, have | {name} if name else have)
                elif name is not None:
                    have |= {name}
        return have

    at_end = run(body, frozenset(known))
    if keeps_result and not _ends(body):
        note([function], at_end)
    return found


# --- Loops ---


def blocks_in(statement: Stmt) -> tuple[Block, ...]:
    """The blocks directly inside *statement*."""
    if isinstance(statement, If):
        return (*(branch.body for branch in statement.branches), statement.otherwise or ())
    if isinstance(statement, Select):
        return tuple(case.body for case in statement.cases)
    return (statement.body,) if isinstance(statement, (For, ForEach, Do)) else ()


def loop_problems(body: Block, function: str) -> Iterator[tuple[int, str]]:
    """(line, word) of what a Python ``for`` would do in another way."""
    for loop in statements(body):
        counter = assigned_name(loop) if isinstance(loop, (For, ForEach)) else None
        if counter == function:  # the answer is what the counter holds after the loop
            yield loop.line, f"{counter} after its loop"
        if counter is None or not isinstance(loop, For):
            continue
        for inner in statements(loop.body):
            if assigned_name(inner) == counter:
                yield inner.line, f"{counter} changes inside its loop"
    counters = {name for s in statements(body) if isinstance(s, (For, ForEach)) and (name := assigned_name(s))}

    def outside(block: Block, inside: frozenset[str]) -> Iterator[tuple[int, str]]:
        for statement in block:
            within = inside | {assigned_name(statement) or ""} if isinstance(statement, (For, ForEach)) else inside
            for name in names_in(*read_expressions(statement)):
                if name in counters - inside:
                    yield statement.line, f"{name} after its loop"
            for inner in blocks_in(statement):
                yield from outside(inner, within)

    yield from outside(body, frozenset())

    def exits(block: Block, innermost: str) -> Iterator[tuple[int, str]]:
        for statement in block:
            if isinstance(statement, Exit) and statement.word in ("for", "do") and statement.word != innermost:
                yield statement.line, f"Exit {statement.word.title()} from an inner loop"
            loop = "for" if isinstance(statement, (For, ForEach)) else ("while" if statement.is_while else "do") if isinstance(statement, Do) else innermost
            for inner in blocks_in(statement):
                yield from exits(inner, loop)

    yield from exits(body, "")
