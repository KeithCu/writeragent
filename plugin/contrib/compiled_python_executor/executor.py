# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Compiled ``=PY()`` engine: the sandbox policy as guards inside compiled code.

This engine rewrites a script's syntax tree once, so that each place where a value enters the
script calls a guard, then compiles the tree and lets CPython run it. The guards call the policy
functions of ``_gates``; this module holds no policy of its own beyond what compiled code adds
(frames, code objects, the alarm).

The rule the rewrite follows: every value is checked where it enters the script, and after that a
name only holds checked values. See docs/scripting/compiled-py-engine-plan.md.

Guards live in the constants of the compiled code, not in a namespace. The rewriter emits a
placeholder string for each guard and ``_bind`` swaps in the function. A script has no name to
shadow and nothing to assign.
"""

from __future__ import annotations

import ast
import builtins
import contextlib
import dataclasses
import functools
import importlib.abc
import importlib.machinery
import itertools
import operator
import re
import signal
import string
import sys
import threading
import time
import types
import uuid
import warnings
import weakref
from collections import OrderedDict
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextvars import copy_context
from typing import TYPE_CHECKING, Any, Literal, NoReturn, cast, final

from . import _gates
from ._gates import CodeError, CodeTimeout, ExecutionTimeoutError, InterpreterError, truncate_content
from ._modules import BASE_BUILTIN_MODULES
from ._validate import _MAX_CACHED_SOURCE_CHARS, TOO_DEEPLY_NESTED, get_hot_entry, rejection_lineno
from .policy import Policy, SandboxPolicy, active_host, active_policy, applied

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator

Interrupt = Literal["none", "signal", "thread"]
_INTERRUPTS = frozenset({"none", "signal", "thread"})

# A script cannot know this text, so none of its own string constants is taken for a guard.
_PLACEHOLDER = f"\0{uuid.uuid4().hex}:"

# Tools whose result is a plain value, a container or an iterator over its arguments. A direct call
# needs no guard: items are checked when the script takes them out.
_DIRECT_TOOLS = frozenset({
    "abs", "all", "any", "bool", "callable", "chr", "complex", "divmod", "enumerate", "filter", "float",
    "hasattr", "int", "isinstance", "issubclass", "len", "list", "map", "ord", "print", "range", "repr",
    "round", "set", "sorted", "str", "tuple", "zip",
})
# The ones that call nothing they are given, so C code may call them with items that no guard has seen.
_PLAIN_FUNCTION_IDS = frozenset(id(_gates.BASE_PYTHON_TOOLS[name]) for name in _DIRECT_TOOLS - {"filter", "map", "sorted"})

# Names CPython resolves for its own use. ``__import__`` and ``__build_class__`` have to be in the
# builtins of compiled code, where a script would otherwise find them.
_HIDDEN_NAMES = frozenset({"__builtins__", "__import__", "__build_class__", "__class__"})

# Statements a script may use beyond ``_gates.BASE_SYNTAX``. A function that changes a cell's name has to
# say so with one of these.
EXTRA_SYNTAX: frozenset[type[ast.stmt]] = frozenset({ast.Global, ast.Nonlocal})

_SAFE_TYPES = frozenset({
    type(None), bool, int, float, complex, str, bytes, range, tuple, set, frozenset, slice,
    type(Ellipsis), type(NotImplemented),
})
_PLAIN_OWNERS = (str, list, dict, set, frozenset, tuple, int, float, bytes, bool, complex)
_FORMAT_NAMES = ("format", "format_map")
# (owner type, method name) pairs that need no further check when called.
_PLAIN_METHODS = frozenset(
    (owner, name)
    for owner in _PLAIN_OWNERS
    for name in dir(owner)
    if not name.startswith("__") and not (owner is str and name in _FORMAT_NAMES)
)

# Changing the alarm or its handler would switch off the script's own time limit.
_ALARM_FUNCTIONS = frozenset({"alarm", "pthread_kill", "pthread_sigmask", "raise_signal", "setitimer", "siginterrupt", "signal"})

# After the time limit the alarm repeats, so a script that discards one alarm inside a blocking call meets the next.
_ALARM_REPEAT_SEC = 0.2
# The watchdog comes after the alarm, whose traceback shows where the script was.
# With an exact request deadline or in time_limited the delay is 0 so the limit is not overshot.
_WATCHDOG_DELAY_SEC = 0.1

_MAX_VERDICTS = 4096
_MAX_CODES = 256
_MAX_POLICIES = 8

_BuiltinMethod = types.BuiltinMethodType


@final
class _Source:
    """The script a code object came from. It is the last constant of every code object this module makes."""

    def __init__(self, label: str, code: str, policy: SandboxPolicy | Policy | None = None) -> None:
        self.label = label
        self.code = code
        self.policy = policy
        self._lines = _gates.PHYSICAL_LINE_END_RE.split(code)
        self._nodes: dict[int, ast.Pass] = {}

    def line_node(self, line: int) -> ast.Pass:
        """A stand-in for source *line*, for ``_gates``'s traceback formatter.

        One object per line: the formatter folds repeated entries of a recursion by comparing them.
        """
        node = self._nodes.get(line)
        if node is None:
            width = len(self._lines[line - 1].encode("utf-8")) if 1 <= line <= len(self._lines) else 0
            node = self._nodes[line] = ast.Pass(lineno=line, end_lineno=line, col_offset=0, end_col_offset=width)
        return node


def _source_of(code: types.CodeType) -> _Source | None:
    consts = code.co_consts
    return consts[-1] if consts and type(consts[-1]) is _Source else None


def is_script_code(code: types.CodeType) -> bool:
    """Whether *code* was compiled from a script by this engine."""
    return _source_of(code) is not None


def script_policy(code: types.CodeType) -> SandboxPolicy | Policy | None:
    """The policy *code* was compiled under, or ``None`` when *code* is not a script's code object."""
    source = _source_of(code)
    return None if source is None else source.policy


@final
class _Refusal(Exception):
    """The rewriter met something the script may not do; *node* is where."""

    def __init__(self, node: Any, message: str) -> None:
        super().__init__(message)
        self.node = node


# ---------------------------------------------------------------------------
# Rewriter
# ---------------------------------------------------------------------------


def _at(node: Any) -> dict[str, Any]:
    return {
        "lineno": node.lineno,
        "col_offset": node.col_offset,
        "end_lineno": node.end_lineno,
        "end_col_offset": node.end_col_offset,
    }


def _at_name(node: ast.Attribute) -> ast.expr:
    """A stand-in for the place of the attribute's name in *node*, which itself starts where its whole chain starts.

    CPython reports a failing step of a multi-line chain there too (Python/codegen.c, update_start_location_to_match_attr).
    """
    line, end = node.end_lineno, node.end_col_offset
    assert line is not None and end is not None
    # A name that Python normalizes (NFKC) can be longer than it is in the source, so the owner's end is the lower bound.
    owner_end = node.value.end_col_offset if node.value.end_lineno == line else 0
    assert owner_end is not None
    start = max(owner_end, end - len(node.attr.encode("utf-8")))
    return ast.Constant(None, lineno=line, col_offset=start, end_lineno=line, end_col_offset=end)


def _shape(target: ast.expr | None) -> tuple[Any, ...]:
    """Nesting of an unpacking target, for the ``unpack`` guard.

    A plain target is ``()`` and ``a, (b, c)`` is ``((), ((), ()))``. With a starred part the tuple
    is ``(Ellipsis, shapes before it, its own shape, shapes after it)``.
    """
    if not isinstance(target, (ast.Tuple, ast.List)):
        return ()
    shapes = tuple(_shape(part.value if isinstance(part, ast.Starred) else part) for part in target.elts)
    for index, part in enumerate(target.elts):
        if isinstance(part, ast.Starred):
            return (Ellipsis, shapes[:index], shapes[index], shapes[index + 1:])
    return shapes


def _bound_names(body: Iterable[ast.AST]) -> set[str]:
    names: set[str] = set()
    for node in itertools.chain.from_iterable(map(ast.walk, body)):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.ExceptHandler)) and node.name:
            names.add(node.name)
    return names


@final
class _Rewriter(ast.NodeTransformer):
    """Put a guard at every place where a value enters the script.

    The input has passed ``validate_sandbox_ast``: node types outside ``_gates.BASE_SYNTAX`` and
    ``EXTRA_SYNTAX``, decorators, blocked imports and forbidden dunder attributes are refused there.
    """

    def __init__(self, tools: frozenset[str], direct: frozenset[str]) -> None:
        self._tools = tools
        self._direct = direct
        self._in_class = False
        # Inside a function or on a comprehension's target, where a new variable leaves the cell's names alone.
        self._is_local = False
        self._class_name = ""

    def rewrite(self, module: ast.Module) -> ast.Module:
        tail = len(module.body) - 1
        body: list[ast.stmt] = []
        for index, statement in enumerate(module.body):
            if index > 0:
                body.append(self._deadline(statement))
            if index == tail:
                self._keep_value(statement, body)
            else:
                body.append(statement)
        module.body = self._statements(body)
        return module

    # -- helpers

    def _guard(self, name: str, at: ast.AST) -> ast.expr:
        return ast.Constant(_PLACEHOLDER + name, **_at(at))

    def _constant(self, value: Any, at: ast.AST) -> ast.expr:
        return ast.Constant(value, **_at(at))

    def _call(self, name: str, *args: ast.expr, at: ast.AST) -> ast.expr:
        return ast.Call(self._guard(name, at), list(args), [], **_at(at))

    def _statements(self, body: list[ast.stmt]) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for statement in body:
            result = self.visit(statement)
            if isinstance(result, list):
                out.extend(result)
            else:
                out.append(result)
        return out

    def _deadline(self, at: ast.AST) -> ast.stmt:
        """``if expired(): stop()``: once time is up, raises at every step until the script is gone."""
        return ast.If(self._call("expired", at=at), [ast.Expr(self._call("stop", at=at), **_at(at))], [], **_at(at))

    def _refuse_binding(self, name: str | None, node: ast.AST) -> None:
        # A function keeps its direct calls of ``super`` when a later cell runs, so the name has to stay what it is.
        if name in ("__builtins__", "super"):
            raise _Refusal(node, f"Cannot assign to name '{name}'")

    def _refuse_tool(self, name: str | None, node: ast.AST) -> None:
        if name in self._tools:
            raise _Refusal(node, f"Cannot assign to name '{name}': doing this would erase the existing tool!")

    def _keep_value(self, statement: ast.stmt, out: list[ast.stmt]) -> None:
        """Record the value of a cell's last statement.

        An ``if``, ``for``, ``with`` or ``try`` has the value of the last inner statement whose value is not
        None. A ``finally`` block does not count, and a ``while`` loop has no value.
        """
        out.append(statement)
        shown: ast.expr | None = None
        if isinstance(statement, ast.Expr):
            statement.value = self._call("last", statement.value, at=statement.value)
        elif isinstance(statement, ast.Assign) or (isinstance(statement, ast.AnnAssign) and statement.value):
            assert statement.value is not None
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            # Targets are assigned from left to right, so this last one records the value only when the others succeeded.
            holder = self._call("keep_item", ast.Dict([], [], **_at(statement)), at=statement)
            kept = ast.Subscript(holder, self._constant(None, statement), ast.Store(), **_at(statement))
            out[-1] = ast.Assign([*targets, kept], statement.value, **_at(statement))
        elif isinstance(statement, ast.AugAssign) and isinstance(statement.target, ast.Name):
            shown = ast.Name(statement.target.id, ast.Load(), **_at(statement))
        elif isinstance(statement, ast.AugAssign) and isinstance(statement.target, (ast.Subscript, ast.Attribute)):
            guard = "keep_item" if isinstance(statement.target, ast.Subscript) else "keep_attribute"
            statement.target.value = self._call(guard, statement.target.value, at=statement.target)
        elif isinstance(statement, (ast.FunctionDef, ast.ClassDef)):
            shown = ast.Name(statement.name, ast.Load(), **_at(statement))
        elif isinstance(statement, (ast.If, ast.For, ast.With, ast.Try)):
            for block in (statement, *(statement.handlers if isinstance(statement, ast.Try) else ())):
                for field, children in ast.iter_fields(block):
                    if field in ("body", "orelse"):
                        inner: list[ast.stmt] = []
                        for child in children:
                            self._keep_value(child, inner)
                        setattr(block, field, inner)
        if shown is not None:
            out.append(ast.Expr(self._call("last", shown, at=statement), **_at(statement)))

    # -- names

    def visit_Name(self, node: ast.Name) -> ast.expr:
        if isinstance(node.ctx, ast.Load):
            if node.id in _HIDDEN_NAMES:
                return self._call("undefined", self._constant(node.id, node), at=node)
            return node
        self._refuse_binding(node.id, node)
        if isinstance(node.ctx, ast.Store) and not self._in_class and not self._is_local:
            self._refuse_tool(node.id, node)
        return node

    def _attribute_name(self, node: ast.Attribute) -> ast.expr:
        """The attribute's name as a constant, with a class's private names mangled as CPython does."""
        name = node.attr
        owner = self._class_name.lstrip("_")
        if owner and name.startswith("__") and not name.endswith("__"):
            name = f"_{owner}{name}"
        return self._constant(name, node)

    # -- values that enter through an expression

    def visit_Constant(self, node: ast.Constant) -> ast.expr:
        # A guard placed by _keep_value before the visit is left as it is, like any constant.
        return node

    def visit_Attribute(self, node: ast.Attribute) -> ast.expr:
        node.value = self.visit(node.value)
        if isinstance(node.ctx, ast.Load):
            return self._call("attribute", node.value, self._attribute_name(node), at=_at_name(node))
        node.value = self._call("writable" if isinstance(node.ctx, ast.Store) else "deletable", node.value, at=node.value)
        return node

    def _is_kept_guard(self, expr: ast.expr) -> bool:
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Constant)
            and isinstance(expr.func.value, str)
            and expr.func.value.startswith(_PLACEHOLDER)
        )

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.stmt:
        target = node.target
        node.value = self.visit(node.value)
        if isinstance(target, ast.Subscript):
            target.slice = self.visit(target.slice)
            if not self._is_kept_guard(target.value):
                target.value = self._call("check_item", target.value, at=target)
            target.value = self.visit(target.value)
        elif isinstance(target, ast.Attribute):
            if not self._is_kept_guard(target.value):
                target.value = self._call("check_attribute", target.value, at=target)
            target.value = self.visit(target.value)
        else:
            node.target = self.visit(target)
        return node

    def visit_Subscript(self, node: ast.Subscript) -> ast.expr:
        self.generic_visit(node)
        return self._call("check", node, at=node) if isinstance(node.ctx, ast.Load) else node

    def visit_Call(self, node: ast.Call) -> ast.expr:
        func = node.func
        if isinstance(func, ast.Constant) and isinstance(func.value, str) and func.value.startswith(_PLACEHOLDER):
            self.generic_visit(node)
            return node
        node.args = [
            ast.Starred(self._call("items", self.visit(arg.value), self._constant((), arg), at=arg), arg.ctx, **_at(arg))
            if isinstance(arg, ast.Starred)
            else self.visit(arg)
            for arg in node.args
        ]
        for keyword in node.keywords:
            keyword.value = self.visit(keyword.value)
            if keyword.arg is None:
                keyword.value = self._call("check_mapping", keyword.value, at=keyword.value)
        if isinstance(func, ast.Name) and func.id in self._direct:
            return node
        if isinstance(func, ast.Attribute):
            name = _at_name(func)
            method = self._call("method", self.visit(func.value), self._attribute_name(func), at=name)
            return self._call("check", ast.Call(method, node.args, node.keywords, **_at(name)), at=name)
        node.func = self._call("callee", self.visit(func), at=func)
        return self._call("check", node, at=node)

    # -- iteration

    def _iterable(self, iterable: ast.expr, target: ast.expr) -> ast.expr:
        shape = self._constant(_shape(target), iterable)
        return self._call("items", self.visit(iterable), shape, at=iterable)

    def visit_For(self, node: ast.For) -> ast.stmt:
        node.iter = self._iterable(node.iter, node.target)
        node.target = self.visit(node.target)
        node.body = [self._deadline(node), *self._statements(node.body)]
        node.orelse = self._statements(node.orelse)
        return node

    def visit_While(self, node: ast.While) -> ast.stmt:
        node.test = self.visit(node.test)
        node.body = [self._deadline(node), *self._statements(node.body)]
        node.orelse = self._statements(node.orelse)
        return node

    def visit_comprehension(self, node: ast.comprehension) -> ast.comprehension:
        iterable = node.iter
        node.iter = self._iterable(iterable, node.target)
        outer, self._is_local = self._is_local, True
        node.target = self.visit(node.target)
        self._is_local = outer
        running = ast.UnaryOp(ast.Not(), self._call("expired", at=iterable), **_at(iterable))
        step = ast.BoolOp(ast.Or(), [running, self._call("stop", at=iterable)], **_at(iterable))
        node.ifs = [step, *(self.visit(test) for test in node.ifs)]
        return node

    # -- assignment

    def visit_Assign(self, node: ast.Assign) -> ast.stmt:
        node.value = self.visit(node.value)
        shapes = tuple(_shape(target) for target in node.targets)
        node.targets = [self.visit(target) for target in node.targets]
        if len(shapes) == 1 and shapes[0]:
            node.value = self._call("unpack", node.value, self._constant(shapes[0], node), at=node.value)
        elif any(shapes):
            # ``a, b = c = value`` becomes ``(a, b), c = ...``, so that ``c`` gets the value itself.
            node.value = self._call("unpack_each", node.value, self._constant(shapes, node), at=node.value)
            node.targets = [ast.Tuple(node.targets, ast.Store(), **_at(node))]
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.stmt | list[ast.stmt]:
        if self._in_class:
            # A class body keeps its annotations: NamedTuple and similar bases read them.
            self.generic_visit(node)
            return node
        # An annotation outside a class body is not evaluated.
        if node.value is None:
            return ast.Pass(**_at(node))
        return self.visit_Assign(ast.Assign([node.target], node.value, **_at(node)))

    # -- functions and classes

    def _checked_parameters(self, args: ast.arguments, at: ast.AST) -> list[tuple[str, str]]:
        """``(parameter, guard)`` for each parameter; C code can pass a script's function anything."""
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
            if arg is not None:
                arg.annotation = None  # parameter annotations are not evaluated
                self._refuse_binding(arg.arg, at)
        checks = [(arg.arg, "check") for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
        if args.vararg:
            checks.append((args.vararg.arg, "check_all"))
        if args.kwarg:
            checks.append((args.kwarg.arg, "check_values"))
        return checks

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.stmt:
        self._refuse_binding(node.name, node)
        node.returns = None
        checks = self._checked_parameters(node.args, node)
        node.args = self.visit(node.args)
        outer = self._in_class, self._is_local
        self._in_class, self._is_local = False, True
        has_docstring = ast.get_docstring(node, clean=False) is not None
        prologue: list[ast.stmt] = [self._deadline(node)]
        for name, guard in checks:
            value = ast.Name(name, ast.Load(), **_at(node))
            assign: ast.stmt = ast.Assign([ast.Name(name, ast.Store(), **_at(node))], self._call(guard, value, at=node), **_at(node))
            if guard == "check":
                # ``check`` starts with this test. Inline, it saves a call for each plain argument.
                new = ast.Compare(self._call("type", value, at=node), [ast.NotIn()], [self._guard("safe_types", node)], **_at(node))
                assign = ast.If(new, [assign], [], **_at(node))
            prologue.append(assign)
        body = self._statements(node.body)
        node.body = [*body[:has_docstring], *prologue, *body[has_docstring:]]
        self._in_class, self._is_local = outer
        return node

    def visit_Lambda(self, node: ast.Lambda) -> ast.expr:
        checks = self._checked_parameters(node.args, node)
        node.args = self.visit(node.args)
        outer, self._in_class = self._in_class, False
        body = self.visit(node.body)
        self._in_class = outer
        # ``enter(a, b, *args, **kw)`` returns None, so ``or`` goes on to the body.
        enter = ast.Call(self._guard("enter", body), [], [], **_at(body))
        for name, guard in checks:
            value = ast.Name(name, ast.Load(), **_at(body))
            if guard == "check_values":
                enter.keywords.append(ast.keyword(None, value, **_at(body)))
            else:
                enter.args.append(ast.Starred(value, ast.Load(), **_at(body)) if guard == "check_all" else value)
        node.body = ast.BoolOp(ast.Or(), [enter, body], **_at(body))
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> list[ast.stmt]:
        self._refuse_binding(node.name, node)
        # A function of the script may take a tool's name, because what it returns has been checked. A
        # class may not: its metaclass can return anything, also to a direct call from an earlier cell.
        self._refuse_tool(node.name, node)
        node.bases = [self.visit(base) for base in node.bases]
        for keyword in node.keywords:
            if keyword.arg != "metaclass":
                raise _Refusal(node, f"Unsupported class keyword argument '{keyword.arg}'")
            keyword.value = self._call("callee", self.visit(keyword.value), at=keyword.value)
        outer = self._in_class, self._class_name
        self._in_class, self._class_name = True, node.name
        node.body = self._statements(node.body)
        self._in_class, self._class_name = outer
        # A metaclass can be any callable, so the class statement binds a call result.
        checked = ast.Assign(
            [ast.Name(node.name, ast.Store(), **_at(node))],
            self._call("check", ast.Name(node.name, ast.Load(), **_at(node)), at=node),
            **_at(node),
        )
        return [node, checked]

    # -- statements that bind or catch

    def visit_With(self, node: ast.With) -> ast.stmt:
        for item in node.items:
            shape = self._constant(_shape(item.optional_vars), node)
            item.context_expr = self._call("managed", self.visit(item.context_expr), shape, at=item.context_expr)
            if item.optional_vars is not None:
                item.optional_vars = self.visit(item.optional_vars)
        node.body = self._statements(node.body)
        return node

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.ExceptHandler:
        self._refuse_binding(node.name, node)
        if not self._is_local:
            self._refuse_tool(node.name, node)
        if node.type is None:
            node.type = self._guard("any_error", node)
        else:
            node.type = self._call("catchable", self.visit(node.type), at=node.type)
        node.body = self._statements(node.body)
        return node

    def visit_Global(self, node: ast.Global) -> ast.stmt:
        for name in node.names:
            self._refuse_binding(name, node)
            self._refuse_tool(name, node)
        return node

    def visit_Assert(self, node: ast.Assert) -> ast.stmt:
        if node.msg is None:
            node.msg = self._constant(f"Assertion failed: {ast.unparse(node.test)}", node)
        self.generic_visit(node)
        return node

    def visit_Import(self, node: ast.Import) -> list[ast.stmt]:
        out: list[ast.stmt] = []
        for alias in node.names:
            target = alias.asname or alias.name.split(".", 1)[0]
            self._refuse_binding(target, node)
            args = [self._constant(value, node) for value in (alias.name, alias.asname, target)]
            out.append(ast.Assign([ast.Name(target, ast.Store(), **_at(node))], self._call("import_", *args, at=node), **_at(node)))
        return out

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.stmt | list[ast.stmt]:
        if node.names[0].name == "*":
            return ast.Expr(self._call("import_star", self._constant(node.module, node), at=node), **_at(node))
        out: list[ast.stmt] = []
        for alias in node.names:
            target = alias.asname or alias.name
            self._refuse_binding(target, node)
            args = [self._constant(value, node) for value in (node.module, alias.name, target)]
            out.append(ast.Assign([ast.Name(target, ast.Store(), **_at(node))], self._call("import_from", *args, at=node), **_at(node)))
        return out


def _bind(code: types.CodeType, guards: dict[str, Any], source: _Source) -> types.CodeType:
    """Swap the guards into *code* and every code object inside it, and append *source*."""
    consts: list[Any] = []
    for value in code.co_consts:
        if isinstance(value, types.CodeType):
            value = _bind(value, guards, source)
        elif type(value) is str and value.startswith(_PLACEHOLDER):
            value = guards[value[len(_PLACEHOLDER):]]
        consts.append(value)
    return code.replace(co_consts=(*consts, source))


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


def _refuse(message: str) -> NoReturn:
    raise InterpreterError(message)


def _from_this_frame(func: Callable[..., Any]) -> Callable[..., Any]:
    """Call *func* from a frame with the normal builtins.

    NumPy's C file functions take ``open`` from the builtins of the calling Python frame
    (numpy/_core/src/common/npy_compat, npy_PyFile_OpenFile), and a script's builtins have none.
    """

    @functools.wraps(func)
    def call(*args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    return call


def _needs_normal_builtins(func: Any) -> bool:
    name = getattr(func, "__name__", "")
    if name == "fromfile":
        return getattr(func, "__module__", "") == "numpy"
    numpy: Any = sys.modules.get("numpy")
    if name != "tofile" or numpy is None:
        return False
    return func is numpy.ndarray.tofile or (type(func) is _BuiltinMethod and isinstance(func.__self__, numpy.ndarray))


def _is_module_level(value: Any) -> bool:
    """True when a module holds *value* under its own name, so keeping a reference to it costs nothing."""
    module = sys.modules.get(getattr(value, "__module__", None) or "")
    name = getattr(value, "__name__", None)
    return isinstance(name, str) and module is not None and vars(module).get(name) is value


@final
class _KeptItem:
    """The owner in ``owner[key] += value``. Reads are checked; *keep* records the stored value when last.

    A last plain assignment also stores into one, over an empty dict, as its final target to record its value.
    """

    __slots__ = ("_check", "_keep", "_owner")

    def __init__(self, owner: Any, check: Callable[[Any], Any], keep: Callable[[Any], Any] | None = None) -> None:
        self._owner = owner
        self._check = check
        self._keep = keep

    def __getitem__(self, key: Any) -> Any:
        return self._check(self._owner[key])

    def __setitem__(self, key: Any, value: Any) -> None:
        self._owner[key] = value
        if self._keep is not None:
            self._keep(value)


@final
class _KeptAttribute:
    """The owner in ``owner.name += value``. Reads are checked; *keep* records the stored value when last."""

    __slots__ = ("_kept",)
    _kept: tuple[Any, Callable[[Any], Any], Callable[[Any], Any] | None]  # pyright: ignore[reportUninitializedInstanceVariable]  (__init__ goes past __setattr__)

    def __init__(self, owner: Any, check: Callable[[Any], Any], keep: Callable[[Any], Any] | None = None) -> None:
        object.__setattr__(self, "_kept", (owner, check, keep))

    def __getattribute__(self, name: str) -> Any:
        owner, check, _keep = object.__getattribute__(self, "_kept")
        return check(getattr(owner, name))

    def __setattr__(self, name: str, value: Any) -> None:
        owner, _check, keep = object.__getattribute__(self, "_kept")
        setattr(owner, name, value)
        if keep is not None:
            keep(value)


@final
class _Managed:
    """A script's context manager, with the entered value checked.

    ``__exit__`` can suppress an ordinary error but not the time limit, a host stop or an exit.
    """

    __slots__ = ("_check", "_manager")

    def __init__(self, manager: Any, check: Callable[[Any], Any]) -> None:
        self._manager = manager
        self._check = check

    def __enter__(self) -> Any:
        return self._check(self._manager.__enter__())

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, trace: types.TracebackType | None) -> Any:
        if exc is None or isinstance(exc, Exception):
            return self._manager.__exit__(kind, exc, trace)
        # The error that ends the script is on its way and matters more than one from here.
        with contextlib.suppress(Exception):
            self._manager.__exit__(kind, exc, trace)
        return False


def _limit_message(timeout_seconds: float | None) -> str:
    if timeout_seconds is None:
        return "Code execution ran past its deadline"
    return f"Code execution exceeded the maximum execution time of {timeout_seconds} seconds"


@final
class Runner:
    """Runs one script at a time and stops it at its deadline.

    Executors that share a runner share its deadline and guards. A script can call functions that another
    executor made, and those stop at this script's deadline only if both executors have the same runner.
    An executor gets a runner of its own unless it is given one. ``evaluate`` refuses a second thread that
    enters while a script is running. That check is not a lock, so threads that start scripts independently
    each need a runner of their own. ``time_limited`` joins the running script's deadline.

    A script on the fallback thread (``call_on_thread``) can outlive its time limit. With *drain_on_timeout*
    the engine waits for it before the caller gets the timeout; without it the caller calls ``drain`` later,
    before the next run.
    """

    def __init__(self, *, drain_on_timeout: bool = True) -> None:
        self.drain_on_timeout = drain_on_timeout
        # Holding this lock means that time is up. ``locked`` is a C call without arguments that
        # returns a bool, the cheapest test compiled code can make of something that changes.
        self._time_up = threading.Lock()
        self.expired = self._time_up.locked
        self.active = False
        self.thread_ident = 0
        self.limit_message = ""
        self.value: Any = None
        self.state: dict[Any, Any] = {}
        self._verdicts: list[Callable[[], Any]] = []
        self._changed = threading.Condition()
        self._deadline: float | None = None
        self._next_look: float | None = None
        self._watchdog: threading.Thread | None = None
        self._guard_sets: OrderedDict[Any, _Guards] = OrderedDict()
        # A script left running on the fallback thread: its future, the seconds to wait for it, its pool.
        self._pending: tuple[Future[Any], float, ThreadPoolExecutor] | None = None
        # What ``drain`` calls once that script has ended.
        self._when_drained: Callable[[], Any] | None = None

    def begin(
        self,
        timeout_seconds: float | None,
        *,
        deadline: float | None = None,
        watchdog_delay: float = _WATCHDOG_DELAY_SEC,
    ) -> None:
        """Start a run on this thread. ``end`` has to follow, however the run goes."""
        self.thread_ident = threading.get_ident()
        self.limit_message = _limit_message(timeout_seconds)
        with self._changed:
            self._deadline = None
            if deadline is None and timeout_seconds is not None:
                deadline = time.monotonic() + timeout_seconds
            # The caller can give up on a worker thread before the script begins there. ``abandon`` found no active run
            # to stop then, so the script has to start with its time up.
            abandoned = self._pending is not None and not self._pending[0].done()
            if abandoned or (deadline is not None and deadline <= time.monotonic()):
                self.expire()
            else:
                if self.expired():
                    self._time_up.release()
                if deadline is not None:
                    self._watch_until(deadline + watchdog_delay)
            # Under the lock, so that ``abandon`` either finds the run active or has come before the check above.
            self.active = True

    @property
    def deadline(self) -> float | None:
        return self._deadline

    def end(self) -> None:
        """Forget the run. A second call finishes the work when an alarm cut the first one short.

        The deadline stays armed until ``begin`` sets the next one, so a thread the script started stops at it too.
        """
        self._forget_verdicts()
        # From here on ``_repeat_alarm`` lets the alarm pass: the script has ended, and what follows has to finish.
        self.active = False
        with self._changed:
            self.value, self.state = None, {}

    def running_here(self) -> bool:
        """Whether this thread is inside a run."""
        return self.active and self.thread_ident == threading.get_ident()

    def expire(self) -> None:
        self._time_up.acquire(blocking=False)

    def abandon(self) -> _Frames | None:
        """Give up waiting for a script on another thread. It stops at its next deadline check.

        Returns where the script was, or ``None`` if it has ended by itself or not begun.
        """
        with self._changed:
            if not self.active:
                return None
            self.expire()
            return _running_frames(self.thread_ident)

    def _watch_until(self, deadline: float) -> None:
        """Have the time run out at *deadline*, whatever the script does to signals and handlers.

        The thread sleeps on between runs and ends when it wakes with no deadline set. A new run wakes it only
        if it would look too late.
        """
        self._deadline = deadline
        # A forked child inherits the slot but not the thread.
        if self._watchdog is None or not self._watchdog.is_alive():
            # Scripts run outside the LibreOffice process, so there is no UNO object this thread could touch.
            watchdog = threading.Thread(target=self._watch, name="py-time-limit", daemon=True)  # nosemgrep: raw-uno-thread-ban
            watchdog.start()
            # Set after the start, which can fail: a slot holding a thread that never ran would leave every later run unwatched.
            self._watchdog = watchdog
        elif self._next_look is None or self._next_look > deadline:
            # All, because in a forked child the parent's watchdog is still listed as the first waiter.
            self._changed.notify_all()

    def _watch(self) -> None:
        with self._changed:
            while self._deadline is not None:
                now = time.monotonic()
                if now >= self._deadline:
                    self._deadline = None
                    self.expire()
                    break
                self._next_look = self._deadline
                # A longer wait, such as for an infinite limit, is an OverflowError.
                self._changed.wait(min(self._deadline - now, threading.TIMEOUT_MAX))
            self._next_look = None
            self._watchdog = None

    def note_verdict(self, forget: Callable[[], Any]) -> None:
        """Remember how to drop a verdict on an object of the script. A class of a script holds its whole session."""
        if len(self._verdicts) >= _MAX_VERDICTS:
            self._forget_verdicts()
        self._verdicts.append(forget)

    def _forget_verdicts(self) -> None:
        noted = self._verdicts[:]
        for forget in noted:
            forget()
        del self._verdicts[: len(noted)]

    @contextlib.contextmanager
    def time_limited(self, seconds: float) -> Generator[None]:
        """Stop script code that is called outside a run after *seconds*, with ``ExecutionTimeoutError``.

        The deadline of the last run stays armed. Without a new one, a function of the script would fail here once that has passed.
        """
        if self.active:
            yield
            return
        self.begin(seconds, watchdog_delay=0.0)
        try:
            yield
        finally:
            self.end()

    def guards_for(self, static_tools: dict[str, Any], authorized_imports: list[str]) -> _Guards:
        """The guards for the active policy and these tools, reused so that verdicts and compiled cells carry over."""
        key = (
            frozenset(authorized_imports),
            active_policy(),
            # The guards hold the tools, so an id in the key cannot be reused while the entry exists.
            frozenset((name, id(tool)) for name, tool in static_tools.items()),
        )
        guards = self._guard_sets.get(key)
        if guards is None:
            guards = self._guard_sets[key] = _Guards(static_tools, authorized_imports, self)
            if len(self._guard_sets) > _MAX_POLICIES:
                self._guard_sets.popitem(last=False)
        self._guard_sets.move_to_end(key)
        return guards

    def call_on_thread(
        self,
        func: Callable[[], Any],
        timeout_seconds: float,
        *,
        message: str | None = None,
    ) -> Any:
        """Call *func* on another thread and return its result, for when no alarm can be installed.

        The thread runs in a copy of the caller's context, so the policy and the embedding application's
        context variables hold there too. It cannot be killed: the deadline check stops Python code, but a
        blocked C call runs until it returns. A Ctrl-C that ends the wait abandons a script that is still running.
        """
        pool = ThreadPoolExecutor(max_workers=1)
        future: Future[Any] = pool.submit(copy_context().run, func)
        # The grace has to exceed the usual overrun of a script that does stop, such as a time.sleep slightly
        # over the limit. With exactly timeout_seconds it would race that script and report it as stuck.
        left_running = (future, min(max(float(timeout_seconds), 0.0) + 2.0, threading.TIMEOUT_MAX), pool)
        try:
            result = future.result(timeout=min(timeout_seconds, threading.TIMEOUT_MAX))
        except FuturesTimeoutError:
            self._pending = left_running
            raise ExecutionTimeoutError(_limit_message(timeout_seconds) if message is None else message)
        except BaseException:
            # The script's own exception arrives here too, with the future done.
            if future.done() or future.cancel():
                pool.shutdown(wait=False)
            else:
                self._pending = left_running
                self.abandon()
            raise
        pool.shutdown(wait=False)
        return result

    def when_drained(self, func: Callable[[], Any]) -> None:
        """Have ``drain`` call *func* once the script left on the fallback thread has ended. Without such a script nothing happens."""
        if self._pending is not None:
            self._when_drained = func

    def still_running(self) -> bool:
        """Whether a script left on the fallback thread has not ended yet.

        One that has ended is drained here, so what ``when_drained`` was given runs before the next script and not after it.
        """
        return self._pending is not None and (not self._pending[0].done() or self.drain())

    def drain(self) -> bool:
        """Wait for a script left running on the fallback thread. True means that it is still running.

        Such a script cannot be stopped, so a worker process should exit. The wait is bounded, and there is
        none when no script was left behind. A script that is still running stays on record, so a later call
        waits for it again. The call that finds it ended calls the function given to ``when_drained``.
        """
        if self._pending is None:
            return False
        future, grace, pool = self._pending
        try:
            # exception(), not result(): the timeout is already the outcome, so the script's own later error is not raised here.
            future.exception(timeout=grace)
        except FuturesTimeoutError:
            return True
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        self._pending = None
        when_drained, self._when_drained = self._when_drained, None
        if when_drained is not None:
            when_drained()
        return False


@final
class _ToolObject:
    """A tool that is an object, such as a smolagents ``Tool``: a call is checked, and every other attribute is the tool's.

    The slots have dunder names, which a script may not read, so it cannot take the tool out unchecked.
    """

    __slots__ = ("__checked__", "__tool__", "__weakref__")  # pyright: ignore[reportUninitializedInstanceVariable]  (__weakref__ is CPython's)

    def __init__(self, checked: Callable[..., Any], tool: Any) -> None:
        self.__checked__ = checked
        self.__tool__ = tool

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.__checked__(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__tool__, name)


_FUNCTION_TYPES = (types.FunctionType, types.BuiltinFunctionType, types.MethodType, functools.partial)
_WRAPPER_ASSIGNMENTS = frozenset(functools.WRAPPER_ASSIGNMENTS)


@final
class _Guards:
    """The guard functions for one policy, with the verdicts they remember.

    A verdict depends on the policy, so an instance is only used for the policy and tools it was
    built for (see ``Runner.guards_for``). It outlives the sessions that use it: what a verdict keeps
    alive is dropped at the end of the run (``Runner.end``), unless a module holds it anyway.
    """

    def __init__(self, static_tools: dict[str, Any], authorized_imports: list[str], run: Runner) -> None:
        self._run = run
        self._imports = authorized_imports
        self._static_tools = static_tools
        self.codes: OrderedDict[Any, types.CodeType] = OrderedDict()
        self._unchecked_tools: dict[int, Callable[..., Any]] = {}
        # id -> a wrapper made here. It is what the script holds already, and wrapping it again would give another object.
        self._adapted: weakref.WeakValueDictionary[int, Any] = weakref.WeakValueDictionary()
        self.table = self._make_guards()
        self.tool_names = frozenset(static_tools)
        self.direct = frozenset(name for name in _DIRECT_TOOLS if static_tools.get(name) is _gates.BASE_PYTHON_TOOLS[name]) | {"super"}
        self.tools = {
            name: tool if name in self.direct or isinstance(tool, type) else self._checked_tool(tool)
            for name, tool in static_tools.items()
        }
        if "map" in self.direct:
            self.tools["map"] = self.table["map"]
        self.builtins: dict[str, Any] = {
            "__build_class__": builtins.__build_class__,
            # C code imports through the ``__import__`` of the running frame's builtins (CPython import.c, PyImport_Import).
            "__import__": builtins.__import__,
            "super": super,
            **_gates.ERRORS,
        }

    # -- guards

    def _checked_tool(self, tool: Callable[..., Any]) -> Callable[..., Any]:
        """*tool* with its result checked, also when C code (``map``, ``sorted``) is what calls it."""
        check, callee, stop = self.table["check"], self.table["callee"], self.table["stop"]
        run = self._run

        @functools.wraps(tool)
        def checked(*args: Any, **kwargs: Any) -> Any:
            if run.expired():
                stop()
            return check(callee(tool)(*args, **kwargs))

        # ``inspect.unwrap`` reads this and would give C code or a script the unchecked tool.
        del checked.__wrapped__
        given: Callable[..., Any] = checked if isinstance(tool, _FUNCTION_TYPES) else _ToolObject(checked, tool)
        self._unchecked_tools[id(given)] = tool
        self._adapted[id(given)] = given
        return given

    def _make_guards(self) -> dict[str, Any]:
        # Closures over local names: every script step goes through these, and a local is the fastest lookup.
        run = self._run
        imports = self._imports
        static_tools = self._static_tools
        policy = active_policy()
        opens_sys = "sys" in _gates._extras_roots(policy, imports)

        def under_policy(func: Callable[..., Any], *args: Any) -> Any:
            """Call *func* under the ``Policy`` of these guards, also in a thread that the script started.

            Such a thread has an empty context, where the default policy asks the host's rule. File access
            in a thread of the script stays refused even under ``files=True``, because the file gate reads
            the thread's own policy.
            """
            if not isinstance(policy, Policy):
                return func(*args)
            with applied(policy):
                return func(*args)
        safe_types: set[type] = set(_SAFE_TYPES)
        methods: set[tuple[Any, ...]] = set(_PLAIN_METHODS)
        # The pairs for which reading the name from an instance always gives that same method: the type
        # defines it in C, looks attributes up in the usual way, and its instances have no ``__dict__``.
        fixed_methods: set[tuple[Any, ...]] = set(_PLAIN_METHODS)
        # id -> (object, what the script gets for it). Holding the object keeps the id from being reused.
        entered: dict[int, tuple[Any, Any]] = {}
        called: dict[int, tuple[Any, Any]] = {}
        # The same for a callable the script gets as it is, held weakly: ``df.iloc`` is a new object on every read
        # and holds its frame.
        entered_live: weakref.WeakValueDictionary[int, Any] = weakref.WeakValueDictionary()
        called_live: weakref.WeakValueDictionary[int, Any] = weakref.WeakValueDictionary()
        adapted = self._adapted
        unchecked_tools = self._unchecked_tools
        function_type, method_type, builtin_method = types.FunctionType, types.MethodType, _BuiltinMethod

        def remember(verdicts: dict[int, tuple[Any, Any]], value: Any, result: Any) -> None:
            if len(verdicts) >= _MAX_VERDICTS:
                # The alarm can stop this loop anywhere, so the replacements stay in place throughout.
                for known in list(verdicts):
                    if known not in replacements:
                        verdicts.pop(known, None)
            if not _is_module_level(value):
                run.note_verdict(functools.partial(verdicts.pop, id(value), None))
            verdicts[id(value)] = (value, result)

        def remember_callable(
            verdicts: dict[int, tuple[Any, Any]], live: weakref.WeakValueDictionary[int, Any], value: Any, result: Any
        ) -> None:
            if result is value and not _is_module_level(value):
                try:
                    live[id(value)] = value
                    return
                except TypeError:
                    pass  # its type has no weak references
            remember(verdicts, value, result)

        def hashes_normally(kind: type) -> bool:
            # A set of types runs the ``__hash__`` and ``__eq__`` of their metaclass, which can be the script's.
            meta: Any = type(kind)
            return meta.__hash__ is type.__hash__ and meta.__eq__ is type.__eq__

        def is_script_function(func: types.FunctionType) -> bool:
            return is_script_code(func.__code__)

        def calls_script(value: Any) -> bool:
            """Whether *value* is an instance whose call only runs a function of a script, so it needs no check as a callable.

            That check reads ``__name__`` and more from the instance, where a script's ``__getattr__`` would answer
            and have its own ``self`` checked again, without end. What ``check_safer_result`` refuses for its
            type, such as a module or a loader, is still checked.
            """
            call = getattr(type(value), "__call__", None)
            return (
                type(call) is function_type
                and is_script_function(call)
                and not isinstance(value, (type, types.ModuleType, dict, importlib.machinery.ModuleSpec, importlib.abc.Loader))
            )

        def check(value: Any) -> Any:
            """The value the script may hold for *value*; raises InterpreterError when there is none."""
            return value if type(value) in safe_types else check_new(value)

        def check_new(value: Any) -> Any:
            kind: Any = type(value)
            if kind is list:
                # What the import system reads. These are found by identity, whichever object or function handed them over.
                if value is sys.path and not opens_sys:
                    return tuple(value)
                if value is sys.meta_path or value is sys.path_hooks:
                    _refuse(f"Forbidden access to sys.{'meta_path' if value is sys.meta_path else 'path_hooks'}")
                return value
            if kind is dict:
                if value is sys.modules or value is sys.path_importer_cache:
                    return types.MappingProxyType(value)
                if "__builtins__" in value or "__build_class__" in value:
                    _refuse("Forbidden access to module namespace")
                if "__spec__" in value:
                    under_policy(_gates.check_safer_result, value, imports)
                return value
            if kind is function_type and is_script_function(value):
                return value
            if kind is builtin_method and (type(value.__self__), value.__name__) in methods:
                return value
            verdict = entered.get(id(value))
            if verdict is not None and verdict[0] is value:
                return verdict[1]
            if entered_live.get(id(value)) is value:
                return value
            if kind is _gates._DelegatingSafeModule:
                # ``_gates.evaluate_import`` returns ``_gates``'s wrappers of ``operator`` and ``string``; hand out
                # this engine's.
                return replacements[id(_gates._REAL_MODULES[id(value)])][1]
            if isinstance(value, (types.FrameType, types.CodeType)):
                _refuse(f"Forbidden access to {kind.__name__} object")
            if isinstance(value, _ENGINE_TYPES) or any(value is engine for engine in _ENGINE_TYPES):
                _refuse("Forbidden access to the script engine")
            if isinstance(value, functools.partial):
                # Not remembered: a script can change ``keywords`` later.
                func, args, keywords = check(value.func), check_all(value.args), check_values(value.keywords)
                if func is value.func and args is value.args and all(keywords[name] is value.keywords[name] for name in keywords):
                    return value
                return functools.partial(func, *args, **keywords)
            if calls_script(value):
                # Not ``remember_callable``: it reads the instance's ``__name__`` too.
                with contextlib.suppress(TypeError):  # its type has no weak references
                    entered_live[id(value)] = value
                return value
            under_policy(_gates.check_safer_result, value, imports)
            if isinstance(value, types.ModuleType):
                remember(entered, value, value)
                return value
            if callable(value):
                result = adapt(value)
                if kind is not builtin_method and kind is not method_type:
                    remember_callable(entered, entered_live, value, result)
                return result
            if hashes_normally(kind) and not isinstance(value, (dict, importlib.machinery.ModuleSpec, importlib.abc.Loader)):
                if len(safe_types) >= _MAX_VERDICTS:
                    safe_types.clear()
                    safe_types.update(_SAFE_TYPES)
                if not _is_module_level(kind):
                    run.note_verdict(functools.partial(safe_types.discard, kind))
                safe_types.add(kind)
            return value

        def adapt(func: Any) -> Any:
            """*func*, or what the script gets instead of it. The policy has already allowed *func*."""
            if adapted.get(id(func)) is func:
                return func
            result = safe_version(func)
            if result is not func:
                adapted[id(result)] = result
            return result

        def by_name(func: Callable[..., Any], parameter: str) -> Callable[..., Any]:
            """*func*, which finds an object by name, held to what the script may import and hold.

            The result is checked here because C code (``map``) can pass it on without the script seeing it.
            ``mock.patch.dict`` is a class, and a script gets a function for it too.
            """

            @functools.wraps(func)
            def find(*args: Any, **kwargs: Any) -> Any:
                under_policy(_gates.check_named_module, func, parameter, args, kwargs, imports)
                return check(func(*args, **kwargs))

            # ``inspect.unwrap`` reads this and would give C code the unchecked function.
            del find.__wrapped__
            return find

        def step(func: Any) -> Any:
            """*func* for C code that calls it with the items of an iterable: it takes and gives only what a script may hold."""
            func = callee(func)
            if id(func) in _PLAIN_FUNCTION_IDS or (type(func) is function_type and is_script_function(func)):
                return func  # a script's function checks its own parameters
            if isinstance(func, functools.partial):
                return lambda *args: check(callee(func)(*check_all(args)))
            return lambda *args: check(func(*check_all(args)))

        class Map(builtins.map):  # pyright: ignore[reportMissingTypeArgument]
            def __new__(cls, func: Any, /, *iterables: Any, **options: Any) -> Any:
                return super().__new__(cls, step(func), *iterables, **options)

        class Starmap(itertools.starmap):  # pyright: ignore[reportMissingTypeArgument]
            def __new__(cls, func: Any, iterable: Any, /) -> Any:
                return super().__new__(cls, step(func), iterable)

        class Accumulate(itertools.accumulate):  # pyright: ignore[reportMissingTypeArgument]
            def __new__(cls, iterable: Any, func: Any = None, *, initial: Any = None) -> Any:
                return super().__new__(cls, iterable, None if func is None else step(func), initial=initial)

        def reduce(func: Any, iterable: Any, /, *initial: Any, **options: Any) -> Any:
            return functools.reduce(step(func), iterable, *initial, **options)

        for replaced, stand_in in ((builtins.map, Map), (itertools.starmap, Starmap), (itertools.accumulate, Accumulate), (functools.reduce, reduce)):
            stand_in.__name__ = stand_in.__qualname__ = replaced.__name__
            stand_in.__module__ = replaced.__module__

        def safe_version(func: Any) -> Any:
            owner = getattr(func, "__self__", None)
            name = getattr(func, "__name__", "")
            if name in _FORMAT_NAMES and isinstance(owner, str):
                return functools.partial(format_text, owner) if name == "format" else functools.partial(format_map_text, owner)
            if name in _ALARM_FUNCTIONS and getattr(func, "__module__", "") in ("signal", "_signal"):
                _refuse(f"Forbidden access to function: {name}")
            parameter = _gates.by_name_parameter(func)
            if parameter is not None:
                return by_name(func, parameter)
            return _from_this_frame(func) if _needs_normal_builtins(func) else _gates._maybe_wrap_callable(func)

        def callee(func: Any) -> Any:
            """What to call for a call of *func*."""
            kind: Any = type(func)
            if kind is builtin_method:
                if (type(func.__self__), func.__name__) in methods:
                    return func
            elif kind is function_type:
                if is_script_function(func):
                    return func
            elif kind is method_type:
                inner = func.__func__
                if type(inner) is function_type and is_script_function(inner):
                    return func
                verdict = called.get(id(inner))
                if verdict is not None and verdict[0] is inner and verdict[1] is inner:
                    return func
            verdict = called.get(id(func))
            if verdict is not None and verdict[0] is func:
                return verdict[1]
            if called_live.get(id(func)) is func:
                return func
            return callee_new(func)

        def callee_new(func: Any) -> Any:
            if not callable(func):
                return func  # the call itself raises CPython's TypeError
            if id(func) in unchecked_tools:
                # A direct call checks the result itself, so it takes the tool without its wrapper.
                tool = callee(unchecked_tools[id(func)])
                remember(called, func, tool)
                return tool
            if calls_script(func):
                result = check(func)
                # ``check`` does not remember a ``functools.partial``, whose ``keywords`` can change.
                if entered_live.get(id(func)) is func:
                    called_live[id(func)] = func
                return result
            kind: Any = type(func)
            name = getattr(func, "__name__", None)
            if (
                kind is builtin_method
                and func.__module__ == "builtins"
                and not any(func is tool for tool in static_tools.values())
            ):
                _refuse(f"Invoking a builtin function that has not been explicitly added as a tool is not allowed ({name}).")
            if (
                isinstance(name, str)
                and name.startswith("__")
                and name.endswith("__")
                and name not in static_tools
                and name not in _gates.ALLOWED_DUNDER_METHODS
            ):
                _refuse(f"Forbidden call to dunder function: {name}")
            result = check(func)
            if isinstance(func, functools.partial):
                return result
            owner: Any = getattr(func, "__self__", None)
            if kind is builtin_method and not isinstance(owner, types.ModuleType):
                # A bound method is a new object on every read, so the verdict is kept for its owner's type.
                if result is func and owner is not None and not isinstance(owner, type) and hashes_normally(type(owner)):
                    if len(methods) >= _MAX_VERDICTS:
                        for known in (methods, fixed_methods):
                            known.clear()
                            known.update(_PLAIN_METHODS)
                    owner_kind = type(owner)
                    if not _is_module_level(owner_kind):
                        run.note_verdict(functools.partial(methods.discard, (owner_kind, name)))
                    methods.add((owner_kind, name))
            elif kind is method_type:
                if result is func:
                    inner: Any = getattr(func, "__func__")  # noqa: B009 - the checkers take func for a plain function here
                    if type(inner) is function_type:
                        remember(called, inner, inner)
            else:
                remember_callable(called, called_live, func, result)
            return result

        def method(owner: Any, name: str) -> Any:
            """``callee(owner.name)``."""
            func = getattr(owner, name)
            kind: Any = type(owner)
            if (kind, name) in fixed_methods:
                return func
            if type(func) is not builtin_method:
                return callee(func)
            verdict = called.get(id(func))
            if verdict is not None and verdict[0] is func:
                return verdict[1]
            result = callee(func)
            if kind is types.ModuleType:
                # The module holds this object, as ``random`` holds a method of its shared generator.
                remember(called, func, result)
            elif (
                func.__name__ == name
                and (kind, name) in methods
                and kind.__dictoffset__ == 0
                and kind.__getattribute__ is object.__getattribute__
                and _is_module_level(kind)
                and type(getattr(kind, name, None)) is types.MethodDescriptorType
            ):
                fixed_methods.add((kind, name))
            return result

        def attribute(owner: Any, name: str) -> Any:
            value = getattr(owner, name)
            return value if type(value) in safe_types else check_new(value)

        def named_attribute(owner: Any, name: Any, *default: Any) -> Any:
            """``getattr`` for a name that is only known at run time."""
            if isinstance(name, str) and _gates.is_forbidden_dunder_attribute(name):
                _refuse(f"Forbidden access to dunder attribute: {name}")
            return check(getattr(owner, name, *default))

        def attrgetter(*names: Any) -> Any:
            if not names or not all(isinstance(name, str) for name in names):
                return operator.attrgetter(*names)  # CPython's TypeError

            def read(owner: Any, dotted: str) -> Any:
                for name in dotted.split("."):
                    owner = named_attribute(owner, name)
                return owner

            if len(names) == 1:
                return lambda owner: read(owner, names[0])
            return lambda owner: tuple(read(owner, name) for name in names)

        def methodcaller(name: Any, *args: Any, **kwargs: Any) -> Any:
            if not isinstance(name, str):
                raise TypeError("method name must be a string")
            return lambda owner: check(callee(named_attribute(owner, name))(*args, **kwargs))

        def call(func: Any, /, *args: Any, **kwargs: Any) -> Any:
            return check(callee(func)(*args, **kwargs))

        for tool in (attrgetter, methodcaller, call):
            tool.__qualname__ = tool.__name__  # CPython's TypeError for wrong arguments shows it

        class Formatter(string.Formatter):
            def get_field(self, field_name: str, args: Any, kwargs: Any) -> Any:
                first, rest = _gates._string.formatter_field_name_split(field_name)
                steps = list(rest)
                for is_attribute, key in steps:
                    if is_attribute and _gates.is_forbidden_dunder_attribute(str(key)):
                        _refuse(f"Forbidden access to dunder attribute: {key}")
                value = check(self.get_value(first, args, kwargs))
                for is_attribute, key in steps:
                    value = named_attribute(value, key) if is_attribute else check(value[key])
                return value, first

        class TextFormatter(Formatter):
            """``str.format``, which also numbers ``{.name}`` and ``{[0]}``. Before Python 3.14 ``string.Formatter`` numbers only ``{}``.

            One object formats one text. ``'{} {0}'`` works here, where CPython refuses to mix the two kinds.
            """

            def __init__(self) -> None:
                self._numbers: Iterator[int] = itertools.count()

            def parse(self, format_string: Any) -> Iterator[tuple[Any, ...]]:
                # A nested format spec is parsed while its field waits here, so the numbers come in CPython's order.
                for literal, field, spec, conversion in super().parse(format_string):
                    if field is not None and field[:1] in ("", ".", "["):
                        field = f"{next(self._numbers)}{field}"
                    yield literal, field, spec, conversion

        def format_text(template: str, /, *args: Any, **kwargs: Any) -> str:
            return TextFormatter().vformat(template, args, kwargs)

        def format_map_text(template: str, mapping: Any, /) -> str:
            return TextFormatter().vformat(template, (), mapping)

        def update_wrapper(
            wrapper: Any,
            wrapped: Any,
            assigned: Any = functools.WRAPPER_ASSIGNMENTS,
            updated: Any = functools.WRAPPER_UPDATES,
        ) -> Any:
            if type(wrapper) is not function_type or not is_script_function(wrapper):
                _refuse(f"Forbidden target for functools.update_wrapper: {type(wrapper).__name__}")
            assigned_names = tuple(assigned)
            for name in assigned_names:
                if type(name) is not str or (name not in _WRAPPER_ASSIGNMENTS and _gates.is_forbidden_dunder_attribute(name)):
                    _refuse(f"Forbidden attribute in functools.update_wrapper: {name!r}")
            updated_names = tuple(updated)
            for name in updated_names:
                if type(name) is not str or (name != "__dict__" and _gates.is_forbidden_dunder_attribute(name)):
                    _refuse(f"Forbidden attribute in functools.update_wrapper: {name!r}")
            for name in assigned_names:
                try:
                    value = getattr(wrapped, name) if name in _WRAPPER_ASSIGNMENTS else named_attribute(wrapped, name)
                except AttributeError:
                    continue
                setattr(wrapper, name, check(value))
            for name in updated_names:
                target_dict = getattr(wrapper, name)
                source_dict = getattr(wrapped, name, {})
                if not isinstance(source_dict, Mapping):
                    _refuse(f"Forbidden mapping in functools.update_wrapper: {type(source_dict).__name__}")
                copied: dict[Any, Any] = {}
                for key, value in dict(source_dict).items():
                    if isinstance(key, str):
                        raw_key = str.__str__(key)
                        if name == "__dict__" and raw_key == "__wrapped__":
                            continue
                        if raw_key not in _WRAPPER_ASSIGNMENTS and _gates.is_forbidden_dunder_attribute(raw_key):
                            _refuse(f"Forbidden access to dunder attribute: {raw_key}")
                    copied[check(key)] = check(value)
                target_dict.update(copied)
            setattr(wrapper, "__wrapped__", check(wrapped))
            return wrapper

        def wraps(
            wrapped: Any,
            assigned: Any = functools.WRAPPER_ASSIGNMENTS,
            updated: Any = functools.WRAPPER_UPDATES,
        ) -> Any:
            return functools.partial(update_wrapper, wrapped=wrapped, assigned=assigned, updated=updated)

        for replaced, stand_in in ((functools.update_wrapper, update_wrapper), (functools.wraps, wraps)):
            stand_in.__name__ = stand_in.__qualname__ = replaced.__name__
            stand_in.__module__ = replaced.__module__

        def safe_module(real: types.ModuleType, **safe: Any) -> types.ModuleType:
            proxy = _gates._DelegatingSafeModule(real, imports)
            for name, value in safe.items():
                setattr(proxy, name, value)
            return proxy

        # Python 3.10 has no operator.call.
        operator_call = {"call": call} if hasattr(operator, "call") else {}
        # Objects that reach attributes by name in C code, and what a script gets for each.
        safe_versions: list[tuple[Any, Any]] = [
            (operator.attrgetter, attrgetter),
            (operator.methodcaller, methodcaller),
            (string.Formatter, Formatter),
            (str.format, format_text),
            (str.format_map, format_map_text),
            (operator, safe_module(operator, attrgetter=attrgetter, methodcaller=methodcaller, **operator_call)),
            (string, safe_module(string, Formatter=Formatter)),
            (getattr, named_attribute),
            (_gates.nodunder_getattr, named_attribute),
            (builtins.map, Map),
            (itertools.starmap, Starmap),
            (itertools.accumulate, Accumulate),
            (functools.reduce, reduce),
            (functools.update_wrapper, update_wrapper),
            (functools.wraps, wraps),
            # ``_gates``'s own versions check names, but not what is called.
            (_gates._safe_methodcaller, methodcaller),
            (_gates._SafeFormatter, Formatter),
            *((getattr(operator, name), safe) for name, safe in operator_call.items()),
        ]
        replacements: dict[int, tuple[Any, Any]] = {id(real): (real, safe) for real, safe in safe_versions}
        entered.update(replacements)
        called.update(replacements)

        def check_all(values: Any) -> Any:
            """*values*, a tuple or a list, with each item checked; a copy where an item had to change."""
            changed: list[Any] | None = None
            for index, value in enumerate(values):
                if type(value) not in safe_types:
                    checked = check_new(value)
                    if checked is not value:
                        changed = changed or list(values)
                        changed[index] = checked
            return values if changed is None else type(values)(changed)

        def check_values(mapping: dict[str, Any]) -> dict[str, Any]:
            return dict(zip(mapping, check_all(list(mapping.values()))))

        def check_mapping(mapping: Any) -> Any:
            """What ``**mapping`` passes on. ``dict(**mapping)`` refuses repeated keys as a call does. Without ``keys`` the call itself raises CPython's TypeError."""
            return check_values(dict(**mapping)) if hasattr(mapping, "keys") else mapping

        def enter(*params: Any, **named: Any) -> None:
            """Prologue of a lambda. A lambda cannot rebind a parameter, so a value that needs a safe version is refused."""
            if run.expired():
                stop()
            values = tuple(named.values())
            if check_all(params) is not params or (values and check_all(values) is not values):
                _refuse("Forbidden lambda argument: library code passed an unchecked function or module. Use def instead of lambda")

        def unpack(value: Any, shape: tuple[Any, ...]) -> Any:
            starred = shape[0] is Ellipsis
            if type(value) in (tuple, list):
                parts = value
            elif not hasattr(value, "__iter__") and not hasattr(value, "__getitem__"):
                return value  # the assignment itself raises CPython's TypeError
            else:
                # One item more than there are targets is enough for CPython to raise "too many values".
                parts = tuple(value if starred else itertools.islice(value, len(shape) + 1))
            parts = check_all(parts)
            out: list[Any] | None = None
            if starred:
                before, middle, after = shape[1:]
                end = len(parts) - len(after)
                if end < len(before):
                    return parts
                if middle:
                    slice_parts = parts[len(before):end]
                    updated = unpack(slice_parts, middle)
                    if updated is not slice_parts:
                        out = list(parts)
                        out[len(before):end] = updated
                indexed: Iterable[tuple[int, Any]] = [
                    *enumerate(before),
                    *((end + offset, inner) for offset, inner in enumerate(after)),
                ]
            else:
                if len(parts) != len(shape):
                    return parts
                indexed = enumerate(shape)
            for index, inner in indexed:
                if inner:
                    updated = unpack(parts[index], inner)
                    if updated is not parts[index]:
                        out = out or list(parts)
                        out[index] = updated
            return parts if out is None else type(parts)(out)

        def unpack_each(value: Any, shapes: tuple[tuple[Any, ...], ...]) -> tuple[Any, ...]:
            return tuple(unpack(value, shape) if shape else value for shape in shapes)

        def items(iterable: Any, shape: tuple[Any, ...]) -> Iterable[Any]:
            if not shape and type(iterable) in (range, str, bytes):
                return iterable
            # ``islice`` calls ``iter`` here, so an object that is not iterable fails now and not at the first item.
            # ``iter`` itself can return an iterator without ``__iter__``, which the loops below could not take.
            iterator = itertools.islice(iterable, None)
            return unpacked_items(iterator, shape) if shape else checked_items(iterator)

        def checked_items(iterable: Iterable[Any]) -> Iterator[Any]:
            for item in iterable:
                yield item if type(item) in safe_types else check_new(item)

        def unpacked_items(iterable: Iterable[Any], shape: tuple[Any, ...]) -> Iterator[Any]:
            flat = not any(shape)
            for item in iterable:
                if flat and type(item) is tuple:
                    for part in item:
                        if type(part) not in safe_types:
                            item = unpack(item, shape)
                            break
                    yield item
                else:
                    yield unpack(item, shape)

        def managed(manager: Any, shape: tuple[Any, ...]) -> _Managed:
            # ``with`` looks for both methods on the type, not on its metaclass, before it runs anything.
            if not all(any(name in vars(base) for base in type(manager).__mro__) for name in ("__enter__", "__exit__")):
                raise TypeError(f"'{type(manager).__name__}' object does not support the context manager protocol")
            return _Managed(manager, (lambda value: unpack(check(value), shape)) if shape else check)

        def catchable(kind: Any) -> Any:
            """The exception types of an ``except`` clause, without the ones that end a script."""
            if isinstance(kind, tuple):
                return tuple(catchable(item) for item in kind)
            if kind is BaseException:
                return Exception
            if isinstance(kind, type) and issubclass(kind, BaseException) and not issubclass(kind, Exception):
                return ()
            return kind

        def writable(owner: Any) -> Any:
            if isinstance(owner, (types.ModuleType, type)):
                _gates._reject_shared_object_mutation(owner)
            return owner

        def deletable(owner: Any) -> Any:
            if isinstance(owner, (types.ModuleType, type)):
                _gates._reject_shared_object_deletion(owner)
            return owner

        def run_import(node: ast.Import | ast.ImportFrom) -> dict[str, Any]:
            names: dict[str, Any] = {}
            under_policy(_gates.evaluate_import, node, names, imports, static_tools)
            return names

        def import_(name: str, asname: str | None, target: str) -> Any:
            return check(run_import(ast.Import([ast.alias(name, asname)]))[target])

        def import_from(module: str, name: str, target: str) -> Any:
            value = run_import(ast.ImportFrom(module, [ast.alias(name, target)], 0))[target]
            if module in ("operator", "string"):
                # Read the name from this engine's version of the module.
                return named_attribute(import_(module, None, module), name)
            return check(value)

        def import_star(module: str) -> None:
            names = run_import(ast.ImportFrom(module, [ast.alias("*", None)], 0))
            if module in ("operator", "string"):
                proxy = import_(module, None, module)
                for name in names:
                    if name not in ("__builtins__", "super"):
                        run.state[name] = named_attribute(proxy, name)
                return
            for name, value in names.items():
                if name in ("__builtins__", "super"):
                    continue
                run.state[name] = check(value)

        def last(value: Any) -> Any:
            if value is not None:
                run.value = value
            return value

        def check_item(owner: Any) -> Any:
            return _KeptItem(owner, check)

        def check_attribute(owner: Any) -> Any:
            return _KeptAttribute(writable(owner), check)

        def keep_item(owner: Any) -> Any:
            return _KeptItem(owner, check, last)

        def keep_attribute(owner: Any) -> Any:
            return _KeptAttribute(writable(owner), check, last)

        def undefined(name: str) -> NoReturn:
            raise NameError(f"name '{name}' is not defined", name=name)

        def stop() -> NoReturn:
            handled = sys.exc_info()[1]
            # Not isinstance: for another type it reads ``handled.__class__``, and a ``__getattribute__`` of the script
            # would run into this deadline check again, without end.
            if handled is not None and issubclass(type(handled), ExecutionTimeoutError):
                # A ``finally`` runs. A new error here would chain to this one, and CPython walks the whole chain on every raise.
                raise handled
            raise ExecutionTimeoutError(run.limit_message)

        return {
            "any_error": Exception,
            "attribute": attribute,
            "callee": callee,
            "catchable": catchable,
            "check": check,
            "check_all": check_all,
            "check_attribute": check_attribute,
            "check_item": check_item,
            "check_mapping": check_mapping,
            "check_values": check_values,
            "deletable": deletable,
            "enter": enter,
            "expired": run.expired,
            "import_": import_,
            "import_from": import_from,
            "import_star": import_star,
            "items": items,
            "keep_attribute": keep_attribute,
            "keep_item": keep_item,
            "last": last,
            "managed": managed,
            "map": Map,
            "method": method,
            "safe_types": safe_types,
            "stop": stop,
            "type": type,
            "undefined": undefined,
            "unpack": unpack,
            "unpack_each": unpack_each,
            "writable": writable,
        }


# ---------------------------------------------------------------------------
# Running a script
# ---------------------------------------------------------------------------


def _compile(code: str, label: str, module: ast.Module, guards: _Guards, state: dict[Any, Any]) -> types.CodeType:
    # A tool the session or the script has rebound is an ordinary name, so its calls need the guards.
    rebound = guards.direct.intersection(state)
    key = (code, label, rebound)
    compiled = guards.codes.get(key)
    if compiled is not None:
        guards.codes.move_to_end(key)
        return compiled
    # *module* is the cached parse, shared with later runs, so the rewrite works on a parse of its own.
    direct = guards.direct - rebound - _bound_names(module.body)
    try:
        tree = _Rewriter(guards.tool_names, direct).rewrite(ast.parse(code))
        with warnings.catch_warnings():
            # A placeholder is a string constant in call position, which CPython warns about.
            warnings.simplefilter("ignore", SyntaxWarning)
            plain = compile(tree, label, "exec", dont_inherit=True)
    except RecursionError:
        raise InterpreterError(TOO_DEEPLY_NESTED) from None
    compiled = _bind(plain, guards.table, _Source(label, code, active_policy()))
    if len(code) <= _MAX_CACHED_SOURCE_CHARS:
        guards.codes[key] = compiled
        if len(guards.codes) > _MAX_CODES:
            guards.codes.popitem(last=False)
    return compiled


_Frames = list[tuple[tuple[str, str, str], ast.Pass]]


def _script_frame(code: types.CodeType, line: int) -> _Frames:
    """The ``_gates`` traceback entry for a frame of *code* at *line*; empty when it is not a script's frame.

    A frame that the alarm stops at its very first instruction has no line yet, and gets line 1.
    """
    source = _source_of(code)
    return [] if source is None else [((code.co_name, source.code, source.label), source.line_node(line or 1))]


def _traceback_frames(exc: BaseException) -> _Frames:
    """The script's frames in the traceback of *exc*, innermost first."""
    frames: _Frames = []
    trace = _gates._real_traceback(exc)
    while trace is not None:
        frames += _script_frame(trace.tb_frame.f_code, trace.tb_lineno)
        trace = trace.tb_next
    return frames[::-1]


def _running_frames(thread_ident: int) -> _Frames:
    """The script's frames on a thread that is still running, innermost first."""
    frames: _Frames = []
    frame = sys._current_frames().get(thread_ident)
    while frame is not None:
        frames += _script_frame(frame.f_code, frame.f_lineno)
        frame = frame.f_back
    return frames


def _user_traceback(exc: BaseException, code: str, handled: BaseException | None) -> str:
    """``_gates``'s traceback text, from the real tracebacks of *exc* and the exceptions it chains from.

    The walk stops at *handled*, the exception that was being handled when the run began. It can belong to an outer
    script, whose ``__str__`` must not run under the policy of this one. The outer run formats it under its own.
    """
    frames_of: dict[int, _Frames] = {}
    seen = {id(handled)}
    link: BaseException | None = exc
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        frames = _traceback_frames(link)
        if frames:
            frames_of[id(link)] = frames
        cause = _gates._real_cause(link)
        if cause is not None:
            link = cause
            if _gates._real_traceback(cause) is None:
                # A cause that was never raised: the empty list makes it print its one line.
                frames_of.setdefault(id(cause), [])
        else:
            link = None if _gates._real_suppress_context(link) else _gates._real_context(link)
    return _gates._format_user_traceback(exc, code, frames_of)


def _rejection(message: str, code: str, filename: str) -> InterpreterError:
    """The error for a script that is refused before it runs, with the refused line as its traceback."""
    error = InterpreterError(message)
    line = rejection_lineno(message)
    if line is not None:
        entry = (("<module>", code, filename), _Source(filename, code).line_node(line))
        error.user_traceback = _gates._format_user_frames(InterpreterError(message.partition("\n")[0]), [entry], code)
    return error


_UNBOUND_LOCAL_RE = re.compile(r"local variable '(\w+)'")


def _safe_str(exc: BaseException) -> str:
    try:
        # A __str__ of the script can return its own subclass of str, whose __format__ would run in the caller's
        # f-string. str.__str__ makes a plain str of it.
        return str.__str__(str(exc))
    except (Exception, SystemExit):
        # A passed time limit and a Ctrl-C are neither, and go on.
        return "<exception str() failed>"


def _name_error_text(exc: NameError, source: str, line: int, state: dict[Any, Any]) -> str:
    """The text of *exc*, raised at *line* of *source*, with what the script's author can do about it."""
    text = _safe_str(exc)
    tree = ast.parse(source)
    unbound = _UNBOUND_LOCAL_RE.search(text) if type(exc) is UnboundLocalError else None
    if unbound is not None:
        name = unbound.group(1)
        # ast.walk goes outside in, so the last one is the function that failed and the others enclose it.
        around = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.lineno <= line <= (node.end_lineno or 0)]
        if any(
            name in _bound_names([function.args, *(node for node in function.body if node is not around[-1])])
            for function in around[:-1]
        ):
            return f"{text}. Add `nonlocal {name}` at the top of the function to change the outer function's {name}."
        if name in state:
            return f"{text}. Add `global {name}` at the top of the function to change the {name} outside it."
        return text
    name = exc.name
    if type(name) is not str or text != f"name '{name}' is not defined":
        return text
    hint = active_host().name_hints.get(name)
    if any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name and node.lineno <= line <= (node.end_lineno or 0)
        for node in ast.walk(tree)
    ):
        text = f"Forbidden function evaluation: '{name}' is not among the explicitly allowed tools or defined/imported in the preceding code"
    if hint is None:
        text += _gates._close_match_hint(name, [other for other in state if other not in ("__builtins__", name)], label="variables")
    return text if hint is None else f"{text}. {hint}"


def _failed_at(exc: Exception) -> tuple[int, int]:
    """The line and column of the cell's own statements where *exc* came up."""
    trace = _gates._real_traceback(exc)
    while trace is not None:
        script = trace.tb_frame.f_code
        if _source_of(script) is not None:
            # This module can run on Python 3.10, which has no co_positions(); tb_lasti can be -1 before execution enters bytecode.
            positions = getattr(script, "co_positions", None)
            if positions is not None and trace.tb_lasti >= 0:
                _line, _end, column, _end_column = next(
                    itertools.islice(positions(), trace.tb_lasti // 2, None),
                    (0, 0, 0, 0),
                )
                return trace.tb_lineno, column or 0
            return trace.tb_lineno, 0
        trace = trace.tb_next
    return 1, 0


def _failure(exc: Exception, code: str, module: ast.Module, at: tuple[int, int]) -> InterpreterError:
    """The error a caller of the executor gets for *exc*. *at* picks the statement, of several on one line too."""
    before = [node for node in module.body if (node.lineno, node.col_offset) <= at]
    statement = before[-1] if before else module.body[0]
    # An uncaught NameError is labelled InterpreterError so that Calc shows #VALUE! and not #NAME?.
    kind = "InterpreterError" if issubclass(type(exc), (NameError, _Refusal)) else _gates._type_name(exc)
    segment = ast.get_source_segment(code, statement)
    assert segment is not None
    # The line that failed can be deep inside a long statement, which is named by its first line only.
    first_line = _gates.PHYSICAL_LINE_END_RE.split(segment, maxsplit=1)[0]
    return InterpreterError(f"Code execution failed at line {at[0]}, in '{first_line}' due to: {kind}: {_safe_str(exc)}")


def _repeat_alarm(runner: Runner) -> None:
    """Make the alarm that ``_gates.timeout`` armed set the deadline too, and repeat.

    ``_gates.timeout`` cancels the timer and restores the handler it replaced when the script is done.
    Outside a run the alarm does nothing: it has come after the script's end, and would cut the cleanup short.
    """
    # Win32 returns before the alarm calls so Windows ty never type-checks them. Without an alarm,
    # ``_gates.timeout`` runs the script on a thread, so ``evaluate`` does not come here.
    if sys.platform == "win32":
        return
    raise_timeout = signal.getsignal(signal.SIGALRM)
    assert callable(raise_timeout)

    def on_alarm(signum: int, frame: types.FrameType | None) -> None:
        if runner.active:
            runner.expire()
            raise_timeout(signum, frame)

    signal.signal(signal.SIGALRM, on_alarm)
    remaining, _interval = signal.getitimer(signal.ITIMER_REAL)
    deadline = runner.deadline
    if deadline is not None:
        remaining = min(remaining, max(deadline - time.monotonic(), 0.001))
    signal.setitimer(signal.ITIMER_REAL, remaining, _ALARM_REPEAT_SEC)


_STILL_RUNNING = "An earlier script ran past its time limit and is still running. Try again when it has stopped."


def evaluate(
    code: str,
    static_tools: dict[str, Any],
    custom_tools: dict[str, Any],
    state: dict[Any, Any],
    authorized_imports: list[str],
    max_print_outputs_length: int = _gates.DEFAULT_MAX_LEN_OUTPUT,
    timeout_seconds: float | None = _gates.MAX_EXECUTION_TIME_SECONDS,
    filename: str = _gates.USER_CODE_FILE,
    script_builtins: dict[str, Any] | None = None,
    deadline: float | None = None,
    *,
    runner: Runner,
    interrupt: Interrupt = "signal",
    wrap_system_exit: bool = False,
) -> Any:
    """Run *code* in *state* on *runner*, under the active policy, and return its value.

    *script_builtins* is the namespace behind the script's globals. A caller that keeps it across
    runs lets functions of an earlier cell see the custom tools of this one. With *wrap_system_exit* a
    ``SystemExit`` in the script raises ``CodeError``.
    """
    if runner.still_running():
        # A refused script must not leave the prints of the previous one in the state.
        state.pop(_gates._PRINT_OUTPUTS_KEY, None)
        raise InterpreterError(_STILL_RUNNING)
    if runner.active and runner.thread_ident != threading.get_ident():
        # Taken for a library of the running script, this one would write its names, prints and value into that script's state.
        raise InterpreterError("Another thread is running a script on this runner. Give each thread its own Runner.")
    # Before the validation, so that a script refused there does not leave the prints of the previous one in the state.
    printed = _gates.PrintContainer(max_length=max_print_outputs_length)
    state[_gates._PRINT_OUTPUTS_KEY] = printed
    hot = get_hot_entry(code, authorized_imports, EXTRA_SYNTAX)
    if hot.error is not None:
        raise _rejection(hot.error, code, filename)
    module = hot.module
    assert module is not None

    static_tools = {**static_tools, "print": _gates._sandboxed_print}
    guards = runner.guards_for(static_tools, authorized_imports)

    names = {**guards.builtins, **custom_tools, **guards.tools}
    if script_builtins is None:
        script_builtins = names
    elif script_builtins.keys() != names.keys() or any(script_builtins[name] is not value for name, value in names.items()):
        script_builtins.clear()
        script_builtins.update(names)

    # A named library loads while its cell runs, on the cell's time.
    in_a_cell = runner.active

    def run() -> Any:
        outer = runner.value, runner.state
        handled = sys.exc_info()[1]
        if not in_a_cell:
            runner.begin(
                timeout_seconds,
                deadline=deadline,
                watchdog_delay=0.0 if deadline is not None or interrupt == "none" else _WATCHDOG_DELAY_SEC,
            )
            if interrupt == "signal" and timeout_seconds is not None and threading.current_thread() is threading.main_thread():
                _repeat_alarm(runner)
        runner.value, runner.state = None, state
        state["__builtins__"] = script_builtins
        print_stack = _gates._get_print_stack()
        print_stack.append(printed)
        failure: CodeError | None = None
        try:
            # The script's own checks come after its first statement, so one that has no time left must not start.
            if module.body and not runner.expired():
                # The script, with its guards compiled in.
                exec(_compile(code, filename, module, guards, state), state)  # nosec B102
            if runner.expired():
                raise ExecutionTimeoutError(runner.limit_message)
            return runner.value
        except ExecutionTimeoutError as exc:
            exc.user_traceback = _user_traceback(exc, code, handled)
            raise
        except SystemExit as exc:
            if not wrap_system_exit:
                raise
            # The text can come from the script's own __str__. Here the policy, the audit window and the time limit
            # still hold for that code.
            failure = CodeError(f"Code execution failed due to: SystemExit: {_safe_str(exc)}")
            failure.user_traceback = _user_traceback(exc, code, handled)
        except _Refusal as refusal:
            error = _failure(refusal, code, module, (refusal.node.lineno, refusal.node.col_offset))
            entry = (("<module>", code, filename), refusal.node)
            error.user_traceback = _gates._format_user_frames(InterpreterError(str(refusal)), [entry], code)
            raise error from None
        except Exception as exc:
            # Reading or setting an attribute of *exc* can run code of the script's exception class. When that fails
            # or exits, the error loses its detail, and what the script's code raised does not get out.
            try:
                frames = _traceback_frames(exc)
                # Without frames it comes from _compile: the script has not run, so no statement of it failed.
                if not (active_host().passthrough(exc) or (issubclass(type(exc), InterpreterError) and not frames)):
                    # Not isinstance, which also believes a __class__ that the script's class defines.
                    if issubclass(type(exc), NameError) and frames:
                        (_function, source, _label), node = frames[0]
                        exc.args = (_name_error_text(cast("NameError", exc), source, node.lineno, state),)
                    failure = _failure(exc, code, module, _failed_at(exc))
                    failure.user_traceback = _user_traceback(exc, code, handled)
            except (Exception, SystemExit):
                failure = InterpreterError(f"Code execution failed due to: {_gates._type_name(exc)}: {_safe_str(exc)}")
            if failure is None:
                raise
        finally:
            print_stack.pop()
            printed.value = truncate_content(str(printed), max_length=max_print_outputs_length)
            # Functions keep the builtins they were made with. Nothing else may read this name from the state.
            state.pop("__builtins__", None)
            if in_a_cell:
                runner.value, runner.state = outer
            else:
                runner.end()
        # Raised here and not where the script's exception is handled, which would become its __context__: a host that
        # logs the error would then run that exception's __str__ outside the audit window.
        raise failure

    if in_a_cell:
        return run()
    printing = len(_gates._get_print_stack())
    if interrupt == "thread" and (deadline is not None or timeout_seconds is not None):
        wait = deadline - time.monotonic() if deadline is not None else timeout_seconds
        assert wait is not None
        limited: Callable[[], Any] = functools.partial(
            runner.call_on_thread,
            run,
            wait,
            message=_limit_message(timeout_seconds),
        )
    elif timeout_seconds is None or interrupt == "none":
        limited = run
    else:
        limited = _gates.timeout(timeout_seconds, runner.call_on_thread)(run)
    try:
        return limited()
    except ExecutionTimeoutError as exc:
        # On another thread the script can still be running.
        frames = None if runner.thread_ident == threading.get_ident() else runner.abandon()
        if frames is None and not exc.user_traceback:
            # The limit passed while ``run`` was reading an exception of the script. Only the frames of the timeout are
            # shown: reading that exception again would run its code after the limit.
            frames = _traceback_frames(exc)
        if frames is not None:
            exc.user_traceback = _gates._format_user_traceback(exc, code, {id(exc): frames})
        if runner.drain_on_timeout:
            runner.drain()
        raise
    finally:
        if runner.running_here():
            # The alarm came during the cleanup of ``run``.
            del _gates._get_print_stack()[printing:]
            state.pop("__builtins__", None)
            runner.end()


@final
class CompiledPythonExecutor:
    """WriterAgent's engine executor: blocklist ``SandboxPolicy``, process-wide ``Host`` import rule, and engine exceptions.

    The package's public ``CompiledPythonExecutor`` (the smolagents adapter, allowlist-by-default) lives in
    ``smolagents.py`` and is what the package root exports.

    *additional_authorized_imports* names modules a script may import although the policy blocks them.
    *additional_functions* are callables a script sees next to the base tools and cannot rebind.
    *timeout_seconds* limits one run; None means no limit.
    *policy* is in force while a script runs and inside ``time_limited``; None means the strict one.
    *runner* holds the deadline. Executors whose functions call each other should share one; None makes a private one.

    The ``final_answer`` tool of smolagents' agents is not supported here; ``=PY()`` scripts have none.
    """

    def __init__(
        self,
        additional_authorized_imports: list[str],
        max_print_outputs_length: int | None = None,
        additional_functions: dict[str, Callable[..., Any]] | None = None,
        timeout_seconds: int | None = _gates.MAX_EXECUTION_TIME_SECONDS,
        *,
        policy: SandboxPolicy | None = None,
        runner: Runner | None = None,
    ) -> None:
        self.policy: SandboxPolicy = SandboxPolicy() if policy is None else policy
        self.runner: Runner = Runner() if runner is None else runner
        self.custom_tools: dict[str, Any] = {}
        self.state: dict[Any, Any] = {"__name__": "__main__"}
        self.max_print_outputs_length: int = (
            _gates.DEFAULT_MAX_LEN_OUTPUT if max_print_outputs_length is None else max_print_outputs_length
        )
        self.additional_authorized_imports = additional_authorized_imports
        # No check here that these modules are installed: one that is missing fails with
        # ModuleNotFoundError at the script's own import line.
        self.authorized_imports = list(set(BASE_BUILTIN_MODULES) | set(self.additional_authorized_imports) | self.policy.extras)
        self.additional_functions = additional_functions or {}
        self.static_tools = {**_gates.BASE_PYTHON_TOOLS, **self.additional_functions}
        self.timeout_seconds = timeout_seconds
        self._script_builtins: dict[str, Any] = {}
        self.deadline: float | None = None

    def __call__(self, code_action: str, filename: str = _gates.USER_CODE_FILE) -> _gates.CodeOutput:
        output = self.evaluate(code_action, self.state, filename)
        return _gates.CodeOutput(output=output, logs=_gates.print_outputs_from_state(self.state), is_final_answer=False)

    def send_variables(self, variables: dict[str, Any]) -> None:
        self.state.update(variables)

    def send_tools(self, tools: dict[str, Any]) -> None:
        self.static_tools = {**tools, **_gates.BASE_PYTHON_TOOLS, **self.additional_functions}

    def evaluate(self, code: str, state: dict[Any, Any], filename: str) -> Any:
        """Run *code* in *state* with this executor's tools, policy and limits."""
        with applied(self.policy):
            return evaluate(
                code,
                static_tools=self.static_tools,
                custom_tools=self.custom_tools,
                state=state,
                authorized_imports=self.authorized_imports,
                max_print_outputs_length=self.max_print_outputs_length,
                timeout_seconds=self.timeout_seconds,
                filename=filename,
                script_builtins=self._script_builtins,
                deadline=self.deadline,
                runner=self.runner,
            )

    @contextlib.contextmanager
    def time_limited(self, seconds: float) -> Generator[None]:
        """Run script code that is called outside a run under this executor's policy, for at most *seconds*."""
        with applied(self.policy), self.runner.time_limited(seconds):
            yield


# Opens the audit window of a run. ``audit.install`` sets it, so without the hook a run opens none.
audit_window: Callable[[Policy], contextlib.AbstractContextManager[None]] | None = None


@dataclasses.dataclass(frozen=True)
class Result:
    """What a run gave: the value of its last statement and what it printed.

    The run's deadline stays armed after the run. Call a function or a method of *value* that the script
    defined inside ``Executor.time_limited``; outside it, the call fails once that deadline has passed.
    """

    value: Any
    stdout: str


def _raise_code_timeout(exc: ExecutionTimeoutError, runner: Runner) -> NoReturn:
    """Raise the public error for *exc*, which is no ``Exception`` so that a script cannot catch it by accident.

    Inside a script that is running on this thread the limit is that script's, so *exc* itself goes on to end it.
    It goes on without ``from None``, which would hide the exception that script was handling from its traceback.
    """
    if runner.running_here():
        raise exc
    error = CodeTimeout(str(exc))
    error.user_traceback = exc.user_traceback
    raise error from None


class Executor:
    """Runs Python scripts as compiled code under a ``Policy`` and keeps their names in ``state`` across runs.

    *timeout* is the per-run limit in seconds; ``timeout=None`` with no *deadline* means no time limit.
    *interrupt* chooses how a time limit stops a script:
    - ``"none"`` (default): deadline flag checked at loop, function, statement and tool boundaries; leaves ``SIGALRM`` alone and works on any thread.
    - ``"signal"``: arms ``SIGALRM`` on the main thread (falls back to a worker thread elsewhere); requires a whole number of seconds >= 1, otherwise ``run`` raises a plain ``TypeError`` (not ``CodeError``). With ``"signal"``, a *deadline* is checked by the flag only and no alarm is armed for it.
    - ``"thread"``: runs each call on a worker thread, where a blocked C call cannot be stopped at the limit (*timeout* or *deadline*). By default ``run`` then waits for the script once more, for the same time plus 2 seconds, before it raises ``CodeTimeout``. With ``Runner(drain_on_timeout=False)`` it raises at the limit and the caller calls ``runner.drain()``. Until a script that is still running has ended, the runner refuses the next one.

    *deadline* on ``run`` is a ``time.monotonic()`` timestamp that replaces *timeout* for that run.
    *require_audit* refuses construction with ``RuntimeError`` unless ``audit.install()`` has been called.
    A nested or concurrent call to ``run`` on the same executor is refused; run the inner script on
    a second ``Executor`` that shares ``runner``. The inner script runs on the outer one's time: its own
    *timeout*, *interrupt* and *deadline* are ignored.
    """

    policy: Policy
    functions: dict[str, Callable[..., Any]]
    timeout: float | None
    interrupt: Interrupt
    runner: Runner
    max_stdout: int
    state: dict[Any, Any]
    stdout: str
    _script_builtins: dict[str, Any]
    _run_lock: threading.Lock

    def __init__(
        self,
        *,
        policy: Policy | None = None,
        functions: Mapping[str, Callable[..., Any]] | None = None,
        timeout: float | None = _gates.MAX_EXECUTION_TIME_SECONDS,
        interrupt: Interrupt = "none",
        runner: Runner | None = None,
        max_stdout: int = _gates.DEFAULT_MAX_LEN_OUTPUT,
        require_audit: bool = False,
    ) -> None:
        if interrupt not in _INTERRUPTS:
            raise ValueError(f"Unknown interrupt mode: {interrupt!r}. Expected 'none', 'signal', or 'thread'.")
        if require_audit and audit_window is None:
            raise RuntimeError("require_audit=True needs the audit hook: call audit.install() first.")
        self.policy = Policy() if policy is None else policy
        self.functions = dict(functions) if functions is not None else {}
        self.timeout = timeout
        self.interrupt = interrupt
        self.runner = Runner() if runner is None else runner
        self.max_stdout = max_stdout
        self.state = {"__name__": "__main__"}
        self.stdout = ""
        self._script_builtins = {}
        self._run_lock = threading.Lock()

    def run(
        self,
        code: str,
        *,
        variables: Mapping[str, Any] | None = None,
        filename: str = _gates.USER_CODE_FILE,
        deadline: float | None = None,
    ) -> Result:
        """Run *code* in ``self.state`` under ``self.policy`` and return its value and printed text.

        A failure raises ``CodeError``, also for a ``SystemExit`` in the script, and a passed limit raises
        ``CodeTimeout``. Other exceptions that are no ``Exception``, such as ``KeyboardInterrupt``, come out unchanged.
        So does the host's own ``SystemExit`` while ``run`` waits for a script on a worker thread. A host signal handler
        that exits while the script runs on the main thread looks like the script's exit and gives ``CodeError``.
        """
        if not self._run_lock.acquire(blocking=False):
            raise InterpreterError(
                "This executor is already running a script. Run the inner script on a second Executor that shares its runner."
            )
        try:
            # ``evaluate`` asks this too, but there the ``when_drained`` function of an ended script would overwrite
            # *variables*, and the audit window of this run would block its file access.
            if self.runner.still_running():
                raise InterpreterError(_STILL_RUNNING)
            static_tools: dict[str, Any] = {
                **_gates.BASE_PYTHON_TOOLS,
                **({"open": open} if self.policy.files else {}),
                **self.functions,
            }
            if variables:
                self.state.update(variables)
            opened = contextlib.nullcontext() if audit_window is None else audit_window(self.policy)
            with opened, applied(self.policy):
                value = evaluate(
                    code,
                    static_tools=static_tools,
                    custom_tools={},
                    state=self.state,
                    authorized_imports=[],
                    max_print_outputs_length=self.max_stdout,
                    timeout_seconds=None if deadline is not None else self.timeout,
                    filename=filename,
                    script_builtins=self._script_builtins,
                    deadline=deadline,
                    runner=self.runner,
                    interrupt=self.interrupt,
                    wrap_system_exit=True,
                )
        except ExecutionTimeoutError as exc:
            _raise_code_timeout(exc, self.runner)
        finally:
            try:
                stdout = self.stdout = str(self.state.pop(_gates._PRINT_OUTPUTS_KEY, ""))
            finally:
                self._run_lock.release()
        return Result(value, stdout)

    @contextlib.contextmanager
    def time_limited(self, seconds: float) -> Generator[None]:
        """Call a script's functions outside a run, under this executor's policy and for at most *seconds*.

        Past the limit the block raises ``CodeTimeout``. Inside a run on the same runner, that run's deadline applies instead.
        """
        opened = contextlib.nullcontext() if audit_window is None else audit_window(self.policy)
        handled = sys.exc_info()[1]
        try:
            with opened, applied(self.policy):
                try:
                    with self.runner.time_limited(seconds):
                        yield
                        # A call that blocked past the limit and then returned has met no check.
                        if self.runner.expired():
                            raise ExecutionTimeoutError(self.runner.limit_message)
                except ExecutionTimeoutError as exc:
                    # Reading the chained exceptions can run script code, so it happens inside the audit window. Inside
                    # a run they are that script's, and the run reads them under its own policy.
                    if not self.runner.running_here():
                        exc.user_traceback = _user_traceback(exc, "", handled)
                    raise
        except ExecutionTimeoutError as exc:
            _raise_code_timeout(exc, self.runner)


# A script holding one of these could change its own policy, authorized imports, or limits.
_ENGINE_TYPES: tuple[type, ...] = (CompiledPythonExecutor, Executor, Runner)
