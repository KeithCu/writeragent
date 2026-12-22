# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Translates VBA functions that take values and return one into readable Python.

Arguments are converted once, on the first lines. After that the body uses plain operators, and a
helper from plugin/scripting/vba.py only where Python would quietly give another answer. What cannot
be translated for certain is refused, with the line and the word. The rules are in
docs/calc/vba-functions-to-python-plan.md, sections 5 and 6.
"""

from __future__ import annotations

import builtins
from dataclasses import dataclass
import json
import keyword
import re
from typing import TYPE_CHECKING, NamedTuple, final

from plugin.calc.vba_import.flow import Return, assigned_name, changed_names, loop_problems, names_in, read_before_set, read_expressions, with_returns
from plugin.calc.vba_import.kinds import BUILTINS, CONSTANTS, CONVERSIONS, DECLARED, EMPTY_VALUE, NUMBERS, Kind
from plugin.calc.vba_import.nodes import (
    Assign,
    Binary,
    Call,
    CaseIs,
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
    Span,
    Text,
    Unary,
    key,
    statements,
    walk,
)
from plugin.calc.vba_import.parser import split_type_suffix
from plugin.calc.vba_import.scope import Blocker, Reason, blockers, function_name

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


# Names a generated one must not take: Python's own, those of the generated code, and those =PY() defines.
_TAKEN = frozenset(dir(builtins)) | frozenset("data dt math np pd plt ranges result run_sql scoped_dir session_duckdb st vba xl".split())
_COMPARISONS = {"=": "==", "<>": "!=", "<": "<", ">": ">", "<=": "<=", ">=": ">="}
_CASE = " case"  # stands for the subject of a Select; no VBA name has a blank


def python_name(name: str) -> str:
    """``TaxBand`` is ``tax_band``."""
    words = name if name.isupper() else re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name)
    words = re.sub("__+", "_", words).lower()
    return words + "_" if keyword.iskeyword(words) or words in _TAKEN else words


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
    return Kind.NUMBER if known <= NUMBERS - {Kind.DATE} else Kind.ANY


def _plus(text: str, step: int) -> str:
    """*text* + *step*, with ``n - 1`` + 1 written as ``n``."""
    if re.fullmatch(r"-?\d+", text):
        return str(int(text) + step)
    match = re.fullmatch(r"(\w+) ([-+]) (\d+)", text)
    if match is not None:
        step += int(match[3]) if match[2] == "+" else -int(match[3])
        text = match[1]
    return f"{text} {'+' if step > 0 else '-'} {abs(step)}" if step else text


@final
class _Function:
    """One function: first what is known about its names, then its Python."""

    def __init__(self, translator: Translator, module: Module, procedure: Procedure) -> None:
        self.translator = translator
        self.module = module
        self.procedure = procedure
        self.me = key(procedure.name)
        self.line = procedure.line
        self.constants: dict[str, str] = {}  # key(): the line that defines it
        self.calls: dict[str, None] = {}
        self.params = {key(p.name): p for p in procedure.params}
        self.declared: dict[str, str | None] = {}
        self.kinds: dict[str, Kind | None] = {}
        self.elements: dict[str, Kind] = {}  # of the arrays
        self.names: dict[str, str] = {}  # in Python
        self.spelled: dict[str, str] = {}  # in the VBA source
        self.sources: dict[str, list[Expr | Kind]] = {}  # what each variable is set to
        self.strict: set[str] = set()  # numbers for which text is refused
        self.positive: set[str] = set()  # loop counters that are 1 or more, inside their loop
        self.local_constants: dict[str, Variable] = {}
        self.unset: list[str] = []  # variables that some path reads before it sets them
        self.collect_names()
        self.find_kinds()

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
            while python in self.names.values():
                python += "_"
            self.names[variable] = python

    def collect_names(self) -> None:
        procedure = self.procedure
        for parameter in procedure.params:
            if parameter.is_array or parameter.is_rest:
                raise Refused(f"{parameter.name}()")
            if parameter.optional and parameter.type in (None, "variant") and parameter.default is None:
                raise Refused(f"Optional {parameter.name}")
            self.declare(parameter.name, parameter.type)
        self.declare(procedure.name, procedure.type)
        for statement in statements(procedure.body):
            self.line = statement.line
            if isinstance(statement, Declare):
                self.collect_declared(statement)
            name = assigned_name(statement)
            if name is None:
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
        self.settle(unknown)
        parameters = [name for name in self.params if self.kinds[name] is Kind.ANY]
        for name in parameters:
            self.kinds[name] = self.parameter_kind(name)
        self.settle(unknown)

    def settle(self, unknown: list[str]) -> None:
        self.kinds.update(dict.fromkeys(unknown))
        changed = True
        while changed:
            changed = False
            for name in unknown:
                kind = _merged({self.kind(source) if isinstance(source, Expr) else source for source in self.sources[name]})
                if kind is not self.kinds[name]:
                    self.kinds[name] = kind
                    changed = True
        for name in unknown:
            if self.kinds[name] is None:
                self.kinds[name] = Kind.ANY
            elif self.kinds[name] is Kind.ARRAY:
                self.elements[name] = _merged({self.element_kind(source) for source in self.sources[name] if isinstance(source, Expr)}) or Kind.ANY

    def parameter_kind(self, name: str) -> Kind:
        """How the body uses a parameter without a type: only as a number, only as text, or both.

        A number that is also compared with, or added to, something of unknown type must not be text,
        because VBA would then compare or join the texts.
        """
        uses = list(self.uses(name))
        kinds = set(uses)
        if len(uses) < sum(names_in(*read_expressions(s)).count(name) for s in statements(self.procedure.body)):
            return Kind.ANY  # stands somewhere that uses() does not know
        if any(isinstance(s, Assign) and assigned_name(s) == name for s in statements(self.procedure.body)):
            kinds |= {("number" if self.kind(source) in NUMBERS else "text" if self.kind(source) is Kind.TEXT else "other") if isinstance(source, Expr) else "other" for source in self.sources[name]}
        if "number" in kinds and kinds <= {"number", "either"}:
            if "either" in kinds:
                self.strict.add(name)
            return Kind.NUMBER
        return Kind.TEXT if kinds == {"text"} else Kind.ANY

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
                        # A comparison with "" asks for a blank, which a number or a text would hide.
                        use(side, Kind.FLAG if other == Text("") else self.kind(other))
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
                tests = [test for case in node.cases for test in case.tests or ()]
                values = [part for test in tests for part in ((test.low, test.high) if isinstance(test, Span) else (test.value,) if isinstance(test, CaseIs) else (test,))]
                if isinstance(node.subject, Name) and names_in(node.subject) == [name]:
                    kind = _merged({self.kind(part) for part in values})
                    use(node.subject, Kind.FLAG if Text("") in values else kind)
                for value in values:
                    use(value, self.kind(node.subject))
        return found

    def argument_kind(self, call: Call, index: int) -> Kind | None:
        """The kind that a function wants for one of its arguments; FLAG when any value may matter."""
        name = function_name(call.target)
        if name is None or name in CONVERSIONS:
            return Kind.FLAG
        if self.kinds.get(name) is Kind.ARRAY:
            return Kind.NUMBER
        if name in self.translator.project.functions:
            callee = self.translator.prepared(name)
            if callee is None or index >= len(callee.procedure.params):
                return Kind.FLAG
            parameter = key(callee.procedure.params[index].name)
            return callee.kinds[parameter] if parameter not in callee.strict else Kind.FLAG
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
        return Kind.ANY

    def name_kind(self, node: Name) -> Kind | None:
        (name,) = names_in(node)
        if name in self.kinds:
            return self.kinds[name]
        if name in CONSTANTS:
            return CONSTANTS[name][0]
        constant = self.local_constants.get(name) or self.translator.project.constant(name, self.module)
        if constant is not None and constant.value is not None:
            return DECLARED[constant.type].kind if constant.type in DECLARED and constant.type else self.kind(constant.value)
        return self.call_kind(Call(node, ()))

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
        if Kind.SINGLE in kinds and Kind.NUMBER not in kinds:
            return Kind.SINGLE
        return Kind.WHOLE if kinds == {Kind.WHOLE} and node.op != "/" else Kind.NUMBER

    def call_kind(self, node: Call) -> Kind | None:
        name = function_name(node.target)
        if name == "array item":
            return self.element_kind(node.args[0])
        if name is None:
            return self.element_kind(node.target) if isinstance(node.target, Call) else Kind.ANY
        if self.kinds.get(name) is Kind.ARRAY:
            return self.elements[name]
        if name in self.translator.project.functions:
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
        if name in ("strconv", "strcomp"):
            return Kind.TEXT if name == "strconv" else Kind.WHOLE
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
            if match is None:
                raise Refused(f"#{node.text}#")
            return Code(f"vba.dateserial({match[3]}, {match[1]}, {match[2]})")
        if isinstance(node, Name):
            return self.name_code(node)
        if isinstance(node, Unary):
            if node.op == "-":
                return Code("-" + self.number(node.operand).at(_NEGATE), _NEGATE)
            operand = self.code(node.operand)
            if self.kind(node.operand) is not Kind.FLAG:
                raise Refused("Not")
            return Code("not " + operand.at(_NOT), _NOT)
        if isinstance(node, Binary):
            return self.binary_code(node)
        if isinstance(node, Call):
            return self.call_code(node)
        if isinstance(node, Omitted):
            raise Refused("omitted argument")
        if isinstance(node, NamedArg):
            raise Refused(node.name + ":=")
        raise Refused(node.name if isinstance(node, Member) else node.word if isinstance(node, ObjectExpr) else "To")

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
        text = text.rstrip("%&!#^").lower().replace("d", "e")
        if text.isdigit():
            return Code(str(int(text)))
        mantissa, e, exponent = text.partition("e")
        mantissa = ("0" if mantissa.startswith(".") else "") + mantissa + ("0" if mantissa.endswith(".") else "")
        return Code(mantissa + e + exponent)

    def name_code(self, node: Name) -> Code:
        (name,) = names_in(node)
        if name in self.names:
            return Code(self.names[name])
        if name in self.local_constants:
            return Code(python_name(self.local_constants[name].name).upper())
        if name in CONSTANTS:
            return Code(CONSTANTS[name][1])
        constant = self.translator.project.constant(name, self.module)
        if constant is not None:
            self.constants[name] = self.constant_line(constant)
            return Code(python_name(constant.name).upper())
        if name in self.translator.project.functions:
            return self.call_code(Call(node, ()))
        raise Refused(node.name)

    def constant_line(self, constant: Variable) -> str:
        assert constant.value is not None  # the parser gives every constant one
        if constant.type not in DECLARED:
            raise Refused(f"{constant.name} As {str(constant.type).title()}")
        return f"{python_name(constant.name).upper()} = {self.converted(constant.type, constant.value).text}"

    def number(self, node: Expr) -> Code:
        """*node* as something to calculate with."""
        code = self.code(node)
        if self.kind(node) in NUMBERS:
            return code
        if self.kind(node) is Kind.ARRAY:
            raise Refused(code.text)
        return Code(f"vba.number({code.text})")

    def whole(self, node: Expr) -> Code:
        code = self.code(node)
        return code if self.kind(node) is Kind.WHOLE else Code(f"vba.long({code.text})")

    def text(self, node: Expr) -> Code:
        kind = self.kind(node)
        code = self.code(node)
        if kind is Kind.TEXT:
            return code
        if kind in (Kind.DATE, Kind.ARRAY):  # a date is written in the form of the user's region
            raise Refused(f"{code.text} as text")
        if _whole_literal(node) is not None:
            return Code(f'"{code.text}"')
        if kind is Kind.WHOLE:
            return Code(f"str({code.text})")
        return Code(f"vba.text({code.text}, 7)" if kind is Kind.SINGLE else f"vba.text({code.text})")

    def condition(self, node: Expr) -> Code:
        """*node* as a test: any number but 0 is true."""
        kind = self.kind(node)
        if kind is Kind.FLAG:
            return self.code(node)
        if kind in NUMBERS:
            return Code(self.code(node).at(_ADD) + " != 0", _COMPARE)
        return Code(f"vba.boolean({self.code(node).text})")

    def as_kind(self, node: Expr, kind: Kind) -> Code:
        """*node* as an argument of the given kind."""
        if kind is Kind.WHOLE:
            return self.whole(node)
        if kind is Kind.TEXT:
            return self.text(node)
        if kind is Kind.ARRAY and self.kind(node) is not Kind.ARRAY:
            raise Refused(self.code(node).text)
        if kind is Kind.DATE and self.kind(node) not in NUMBERS:
            return Code(f"vba.date({self.code(node).text})")
        return self.number(node) if kind in NUMBERS else self.code(node)

    def binary_code(self, node: Binary) -> Code:
        op, left, right = node.op, node.left, node.right
        if op == "&":
            return Code(f"{self.text(left).at(_ADD)} + {self.text(right).at(_MULTIPLY)}", _ADD)
        if op == "+":
            kinds = {self.kind(left), self.kind(right)}
            if kinds == {Kind.TEXT}:
                return Code(f"{self.code(left).at(_ADD)} + {self.code(right).at(_MULTIPLY)}", _ADD)
            if not kinds & NUMBERS:
                return Code(f"vba.add({self.code(left).text}, {self.code(right).text})")
        if op in ("+", "-"):
            return Code(f"{self.number(left).at(_ADD)} {op} {self.number(right).at(_MULTIPLY)}", _ADD)
        if op in ("*", "/"):
            return Code(f"{self.number(left).at(_MULTIPLY)} {op} {self.number(right).at(_NEGATE)}", _MULTIPLY)
        if op in ("\\", "mod"):
            if names_in(left)[:1] and isinstance(left, Name) and names_in(left)[0] in self.positive and (_whole_literal(right) or 0) > 0:
                return Code(f"{self.code(left).text} {'%' if op == 'mod' else '//'} {self.code(right).text}", _MULTIPLY)
            return Code(f"vba.{'mod' if op == 'mod' else 'idiv'}({self.code(left).text}, {self.code(right).text})")
        if op == "^":
            if _whole_literal(right) is not None or (_whole_literal(left) or 0) > 0:
                return Code(f"{self.number(left).at(_ATOM)} ** {self.number(right).at(_NEGATE)}", _POWER)
            return Code(f"vba.power({self.code(left).text}, {self.code(right).text})")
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
        if kinds == {Kind.TEXT} or kinds == {Kind.FLAG} and op in ("=", "<>"):
            return Code(f"{self.code(left).at(_ADD)} {python} {self.code(right).at(_ADD)}", _COMPARE)
        if kinds == {Kind.TEXT, Kind.ANY}:
            return Code(f"{self.text(left).at(_ADD)} {python} {self.text(right).at(_ADD)}", _COMPARE)
        if Kind.ANY in kinds:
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
        if name in self.translator.project.functions:
            return self.user_call(name, args)
        if name in CONVERSIONS and len(args) == 1:
            return self.converted(CONVERSIONS[name], args[0])
        if name == "iif" and len(args) == 3:
            return Code(f"{self.code(args[1]).at(_OR)} if {self.condition(args[0]).at(_OR)} else {self.code(args[2]).text}", _CONDITIONAL)
        if name == "array" and self.module.lower_bound == 0:
            return Code(f"vba.Array([{', '.join(self.code(item).text for item in args)}])")
        if name == "strcomp" and len(args) == 2:
            return Code(f"vba.compare({self.text(args[0]).text}, {self.text(args[1]).text})")
        if name == "strconv" and len(args) == 2:
            method = {"1": "{}.upper()", "2": "{}.lower()", "3": "vba.proper({})"}.get(self.code(args[1]).text)
            if method is not None:
                return Code(method.format(self.text(args[0]).at(_ATOM)))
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
        if name == "len" and self.kind(args[0]) in NUMBERS:  # the size of the variable in memory
            raise Refused("Len of a number")
        short = self.slice(name, args)
        if short is not None:
            return short
        if name == "replace" and len(args) == 3 and isinstance(args[1], Text) and args[1].value:
            return Code(f"{self.text(args[0]).at(_ATOM)}.replace({self.text(args[1]).text}, {self.text(args[2]).text})")
        codes = [self.as_kind(argument, kind) for argument, kind in zip(args, builtin.args, strict=False)]
        python = builtin.python
        first = codes[0].at(_ATOM) if python.startswith("{0}") else codes[0].text
        return Code(python.replace("{all}", ", ".join(code.text for code in codes)).replace("{0}", first))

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
        if start is not None and start >= 1:
            end = "" if len(args) == 2 else str(start - 1 + (length or 0))
            return Code(f"{self.text(args[0]).at(_ATOM)}[{start - 1 or ''}:{end}]")
        if isinstance(args[1], Name) and names_in(args[1])[0] in self.positive:
            counter = self.code(args[1]).text
            end = "" if len(args) == 2 else _plus(counter, (length or 0) - 1)
            return Code(f"{self.text(args[0]).at(_ATOM)}[{counter} - 1:{end}]")
        return None

    def user_call(self, name: str, args: tuple[Expr, ...]) -> Code:
        callee = self.translator.project.functions[name][0]
        if len(args) > len(callee.params):
            raise Refused(callee.name + "()")
        changed = changed_names(callee.body)
        for argument, parameter in zip(args, callee.params, strict=False):
            if not parameter.by_value and key(parameter.name) in changed and isinstance(argument, Name) and names_in(argument)[0] in self.names:
                raise Refused(f"{callee.name}, which changes {parameter.name}")
        self.calls[name] = None
        return Code(f"{python_name(callee.name)}({', '.join(self.code(argument).text for argument in args)})")

    def element(self, name: str, args: tuple[Expr, ...]) -> str:
        if len(args) != 1:
            raise Refused(f"{self.spelled[name]}({', '.join('…' for _arg in args)})")
        return f"{self.names[name]}[{self.code(args[0]).text}]"

    # --- Statements ---

    def converted(self, declared: str | None, node: Expr) -> Code:
        """*node* as VBA stores it in a variable of the type *declared*."""
        kind = self.kind(node)
        wanted, helper = DECLARED[declared]
        if wanted is Kind.ANY or (wanted is Kind.WHOLE and kind is Kind.WHOLE) or (wanted is Kind.FLAG and kind is Kind.FLAG):
            return self.code(node)
        if wanted is Kind.TEXT:
            return self.text(node)
        if wanted is Kind.FLAG and kind in NUMBERS:
            return self.condition(node)
        if wanted is Kind.NUMBER or (wanted is Kind.DATE and kind in NUMBERS) or (wanted is Kind.SINGLE and _whole_literal(node) is not None):
            return self.number(node)
        return Code(f"vba.{helper}({self.code(node).text})")

    def assignment(self, statement: Assign) -> str:
        if statement.is_set:
            raise Refused("Set")
        target = statement.target
        name = assigned_name(statement)
        if name is not None:
            if self.kinds[name] is Kind.ARRAY:
                if self.kind(statement.value) is not Kind.ARRAY:
                    raise Refused(self.spelled[name])
                return f"{self.names[name]} = {self.code(statement.value).text}{'.copy()' if isinstance(statement.value, Name) else ''}"
            if self.kind(statement.value) is Kind.ARRAY:
                raise Refused(self.spelled[name])
            return f"{self.names[name]} = {self.converted(self.declared[name], statement.value).text}"
        array = function_name(target.target) if isinstance(target, Call) else None
        if not isinstance(target, Call) or array is None or self.kinds.get(array) is not Kind.ARRAY:
            raise Refused("Mid statement" if array in ("mid", "midb") else target.name if isinstance(target, Member) else f"{array}()")
        return f"{self.element(array, target.args)} = {self.converted(self.declared[array], statement.value).text}"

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
            if self.kind(statement.items) is not Kind.ARRAY:
                raise Refused("For Each")
            return [f"for {self.code(statement.variable).text} in {self.code(statement.items).text}:", *self.block(statement.body)]
        if isinstance(statement, Do):
            return self.do_lines(statement)
        if isinstance(statement, Exit):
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
        return EMPTY_VALUE[DECLARED[self.procedure.type].kind] if self.procedure.type not in (None, "variant") else "0"

    def held_answer(self) -> str:
        if self.kinds[self.me] is Kind.ARRAY:
            raise Refused("Array")
        if self.procedure.type in (None, "variant"):
            if self.kinds[self.me] is Kind.ANY:
                return "vba.result(result)"
            if self.kinds[self.me] is Kind.TEXT and self.me in self.unset:
                return "result or 0  # Excel shows 0 for an answer that was never set"
        return "result"

    def if_lines(self, statement: If) -> list[str]:
        lines = []
        for index, branch in enumerate(statement.branches):
            lines += [f"{'elif' if index else 'if'} {self.condition(branch.test).text}:", *self.block(branch.body)]
        if statement.otherwise:
            lines += ["else:", *self.block(statement.otherwise)]
        return lines

    def select_lines(self, statement: Select) -> list[str]:
        lines: list[str] = []
        subject = statement.subject
        is_true = subject == Name("True")  # Select Case True: the first case that holds
        if not is_true and not isinstance(subject, Name):
            self.kinds[_CASE] = self.kind(subject)
            self.names[_CASE] = "case"
            while list(self.names.values()).count(self.names[_CASE]) > 1:
                self.names[_CASE] += "_"
            lines.append(f"{self.names[_CASE]} = {self.code(subject).text}")
            subject = Name(_CASE)
        word = "if"
        for case in statement.cases:
            if case.tests is None:
                body = self.block(case.body)
                lines += ["else:", *body] if word == "elif" else [line[4:] for line in body]
                break
            tests = [self.condition(test) for test in case.tests] if is_true else self.case_tests(subject, case.tests)
            lines += [f"{word} {tests[0].text if len(tests) == 1 else ' or '.join(test.at(_AND) for test in tests)}:", *self.block(case.body)]
            word = "elif"
        return lines

    def case_tests(self, subject: Expr, tests: tuple[Expr, ...]) -> list[Code]:
        codes = []
        plain = [test for test in tests if not isinstance(test, (Span, CaseIs))]
        kinds = {self.kind(test) for test in (*plain, subject)}
        if len(plain) > 1 and (kinds <= {Kind.WHOLE, Kind.NUMBER} or kinds == {Kind.TEXT}):
            codes.append(Code(f"{self.code(subject).at(_ADD)} in ({', '.join(self.code(test).text for test in plain)})", _COMPARE))
            plain = []
        for test in tests:
            if isinstance(test, CaseIs):
                codes.append(self.comparison(test.op, subject, test.value))
            elif isinstance(test, Span):
                kinds = {self.kind(test.low), self.kind(test.high), self.kind(subject)}
                if not (kinds <= NUMBERS - {Kind.SINGLE} or kinds == {Kind.TEXT}):
                    raise Refused("Case … To")
                codes.append(Code(f"{self.code(test.low).at(_ADD)} <= {self.code(subject).at(_ADD)} <= {self.code(test.high).at(_ADD)}", _COMPARE))
            elif test in plain:
                codes.append(self.comparison("=", subject, test))
        return codes

    def for_lines(self, statement: For) -> list[str]:
        (counter,) = names_in(statement.counter)
        step = 1 if statement.step is None else _whole_literal(statement.step)
        if not step:
            raise Refused("Step")
        is_whole = self.declared[counter] is not None and DECLARED[self.declared[counter]].kind is Kind.WHOLE
        if not is_whole and self.kind(statement.start) is not Kind.WHOLE:
            raise Refused("For with a start that may have decimals")
        start = self.converted(self.declared[counter], statement.start).text if is_whole else self.code(statement.start).text
        if self.kind(statement.end) is Kind.WHOLE:
            end = self.code(statement.end).text
        elif is_whole:
            end = f"vba.{self.declared[counter]}({self.code(statement.end).text})"
        else:
            end = f"math.{'floor' if step > 0 else 'ceil'}({self.number(statement.end).text})"
        limits = [start, _plus(end, 1 if step > 0 else -1), *([] if step == 1 else [str(step)])]
        if limits[0] == "0" and len(limits) == 2:
            limits = limits[1:]
        is_positive = counter not in self.positive and step > 0 and ((_whole_literal(statement.start) or 0) >= 1)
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
        for self.line, word in loop_problems(procedure.body):
            raise Refused(word)
        body = with_returns(procedure.body, self.me)
        keeps_result = body is None
        body = procedure.body if body is None else body
        fixed_arrays = [variable for s in statements(body) if isinstance(s, Declare) and s.word == "dim" for variable in s.variables if variable.bounds]
        self.unset = read_before_set(body, {*self.params, *(key(array.name) for array in fixed_arrays)}, self.me if keeps_result else None)

        lines: list[str] = []
        while body and isinstance(body[0], (Comment, Declare)) and not (isinstance(body[0], Declare) and body[0].word.startswith("redim")):
            lines += self.lines(body[:1])  # the comments that describe the function
            body = body[1:]
        lines += [self.door(key(parameter.name)) for parameter in procedure.params]
        for constant in self.local_constants.values():
            lines.append(self.constant_line(constant))
        for name in self.unset:
            if name in self.names and (name != self.me or keeps_result):
                lines.append(f"{self.names[name]} = {EMPTY_VALUE[self.kinds[name] or Kind.ANY]}")
        for array in fixed_arrays:
            name = key(array.name)
            lines.append(f"{self.names[name]} = vba.array({', '.join(self.new_array(name, array.bounds or ()))})")
        lines += self.lines(body)
        if keeps_result:
            lines.append("return " + self.held_answer())
        name = python_name(procedure.name)
        code = "\n".join([f"def {name}({', '.join(self.signature())}):", *("    " + line for line in lines)])
        return TranslatedFunction(name, code + "\n", tuple(self.constants.values()), tuple(self.calls))

    def door(self, name: str) -> str:
        """The line that converts an argument when the function starts."""
        declared = self.params[name].type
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
        self.functions: dict[str, _Function | Refused | None] = {}  # None while it is being looked at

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


def script(functions: Sequence[TranslatedFunction]) -> str:
    """The Python source that defines *functions*."""
    code = "\n\n".join(function.code for function in functions)
    constants = "".join(line + "\n" for line in dict.fromkeys(line for function in functions for line in function.constants))
    imports = ("import math\n\n" if "math." in constants + code else "") + "import writeragent.scripting.vba as vba\n"
    return f"{imports}\n{constants}\n\n{code}" if constants else f"{imports}\n\n{code}"
