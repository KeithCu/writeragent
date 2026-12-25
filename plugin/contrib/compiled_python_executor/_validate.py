# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Static AST sandbox policy checks and in-memory parse/validation hot cache (extras + blocklist)."""

from __future__ import annotations

import ast
import hashlib
import re
import threading
import functools
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

from ._gates import BASE_SYNTAX, PHYSICAL_LINE_END_RE, check_import_authorized, is_forbidden_dunder_attribute
from .policy import BLOCKED_SYNTAX_LABELS, Policy, active_policy

_DEFAULT_MAX_ENTRIES = 256
_MAX_CACHED_SOURCE_CHARS = 65536

# The syntax nodes that are neither a statement nor an expression and hold nothing an engine would miss.
_HELPER_NODES = (
    ast.mod, ast.expr_context, ast.boolop, ast.operator, ast.unaryop, ast.cmpop, ast.comprehension,
    ast.excepthandler, ast.arguments, ast.arg, ast.keyword, ast.alias, ast.withitem,
)


def validate_sandbox_ast(
    module: ast.Module,
    authorized_imports: Sequence[str],
    extra_syntax: frozenset[type[ast.stmt]] = frozenset(),
) -> tuple[str, int | None] | None:
    """Return ``(error_message, lineno)`` if *module* violates sandbox policy, else ``None``.

    *extra_syntax* is what the calling engine runs beyond ``BASE_SYNTAX``.
    """
    for node in ast.walk(module):
        if isinstance(node, (ast.stmt, ast.expr)):
            node_type = type(node)
            if node_type not in BASE_SYNTAX and node_type not in extra_syntax:
                lineno = node.lineno
                kind = node_type.__name__
                label = BLOCKED_SYNTAX_LABELS[kind][0] if kind in BLOCKED_SYNTAX_LABELS else kind
                return f"{label} is not supported on line {lineno}.", lineno
        elif not isinstance(node, _HELPER_NODES):
            # Type parameters (``class A[T, U = expr]``) hold expressions that the engine does not rewrite or
            # check, and CPython runs them. Refusing every other class also covers what a later Python adds.
            # The nodes without a line number (``match_case``) come after their refused statement.
            # A helper node added by a later Python version may carry no line number.
            helper_lineno: int | None = getattr(node, "lineno", None)
            where = f" on line {helper_lineno}" if helper_lineno is not None else ""
            return f"{type(node).__name__} is not supported{where}.", helper_lineno
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.decorator_list:
            lineno = node.decorator_list[0].lineno
            return f"Decorators are not supported in the sandbox on line {lineno}.", lineno
        if isinstance(node, ast.Import):
            for alias in node.names:
                # The active import rule decides here, before the import runs and can load the module.
                if not check_import_authorized(alias.name, authorized_imports):
                    # Keep the message short. Never leak the blocklist or extras.
                    lineno = node.lineno
                    return f"Import of {alias.name} is not allowed on line {lineno}.", lineno
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # Relative imports (from . import x) are not supported in the sandbox.
                lineno = node.lineno
                return f"Relative imports are not allowed on line {lineno}.", lineno
            module_name = node.module or ""
            if not check_import_authorized(module_name, authorized_imports):
                # Keep the message short. Never leak the blocklist or extras.
                lineno = node.lineno
                return f"Import from {module_name} is not allowed on line {lineno}.", lineno
            for alias in node.names:
                if alias.name != "*" and is_forbidden_dunder_attribute(alias.name):
                    lineno = node.lineno
                    return f"Forbidden access to dunder attribute: {alias.name} on line {lineno}.", lineno
        elif isinstance(node, ast.Attribute):
            if is_forbidden_dunder_attribute(node.attr):
                lineno = node.lineno
                return f"Forbidden access to dunder attribute: {node.attr} on line {lineno}.", lineno
    return None


@dataclass(frozen=True)
class HotEntry:
    """Cached parse + static validation for one code + import-policy key."""

    module: ast.Module | None
    error: str | None


# Also raised by ``executor._compile``, whose rewritten tree is deeper than the one checked here.
TOO_DEEPLY_NESTED = "Code parsing failed: expression is too deeply nested"

_lock = threading.Lock()
_cache: OrderedDict[tuple[str, Policy | None], HotEntry] = OrderedDict()


@functools.cache
def _fingerprint(names: tuple[str, ...]) -> str:
    # CompiledPythonExecutor.authorized_imports is a set union, so order is not
    # the policy. Sort and dedupe or the same allowlist misses the cache.
    # Names are joined with newline. A newline or NUL in a name would alias
    # two allowlists; test_blocked_entries_fit_cache_key locks that out.
    # _cache_key then joins source and these fingerprints with NUL. No
    # fingerprint contains NUL, so the key material splits uniquely at its
    # last three NULs, and a NUL inside the source cannot alias another key.
    return "\n".join(sorted(set(names)))


def _cache_key(
    code: str,
    authorized_imports: Sequence[str],
    extra_syntax: frozenset[type[ast.stmt]] = frozenset(),
) -> tuple[str, Policy | None]:
    policy = active_policy()
    material = (
        code
        + "\0"
        + _fingerprint(tuple(authorized_imports))
        + "\0"
        + _fingerprint(tuple(policy.blocked))
        + "\0"
        + _fingerprint(tuple(node_type.__name__ for node_type in extra_syntax))
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest(), policy if isinstance(policy, Policy) else None


_LINE_NUMBER_RE = re.compile(r" on line (\d+)\.")


def rejection_lineno(message: str) -> int | None:
    """Extract the 1-based line number from a static sandbox rejection header."""
    first_line = message.partition("\n")[0]
    match = _LINE_NUMBER_RE.search(first_line)
    return int(match.group(1)) if match else None


_REFUSED_IMPORT_RE = re.compile(r"^Import (?:of|from) ([A-Za-z_][\w.]*) is not allowed(?: on line \d+)?\.")


def refused_import(message: str) -> str | None:
    """The module named in the message of a refused import, or ``None`` for any other message."""
    match = _REFUSED_IMPORT_RE.match(message)
    return match.group(1) if match else None


def _format_line_context(header: str, source_line: str, offset: int | None = None) -> str:
    line_text = source_line.rstrip("\r\n")
    if offset is None:
        return f"{header}\n{line_text}" if line_text else header
    caret = (" " * (offset - 1) + "^") if offset else "^"
    return f"{header}\n{line_text}\n{caret}" if line_text else f"{header}\n{caret}"


def _format_syntax_error(exc: SyntaxError) -> str:
    # offset is 1-based. Spacing by offset puts the caret one column to the
    # right of the token CPython underlines (ast.parse("def f(:") is offset 7,
    # the ':'). A null byte on 3.12+ is a SyntaxError with lineno/offset/text
    # None; "line None" and a caret are not a location. str(exc) would add
    # "(<unknown>, line 1)" to the message; the header has the line already.
    if exc.lineno is None:
        return f"Code parsing failed due to: {type(exc).__name__}: {exc.msg}"
    header = f"Code parsing failed on line {exc.lineno} due to: {type(exc).__name__}: {exc.msg}"
    return _format_line_context(header, exc.text or "", exc.offset or 0)


def _build_entry(
    code: str,
    authorized_imports: Sequence[str],
    extra_syntax: frozenset[type[ast.stmt]],
) -> HotEntry:
    # A long 1+1+... chain makes ast.parse or validate_sandbox_ast raise
    # RecursionError. That is bad user source, not an internal fault: return
    # a HotEntry error (the except below) so execute_with_return does not log
    # a traceback.
    try:
        try:
            module = ast.parse(code)
        except ValueError as exc:
            # ValueError from ast.parse on NUL bytes (pre-3.12) is cached as a parse error so LibreOffice 3.9 runtimes behave like newer CPython.
            return HotEntry(
                module=None,
                error=f"Code parsing failed due to: {type(exc).__name__}: {exc}",
            )
        compile(module, "<sandbox>", "exec", dont_inherit=True)
        rejection = validate_sandbox_ast(module, authorized_imports, extra_syntax)
        if rejection is None:
            return HotEntry(module=module, error=None)
        msg, lineno = rejection
        if lineno is not None:
            # str.splitlines also breaks on form feed and Unicode separators, which CPython's tokenizer does not count as line ends.
            lines = PHYSICAL_LINE_END_RE.split(code)
            if 1 <= lineno <= len(lines):
                msg = _format_line_context(msg, lines[lineno - 1])
        return HotEntry(module=module, error=msg)
    except SyntaxError as exc:
        return HotEntry(module=None, error=_format_syntax_error(exc))
    except RecursionError:
        return HotEntry(module=None, error=TOO_DEEPLY_NESTED)


def get_hot_entry(
    code: str,
    authorized_imports: Sequence[str],
    extra_syntax: frozenset[type[ast.stmt]] = frozenset(),
) -> HotEntry:
    """Return cached or freshly built parse + static validation for *code*."""
    if len(code) > _MAX_CACHED_SOURCE_CHARS:
        return _build_entry(code, authorized_imports, extra_syntax)
    key = _cache_key(code, authorized_imports, extra_syntax)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    entry = _build_entry(code, authorized_imports, extra_syntax)
    with _lock:
        _cache[key] = entry
        if len(_cache) > _DEFAULT_MAX_ENTRIES:
            _cache.popitem(last=False)
    return entry
