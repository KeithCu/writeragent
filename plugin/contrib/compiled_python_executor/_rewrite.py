# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Rewrite a script's syntax tree so that each place where a value enters it calls a guard.

The rule the rewrite follows: every value is checked where it enters the script, and after that a
name only holds checked values. See docs/scripting/compiled-py-engine-plan.md.

Guards live in the constants of the compiled code, not in a namespace. The rewriter emits a
placeholder string for each guard and ``_bind`` swaps in the function, which ``_guards`` makes. A
script has no name to shadow and nothing to assign.
"""

from __future__ import annotations

import ast
import types
import uuid
from typing import TYPE_CHECKING, Any, final

from . import _gates

if TYPE_CHECKING:
    from .policy import Policy, SandboxPolicy

# A script cannot know this text, so none of its own string constants is taken for a guard.
_PLACEHOLDER = f"\0{uuid.uuid4().hex}:"

# Names CPython resolves for its own use. ``__import__`` and ``__build_class__`` have to be in the
# builtins of compiled code, where a script would otherwise find them.
_HIDDEN_NAMES = frozenset({"__builtins__", "__import__", "__build_class__", "__class__"})

# Names a script may not bind. A function keeps its direct calls of ``super`` when a later cell runs, so the
# name has to stay what it is.
_UNBINDABLE_NAMES = frozenset({"__builtins__", "super"})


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


def _is_flat_display(value: ast.expr, shape: tuple[Any, ...]) -> bool:
    """Whether *value* is written as a tuple with one plain part for each plain target of *shape*, as in ``a, b = b, a``."""
    return (
        isinstance(value, ast.Tuple)
        and len(value.elts) == len(shape)
        and not any(shape)
        and not any(isinstance(part, ast.Starred) for part in value.elts)
    )


def _binds_result(target: ast.AST | None) -> bool:
    """True when assignment *target* binds the name ``result``."""
    if target is None:
        return False
    if isinstance(target, ast.Name):
        return isinstance(target.ctx, ast.Store) and target.id == "result"
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(_binds_result(elt) for elt in target.elts)
    if isinstance(target, ast.Starred):
        return _binds_result(target.value)
    return False


def _body_globals(body: list[ast.stmt]) -> set[str]:
    """Names declared ``global`` directly in *body*, skipping nested scopes."""
    names: set[str] = set()

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(child, ast.Global):
                names.update(child.names)
                continue
            walk(child)

    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(stmt, ast.Global):
            names.update(stmt.names)
            continue
        walk(stmt)
    return names


@final
class _Rewriter(ast.NodeTransformer):
    """Put a guard at every place where a value enters the script.

    The input has passed ``validate_sandbox_ast``: node types outside ``_gates.BASE_SYNTAX`` and
    ``EXTRA_SYNTAX``, decorators, relative imports and forbidden dunder attributes are refused there.
    """

    def __init__(self, tools: frozenset[str], direct: frozenset[str]) -> None:
        self._tools = tools
        self._direct = direct
        self._in_class = False
        # Inside a function or on a comprehension's target, where a new variable leaves the cell's names alone.
        self._is_local = False
        self._globals: set[str] = set()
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

    def _stores_result(self, name: str | None) -> bool:
        return name == "result" and ((not self._in_class and not self._is_local) or "result" in self._globals)

    def _mark_result(self, at: ast.AST) -> ast.stmt:
        return ast.Expr(self._call("mark_result", at=at), **_at(at))

    def _refuse_binding(self, name: str | None, node: ast.AST) -> None:
        if name in _UNBINDABLE_NAMES:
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

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.stmt | list[ast.stmt]:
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
        if isinstance(node.target, ast.Name) and self._stores_result(node.target.id):
            return [node, self._mark_result(node)]
        return node

    def visit_Subscript(self, node: ast.Subscript) -> ast.expr:
        self.generic_visit(node)
        return self._call("check", node, at=node) if isinstance(node.ctx, ast.Load) else node

    def visit_Call(self, node: ast.Call) -> ast.expr:
        if self._is_kept_guard(node):
            self.generic_visit(node)
            return node
        func = node.func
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
        marks = self._stores_result("result") and _binds_result(node.target)
        node.target = self.visit(node.target)
        prologue = [self._deadline(node), self._mark_result(node)] if marks else [self._deadline(node)]
        node.body = [*prologue, *self._statements(node.body)]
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

    def visit_Assign(self, node: ast.Assign) -> ast.stmt | list[ast.stmt]:
        node.value = self.visit(node.value)
        shapes = tuple(_shape(target) for target in node.targets)
        marks = self._stores_result("result") and any(_binds_result(target) for target in node.targets)
        node.targets = [self.visit(target) for target in node.targets]
        if len(shapes) == 1 and _is_flat_display(node.value, shapes[0]):
            return [node, self._mark_result(node)] if marks else node  # each part is bound as a plain assignment would bind it, so it needs no further check
        if len(shapes) == 1 and shapes[0]:
            node.value = self._call("unpack", node.value, self._constant(shapes[0], node), at=node.value)
        elif any(shapes):
            # ``a, b = c = value`` becomes ``(a, b), c = ...``, so that ``c`` gets the value itself.
            node.value = self._call("unpack_each", node.value, self._constant(shapes, node), at=node.value)
            node.targets = [ast.Tuple(node.targets, ast.Store(), **_at(node))]
        return [node, self._mark_result(node)] if marks else node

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

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.stmt | list[ast.stmt]:
        self._refuse_binding(node.name, node)
        node.returns = None
        checks = self._checked_parameters(node.args, node)
        node.args = self.visit(node.args)
        outer = self._in_class, self._is_local, self._globals
        self._in_class, self._is_local, self._globals = False, True, _body_globals(node.body)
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
        self._in_class, self._is_local, self._globals = outer
        return [node, self._mark_result(node)] if self._stores_result(node.name) else node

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
        outer = self._in_class, self._class_name, self._globals
        self._in_class, self._class_name, self._globals = True, node.name, _body_globals(node.body)
        node.body = self._statements(node.body)
        self._in_class, self._class_name, self._globals = outer
        # A metaclass can be any callable, so the class statement binds a call result.
        checked = ast.Assign(
            [ast.Name(node.name, ast.Store(), **_at(node))],
            self._call("check", ast.Name(node.name, ast.Load(), **_at(node)), at=node),
            **_at(node),
        )
        out: list[ast.stmt] = [node, checked]
        if self._stores_result(node.name):
            out.append(self._mark_result(node))
        return out

    # -- statements that bind or catch

    def visit_With(self, node: ast.With) -> ast.stmt:
        marks = self._stores_result("result") and any(_binds_result(item.optional_vars) for item in node.items)
        for item in node.items:
            shape = self._constant(_shape(item.optional_vars), node)
            item.context_expr = self._call("managed", self.visit(item.context_expr), shape, at=item.context_expr)
            if item.optional_vars is not None:
                item.optional_vars = self.visit(item.optional_vars)
        body = self._statements(node.body)
        node.body = [self._mark_result(node), *body] if marks else body
        return node

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.ExceptHandler:
        self._refuse_binding(node.name, node)
        if not self._is_local:
            self._refuse_tool(node.name, node)
        if node.type is None:
            node.type = self._guard("any_error", node)
        else:
            node.type = self._call("catchable", self.visit(node.type), at=node.type)
        body = self._statements(node.body)
        node.body = [self._mark_result(node), *body] if self._stores_result(node.name) else body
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
            if self._stores_result(target):
                out.append(self._mark_result(node))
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
            if self._stores_result(target):
                out.append(self._mark_result(node))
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
