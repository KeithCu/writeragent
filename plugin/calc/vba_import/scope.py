# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""What stops a VBA function from being converted.

A function qualifies when its result depends only on its arguments, constants and other functions
that qualify. ``blockers`` lists everything that breaks that rule, with the line and the word to show
the user.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TypeGuard, final

from plugin.calc.vba_import.kinds import BUILTINS
from plugin.calc.vba_import.nodes import (
    Assign,
    Branch,
    Call,
    CallStmt,
    Case,
    Declare,
    Expr,
    For,
    ForEach,
    GoTo,
    Member,
    Module,
    Name,
    NamedArg,
    ObjectExpr,
    OnError,
    OtherStmt,
    Procedure,
    Stmt,
    Variable,
    children,
    key,
    statements,
)
from plugin.calc.vba_import.parser import split_type_suffix
from plugin.framework.i18n import _


class Reason(Enum):
    """Why a function stays VBA. The names group the counts in the plan's list of missing calls."""

    SYNTAX = "syntax"
    CELLS = "cells"
    WORKSHEET_FUNCTION = "worksheet function"
    EXCEL = "excel"
    OBJECT = "object"
    OUTSIDE = "outside"
    DIALOG = "dialog"
    STATE = "state"
    CHANGES = "changes"
    WRITES = "writes"
    JUMP = "jump"
    ARRAY_RESULT = "array result"
    STATEMENT = "statement"
    UNKNOWN = "unknown"
    TWICE = "twice"
    CALLS = "calls"
    NOT_YET = "not yet"


@dataclass(frozen=True)
class Blocker:
    line: int
    reason: Reason
    word: str  # as in the source

    def message(self) -> str:
        """One sentence for the report."""
        return _sentence(self.reason).format(line=self.line, word=self.word)


def _sentence(reason: Reason) -> str:
    return {
        Reason.SYNTAX: _("Line {line} could not be read ({word})."),
        Reason.CELLS: _("Line {line} uses cells or sheets that are not arguments ({word})."),
        Reason.WORKSHEET_FUNCTION: _("Line {line} calls an Excel worksheet function ({word})."),
        Reason.EXCEL: _("Line {line} asks Excel for something ({word})."),
        Reason.OBJECT: _("Line {line} uses an object ({word})."),
        Reason.OUTSIDE: _("Line {line} uses files, the system or another program ({word})."),
        Reason.DIALOG: _("Line {line} shows a dialog ({word})."),
        Reason.STATE: _("Line {line} uses a value kept between calls ({word})."),
        Reason.CHANGES: _("Line {line} gives another answer on each run ({word})."),
        Reason.WRITES: _("Line {line} changes a cell ({word})."),
        Reason.JUMP: _("Line {line} jumps to another line ({word})."),
        Reason.ARRAY_RESULT: _("Line {line}: the function returns more than one value ({word})."),
        Reason.STATEMENT: _("Line {line} uses a statement that is not converted ({word})."),
        Reason.UNKNOWN: _("Line {line} uses a name that is not in the workbook ({word})."),
        Reason.TWICE: _("Line {line}: {word} is defined more than once in the workbook."),
        Reason.NOT_YET: _("Line {line} uses something that is not converted yet ({word})."),
        Reason.CALLS: _("Line {line} calls {word}, which cannot be converted."),
    }[reason]


VALUE_TYPES = frozenset("boolean byte currency date decimal double integer long longlong longptr single string variant vbcomparemethod vbdayofweek vbvartype".split())
# A range argument may be read for its values and its size.
_RANGE_READS = frozenset("cells columns count item rows value value2".split())
_RANGE_TYPES = (None, "variant", "object", "range", "excel.range")

# VBA's own functions that depend on nothing but their arguments.
VALUE_FUNCTIONS = frozenset(
    """abs array asc ascw atn cbool cbyte ccur cdate cdbl cdec choose chr chrw cint clng clnglng cos csng cstr cvar cvdate cverr
    dateadd datediff datepart dateserial datevalue day exp filter fix format formatcurrency formatdatetime formatnumber formatpercent
    hex hour iif instr instrrev int isarray isdate isempty iserror ismissing isnull isnumeric join lbound lcase left len log ltrim
    mid minute month monthname oct partition qbcolor replace rgb right round rtrim second sgn sin space split sqr str strcomp strconv
    string strreverse switch tan timeserial timevalue trim typename ubound ucase val vartype weekday weekdayname year""".split()
)
_VALUE_WORDS = frozenset("empty false nothing null true".split())

_NAMES: dict[str, Reason] = {
    name: reason
    for reason, names in {
        Reason.CELLS: """activecell activechart activesheet activeworkbook cells charts columns evaluate intersect me names range rows
            selection sheets thisworkbook union workbooks worksheets""",
        Reason.OUTSIDE: """activedocument callbyname command createobject curdir currentdb deletesetting dir docmd doevents environ eof filecopy
            filedatetime filelen forms freefile getallsettings getattr getobject getsetting input kill loc lof objptr savesetting sendkeys shell
            strptr varptr wscript""",
        Reason.DIALOG: "inputbox msgbox userforms",
        Reason.CHANGES: "date now randomize rnd time timer",
        Reason.OBJECT: "err isobject",
    }.items()
    for name in names.split()
}

# Application.X is a worksheet function (Application.Max) unless it is one of these.
_APPLICATION_MEMBERS = frozenset(
    """caller calculation cursor cutcopymode defaultfilepath displayalerts enableevents filedialog getopenfilename getsaveasfilename goto hwnd
    international name ontime operatingsystem path pathseparator quit run screenupdating speech statusbar thiscell username version wait
    windows""".split()
)


_FUNCTION_MODULES = frozenset("conversion datetime information math strings vba".split())


def function_name(target: Expr) -> str | None:
    """The key() of the name in the calls ``Left(…)``, ``Left$(…)`` and ``VBA.Left(…)``; None for anything else.

    ``application.max`` for ``Application.Max(…)``, ``WorksheetFunction.Max(…)`` and ``Application.WorksheetFunction.Max(…)``.
    """
    names = [key(name) for name in _dotted(target)]
    if names[:-1] in (["application"], ["worksheetfunction"], ["application", "worksheetfunction"]):
        return "application." + names[-1]
    if isinstance(target, Member) and isinstance(target.base, Name) and key(target.base.name) in _FUNCTION_MODULES:
        return key(split_type_suffix(target.name)[0])
    return key(split_type_suffix(target.name)[0]) if isinstance(target, Name) else None


def _dotted(node: Expr) -> tuple[str, ...]:
    """The names along ``Application.WorksheetFunction.Sum(x)``; empty when it does not start with a name."""
    if isinstance(node, Name):
        return (node.name,)
    if isinstance(node, Member) and node.base is not None:
        base = _dotted(node.base)
        return (*base, node.name) if base else ()
    if isinstance(node, Call):
        return _dotted(node.target)
    return ()


@final
class Project:
    """The modules of one workbook and the functions in them."""

    def __init__(self, modules: list[Module]) -> None:
        self.modules = modules
        self.functions: dict[str, tuple[Procedure, Module]] = {}  # by key() of the name
        self.repeated: list[Procedure] = []  # functions whose name an earlier one has
        self.others = {key(p.name) for module in modules for p in module.procedures if p.kind != "function"}
        for module in modules:
            for procedure in module.procedures:
                if procedure.kind == "function":
                    first = self.functions.setdefault(key(procedure.name), (procedure, module))[0]
                    if first is not procedure:
                        self.repeated.append(procedure)
        self.variables = {name for module in modules for name in module.variables}
        self.dll_functions = {name for module in modules for name in module.dll_functions}

    def constant(self, name: str, module: Module) -> tuple[Variable, Module] | None:
        """The Const or Enum member *name* that code in *module* sees, with its module; its own one hides the others."""
        return next(((m.constants[name], m) for m in (module, *self.modules) if name in m.constants and (m is module or name not in m.private)), None)

    def sees(self, name: str | None, module: Module) -> TypeGuard[str]:
        """Whether *name* is a function of the workbook that code in *module* can call.

        Only its own module sees a Private function. A name that two functions have is seen everywhere,
        because which of them a module means is not worked out: its callers are refused with it.
        """
        if name not in self.functions:
            return False
        procedure, owner = self.functions[name]
        return owner is module or not procedure.is_private or any(key(other.name) == name for other in self.repeated)


@final
class _Scope:
    """The names one function can see, and what it does with those it should not use."""

    def __init__(self, procedure: Procedure, module: Module, project: Project) -> None:
        self.procedure = procedure
        self.module = module
        self.project = project
        self.calls: dict[str, int] = {}  # key() of a called function: first line
        self.found: list[Blocker] = []
        self.line = procedure.line
        self.types: dict[str, str | None] = {key(p.name): p.type for p in procedure.params}
        self.ranges = {key(p.name) for p in procedure.params if p.type in _RANGE_TYPES}
        self.collect_locals()

    def collect_locals(self) -> None:
        """Names the function declares or sets: VBA makes a variable of any unknown name that is set."""
        self.types[key(self.procedure.name)] = self.procedure.type
        for statement in statements(self.procedure.body):
            if isinstance(statement, Declare):
                self.types.update((key(variable.name), variable.type) for variable in statement.variables)
            elif isinstance(statement, (Assign, For, ForEach)):
                target = statement.target if isinstance(statement, Assign) else statement.counter if isinstance(statement, For) else statement.variable
                if isinstance(target, Name) and not target.name.startswith("["):  # [A1] = 1 writes to a cell
                    name = key(split_type_suffix(target.name)[0])
                    if name not in self.project.variables:
                        self.types.setdefault(name, None)
                    if isinstance(statement, ForEach) and self.is_range(statement.items):
                        self.ranges.add(name)

    def is_range(self, node: Expr) -> bool:
        names = _dotted(node)
        return bool(names) and key(names[0]) in self.ranges

    def add(self, reason: Reason, word: str) -> None:
        self.found.append(Blocker(self.line, reason, word))

    def check(self) -> None:
        procedure = self.procedure
        if procedure.problem is not None:
            self.line = procedure.problem.line
            self.add(Reason.SYNTAX, procedure.problem.word)
            return
        for parameter in procedure.params:
            self.check_type(parameter.name, parameter.type, is_parameter=True)
        self.check_type(procedure.name, procedure.type)
        if procedure.returns_array:
            self.add(Reason.ARRAY_RESULT, procedure.name)
        if procedure.is_static:
            self.add(Reason.STATE, "Static")
        for statement in statements(procedure.body):
            self.line = statement.line
            self.check_statement(statement)

    def check_type(self, name: str, declared: str | None, *, is_parameter: bool = False) -> None:
        if declared is None or declared in VALUE_TYPES or declared == "string *":
            return
        if is_parameter and declared in _RANGE_TYPES:
            return
        if key(name) in self.ranges:  # the variable of a For Each over a range argument
            return
        self.add(Reason.OBJECT, f"{name} As {declared.title()}")

    def check_statement(self, statement: Stmt) -> None:
        if isinstance(statement, Declare):
            if statement.word == "static":
                self.add(Reason.STATE, "Static")
            for variable in statement.variables:
                self.check_type(variable.name, variable.type)
        elif isinstance(statement, GoTo):
            self.add(Reason.JUMP, "GoTo " + statement.label)
        elif isinstance(statement, OnError) and statement.action == "next":
            self.add(Reason.JUMP, "On Error Resume Next")
        elif isinstance(statement, OtherStmt):
            self.add(Reason.STATEMENT, statement.word)
        elif isinstance(statement, CallStmt) and self.is_volatile(statement.target):
            return
        elif isinstance(statement, Assign) and not statement.is_set and self.is_cell(statement.target):
            self.add(Reason.WRITES, ".".join(_dotted(statement.target)))
        for part in children(statement):
            self.line = part.line if isinstance(part, (Branch, Case)) else statement.line
            for expression in (part,) if isinstance(part, Expr) else () if isinstance(part, Stmt) else children(part):
                if isinstance(expression, Expr):
                    self.check_expression(expression)

    def is_cell(self, target: Expr) -> bool:
        """``rng.Value`` for any range argument; ``rng`` and ``rng(1)`` where the type says that it is a range."""
        if not self.is_range(target):
            return False
        return isinstance(target, Member) or self.types.get(key(_dotted(target)[0])) not in (None, "variant")

    def is_volatile(self, target: Expr) -> bool:
        if [key(name) for name in _dotted(target)] != ["application", "volatile"]:
            return False
        self.add(Reason.CHANGES, "Application.Volatile")
        return True

    def check_expression(self, node: Expr) -> None:
        if isinstance(node, Name):
            self.check_name(node.name)
        elif isinstance(node, Member):
            self.check_member(node)
        elif isinstance(node, ObjectExpr):
            self.add(Reason.OUTSIDE if node.word.startswith("New ") else Reason.OBJECT, node.word)
        elif isinstance(node, NamedArg):
            self.check_expression(node.value)
        else:
            for child in children(node):
                if isinstance(child, Expr):
                    self.check_expression(child)

    def check_name(self, source_name: str) -> None:
        name = key(split_type_suffix(source_name)[0])
        project = self.project
        if name in self.types or name in _VALUE_WORDS or project.constant(name, self.module) is not None:
            return
        if name in project.variables:
            self.add(Reason.STATE, source_name)
        elif project.sees(name, self.module):
            self.calls.setdefault(name, self.line)
        elif name in project.others:
            self.add(Reason.CALLS, source_name)
        elif name in project.dll_functions:
            self.add(Reason.OUTSIDE, source_name)
        elif name in _NAMES:
            self.add(_NAMES[name], source_name)
        elif name.startswith("["):  # [A1] reads a cell
            self.add(Reason.CELLS, source_name)
        elif name not in VALUE_FUNCTIONS and not name.startswith(("vb", "xl", "mso")):
            self.add(Reason.UNKNOWN, source_name)

    def check_member(self, node: Member) -> None:
        names = _dotted(node)
        self.check_arguments(node)
        if not names:  # .Value inside a With block, or f(x)(1).Value
            self.add(Reason.OBJECT, "." + node.name)
            return
        keys = [key(name) for name in names]
        word = ".".join(names)
        if keys[0] in self.types:
            if not (keys[0] in self.ranges and _RANGE_READS.issuperset(keys[1:])):
                self.add(Reason.OBJECT, word)
        elif keys[0] in _FUNCTION_MODULES and len(names) == 2:
            if self.project.sees(key(split_type_suffix(names[1])[0]), self.module):  # VBA.Abs, where the workbook has an Abs of its own
                self.add(Reason.NOT_YET, word)
            self.check_name(names[1])
        elif function_name(node) in BUILTINS:  # Application.Max
            return
        elif keys[0] == "worksheetfunction" or keys[:2] == ["application", "worksheetfunction"]:
            self.add(Reason.WORKSHEET_FUNCTION, names[-1])
        elif keys[0] == "application":
            self.add(Reason.EXCEL if keys[1] in _APPLICATION_MEMBERS else _NAMES.get(keys[1], Reason.WORKSHEET_FUNCTION), word)
        elif keys[0] in _NAMES or keys[0] in self.project.variables:
            self.check_name(names[0])
        else:
            self.add(Reason.OBJECT, word)

    def check_arguments(self, node: Expr) -> None:
        """The arguments along ``a(i).b(j).c``."""
        inner: Expr | None = node
        while isinstance(inner, (Member, Call)):
            if isinstance(inner, Call):
                for argument in inner.args:
                    self.check_expression(argument)
            inner = inner.target if isinstance(inner, Call) else inner.base


def blockers(project: Project) -> dict[str, list[Blocker]]:
    """For every function, by ``key`` of its name, what stops it; empty when nothing does."""
    scopes = {name: _Scope(procedure, module, project) for name, (procedure, module) in project.functions.items()}
    for scope in scopes.values():
        scope.check()
    for procedure in project.repeated:
        scopes[key(procedure.name)].found.append(Blocker(procedure.line, Reason.TWICE, procedure.name))
    # A function that calls a blocked one is blocked too, through any number of calls.
    changed = True
    while changed:
        changed = False
        for scope in scopes.values():
            for name in [name for name in scope.calls if scopes[name].found]:
                scope.found.append(Blocker(scope.calls.pop(name), Reason.CALLS, scopes[name].procedure.name))
                changed = True
    return {name: sorted(scope.found, key=lambda blocker: blocker.line) for name, scope in scopes.items()}
