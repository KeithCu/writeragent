# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Range arguments that are only read for their values.

VBA writes the value of a cell in many ways: ``rng(i)``, ``rng.Cells(i, 1)``, ``rng.Cells(i, 1).Value``,
``rng.Item(i)``, and just ``rng`` for a range of one cell. They all become one kind of node here, `Cell`,
so that the translator needs to know only that. What is left as it was is something else, and is refused.
"""

from __future__ import annotations

from dataclasses import fields, replace
from typing import TYPE_CHECKING, Any, TypeVar, cast

from plugin.calc.vba_import.flow import variable_key
from plugin.calc.vba_import.nodes import Assign, Call, Cell, Expr, ForEach, Member, Name, Node, Size, Variable, key, statements, walk
from plugin.calc.vba_import.scope import function_name

if TYPE_CHECKING:
    from plugin.calc.vba_import.nodes import Procedure
    from plugin.calc.vba_import.scope import Project

RANGE_TYPES = ("range", "excel.range", "object")
MAY_BE_RANGE = (None, "variant", *RANGE_TYPES)
_VALUE = ("value", "value2")

N = TypeVar("N", bound=Node)


def _member(node: Expr, *names: str) -> Expr | None:
    """What stands before ``.Value`` and the like."""
    return node.base if isinstance(node, Member) and key(node.name) in names else None


def range_parameters(project: Project) -> dict[str, set[str]]:
    """For every function, the ``key`` of each parameter that takes a range.

    That is one that the function reads like ``x(1)``, ``x.Rows`` or ``For Each c In x``, or passes to
    such a parameter. One that is only read as ``x`` or ``x.Value`` takes a single cell.
    """
    ranges: dict[str, set[str]] = {}
    may_be = {name: {key(p.name) for p in procedure.params if p.type in MAY_BE_RANGE and not p.is_array and not p.is_rest} for name, (procedure, _module) in project.functions.items()}
    for name, (procedure, _module) in project.functions.items():
        read = {variable_key(s.items) for s in statements(procedure.body) if isinstance(s, ForEach)}
        for node in walk(*procedure.body):
            if isinstance(node, Call):
                read.add(variable_key(node.target))
            elif isinstance(node, Member) and node.base is not None and key(node.name) not in _VALUE:
                read.add(variable_key(node.base))
        ranges[name] = may_be[name] & read
    changed = True
    while changed:
        changed = False
        for name, (procedure, module) in project.functions.items():
            for node in walk(*procedure.body):
                callee = function_name(node.target) if isinstance(node, Call) else None
                if not isinstance(node, Call) or callee is None or not project.sees(callee, module):
                    continue
                for argument, parameter in zip(node.args, project.functions[callee][0].params, strict=False):
                    if (passed := variable_key(argument)) in may_be[name] - ranges[name] and key(parameter.name) in ranges[callee]:
                        ranges[name].add(str(passed))
                        changed = True
    return ranges


class _Reader:
    """Rewrites one function."""

    ranges: set[str]
    cells: set[str]
    objects: set[str]

    def __init__(self, procedure: Procedure, ranges: set[str]) -> None:
        self.ranges = ranges
        # Names that stand for one value, where c and c.Value are the same: a parameter for one cell, and c in For Each c In rng.
        self.cells = {key(p.name) for p in procedure.params if p.type in MAY_BE_RANGE} - ranges
        self.objects = {name for s in statements(procedure.body) if isinstance(s, ForEach) and self.whole(s.items) and (name := variable_key(s.variable))}
        self.cells |= self.objects

    def whole(self, node: Expr | None) -> Name | None:
        """The parameter, where *node* is all of it: ``rng`` or ``rng.Cells``."""
        if isinstance(node, Name) and variable_key(node) in self.ranges:
            return node
        inner = _member(node, "cells") if node else None
        return self.whole(inner) if inner else None

    def read(self, node: Expr) -> Expr | None:
        """The `Cell`, `Size` or variable that *node* reads; None for anything else."""
        if (name := self.whole(node)) is not None:
            return Cell(name, (), is_range=True)
        if (inner := _member(node, *_VALUE)) is not None:
            found = self.read(inner)
            return inner if variable_key(inner) in self.cells else replace(found, is_range=False) if isinstance(found, Cell) else None
        if isinstance(node, Call) and (name := self.whole(node.target) or self.whole(_member(node.target, "item"))) is not None:
            return Cell(name, tuple(self.rewritten(argument) for argument in node.args))
        if (inner := _member(node, "count")) is not None:
            for what in ("rows", "columns"):
                if (name := self.whole(_member(inner, what))) is not None:
                    return Size(name, what)
            if (name := self.whole(inner)) is not None:
                return Size(name, "count")
        return None

    def written(self, target: Expr) -> Name | None:
        """The range that ``c.Value = 1`` changes, or ``c = 1`` for a name that VBA knows as an object."""
        inner = _member(target, *_VALUE)
        name = inner or target
        return name if isinstance(name, Name) and (variable_key(name) in self.objects or (inner and variable_key(name) in self.cells)) else None

    def rewritten(self, node: N) -> N:
        if isinstance(node, Expr) and (found := self.read(node)) is not None:
            return cast("N", found)
        if isinstance(node, ForEach) and (name := self.whole(node.items)) is not None:
            return cast("N", replace(node, items=name, body=self.changed(node.body)))
        if isinstance(node, Assign) and (name := self.written(node.target)) is not None:
            return cast("N", replace(node, target=Cell(name, ())))
        if isinstance(node, Variable) and key(node.name) in self.cells and node.type in RANGE_TYPES:
            return cast("N", replace(node, type=None))
        return cast("N", replace(cast("Any", node), **{f.name: self.changed(getattr(node, f.name)) for f in fields(cast("Any", node))}))

    def changed(self, value: Any) -> Any:
        if isinstance(value, Node):
            return self.rewritten(value)
        return tuple(self.changed(item) for item in value) if isinstance(value, tuple) else value


def with_cells(procedure: Procedure, ranges: set[str]) -> Procedure:
    """*procedure* with a `Cell` for every value that it reads from one of its *ranges*."""
    params = tuple(replace(p, type=None) if p.type in RANGE_TYPES else p for p in procedure.params)
    return replace(procedure, params=params, body=_Reader(procedure, ranges).changed(procedure.body))
