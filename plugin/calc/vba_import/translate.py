# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Translates VBA functions that take values and return one into readable Python.

Arguments are converted once, on the first lines. After that the body uses plain operators, and a
helper from plugin/scripting/vba.py only where Python would quietly give another answer. What cannot
be translated for certain is refused, with the line and the word. The rules are in
docs/calc/vba-functions-to-python.md, "Generated Python" and "Where VBA and Python differ quietly".
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from itertools import groupby
import json
import re
from typing import TYPE_CHECKING, NamedTuple, final

from plugin.calc.spreadsheet_import.input_names import free_name
from plugin.calc.vba_import.flow import Return, assigned_name, changed_names, loop_problems, names_in, read_before_set, read_expressions, variable_key, with_returns
from plugin.calc.vba_import.kinds import BUILTINS, CONSTANTS, CONVERSIONS, DECLARED, EMPTY_VALUE, NUMBERS, TYPED_RESULTS, Kind
from plugin.calc.vba_import.nodes import (
    Assign,
    Binary,
    Call,
    CaseIs,
    Cell,
    Comment,
    DateLiteral,
    Declare,
    Do,
    Exit,
    Expr,
    For,
    ForEach,
    If,
    LoopTest,
    Member,
    Name,
    NamedArg,
    Number,
    ObjectExpr,
    Omitted,
    OnError,
    Procedure,
    Select,
    Size,
    Span,
    Text,
    Unary,
    key,
    statements,
    walk,
)
from plugin.calc.vba_import.parser import split_type_suffix
from plugin.calc.vba_import.ranges import MAY_BE_RANGE, RANGE_TYPES, range_parameters, with_cells
from plugin.calc.vba_import.scope import Blocker, Reason, blockers, function_name
from plugin.scripting import vba

if TYPE_CHECKING:
    from collections.abc import Sequence

    from plugin.calc.vba_import.nodes import Block, Module, Stmt, Variable
    from plugin.calc.vba_import.scope import Project


class Refused(Exception):
    """The function holds something that is not translated; the message is the word to show."""


# How tightly a piece of Python binds, to know when it needs brackets.
_CONDITIONAL, _OR, _AND, _NOT, _COMPARE, _ADD, _MULTIPLY, _NEGATE, _POWER, _ATOM = range(10)


class Code(NamedTuple):
    text: str
    level: int = _ATOM

    def at(self, level: int) -> str:
        """The text, in brackets when it binds less tightly than *level*."""
        return self.text if self.level >= level else f"({self.text})"


@dataclass(frozen=True)
class TranslatedFunction:
    name: str  # in Python
    code: str
    constants: tuple[str, ...]  # the lines that define the module constants it uses
    calls: tuple[str, ...]  # key()s of the functions it calls
    arguments: tuple[Kind, ...]  # how it uses each one
    required: int  # how many of them a cell must give


_COMPARISONS = {"=": "==", "<>": "!=", "<": "<", ">": ">", "<=": "<=", ">=": ">="}
_KEEP_KIND = ("abs", "fix", "int")  # a date stays a date, and a Single a Single
_WRITTEN_OTHERWISE = frozenset({Kind.DATE, Kind.SINGLE})  # as text these are not what their number is as text
_CASE = " case"  # stands for the subject of a Select; no VBA name has a blank


def python_name(name: str) -> str:
    """``TaxBand`` is ``tax_band``."""
    words = name if name.isupper() else re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name)
    words = re.sub("__+", "_", words).lower()
    return free_name(words)


def _whole_literal(expression: Expr | None) -> int | None:
    if isinstance(expression, Unary) and expression.op == "-":
        inner = _whole_literal(expression.operand)
        return None if inner is None else -inner
    if isinstance(expression, Number) and re.fullmatch(r"\d+[%&]?", expression.text):
        return int(expression.text.rstrip("%&"))
    return None


def _merged(kinds: set[Kind | None]) -> Kind | None:
    """The kind of a value that can be any of *kinds*; None when nothing is known yet."""
    known = kinds - {None}
    if len(known) <= 1:
        return next(iter(known), None)
    if known <= NUMBERS:
        return Kind.DATE if Kind.DATE in known else Kind.NUMBER
    return Kind.ANY


def _word(node: Expr) -> str:
    """The first name in *node*, to show what a refusal is about."""
    names = [part.name for part in walk(node) if isinstance(part, (Name, Member))]
    return (names[0] if names else "a value") + ("()" if isinstance(node, Call) else "")


def _plus(text: str, step: int) -> str:
    """*text* + *step*, with ``n - 1`` + 1 written as ``n``."""
    if re.fullmatch(r"-?\d+", text):
        return str(int(text) + step)
    match = re.fullmatch(r"(\w+) ([-+]) (\d+)", text)
    if match is not None:
        step += int(match[3]) if match[2] == "+" else -int(match[3])
        text = match[1]
    return f"{text} {'+' if step > 0 else '-'} {abs(step)}" if step else text


def _case_values(select: Select) -> list[Expr]:
    """Every value that the cases of *select* compare its subject with."""
    tests = [test for case in select.cases for test in case.tests or ()]
    return [part for test in tests for part in ((test.low, test.high) if isinstance(test, Span) else (test.value,) if isinstance(test, CaseIs) else (test,))]


@final
class _Function:
    """One function: first what is known about its names, then its Python."""

    def __init__(self, translator: Translator, module: Module, procedure: Procedure) -> None:
        self.ranges = translator.ranges.get(key(procedure.name), set())
        procedure = with_cells(procedure, self.ranges)
        self.translator = translator
        self.module = module
        self.procedure = procedure
        self.cells = {variable_key(s.variable) for s in statements(procedure.body) if isinstance(s, ForEach) and variable_key(s.items) in self.ranges}
        self.me = key(procedure.name)
        self.line = procedure.line
        self.constants: dict[str, str] = {}  # key(): the line that defines it
        self.calls: dict[str, None] = {}
        self.params = {key(p.name): p for p in procedure.params}
        self.declared: dict[str, str | None] = {}
        self.kinds: dict[str, Kind | None] = {}
        self.elements: dict[str, Kind] = {}  # of the arrays
        self.held: dict[str, set[Kind]] = {}  # every kind that a variable without a type can hold
        self.names: dict[str, str] = {}  # in Python
        self.spelled: dict[str, str] = {}  # in the VBA source
        self.sources: dict[str, list[Expr]] = {}  # what each variable is set to
        self.items: dict[str, list[Expr]] = {}  # what the elements of each array are set to
        self.strict: set[str] = set()  # numbers for which text is refused
        self.split_arrays: set[str] = set()  # untyped variables that only hold a String array from Split
        self.before_empty: dict[str, set[Kind]] = {}  # what each variable held before Empty was added
        self.positive: set[str] = set()  # loop counters that are 1 or more, inside their loop
        self.local_constants: dict[str, Variable] = {}
        self.writes_numbers = False  # as text, here or in a function that it calls
        project = translator.project
        self.called = {python_name(project.functions[name][0].name) for s in statements(procedure.body) for name in names_in(*read_expressions(s)) if project.sees(name, module)}
        self.collect_names()
        returning = with_returns(procedure.body, self.me)
        self.keeps_result = returning is None  # a variable holds the answer
        self.body = procedure.body if returning is None else returning
        self.fixed_arrays = [variable for s in statements(self.body) if isinstance(s, Declare) and s.word == "dim" for variable in s.variables if variable.bounds]
        known = {*self.params, *(key(array.name) for array in self.fixed_arrays)}
        self.unset = read_before_set(self.body, known, self.me, self.keeps_result)  # read on some path before they are set
        self.find_kinds()
        # Whether a caller in VBA could see Empty where a cell, and the Python, has 0.
        # For can_be_empty, every use in a caller except calculating is refused.
        no_answer = self.me in self.unset or any(isinstance(s, Return) and s.value is None for s in statements(self.body))
        self.can_be_empty = self.is_untyped(self.me) and (no_answer or Kind.ANY in self.held.get(self.me, ()))
        # For zero_for_empty, the answer's kind is known, so only writing it as text or passing it as text/Variant is refused.
        copied_unset = any(self.is_untyped(name) and self.me in self.copies(name) for name in self.unset if name in self.names)
        copied_empty = any(self.empty_callee(s.value) is not None for s in statements(self.procedure.body) if isinstance(s, Assign) and assigned_name(s) == self.me)
        self.zero_for_empty = self.is_untyped(self.me) and (copied_unset or copied_empty)

    # --- Names and kinds ---

    def declare(self, name: str, declared: str | None, *, is_array: bool = False) -> None:
        """Give *name* a type and a Python name."""
        if declared not in DECLARED:
            raise Refused(f"{name} As {str(declared).title()}")
        variable = key(name)
        kind = DECLARED[declared].kind
        self.declared[variable] = declared
        self.kinds[variable] = Kind.ARRAY if is_array else kind
        if is_array:
            self.elements[variable] = kind
        self.spelled.setdefault(variable, name)
        if variable not in self.names:
            python = "result" if variable == self.me else python_name(name)
            while python in self.names.values() or python in self.called:
                python += "_"
            self.names[variable] = python

    def is_untyped(self, name: str) -> bool:
        return self.declared[name] in (None, "variant")

    def collect_names(self) -> None:
        procedure = self.procedure
        for parameter in procedure.params:
            if parameter.is_array or parameter.is_rest:
                raise Refused(f"{parameter.name}()")
            is_range = key(parameter.name) in self.ranges
            if parameter.optional and (is_range or (parameter.type in (None, "variant") and parameter.default is None)):
                raise Refused(f"Optional {parameter.name}")
            self.declare(parameter.name, parameter.type)
            if is_range:
                self.kinds[key(parameter.name)] = Kind.RANGE
        self.declare(procedure.name, procedure.type)
        for statement in statements(procedure.body):
            self.line = statement.line
            if isinstance(statement, Declare):
                self.collect_declared(statement)
            name = assigned_name(statement)
            if name is None:
                if isinstance(statement, Assign) and isinstance(statement.target, Call) and (array := function_name(statement.target.target)):
                    self.items.setdefault(array, []).append(statement.value)
                continue
            target = statement.target if isinstance(statement, Assign) else statement.counter if isinstance(statement, For) else statement.variable if isinstance(statement, ForEach) else None
            if name not in self.names and isinstance(target, Name):
                self.declare(*split_type_suffix(target.name))
            if isinstance(statement, Assign):
                self.sources.setdefault(name, []).append(statement.value)
            elif isinstance(statement, For):
                self.sources.setdefault(name, []).extend([statement.start, *([statement.step] if statement.step else [])])
            elif isinstance(statement, ForEach):
                self.sources.setdefault(name, []).append(Call(Name("array item"), (statement.items,)))

    def collect_declared(self, statement: Declare) -> None:
        for variable in statement.variables:
            name = key(variable.name)
            if statement.word == "const":
                self.local_constants[name] = variable
            elif statement.word == "dim" or name not in self.names:
                self.declare(variable.name, variable.type, is_array=variable.bounds is not None)
            elif self.kinds[name] is Kind.ANY and name not in self.params and name != self.me:  # Dim a: ReDim a(5)
                self.declare(variable.name, variable.type, is_array=True)

    def find_kinds(self) -> None:
        """Find out what the variables without a type hold, from what they are set to."""
        unknown = [name for name in self.sources if self.kinds.get(name) is Kind.ANY and name not in self.params]
        self.split_arrays = self.find_split_arrays(unknown)
        self.settle(unknown)
        self.kinds.update({name: self.parameter_kind(name) for name in self.params if self.kinds[name] is Kind.ANY})
        self.settle(unknown)
        # Before it is set, a variable without a type is Empty. That counts and tests like 0, but is "" as text.
        empty = [name for name in unknown if name in self.unset and self.shows_empty(name)]
        if empty:
            self.before_empty = self.held
            self.settle([name for name in unknown if name not in empty], dict.fromkeys(empty, Kind.ANY))

    def find_split_arrays(self, unknown: list[str]) -> set[str]:
        """Untyped variables that only ever hold a String array from ``Split``: VBA stores ``v(0) = 5`` as ``"5"``."""
        candidates = {name for name in unknown if name != self.me}
        found: set[str] = set()

        def is_split(node: Expr) -> bool:
            if isinstance(node, Call) and function_name(node.target) == "split":
                return True
            if isinstance(node, Call) and function_name(node.target) == "iif" and len(node.args) == 3:
                return is_split(node.args[1]) and is_split(node.args[2])
            return variable_key(node) in found

        changed = True
        while changed:
            changed = False
            for name in candidates - found:
                if all(is_split(source) for source in self.sources[name]):
                    found.add(name)
                    changed = True
        return found

    def copies(self, start: str) -> set[str]:
        """*start* and every untyped variable that gets its value directly from it."""
        found = {start}
        changed = True
        while changed:
            changed = False
            for statement in statements(self.procedure.body):
                if isinstance(statement, Assign) and (target := assigned_name(statement)) is not None:
                    if target not in found and self.is_untyped(target) and variable_key(statement.value) in found:
                        found.add(target)
                        changed = True
        return found

    def is_text_or_empty(self, node: Expr) -> bool:
        """Whether *node* is an untyped variable that only ever holds text or Empty."""
        name = variable_key(node)
        return name is not None and self.before_empty.get(name) == {Kind.TEXT}

    def shows_empty(self, name: str) -> bool:
        kind = self.kinds[name]
        reached = self.copies(name)
        uses = {use for copy in reached for use in self.uses(copy)}
        if self.me in reached and kind in (Kind.TEXT, Kind.FLAG):
            return True  # a cell shows 0 for Empty
        if kind is Kind.TEXT:
            return not uses <= {"text"}  # vba.number("") is an error, whereas Empty counts as 0
        return kind in (*NUMBERS, Kind.FLAG) and not uses <= {"number", "either"}

    def settle(self, unknown: list[str], fixed: dict[str, Kind | None] | None = None) -> None:
        """Work out what the *unknown* names hold. What is found is only added to, so that this ends."""
        self.kinds.update(dict.fromkeys(unknown) | (fixed or {}))
        self.held = {name: set() for name in unknown} | {name: self.before_empty[name] | {Kind.ANY} for name in fixed or ()}
        for name in unknown:
            self.elements.pop(name, None)
        changed = True
        while changed:
            changed = False
            for name in unknown:
                held = self.held[name].union(*(self.possible(source) for source in self.sources[name]))
                if held != self.held[name]:
                    self.held[name] = held
                    self.kinds[name] = _merged({*held})
                    changed = True
                if self.kinds[name] is Kind.ARRAY:
                    if name in self.split_arrays:
                        element: Kind | None = Kind.TEXT
                    else:
                        items = [self.element_kind(source) for source in self.sources[name]] + [self.kind(item) for item in self.items.get(name, ())]
                        element = _merged({*items, self.elements.get(name)})
                    changed = changed or element is not self.elements.get(name)
                    if element is not None:
                        self.elements[name] = element
        for name in unknown:
            self.kinds[name] = self.kinds[name] or Kind.ANY
            self.elements.setdefault(name, Kind.ANY)

    def possible(self, node: Expr) -> set[Kind]:
        """Every kind that *node* can have; `kind` gives the one that covers them."""
        name = function_name(node.target) if isinstance(node, Call) else names_in(node)[0] if isinstance(node, Name) else None
        if name in self.held and self.kinds[name] is not Kind.ARRAY:
            return self.held[name]
        if isinstance(node, Call) and name == "iif" and len(node.args) == 3:
            return self.possible(node.args[1]) | self.possible(node.args[2])
        callee = self.translator.prepared(name) if self.translator.project.sees(name, self.module) and name not in self.names else None
        if callee is not None and callee.me in callee.held:
            return callee.held[callee.me]
        kind = self.kind(node)
        found = set() if kind is None else {kind}
        operands = node.args[:1] if isinstance(node, Call) and name in _KEEP_KIND else (node.operand,) if isinstance(node, Unary) else (node.left, node.right) if isinstance(node, Binary) and node.op in ("+", "-", "*", "/") else ()
        for held in map(self.possible, operands):
            if len(held) > 1:  # -v, v + 1 and Int(v) are dates when v holds one
                found |= held & _WRITTEN_OTHERWISE
        return found

    def is_variant(self, node: Expr) -> bool:
        """Whether VBA sees a Variant here: two of them compare by what they hold, a number before any text."""
        if isinstance(node, Cell):
            return True
        if isinstance(node, Name):
            (name,) = names_in(node)
            return self.is_untyped(name) if name in self.names else self.translator.project.sees(name, self.module) and self.is_variant(Call(node, ()))
        if isinstance(node, Unary):
            return self.is_variant(node.operand)
        if isinstance(node, Binary):
            return self.is_variant(node.left) or self.is_variant(node.right)
        if not isinstance(node, Call):
            return False
        called = function_name(node.target)
        if called in self.names and called != self.me:
            return self.is_untyped(called)
        if self.translator.project.sees(called, self.module):
            return self.translator.project.functions[called][0].type in (None, "variant")
        if called is None:  # Split(s)(0) is a String
            return not (isinstance(node.target, Call) and function_name(node.target.target) == "split")
        return called not in CONVERSIONS and called not in TYPED_RESULTS and not (isinstance(node.target, Name) and node.target.name.endswith("$"))

    def parameter_kind(self, name: str) -> Kind:
        """How the body uses a parameter without a type: only as a number, only as text, or both.

        A number that is also compared with, or added to, something of unknown type must not be text,
        because VBA would then compare or join the texts.
        """
        uses = list(self.uses(name))
        kinds = set(uses)
        if len(uses) < sum(names_in(*read_expressions(s)).count(name) for s in statements(self.procedure.body)):
            return Kind.ANY  # stands somewhere that uses() does not know
        if name in self.sources:
            kinds |= {"number" if self.kind(source) in NUMBERS else "text" if self.kind(source) is Kind.TEXT else "other" for source in self.sources[name]}
        if "number" in kinds and kinds <= {"number", "either"}:
            if "either" in kinds:
                self.strict.add(name)
            return Kind.NUMBER
        return Kind.TEXT if kinds == {"text"} else Kind.ANY

    def used_as(self, name: str) -> Kind:
        """The kind of a parameter, for the cells that call the function."""
        kind = self.kinds[name] or Kind.ANY
        # A date is a number here, but VBA writes it as a date.
        if kind is Kind.RANGE:
            return kind if self.writes_numbers else Kind.NUMBER_RANGE
        return Kind.ANY if kind is Kind.NUMBER and self.is_untyped(name) and self.writes_numbers else kind

    def uses(self, name: str) -> list[str]:
        """"number", "text", "either" or "other" for each place that reads the parameter *name*."""
        found: list[str] = []

        def use(node: Expr | None, kind: Kind | None) -> None:
            if isinstance(node, Name) and names_in(node) == [name]:
                found.append("number" if kind in NUMBERS else "text" if kind is Kind.TEXT else "either" if kind is Kind.ANY or kind is None else "other")

        for node in walk(*self.procedure.body):
            if isinstance(node, Binary):
                for side, other in ((node.left, node.right), (node.right, node.left)):
                    if node.op in ("-", "*", "/", "\\", "mod", "^"):
                        use(side, Kind.NUMBER)
                    elif node.op in ("&", "like"):
                        use(side, Kind.TEXT)
                    elif node.op == "+":  # 7 + "a" is an error, so + does not make a number text
                        use(side, Kind.FLAG if self.kind(other) is Kind.TEXT else self.kind(other))
                    elif node.op in _COMPARISONS:
                        use(side, self.compared_kind(other))
                    else:
                        use(side, Kind.FLAG)
            elif isinstance(node, Unary):
                use(node.operand, Kind.NUMBER if node.op == "-" else Kind.FLAG)
            elif isinstance(node, Call):
                for index, argument in enumerate(node.args):
                    use(argument, self.argument_kind(node, index))
            elif isinstance(node, Assign):
                target = names_in(node.target)[:1]
                kind = self.kinds.get(target[0]) if target and isinstance(node.target, Name) else Kind.FLAG
                use(node.value, kind if kind in NUMBERS or kind is Kind.TEXT or target == [self.me] else Kind.FLAG)
            elif isinstance(node, For):
                for bound in (node.start, node.end, node.step):
                    use(bound, Kind.NUMBER)
            elif isinstance(node, Select):
                values = _case_values(node)
                if isinstance(node.subject, Name) and names_in(node.subject) == [name]:
                    compared = {self.compared_kind(part) for part in values}
                    use(node.subject, _merged(compared) if compared == {Kind.TEXT} or compared <= NUMBERS | {Kind.ANY, None} else Kind.FLAG)
                for value in values:
                    use(value, self.compared_kind(node.subject))
        return found

    def compared_kind(self, other: Expr) -> Kind | None:
        """What a comparison with *other* makes of a value without a type."""
        kind = self.kind(other)
        if other == Text(""):
            return Kind.FLAG  # asks for a blank, which a number or a text would hide
        if self.is_variant(other):
            return Kind.FLAG if kind is Kind.TEXT else Kind.ANY if kind in NUMBERS else kind
        return kind

    def argument_kind(self, call: Call, index: int) -> Kind | None:
        """The kind that a function wants for one of its arguments; FLAG when any value may matter."""
        name = function_name(call.target)
        if name is None or name in CONVERSIONS:
            return Kind.FLAG
        if self.kinds.get(name) is Kind.ARRAY:
            return Kind.NUMBER
        if self.translator.project.sees(name, self.module):
            callee = self.translator.prepared(name)
            if callee is None or index >= len(callee.procedure.params):
                return Kind.FLAG
            parameter = key(callee.procedure.params[index].name)
            kind = callee.kinds[parameter]
            return Kind.FLAG if parameter in callee.strict or kind is Kind.ANY else kind
        builtin = BUILTINS.get(name)
        if name == "instr" and builtin is not None and len(call.args) == 2:
            index += 1
        if builtin is None or index >= len(builtin.args):
            return Kind.FLAG
        return builtin.args[index] if builtin.args[index] is not Kind.ANY else Kind.FLAG

    def kind(self, node: Expr) -> Kind | None:
        """What *node* gives; None while a variable in it is not settled."""
        if isinstance(node, Number):
            if node.text[-1] == "!":
                return Kind.SINGLE
            return Kind.WHOLE if node.text[0] == "&" or _whole_literal(node) is not None else Kind.NUMBER
        if isinstance(node, Text):
            return Kind.TEXT
        if isinstance(node, DateLiteral):
            return Kind.DATE
        if isinstance(node, Unary):
            if node.op == "not":
                return Kind.FLAG
            inner = self.kind(node.operand)
            return inner if inner in NUMBERS or inner is None else Kind.NUMBER
        if isinstance(node, Name):
            return self.name_kind(node)
        if isinstance(node, Binary):
            return self.binary_kind(node)
        if isinstance(node, Call):
            return self.call_kind(node)
        return Kind.WHOLE if isinstance(node, Size) else Kind.ANY

    def name_kind(self, node: Name) -> Kind | None:
        (name,) = names_in(node)
        if name in self.kinds:
            return self.kinds[name]
        if name in CONSTANTS:
            return CONSTANTS[name][0]
        if (found := self.constant(name)) is not None:
            constant, scope = found
            if constant.value is not None:
                return DECLARED[constant.type].kind if constant.type in DECLARED and constant.type else scope.kind(constant.value)
        return self.call_kind(Call(node, ()))

    def constant(self, name: str) -> tuple[Variable, _Function] | None:
        """The constant *name* of this function or of the project, and what its value sees."""
        if name in self.local_constants:
            return self.local_constants[name], self
        found = self.translator.project.constant(name, self.module)
        return None if found is None else (found[0], self.translator.outside(found[1]))

    def binary_kind(self, node: Binary) -> Kind | None:
        if node.op == "&":
            return Kind.TEXT
        if node.op in ("\\", "mod"):
            return Kind.WHOLE
        if node.op == "^":
            return Kind.NUMBER
        if node.op not in ("+", "-", "*", "/"):
            return Kind.FLAG
        left, right = self.kind(node.left), self.kind(node.right)
        kinds = {left, right}
        if None in kinds:
            return next(iter(kinds - {None}), None)
        if node.op == "+" and kinds == {Kind.TEXT}:
            return Kind.TEXT
        if node.op == "+" and Kind.ANY in kinds and not kinds & NUMBERS:
            return Kind.ANY
        if Kind.DATE in kinds:
            return Kind.DATE if node.op == "+" or (node.op == "-" and right is not Kind.DATE) else Kind.NUMBER
        if Kind.SINGLE in kinds and all(kind in (Kind.SINGLE, Kind.FLAG) or self.is_integer(side) for kind, side in ((left, node.left), (right, node.right))):
            return Kind.SINGLE
        return Kind.WHOLE if kinds == {Kind.WHOLE} and node.op != "/" else Kind.NUMBER

    def is_integer(self, node: Expr) -> bool:
        """Whether VBA has *node* as an Integer: with a Single that gives a Single, and a Long gives a Double."""
        literal = _whole_literal(node)
        if literal is not None:
            return abs(literal) < 0x8000 and "&" not in repr(node)
        if isinstance(node, Unary):
            return node.op == "-" and self.is_integer(node.operand)
        if isinstance(node, Binary):
            return node.op in ("+", "-", "*", "\\", "mod") and self.is_integer(node.left) and self.is_integer(node.right)
        name = names_in(node)[0] if isinstance(node, Name) else function_name(node.target) if isinstance(node, Call) else None
        if name in self.declared:
            return self.declared[name] in ("integer", "byte")
        if isinstance(node, Name) and (found := self.constant(names_in(node)[0])) is not None:
            constant, scope = found
            return constant.type in ("integer", "byte") or (constant.type is None and constant.value is not None and scope.is_integer(constant.value))
        return name in ("cbyte", "cint", "day", "hour", "minute", "month", "second", "weekday", "year")

    def call_kind(self, node: Call) -> Kind | None:
        name = function_name(node.target)
        if name == "array item":
            return self.element_kind(node.args[0])
        if name is None:
            return self.element_kind(node.target) if isinstance(node.target, Call) else Kind.ANY
        if self.kinds.get(name) is Kind.ARRAY:
            return self.elements.get(name)
        if self.translator.project.sees(name, self.module):
            callee = self.translator.prepared(name)
            if callee is None:  # it is being worked out now: the function calls itself
                return DECLARED[self.procedure.type].kind if name == self.me and self.procedure.type else Kind.ANY if name != self.me else None
            return callee.kinds[callee.me]
        if name in CONVERSIONS:
            return DECLARED[CONVERSIONS[name]].kind
        if name == "iif" and len(node.args) == 3:
            return _merged({self.kind(node.args[1]), self.kind(node.args[2])})
        if name == "array":
            return Kind.ARRAY
        if name == "isempty":
            return Kind.FLAG
        if name in ("strconv", "strcomp"):
            return Kind.TEXT if name == "strconv" else Kind.WHOLE
        if name in _KEEP_KIND and node.args and (kind := self.kind(node.args[0])) in _WRITTEN_OTHERWISE:
            return kind
        return BUILTINS[name].result if name in BUILTINS else Kind.ANY

    def element_kind(self, node: Expr) -> Kind | None:
        if isinstance(node, Name):
            return self.elements.get(names_in(node)[0], Kind.ANY)
        if isinstance(node, Call) and function_name(node.target) == "split":
            return Kind.TEXT
        if isinstance(node, Call) and function_name(node.target) == "array":
            return _merged({self.kind(item) for item in node.args})
        return Kind.ANY

    # --- Expressions ---

    def code(self, node: Expr) -> Code:
        if isinstance(node, Number):
            return self.number_code(node)
        if isinstance(node, Text):
            return Code(json.dumps(node.value, ensure_ascii=False))  # JSON and Python write text the same way
        if isinstance(node, DateLiteral):
            match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", node.text)  # month first, on any system
            month, day, year = map(int, match.groups()) if match else (0, 0, 0)
            if not 1 <= month <= 12 or not 1 <= day <= calendar.monthrange(year, month)[1]:
                raise Refused(f"#{node.text}#")
            return Code(f"vba.dateserial({year}, {month}, {day})")
        if isinstance(node, Name):
            return self.name_code(node)
        if isinstance(node, Unary):
            if node.op == "-":
                return Code("-" + self.number(node.operand).at(_NEGATE), _NEGATE)
            operand = self.code(node.operand)
            if self.kind(node.operand) is not Kind.FLAG:
                raise Refused("Not")
            if operand.text.endswith(" is None") and operand.level == _COMPARE:
                return Code(operand.text.removesuffix(" is None") + " is not None", _COMPARE)
            return Code("not " + operand.at(_NOT), _NOT)
        if isinstance(node, Binary):
            code = self.binary_code(node)
            return Code(f"vba.single({code.text})") if self.kind(node) is Kind.SINGLE else code
        if isinstance(node, Call):
            return self.call_code(node)
        if isinstance(node, Cell):
            return self.cell_code(node)
        if isinstance(node, Size):
            return Code(f"{self.code(node.range).text}.{node.what}")
        if isinstance(node, Omitted):
            raise Refused("omitted argument")
        if isinstance(node, NamedArg):
            raise Refused(node.name + ":=")
        raise Refused(node.name if isinstance(node, Member) else node.word if isinstance(node, ObjectExpr) else "To")

    def cell_code(self, node: Cell) -> Code:
        name = self.code(node.range).text
        if any(self.kind(argument) is Kind.TEXT for argument in node.args) or len(node.args) > 2:  # Cells(1, "B")
            raise Refused(f"{node.range.name}()")
        return Code(f"{name}.cell({', '.join(self.code(argument).text for argument in node.args)})" if node.args else f"{name}.value")

    def number_code(self, node: Number) -> Code:
        text = node.text
        if text[0] == "&":
            digits = text[2:].rstrip("&%^")
            value = int(digits, 16 if text[1] in "hH" else 8)
            if value >= 0x8000:  # &HFFFF is -1, and &HFFFF& is 65535
                raise Refused(text)
            return Code(str(value))
        if text[-1] == "@":
            raise Refused(text)
        is_single = text[-1] == "!"
        text = text.rstrip("%&!#^").lower().replace("d", "e")
        mantissa, e, exponent = text.partition("e")
        mantissa = ("0" if mantissa.startswith(".") else "") + mantissa + ("0" if mantissa.endswith(".") else "")
        code = str(int(text)) if text.isdigit() else mantissa + e + exponent
        return Code(f"vba.single({code})" if is_single and vba.single(float(code)) != float(code) else code)

    def name_code(self, node: Name) -> Code:
        (name,) = names_in(node)
        if name in self.names:
            return Code(self.names[name])
        if name in self.local_constants:
            return Code(python_name(self.local_constants[name].name).upper())
        if name in CONSTANTS:
            return Code(CONSTANTS[name][1])
        found = self.translator.project.constant(name, self.module)
        if found is not None:
            constant, module = found
            scope = self.translator.outside(module)  # a name in its value is never one of this function
            line = scope.constant_line(constant)
            for needed, its_line in {**scope.constants, name: line}.items():
                if self.constants.setdefault(needed, its_line) != its_line:
                    raise Refused(f"two constants {needed}")
            return Code(python_name(constant.name).upper())
        if self.translator.project.sees(name, self.module):
            return self.call_code(Call(node, ()))
        raise Refused(node.name)

    def constant_line(self, constant: Variable) -> str:
        assert constant.value is not None  # the parser gives every constant one
        if constant.type not in DECLARED:
            raise Refused(f"{constant.name} As {str(constant.type).title()}")
        return f"{python_name(constant.name).upper()} = {self.converted(constant.type, constant.value).text}"

    def counted(self, node: Expr) -> Code:
        """The code of *node* where it is made a number: Empty and the 0 that a called function gives for it are the same there."""
        call = Call(node, ()) if isinstance(node, Name) and names_in(node)[0] not in CONSTANTS and self.constant(names_in(node)[0]) is None else node
        name = function_name(call.target) if isinstance(call, Call) else None
        if (
            isinstance(call, Call)
            and name is not None
            and self.translator.project.sees(name, self.module)
            and (name not in self.names or (name == self.me and call is node and self.kinds.get(name) is not Kind.ARRAY))
        ):
            return self.user_call(name, call.args, counts=True)
        return self.code(node)

    def number(self, node: Expr, *, counts: bool = True) -> Code:
        """*node* as something to calculate with."""
        code = self.counted(node) if counts else self.code(node)
        if self.kind(node) in NUMBERS:
            return code
        if self.kind(node) is Kind.ARRAY:
            raise Refused(_word(node))
        return Code(f"vba.number({code.text})")

    def whole(self, node: Expr) -> Code:
        code = self.counted(node)
        return code if self.kind(node) is Kind.WHOLE else Code(f"vba.long({code.text})")

    def empty_callee(self, node: Expr, seen: set[str] | None = None) -> str | None:
        """The VBA name of a called function whose answer may be 0 where VBA has Empty."""
        if isinstance(node, Call) and function_name(node.target) == "iif" and len(node.args) == 3:
            return self.empty_callee(node.args[1], seen) or self.empty_callee(node.args[2], seen)
        if isinstance(node, Name) and (name := variable_key(node)) is not None and name in self.names:
            visited = seen if seen is not None else set()
            if name in visited or not self.is_untyped(name):
                return None
            visited.add(name)
            return next((found for s in statements(self.procedure.body) if isinstance(s, Assign) and assigned_name(s) == name and (found := self.empty_callee(s.value, visited))), None)
        name = function_name(node.target) if isinstance(node, Call) else variable_key(node)
        if (name not in self.names or name == self.me) and self.translator.project.sees(name, self.module):
            callee = self.translator.prepared(name)
            return callee.procedure.name if callee is not None and callee.zero_for_empty else None
        return None

    def refuse_empty(self, node: Expr) -> None:
        """Refuse *node* when it carries a callee whose 0 stands for VBA's Empty."""
        if (empty := self.empty_callee(node)) is not None:
            raise Refused(f"{empty}, which can end without an answer")

    def text(self, node: Expr) -> Code:
        kind = self.kind(node)
        code = self.code(node)
        if kind is Kind.TEXT:
            return code
        # A date is written in the form of the user's region, and a Single with 7 digits.
        if kind in (Kind.DATE, Kind.ARRAY) or (kind is not Kind.SINGLE and self.possible(node) & _WRITTEN_OTHERWISE):
            raise Refused(f"{_word(node)} as text")
        self.refuse_empty(node)
        if _whole_literal(node) is not None:
            return Code(f'"{code.text}"')
        self.writes_numbers |= not self.is_text_or_empty(node)
        if kind is Kind.WHOLE:
            return Code(f"str({code.text})")
        return Code(f"vba.text({code.text}, 7)" if kind is Kind.SINGLE else f"vba.text({code.text})")

    def condition(self, node: Expr) -> Code:
        """*node* as a test: any number but 0 is true."""
        kind = self.kind(node)
        if kind is Kind.FLAG:
            return self.code(node)
        if kind in NUMBERS:
            return Code(self.counted(node).at(_ADD) + " != 0", _COMPARE)
        return Code(f"vba.boolean({self.counted(node).text})")

    def as_kind(self, node: Expr, kind: Kind) -> Code:
        """*node* as an argument of the given kind."""
        if kind is Kind.WHOLE:
            return self.whole(node)
        if kind is Kind.TEXT:
            return self.text(node)
        if kind is Kind.ARRAY and self.kind(node) is not Kind.ARRAY:
            raise Refused(_word(node))
        if kind is Kind.DATE and self.kind(node) not in NUMBERS:
            return Code(f"vba.date({self.counted(node).text})")
        return self.number(node) if kind in NUMBERS else self.code(node)

    def binary_code(self, node: Binary) -> Code:
        op, left, right = node.op, node.left, node.right
        if op == "&":
            return Code(f"{self.text(left).at(_ADD)} + {self.text(right).at(_MULTIPLY)}", _ADD)
        if op == "+":
            kinds = {self.kind(left), self.kind(right)}
            if kinds == {Kind.TEXT}:
                return Code(f"{self.code(left).at(_ADD)} + {self.code(right).at(_MULTIPLY)}", _ADD)
            # Empty + "5" is "5" and 0 + "5" is 5, so a zero-for-empty callee cannot stand beside text or an untyped value.
            for side, other in ((left, right), (right, left)):
                if self.kind(other) in (Kind.TEXT, Kind.ANY):
                    self.refuse_empty(side)
            if not kinds & NUMBERS:
                return Code(f"vba.add({self.code(left).text}, {self.code(right).text})")
        if op in ("+", "-", "*", "/"):
            # Singles are rounded once, at the end; a can_be_empty callee counts as 0 with + only beside a number.
            first, second = (
                self.binary_code(s) if isinstance(s, Binary) and self.kind(s) is Kind.SINGLE and self.kind(node) is Kind.SINGLE else self.number(s, counts=op != "+" or self.kind(other) in NUMBERS)
                for s, other in ((left, right), (right, left))
            )
            if op in ("+", "-"):
                return Code(f"{first.at(_ADD)} {op} {second.at(_MULTIPLY)}", _ADD)
            return Code(f"{first.at(_MULTIPLY)} {op} {second.at(_NEGATE)}", _MULTIPLY)
        if op in ("\\", "mod"):
            if names_in(left)[:1] and isinstance(left, Name) and names_in(left)[0] in self.positive and (_whole_literal(right) or 0) > 0:
                return Code(f"{self.code(left).text} {'%' if op == 'mod' else '//'} {self.code(right).text}", _MULTIPLY)
            return Code(f"vba.{'mod' if op == 'mod' else 'idiv'}({self.counted(left).text}, {self.counted(right).text})")
        if op == "^":
            if _whole_literal(right) is not None or (_whole_literal(left) or 0) > 0:
                return Code(f"{self.number(left).at(_ATOM)} ** {self.number(right).at(_NEGATE)}", _POWER)
            return Code(f"vba.power({self.counted(left).text}, {self.counted(right).text})")
        if op == "like":
            return Code(f"vba.like({self.text(left).text}, {self.text(right).text})")
        if op in _COMPARISONS:
            return self.comparison(op, left, right)
        first, second = self.code(left), self.code(right)
        if self.kind(left) is not Kind.FLAG or self.kind(right) is not Kind.FLAG or op not in ("and", "or", "xor"):
            raise Refused(op.title())  # And, Or and Xor work on the bits of numbers
        if op == "xor":
            return Code(f"{first.at(_ADD)} != {second.at(_ADD)}", _COMPARE)
        level = _AND if op == "and" else _OR
        return Code(f"{first.at(level)} {op} {second.at(level + 1)}", level)

    def comparison(self, op: str, left: Expr, right: Expr) -> Code:
        left_kind, right_kind = self.kind(left), self.kind(right)
        python = _COMPARISONS[op]
        for side, other in ((left, right), (right, left)):
            if self.kind(side) is Kind.ANY and other == Text("") and op in ("=", "<>"):
                return Code(f'{self.code(side).at(_ADD)} {"in" if op == "=" else "not in"} (None, "")', _COMPARE)
            if self.kind(side) is Kind.FLAG and other in (Name("True"), Name("False")) and op == "=":
                return self.code(side) if other == Name("True") else Code("not " + self.code(side).at(_NOT), _NOT)
        kinds = {left_kind, right_kind}
        if kinds <= NUMBERS:
            sides = [self.code(left).at(_ADD), self.code(right).at(_ADD)]
            if kinds == {Kind.SINGLE, Kind.NUMBER}:  # VBA rounds the Double to a Single first
                position = 0 if left_kind is Kind.NUMBER else 1
                sides[position] = f"vba.single({sides[position]})"
            return Code(f"{sides[0]} {python} {sides[1]}", _COMPARE)
        if Kind.ARRAY in kinds or (Kind.DATE in kinds and Kind.TEXT in kinds):
            raise Refused(op)
        if kinds == {Kind.ANY, Kind.FLAG} and Name("False") not in (left, right):  # a cell with TRUE arrives as 1
            raise Refused(f"{_word(left)} {op} {_word(right)}")
        if kinds == {Kind.TEXT} or kinds == {Kind.FLAG} and op in ("=", "<>"):
            return Code(f"{self.code(left).at(_ADD)} {python} {self.code(right).at(_ADD)}", _COMPARE)
        if any(self.is_text_or_empty(a) and self.kind(b) is Kind.DATE for a, b in ((left, right), (right, left))):
            raise Refused(op)
        # MS-VBAL Relational Operators: a typed Single with a String, Empty, or Variant rounds the other side to Single.
        if any(self.kind(a) is Kind.SINGLE and not self.is_variant(a) and self.kind(b) in (Kind.ANY, Kind.TEXT) for a, b in ((left, right), (right, left))):
            sides = [self.code(s).at(_ADD) if self.kind(s) is Kind.SINGLE else f"vba.single({self.code(s).text})" for s in (left, right)]
            return Code(f"{sides[0]} {python} {sides[1]}", _COMPARE)
        if any(self.is_text_or_empty(a) and self.kind(b) in NUMBERS and not self.is_variant(b) for a, b in ((left, right), (right, left))):
            return Code(f"{self.number(left).at(_ADD)} {python} {self.number(right).at(_ADD)}", _COMPARE)
        both_variant = self.is_variant(left) and self.is_variant(right)
        typed_text = Kind.TEXT in kinds and not self.is_variant(left if left_kind is Kind.TEXT else right)
        if typed_text and self.is_variant(right if left_kind is Kind.TEXT else left):  # a String makes the other side text
            return Code(f"{self.text(left).at(_ADD)} {python} {self.text(right).at(_ADD)}", _COMPARE)
        if Kind.ANY in kinds or (Kind.TEXT in kinds and both_variant):
            return Code(f"vba.compare({self.code(left).text}, {self.code(right).text}) {python} 0", _COMPARE)
        return Code(f"{self.number(left).at(_ADD)} {python} {self.number(right).at(_ADD)}", _COMPARE)

    def call_code(self, node: Call) -> Code:
        name = function_name(node.target)
        args = node.args
        if name is None and isinstance(node.target, Call) and self.kind(node.target) is Kind.ARRAY and len(args) == 1:  # Split(s, ",")(0)
            return Code(f"{self.code(node.target).text}[{self.code(args[0]).text}]")
        if name is None:
            raise Refused(node.target.name if isinstance(node.target, Member) else "()")
        if self.kinds.get(name) is Kind.ARRAY:
            return Code(self.element(name, args))
        if name in self.names and name != self.me:
            raise Refused(f"{self.spelled[name]}()")
        if self.translator.project.sees(name, self.module):
            return self.user_call(name, args)
        if name in CONVERSIONS and len(args) == 1:
            return self.converted(CONVERSIONS[name], args[0])
        if name == "iif" and len(args) == 3:
            return Code(f"{self.code(args[1]).at(_OR)} if {self.condition(args[0]).at(_OR)} else {self.code(args[2]).text}", _CONDITIONAL)
        if name == "isempty" and len(args) == 1 and (isinstance(args[0], Cell) or variable_key(args[0]) in self.cells):
            return Code(f"{self.code(args[0]).at(_ADD)} is None", _COMPARE)
        if name == "array" and self.module.lower_bound == 0:
            if self.element_kind(node) is Kind.ANY:
                self.check_elements(args)
            return Code(f"vba.Array([{', '.join(self.code(item).text for item in args)}])")
        if name == "strcomp" and len(args) == 2:
            return Code(f"vba.compare({self.text(args[0]).text}, {self.text(args[1]).text})")
        if name == "strconv" and len(args) == 2:
            method = {"1": "vba.upper({})", "2": "vba.lower({})", "3": "vba.proper({})"}.get(self.code(args[1]).text)
            if method is not None:
                return Code(method.format(self.text(args[0]).text))
        return self.builtin_call(name, args)

    def builtin_call(self, name: str, args: tuple[Expr, ...]) -> Code:
        builtin = BUILTINS.get(name)
        if name == "round" and len(args) == 2 and _whole_literal(args[1]) == 0:
            args = args[:1]
        if name == "instr" and len(args) == 2:
            args = (Number("1"), *args)
        if builtin is None or not builtin.required <= len(args) <= len(builtin.args):
            raise Refused(f"{name.title()}()")
        if name in ("chr", "chrw") and (code := _whole_literal(args[0])) is not None and 0 <= code < 128:
            return self.code(Text(chr(code)))
        if name == "isnumeric" and self.possible(args[0]) & {Kind.DATE, Kind.ARRAY}:  # False in VBA
            raise Refused(f"IsNumeric({_word(args[0])})")
        if name == "application.max" and (word := next((_word(a) for a in args if self.kind(a) not in NUMBERS or self.may_be_blank(a)), None)) is not None:
            raise Refused(f"Max({word})")
        if name == "len" and self.kind(args[0]) in NUMBERS | {Kind.FLAG}:  # the size of the variable in memory
            raise Refused("Len of a number or a logical value")
        if name == "join" and self.element_kind(args[0]) in _WRITTEN_OTHERWISE:
            raise Refused(f"{_word(args[0])} as text")
        # To IsNumeric, a date is no number.
        self.writes_numbers |= name == "isnumeric" or (name == "join" and self.element_kind(args[0]) is not Kind.TEXT)
        short = self.slice(name, args)
        if short is not None:
            return short
        if name == "replace" and len(args) == 3 and isinstance(args[1], Text) and args[1].value:
            return Code(f"{self.text(args[0]).at(_ATOM)}.replace({self.text(args[1]).text}, {self.text(args[2]).text})")
        # Excel's Max does not count a blank, so 0 is not the same as Empty there.
        codes = [self.code(argument) if name == "application.max" else self.as_kind(argument, kind) for argument, kind in zip(args, builtin.args, strict=False)]
        first = codes[0].at(_ATOM) if builtin.python.startswith("{0}") else codes[0].text
        parts = {"{0}": first, "{all}": ", ".join(code.text for code in codes)}
        return Code(re.sub(r"\{(?:0|all)\}", lambda part: parts[part.group()], builtin.python))

    def may_be_blank(self, node: Expr) -> bool:
        """Whether *node* may be a cell or have no value yet. Excel's Max does not count a cell that is blank or has a text."""
        name = variable_key(node)
        if name in self.params:
            return self.params[name].type in MAY_BE_RANGE
        return isinstance(node, Cell) or name in self.cells or (name in self.unset and name in self.names and self.is_untyped(name))  # unset also has constants and functions

    def slice(self, name: str, args: tuple[Expr, ...]) -> Code | None:
        """``Left`` and ``Mid`` as a slice, where the position is known to be 1 or more."""
        length = _whole_literal(args[-1])
        if name == "left" and length is not None and length >= 0:
            return Code(f"{self.text(args[0]).at(_ATOM)}[:{length}]")
        if name != "mid":
            return None
        start = _whole_literal(args[1])
        if len(args) == 3 and (length is None or length < 0):
            return None
        if start == 1 and len(args) == 2:
            return self.text(args[0])
        if start is not None and start >= 1:
            end = "" if len(args) == 2 else str(start - 1 + (length or 0))
            return Code(f"{self.text(args[0]).at(_ATOM)}[{start - 1 or ''}:{end}]")
        if isinstance(args[1], Name) and names_in(args[1])[0] in self.positive:
            counter = self.code(args[1]).text
            end = "" if len(args) == 2 else _plus(counter, (length or 0) - 1)
            return Code(f"{self.text(args[0]).at(_ATOM)}[{counter} - 1:{end}]")
        return None

    def user_call(self, name: str, args: tuple[Expr, ...], *, counts: bool = False) -> Code:
        callee = self.translator.project.functions[name][0]
        if len(args) > len(callee.params):
            raise Refused(callee.name + "()")
        changed = changed_names(callee.body)
        prepared = self if name == self.me else self.translator.prepared(name)
        for argument, parameter in zip(args, callee.params, strict=False):
            # An element of an array is one too.
            variable = argument.target if isinstance(argument, Call) else argument.range if isinstance(argument, Cell) and argument.is_range else argument
            is_own = isinstance(variable, Name) and names_in(variable)[0] in self.names.keys() - ({self.me} if isinstance(argument, Call) else set())  # F(1) calls F again
            if not parameter.by_value and key(parameter.name) in changed and is_own:
                raise Refused(f"{callee.name}, which changes {parameter.name}")
            # The text of a date or a Single is not that of its number, and the function called does not know which one it gets.
            if parameter.type in (None, "variant", "string") and self.possible(argument) & _WRITTEN_OTHERWISE:
                raise Refused(f"{_word(argument)} for {callee.name}")
            if prepared is not None and prepared.kinds[key(parameter.name)] in (Kind.TEXT, Kind.ANY):
                self.refuse_empty(argument)
            if parameter.type in (None, "variant", "string", *RANGE_TYPES):
                self.writes_numbers |= self.kind(argument) is Kind.NUMBER or (bool(self.ranges) and self.kind(argument) is Kind.ANY)
        if prepared is not None and prepared.can_be_empty and not counts:
            raise Refused(f"{callee.name}, which can end without an answer")
        self.calls[name] = None
        takes_range = [key(parameter.name) in self.translator.ranges[name] for parameter in callee.params]
        codes = [self.range_code(argument) if is_range else self.code(argument) for argument, is_range in zip(args, takes_range, strict=False)]
        return Code(f"{python_name(callee.name)}({', '.join(code.text for code in codes)})")

    def range_code(self, node: Expr) -> Code:
        """*node* for a function that takes a range."""
        if not isinstance(node, Cell) or not node.is_range:
            raise Refused(f"{_word(node)} as a range")
        return self.code(node.range)

    def element(self, name: str, args: tuple[Expr, ...]) -> str:
        if len(args) != 1:
            raise Refused(f"{self.spelled[name]}({', '.join('…' for _arg in args)})")
        return f"{self.names[name]}[{self.code(args[0]).text}]"

    def check_elements(self, items: tuple[Expr, ...]) -> None:
        """Refuse a date or a Single in an array that holds other values too: an element does not tell which one it is."""
        for item in items:
            if self.possible(item) & _WRITTEN_OTHERWISE:
                raise Refused(f"{_word(item)} in an array")

    # --- Statements ---

    def converted(self, declared: str | None, node: Expr) -> Code:
        """*node* as VBA stores it in a variable of the type *declared*."""
        kind = self.kind(node)
        wanted, helper = DECLARED[declared]
        literal = _whole_literal(node)
        if wanted is Kind.ANY or (wanted is kind and kind in (Kind.WHOLE, Kind.FLAG, Kind.SINGLE)):
            # The 0 that a called function gives for Empty is not False, in a cell or as text.
            return self.code(node) if wanted in (Kind.ANY, Kind.FLAG) else self.counted(node)
        if wanted is Kind.TEXT:
            return self.text(node)
        if wanted is Kind.FLAG and kind in NUMBERS:
            return self.condition(node)
        if wanted is Kind.NUMBER or (wanted is Kind.DATE and kind in NUMBERS) or (wanted is Kind.SINGLE and literal is not None and abs(literal) <= 2**24):
            return self.number(node)
        return Code(f"vba.{helper}({self.counted(node).text})")

    def assignment(self, statement: Assign) -> str:
        if statement.is_set:
            raise Refused("Set")
        target = statement.target
        name = assigned_name(statement)
        if name is not None:
            if self.kinds[name] is Kind.ARRAY:
                if self.kind(statement.value) is not Kind.ARRAY:
                    raise Refused(self.spelled[name])
                if self.elements[name] is Kind.ANY and self.element_kind(statement.value) in _WRITTEN_OTHERWISE:
                    raise Refused(f"{_word(statement.value)} in {self.spelled[name]}")
                is_new = isinstance(statement.value, Call) and function_name(statement.value.target) != "iif"
                return f"{self.names[name]} = {self.code(statement.value).text if is_new else self.code(statement.value).at(_ATOM) + '.copy()'}"
            if self.kind(statement.value) is Kind.ARRAY:
                raise Refused(self.spelled[name])
            return f"{self.names[name]} = {self.converted(self.declared[name], statement.value).text}"
        array = function_name(target.target) if isinstance(target, Call) else None
        if not isinstance(target, Call) or array is None or self.kinds.get(array) is not Kind.ARRAY:
            raise Refused(f"{_word(target)} is changed" if isinstance(target, Cell) else "Mid statement" if array in ("mid", "midb") else target.name if isinstance(target, Member) else f"{array}()")
        if self.elements[array] is Kind.ANY:
            self.check_elements((statement.value,))
        declared = "string" if array in self.split_arrays else self.declared[array]
        return f"{self.element(array, target.args)} = {self.converted(declared, statement.value).text}"

    def lines(self, block: Block) -> list[str]:
        lines: list[str] = []
        for statement in block:
            if isinstance(statement, Comment) and statement.is_trailing and lines and "#" not in lines[-1]:
                lines[-1] += f"  # {statement.text}"
            else:
                lines += self.statement(statement)
        return lines

    def block(self, block: Block) -> list[str]:
        """The lines of an indented block."""
        lines = self.lines(block)
        if all(line.lstrip().startswith("#") for line in lines):
            lines.append("pass")
        return ["    " + line for line in lines]

    def statement(self, statement: Stmt) -> list[str]:
        self.line = statement.line or self.line
        if isinstance(statement, Comment):
            return [f"# {statement.text}".rstrip()]
        if isinstance(statement, Assign):
            return [self.assignment(statement)]
        if isinstance(statement, Return):
            return ["return " + self.answer(statement)]
        if isinstance(statement, If):
            return self.if_lines(statement)
        if isinstance(statement, Select):
            return self.select_lines(statement)
        if isinstance(statement, For):
            return self.for_lines(statement)
        if isinstance(statement, ForEach):
            if self.kind(statement.items) not in (Kind.ARRAY, Kind.RANGE):
                raise Refused("For Each")
            return [f"for {self.code(statement.variable).text} in {self.code(statement.items).text}:", *self.block(statement.body)]
        if isinstance(statement, Do):
            return self.do_lines(statement)
        if isinstance(statement, Exit):
            if statement.word not in ("for", "do", "function"):
                raise Refused(f"Exit {statement.word.title()}")
            return ["break" if statement.word != "function" else "return " + self.held_answer()]
        if isinstance(statement, Declare):
            return self.redim_lines(statement) if statement.word.startswith("redim") else []
        if isinstance(statement, OnError) and statement.action == "0":
            return []
        raise Refused({"OnError": "On Error GoTo", "CallStmt": "Call"}.get(type(statement).__name__, type(statement).__name__))

    def answer(self, statement: Return) -> str:
        if statement.value is not None:
            if self.kind(statement.value) is Kind.ARRAY:
                raise Refused("Array")
            code = self.converted(self.procedure.type, statement.value).text
            return code if self.kinds[self.me] is not Kind.ANY or self.kind(statement.value) is not Kind.ANY else f"vba.result({code})"
        # Without a type the answer is Empty, which Excel shows as 0.
        return EMPTY_VALUE[DECLARED[self.procedure.type].kind] if not self.is_untyped(self.me) else "0"

    def held_answer(self) -> str:
        if self.kinds[self.me] is Kind.ARRAY:
            raise Refused("Array")
        if self.is_untyped(self.me) and self.kinds[self.me] is Kind.ANY:
            return "vba.result(result)"
        return "result"

    def if_lines(self, statement: If) -> list[str]:
        lines = []
        for index, branch in enumerate(statement.branches):
            self.line = branch.line
            lines += [f"{'elif' if index else 'if'} {self.condition(branch.test).text}:", *self.block(branch.body)]
        if statement.otherwise:
            lines += ["else:", *self.block(statement.otherwise)]
        return lines

    def select_lines(self, statement: Select) -> list[str]:
        lines: list[str] = []
        subject = statement.subject
        is_true = subject == Name("True")  # Select Case True: the first case that holds
        case_name = _CASE
        is_kept = not is_true and not isinstance(subject, Name)
        if is_kept:
            # The generated case variable hides the callee from empty_callee, so a later text comparison would not refuse it.
            if any(self.kind(value) is Kind.TEXT for value in _case_values(statement)):
                self.refuse_empty(subject)
            while case_name in self.names:  # a Select inside another one
                case_name += "_"
            python = "case"
            while python in self.names.values():
                python += "_"
            lines.append(f"{python} = {self.code(subject).text}")
            self.kinds[case_name], self.declared[case_name] = self.kind(subject), "variant" if self.is_variant(subject) else "of the subject"
            self.names[case_name] = python
            subject = Name(case_name)
        word = "if"
        for case in statement.cases:
            self.line = case.line
            if case.tests is None:
                body = self.block(case.body)
                lines += ["else:", *body] if word == "elif" else [line[4:] for line in body]
                break
            tests = [self.condition(test) for test in case.tests] if is_true else self.case_tests(subject, case.tests)
            lines += [f"{word} {tests[0].text if len(tests) == 1 else ' or '.join(test.at(_AND) for test in tests)}:", *self.block(case.body)]
            word = "elif"
        if is_kept:
            del self.names[case_name]
        return lines

    def case_tests(self, subject: Expr, tests: tuple[Expr, ...]) -> list[Code]:
        """The tests of one Case, in their order: VBA does not calculate those after the first that holds."""
        codes = []
        for is_plain, group in groupby(tests, lambda test: not isinstance(test, (Span, CaseIs))):
            run = [*group]
            kinds = {self.kind(test) for test in (*run, subject)} if is_plain else set()
            if len(run) > 1 and all(self.cannot_fail(test) for test in run[1:]) and (kinds == {Kind.TEXT} or (kinds and kinds <= {Kind.WHOLE, Kind.NUMBER})):
                codes.append(Code(f"{self.code(subject).at(_ADD)} in ({', '.join(self.code(test).text for test in run)})", _COMPARE))
            else:
                codes += [self.case_test(subject, test) for test in run]
        return codes

    def cannot_fail(self, test: Expr) -> bool:
        """Whether *test* is a number, a text, a variable or a constant, so that calculating it early changes nothing."""
        # Case G calls the function G, and Case -s turns the text s into a number.
        return isinstance(test, (Number, Text)) or (isinstance(test, (Name, Unary)) and "(" not in self.code(test).text)

    def case_test(self, subject: Expr, test: Expr) -> Code:
        if isinstance(test, CaseIs):
            return self.comparison(test.op, subject, test.value)
        if not isinstance(test, Span):
            return self.comparison("=", subject, test)
        kinds = {self.kind(test.low), self.kind(test.high), self.kind(subject)}
        if self.kind(subject) is Kind.ANY and {self.kind(test.low), self.kind(test.high)} <= NUMBERS - {Kind.SINGLE, Kind.DATE} and not self.is_variant(test.low) and not self.is_variant(test.high):
            low, high = self.comparison(">=", subject, test.low), self.comparison("<=", subject, test.high)
            return Code(f"{low.at(_AND)} and {high.at(_AND)}", _AND)
        if self.is_text_or_empty(subject) and {self.kind(test.low), self.kind(test.high)} == {Kind.TEXT}:
            return Code(f"{self.code(test.low).at(_ADD)} <= {self.text(subject).at(_ADD)} <= {self.code(test.high).at(_ADD)}", _COMPARE)
        if not (kinds <= NUMBERS - {Kind.SINGLE} or kinds == {Kind.TEXT}):
            raise Refused("Case … To")
        return Code(f"{self.code(test.low).at(_ADD)} <= {self.code(subject).at(_ADD)} <= {self.code(test.high).at(_ADD)}", _COMPARE)

    def for_lines(self, statement: For) -> list[str]:
        (counter,) = names_in(statement.counter)
        step = 1 if statement.step is None else _whole_literal(statement.step)
        if not step:
            raise Refused("Step")
        if self.kinds[counter] in (Kind.TEXT, Kind.FLAG):
            raise Refused(f"For {self.spelled[counter]}")
        is_whole = self.declared[counter] is not None and DECLARED[self.declared[counter]].kind is Kind.WHOLE
        if not is_whole and self.kind(statement.start) is not Kind.WHOLE:
            raise Refused("For with a start that may have decimals")
        start = self.converted(self.declared[counter], statement.start).text if is_whole else self.code(statement.start).text
        if self.kind(statement.end) is Kind.WHOLE:
            end = self.counted(statement.end).at(_ADD)
        elif is_whole:
            end = f"vba.{self.declared[counter]}({self.counted(statement.end).text})"
        else:
            end = f"math.{'floor' if step > 0 else 'ceil'}({self.number(statement.end).text})"
        limits = [start, _plus(end, 1 if step > 0 else -1), *([] if step == 1 else [str(step)])]
        if limits[0] == "0" and len(limits) == 2:
            limits = limits[1:]
        is_positive = counter not in self.positive and (_whole_literal(statement.start if step > 0 else statement.end) or 0) >= 1
        if is_positive:
            self.positive.add(counter)
        lines = [f"for {self.names[counter]} in range({', '.join(limits)}):", *self.block(statement.body)]
        if is_positive:
            self.positive.discard(counter)
        return lines

    def do_lines(self, statement: Do) -> list[str]:
        if statement.after is not None:
            until = LoopTest("while" if statement.after.word == "until" else "until", statement.after.test)
            return ["while True:", *self.block(statement.body), f"    if {self.loop_condition(until)}:", "        break"]
        return [f"while {self.loop_condition(statement.before) if statement.before else 'True'}:", *self.block(statement.body)]

    def loop_condition(self, test: LoopTest) -> str:
        """The condition to go on for ``While``, turned round for ``Until``."""
        node = test.test
        if test.word == "while":
            return self.condition(node).text
        opposite = {"=": "<>", "<>": "=", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}
        if isinstance(node, Binary) and node.op in opposite:
            return self.condition(Binary(opposite[node.op], node.left, node.right)).text
        return "not " + self.condition(node).at(_NOT)

    def new_array(self, name: str, bounds: tuple[Expr, ...]) -> tuple[str, str]:
        """The bounds of an array and what its elements hold at first."""
        if len(bounds) != 1:
            raise Refused(f"{self.spelled[name]}({', '.join('…' for _bound in bounds)})")
        if self.module.lower_bound:
            raise Refused("Option Base")
        bound = bounds[0]
        low = self.whole(bound.low).text if isinstance(bound, Span) else "0"
        high = self.whole(bound.high if isinstance(bound, Span) else bound).text
        return f"{low}, {high}", EMPTY_VALUE[self.elements[name]]

    def redim_lines(self, statement: Declare) -> list[str]:
        lines = []
        for variable in statement.variables:
            name = key(variable.name)
            if self.kinds[name] is not Kind.ARRAY:
                raise Refused("ReDim")
            bounds, fill = self.new_array(name, variable.bounds or ())
            python = self.names[name]
            lines.append(f"{python} = vba.redim({python}, {bounds}, {fill})" if statement.word == "redim preserve" else f"{python} = vba.array({bounds}, {fill})")
        return lines

    # --- The whole function ---

    def translate(self) -> TranslatedFunction:
        procedure = self.procedure
        if self.module.compare_text:
            raise Refused("Option Compare Text")
        if self.module.def_type:
            raise Refused(self.module.def_type)
        for self.line, word in loop_problems(procedure.body, self.me):
            raise Refused(word)
        body = self.body

        lines: list[str] = []
        while body and isinstance(body[0], (Comment, Declare)) and not (isinstance(body[0], Declare) and body[0].word.startswith("redim")):
            lines += self.lines(body[:1])  # the comments that describe the function
            body = body[1:]
        lines += [self.door(key(parameter.name)) for parameter in procedure.params]
        for constant in self.local_constants.values():
            lines.append(self.constant_line(constant))
        for name in self.unset:
            if name in self.names:
                lines.append(f"{self.names[name]} = {EMPTY_VALUE[self.kinds[name] or Kind.ANY]}")
        for array in self.fixed_arrays:
            name = key(array.name)
            lines.append(f"{self.names[name]} = vba.array({', '.join(self.new_array(name, array.bounds or ()))})")
        lines += self.lines(body)
        if self.keeps_result:
            lines.append("return " + self.held_answer())
        constants = [python_name(constant.name).upper() for constant in self.local_constants.values()] + [line.partition(" =")[0] for line in self.constants.values()]
        if twice := next((constant for constant in constants if constants.count(constant) > 1), None):  # TaxRate and Tax_Rate
            raise Refused(f"two constants {twice}")
        name = python_name(procedure.name)
        code = "\n".join([f"def {name}({', '.join(self.signature())}):", *("    " + line for line in lines)])
        kinds = tuple(self.used_as(key(parameter.name)) for parameter in procedure.params)
        required = sum(not parameter.optional for parameter in procedure.params)
        return TranslatedFunction(name, code + "\n", tuple(self.constants.values()), tuple(self.calls), kinds, required)

    def door(self, name: str) -> str:
        """The line that converts an argument when the function starts."""
        declared = self.params[name].type
        if name in self.ranges:
            return f"{self.names[name]} = vba.cells({self.names[name]})"
        helper = DECLARED[declared].helper
        if declared in (None, "variant"):
            helper = {Kind.NUMBER: "number", Kind.TEXT: "text"}.get(self.kinds[name] or Kind.ANY, "value")
        python = self.names[name]
        return f"{python} = vba.{helper}({python}{', text=False' if name in self.strict else ''})"

    def signature(self) -> list[str]:
        parameters = []
        for parameter in self.procedure.params:
            name = key(parameter.name)
            default = ""
            if parameter.default is not None:
                default = "=" + self.code(parameter.default).text
            elif parameter.optional:
                default = "=" + EMPTY_VALUE[DECLARED[parameter.type].kind]
            parameters.append(self.names[name] + default)
        return parameters


@final
class Translator:
    """All functions of a project; each is looked at once, also when others call it."""

    def __init__(self, project: Project) -> None:
        self.project = project
        self.ranges = range_parameters(project)
        self.functions: dict[str, _Function | Refused | None] = {}  # None while it is being looked at

    def outside(self, module: Module) -> _Function:
        """What code in *module* sees outside its functions."""
        return _Function(self, module, Procedure("function", "", 0))

    def prepared(self, name: str) -> _Function | None:
        """The function with its kinds; None for one that is refused, or that is being looked at now."""
        if name not in self.functions:
            self.functions[name] = None
            procedure, module = self.project.functions[name]
            try:
                self.functions[name] = _Function(self, module, procedure)
            except Refused as refused:
                self.functions[name] = refused
        found = self.functions[name]
        return found if isinstance(found, _Function) else None


def translate(project: Project) -> dict[str, TranslatedFunction | Blocker]:
    """Every function by its ``key``: the Python, or the first thing that stops it."""
    translator = Translator(project)
    answers: dict[str, TranslatedFunction | Blocker] = {}
    for name, found in blockers(project).items():
        answers[name] = found[0] if found else _translate_one(translator, name)
    # All of them go into one script, where TaxBand and Tax_Band, or two modules' RATE, would be one name.
    taken: dict[str, str] = {}
    for name, answer in answers.items():
        if isinstance(answer, TranslatedFunction):
            defined = {answer.name: name, **{line.partition(" =")[0]: line for line in answer.constants}}
            twice = [python for python, what in defined.items() if taken.setdefault(python, what) != what]
            if twice:
                answers[name] = Blocker(project.functions[name][0].line, Reason.TWICE, twice[0])
    # A function that calls one that is refused is refused too, through any number of calls.
    changed = True
    while changed:
        changed = False
        for name, answer in answers.items():
            refused = next((c for c in answer.calls if isinstance(answers[c], Blocker)), None) if isinstance(answer, TranslatedFunction) else None
            if refused is not None:
                answers[name] = Blocker(project.functions[name][0].line, Reason.CALLS, project.functions[refused][0].name)
                changed = True
    return answers


def _translate_one(translator: Translator, name: str) -> TranslatedFunction | Blocker:
    procedure, module = translator.project.functions[name]
    function: _Function | None = None
    try:
        function = translator.prepared(name) or _Function(translator, module, procedure)
        return function.translate()
    except Refused as refused:
        return Blocker(function.line if function else procedure.line, Reason.NOT_YET, str(refused))
    except RecursionError:  # each call or constant in a long chain is looked at from within the one that uses it
        # The functions that were being looked at are not any more: a None would hide from their callers what they give.
        translator.functions = {other: found for other, found in translator.functions.items() if found is not None}
        return Blocker(function.line if function else procedure.line, Reason.NOT_YET, procedure.name)


def script(functions: Sequence[TranslatedFunction]) -> str:
    """The Python source that defines *functions*."""
    code = "\n\n".join(function.code for function in functions)
    constants = "".join(line + "\n" for line in dict.fromkeys(line for function in functions for line in function.constants))
    modules = "".join(f"import {module}\n" for module in ("math", "statistics") if module + "." in constants + code)
    imports = modules + ("\n" if modules else "") + "import writeragent.scripting.vba as vba\n"
    return f"{imports}\n{constants}\n\n{code}" if constants else f"{imports}\n\n{code}"
