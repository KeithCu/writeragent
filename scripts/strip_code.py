#!/usr/bin/env python3
# WriterAgent — AST-based release-bundle stripping tool
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""AST-based utility to strip debug/observability call sites from production bundles.

Release / ``--strip`` / ``--no-tests`` OXT assembly removes:

* ``assert ...`` statements (like ``python -O``; replaced with ``pass`` if block becomes empty)
* ``grammar_obs(...)`` / ``_grammar_obs(...)`` expression statements
* Logger ``.debug(...)`` / ``.info(...)`` expression statements
* ``print(...)`` / ``pprint(...)`` expression statements (except a keep-list)
* ``@deal.*`` decorators (keep ``deal_shim`` imports)
* ``@main_thread_only`` decorators
* Full ``thread_guard.py`` → no-op stubs

Retail keeps ``warning`` / ``error`` / ``exception`` (and keep-listed prints).
Checkout / ``make build`` (no strip) is unchanged.

Tests that assert ``deal.PreContractError`` or ``log.debug``/``log.info`` output must
accept the stripped tree: see ``tests/harness/strip_bundle.py`` (dual-path body guards;
skip log-line asserts when call sites are gone). ``make release`` pytest runs
against a stripped temp tree (``tempfile.mkdtemp``, typically under ``/tmp``) after this stripper.

Why bother (measured 2026-08-10 under ``plugin/``, excluding tests):

* ``.debug`` — ~849 call sites, ~76 KB of source text (eager args still run at WARN)
* ``.info`` — ~292 call sites, ~29 KB
* ``print`` / ``pprint`` — ~49 call sites, ~3 KB (small now; still strip for quiet retail;
  keep-list preserves stderr fallbacks, subprocess IPC, and CLI UX)
* ``@deal.*`` — ~364 decorators, ~34 KB (shim already no-ops; strip skips def-time wrappers)

Imports, logger setup, ``grammar_obs.py``, ``GrammarStatus``, and
``from plugin.framework.deal_shim import deal`` stay intact.

Line edits / empty-suite ``pass`` live in this module (using
[`plugin.framework.ast_stmt_edit`](../plugin/framework/ast_stmt_edit.py) for
line-start and UTF-8 byte-to-char offset mapping).
"""

from __future__ import annotations

import argparse
import ast
import os
import sys
from typing import TYPE_CHECKING

from plugin.framework.ast_stmt_edit import ast_source_offset, line_starts_exact
from plugin.framework.deal_shim import DEAL_MAX_CMD_ARGS, DEAL_MAX_TOKEN, ascii_bounded, deal

if TYPE_CHECKING:
    from collections.abc import Callable

GRAMMAR_OBS_CALL_NAMES: frozenset[str] = frozenset({"grammar_obs", "_grammar_obs"})
PRINT_CALL_NAMES: frozenset[str] = frozenset({"print", "pprint"})
# 'log' stays out of this set because agent_log emits with
# Logger.log(DEBUG, ...) so a release strip still writes [Agent] lines.
LOGGER_STRIP_ATTRS: frozenset[str] = frozenset({"debug", "info"})

EXCLUDED_STRIP_PATTERNS: list[str] = [
    "plugin/lib/",
    # Samples are shown verbatim in the picker; stripping would remove the prints users read.
    "plugin/scripting/samples/",
    "plugin/testing_runner.py",
    "plugin/tests/",
    "tests/",
]

# Print/pprint keep-list: load-bearing stderr, subprocess stdout IPC, CLI UX.
# (Logger .debug/.info are still stripped in these files.)
PRINT_KEEP_PATTERNS: list[str] = [
    "plugin/framework/logging.py",
    "plugin/scripting/venv/editor_main.py",
    "plugin/scripting/venv_diagnostics.py",
    "plugin/calc/excel_py_convert/cli.py",
    "plugin/lib/latex2mathml/converter.py",
    "plugin/contrib/smolagents/monitoring.py",
    # Pre-logging CLI errors / deps check / bind refusal under compute_service/
    "compute_service/",
]

# Logger .debug/.info keep-list: container operator log.
LOG_KEEP_PATTERNS: list[str] = [
    # Container operator log (Starting Python Compute Service, exec /v1/execute, done...)
    "compute_service/",
]


@deal.pre(lambda node, names: isinstance(names, frozenset) and len(names) <= DEAL_MAX_CMD_ARGS and all(ascii_bounded(n, DEAL_MAX_TOKEN) for n in names))
@deal.post(lambda result: isinstance(result, bool))
def is_name_call_expr(node: ast.Expr, names: frozenset[str]) -> bool:
    """True if *node* is an expression-statement call to one of *names*."""
    # crosshair: off
    value = node.value if isinstance(node, ast.Expr) else None
    if not isinstance(value, ast.Call):
        return False
    func = value.func
    return isinstance(func, ast.Name) and func.id in names


def _discover_statements(
    source: str,
    should_remove: Callable[[ast.stmt], bool],
) -> tuple[list[ast.stmt], dict[ast.AST, ast.AST]]:
    """Parse once; return ``(matching stmt nodes, child -> parent map)``.

    Shared by :func:`iter_matching_statements` and
    :func:`remove_statements` so there is one matching implementation.
    """
    tree = ast.parse(source)

    found: list[ast.stmt] = []
    parents: dict[ast.AST, ast.AST] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.stmt) and should_remove(node):
            found.append(node)
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    found.sort(key=lambda node: (node.lineno, node.col_offset))
    return found, parents


def iter_matching_statements(source: str, should_remove: Callable[[ast.stmt], bool]) -> list[ast.stmt]:
    """Discover matching statements in *source*."""
    found, _parents = _discover_statements(source, should_remove)
    return found


def _cut_same_line_span(raw: str, start: int, end: int) -> str:
    """Remove ``raw[start:end]`` and one neighboring ``;`` separator.

    Indent before the cut is kept when the keeper sits only on the right
    (``    print(1); keep()`` must not lose the suite indent).
    """
    prefix = raw[:start]
    suffix = raw[end:]
    indent = prefix[: len(prefix) - len(prefix.lstrip(" \t"))]
    left = prefix.rstrip()
    if left.endswith(";"):
        left = left[:-1].rstrip()
    right = suffix.lstrip(" \t")
    if right.startswith(";"):
        right = right[1:].lstrip(" \t")
    if left.strip() and right.strip():
        return left + "; " + right
    if left.strip():
        return left + right
    if right.strip():
        newline = "\n" if right.endswith("\n") else ""
        body = right[:-1] if newline else right
        return indent + body.lstrip() + newline
    return left + right


def _get_container(node: ast.AST, parent_map: dict[ast.AST, ast.AST]) -> list[ast.stmt] | None:
    """Suite (``body`` / ``orelse`` / ``finalbody``, including ExceptHandler and match_case)."""
    # crosshair: off
    parent = parent_map[node]
    for attr in ("body", "orelse", "finalbody"):
        container = getattr(parent, attr, None)
        if isinstance(container, list) and node in container:
            return container
    return None


@deal.post(lambda result: isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], str) and isinstance(result[1], int) and result[1] >= 0)
def remove_statements(source: str, should_remove: Callable[[ast.stmt], bool], *, pass_comment: str = "") -> tuple[str, int]:
    """Remove matching statement nodes from *source*.

    Rules (one source of truth):

    * Multi-line ranges use ``lineno`` / ``end_lineno`` (1-based, matching ``ast``).
    * If a non-``Module`` suite would be empty after removals, keep one indented
      ``pass`` — otherwise ``if cond:`` with an empty body is a SyntaxError.
    * If siblings remain in the suite, delete the statement lines entirely (or
      cut only the statement span when sharing a line).

    Uses ``_discover_statements`` — the same function
    :func:`iter_matching_statements` wraps — then applies line edits.
    Dry-run callers use ``iter``; edit callers use this. One matching path.
    Returns ``(new_source, removed_count)``.
    """
    # Callable argument plus a parse loop hangs deep check.
    # crosshair: off
    src = source or ""
    nodes_to_remove, parent_map = _discover_statements(src, should_remove)
    if not nodes_to_remove:
        return src, 0

    # Exact AST lines. splitlines() also breaks on \x0c, \x0b, U+2028, U+2029
    # (see line_starts_exact), which shifts AST line numbers and deletes the
    # wrong line. Splits only on \r\n, \r, \n. ``if a < b`` drops the empty
    # trailing slice so the list matches splitlines().
    starts = line_starts_exact(src)
    lines = [src[a:b] for a, b in zip(starts, starts[1:] + [len(src)]) if a < b]
    remove_set = set(nodes_to_remove)
    replacements: dict[int, str] = {}
    to_delete: set[int] = set()
    # Spans are character columns on the original line. They are collected here
    # and cut right to left below, because cutting in place would shift the
    # columns of the next statement on that line.
    same_line_spans: dict[int, list[tuple[int, int]]] = {}

    for node in nodes_to_remove:
        start_line = node.lineno
        end_line = node.end_lineno or start_line
        first_idx = start_line - 1
        last_idx = end_line - 1
        original_line = lines[first_idx]
        indent = original_line[: len(original_line) - len(original_line.lstrip())]
        line_start = starts[first_idx]
        # AST col_offset/end_col_offset are UTF-8 byte offsets; convert to str
        # character offsets before slicing lines[first_idx].
        col_char = (
            ast_source_offset(src, start_line, node.col_offset, line_starts=starts) - line_start
            if start_line == end_line
            else 0
        )

        # Empty non-module suite → keep ``pass`` or ``if cond:`` is a SyntaxError.
        container = _get_container(node, parent_map)
        needs_pass = False
        if container and not isinstance(parent_map.get(node), ast.Module):
            needs_pass = all(s in remove_set for s in container) and node is container[0]

        if needs_pass:
            comment = f"  # {pass_comment}" if pass_comment else ""
            # ``if cond: debug()`` shares the header line. Replacing the
            # whole line with ``pass`` drops the suite header and is invalid
            # or changes the program. Splice ``pass`` after the colon.
            if start_line == end_line and col_char > len(indent):
                prefix = lines[first_idx][:col_char].rstrip()
                replacements[first_idx] = f"{prefix} pass{comment}\n"
            else:
                replacements[first_idx] = f"{indent}pass{comment}\n"
            for idx in range(first_idx + 1, last_idx + 1):
                to_delete.add(idx)
        else:
            end_col = node.end_col_offset
            # ``print(1); keep()`` shares a line. Deleting the whole line drops keep().
            if start_line == end_line and end_col is not None:
                raw = lines[first_idx]
                end_char = ast_source_offset(src, start_line, end_col, line_starts=starts) - line_start
                if raw[:col_char].strip() or raw[end_char:].strip():
                    same_line_spans.setdefault(first_idx, []).append((col_char, end_char))
                    continue
            for idx in range(first_idx, last_idx + 1):
                to_delete.add(idx)

    # One rewrite per line, rightmost span first, so earlier columns still
    # address the original text. A line touched by several calls is changed once.
    for idx, spans in same_line_spans.items():
        if idx in to_delete or idx in replacements:
            continue
        raw = lines[idx]
        for start, end in sorted(spans, key=lambda span: span[0], reverse=True):
            if start < 0 or end > len(raw) or start > end:
                continue
            raw = _cut_same_line_span(raw, start, end)
        if raw.strip():
            lines[idx] = raw
        else:
            to_delete.add(idx)

    return "".join(
        replacements[i] if i in replacements else line
        for i, line in enumerate(lines)
        if i not in to_delete or i in replacements
    ), len(nodes_to_remove)


def should_skip_strip(rel_path: str) -> bool:
    """Determine if a project-relative Python file should be skipped during stripping."""
    for pattern in EXCLUDED_STRIP_PATTERNS:
        if pattern.endswith("/"):
            if rel_path.startswith(pattern):
                return True
        elif rel_path == pattern:
            return True
    return False


def should_skip_print_strip(rel_path: str) -> bool:
    """True if *rel_path* is globally excluded or on the print keep-list."""
    if should_skip_strip(rel_path):
        return True
    for pattern in PRINT_KEEP_PATTERNS:
        if pattern.endswith("/"):
            if rel_path.startswith(pattern):
                return True
        elif rel_path == pattern:
            return True
    return False


def should_skip_log_strip(rel_path: str) -> bool:
    """True if *rel_path* is globally excluded or on the log keep-list."""
    if should_skip_strip(rel_path):
        return True
    for pattern in LOG_KEEP_PATTERNS:
        if pattern.endswith("/"):
            if rel_path.startswith(pattern):
                return True
        elif rel_path == pattern:
            return True
    return False


def _is_grammar_obs_call(node: ast.Expr) -> bool:
    """True if ``node`` is an expression-statement call to grammar_obs / _grammar_obs."""
    return is_name_call_expr(node, GRAMMAR_OBS_CALL_NAMES)


def _is_print_call(node: ast.Expr) -> bool:
    """True if ``node`` is an expression-statement ``print(...)`` / ``pprint(...)``."""
    return is_name_call_expr(node, PRINT_CALL_NAMES)


def _is_logger_debug_or_info_call(node: ast.Expr) -> bool:
    """True if ``node`` is an expression-statement logger ``.debug(...)`` / ``.info(...)``.

    Matches ``log.debug``, ``logger.info``, ``self.logger.debug``,
    ``logging.getLogger(...).info``, and similar Attribute receivers. Does not
    match bare ``debug(...)`` / ``info(...)`` Name calls.
    """
    value = getattr(node, "value", None) if isinstance(node, ast.Expr) else None
    if not isinstance(value, ast.Call):
        return False
    func = value.func
    return isinstance(func, ast.Attribute) and func.attr in LOGGER_STRIP_ATTRS


def _is_assert_statement(node: ast.stmt) -> bool:
    """True if ``node`` is an assert statement."""
    return isinstance(node, ast.Assert)


def _walk_and_strip_statements(
    bundle_path: str,
    *,
    label: str,
    should_remove: Callable[[ast.stmt], bool],
    pass_comment: str,
    dry_run: bool,
    skip_file: Callable[[str], bool] = should_skip_strip,
) -> None:
    """Shared walk: dry-run report or ``remove_statements`` rewrite."""
    action = "Dry run: would strip" if dry_run else "Stripping"
    print(f"  {action} {label} from {bundle_path} using AST...")

    errors: list[str] = []
    for root, _, filenames in os.walk(bundle_path):
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            path = os.path.join(root, fn)
            rel_path = os.path.relpath(path, bundle_path).replace(os.sep, "/")
            if skip_file(rel_path):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    content = f.read()

                if dry_run:
                    nodes = iter_matching_statements(content, should_remove)
                    if not nodes:
                        continue
                    lines = content.splitlines(keepends=True)
                    for node in nodes:
                        start_line = node.lineno
                        end_line = getattr(node, "end_lineno", None) or start_line
                        original_line = lines[start_line - 1]
                        snippet = original_line.strip()
                        if end_line > start_line:
                            snippet += f" ... (spans {end_line - start_line + 1} lines)"
                        print(f"    [DryRun] {rel_path}: L{start_line}-{end_line}: {snippet}")
                    continue

                new_content, removed = remove_statements(
                    content,
                    should_remove,
                    pass_comment=pass_comment,
                )
                if removed:
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(new_content)

            except Exception as e:
                errors.append(f"{rel_path}: {e}")

    if errors:
        raise RuntimeError(
            f"Failed stripping {label} due to parse/rewrite errors:\n"
            + "\n".join(f"  {err}" for err in errors)
        )

    print(f"  Done: Stripped {label} from bundle.")


def _walk_and_strip_expr_statements(
    bundle_path: str,
    *,
    label: str,
    should_remove: Callable[[ast.Expr], bool],
    pass_comment: str,
    dry_run: bool,
    skip_file: Callable[[str], bool] = should_skip_strip,
) -> None:
    """Shared walk for expression statements."""
    _walk_and_strip_statements(
        bundle_path,
        label=label,
        should_remove=lambda node: isinstance(node, ast.Expr) and should_remove(node),
        pass_comment=pass_comment,
        dry_run=dry_run,
        skip_file=skip_file,
    )


def strip_assert_statements(bundle_path: str, dry_run: bool = False) -> None:
    """Remove ``assert ...`` statements from Python files.

    LibreOffice runs an embedded Python interpreter without the ``-O`` flag.
    Stripping assert statements at build time removes debug invariants and overhead
    from production/release bundles just like ``python -O``.
    """
    _walk_and_strip_statements(
        bundle_path,
        label="assert statements",
        should_remove=_is_assert_statement,
        pass_comment="stripped assert",
        dry_run=dry_run,
    )


def strip_grammar_obs_calls(bundle_path: str, dry_run: bool = False) -> None:
    """Remove ``grammar_obs(...)`` / ``_grammar_obs(...)`` expression statements from Python files.

    Uses :func:`remove_statements` (AST line ranges,
    including multi-line calls; inserts ``pass`` when stripping would leave an empty block).
    """
    _walk_and_strip_expr_statements(
        bundle_path,
        label="grammar_obs calls",
        should_remove=_is_grammar_obs_call,
        pass_comment="stripped obs call",
        dry_run=dry_run,
    )


def strip_log_debug_info_calls(bundle_path: str, dry_run: bool = False) -> None:
    """Remove logger ``.debug`` / ``.info`` expression statements from Python files.

    Measured 2026-08-10: ~849 debug + ~292 info sites (~105 KB) under ``plugin/``
    (excluding tests). Eager argument evaluation still runs when ``log_level`` is WARN,
    so stripping also avoids wasted JSON/UNO work in retail builds.
    """
    _walk_and_strip_expr_statements(
        bundle_path,
        label="log.debug/log.info calls (~849+~292 sites / ~105 KB as of 2026-08-10)",
        should_remove=_is_logger_debug_or_info_call,
        pass_comment="stripped log",
        dry_run=dry_run,
        skip_file=should_skip_log_strip,
    )


def strip_print_calls(bundle_path: str, dry_run: bool = False) -> None:
    """Remove ``print`` / ``pprint`` expression statements except :data:`PRINT_KEEP_PATTERNS`.

    Measured 2026-08-10: ~49 sites / ~3 KB under ``plugin/`` (excluding tests). Small,
    but retail builds should not spam stdout; keep-list preserves logging fallbacks,
    editor stderr, venv diagnostics IPC, and CLI helpers.
    """
    _walk_and_strip_expr_statements(
        bundle_path,
        label="print/pprint calls (~49 sites / ~3 KB as of 2026-08-10; keep-list excluded)",
        should_remove=_is_print_call,
        pass_comment="stripped print",
        dry_run=dry_run,
        skip_file=should_skip_print_strip,
    )


def _is_deal_decorator(node: ast.expr) -> bool:
    """True if *node* is a decorator under the ``deal`` namespace (e.g. ``@deal.pre``)."""
    curr: ast.AST = node
    if isinstance(curr, ast.Call):
        curr = curr.func
    while isinstance(curr, ast.Attribute):
        curr = curr.value
    return isinstance(curr, ast.Name) and curr.id == "deal"


def _strip_matching_decorators(
    bundle_path: str,
    *,
    label: str,
    needle: str,
    should_remove: Callable[[ast.expr], bool],
    dry_run: bool,
) -> None:
    """Delete matching decorators from FunctionDef / AsyncFunctionDef / ClassDef lists."""
    action = "Dry run: would strip" if dry_run else "Stripping"
    print(f"  {action} {label} from {bundle_path} using AST...")

    errors: list[str] = []
    for root, _, filenames in os.walk(bundle_path):
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            path = os.path.join(root, fn)
            rel_path = os.path.relpath(path, bundle_path).replace(os.sep, "/")
            if should_skip_strip(rel_path):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    content = f.read()
                    lines = content.splitlines(keepends=True)

                if needle not in content:
                    continue

                tree = ast.parse(content)
                decorators_to_remove: list[ast.expr] = []

                class FindVisitor(ast.NodeVisitor):
                    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                        self.check_decorators(node)
                        self.generic_visit(node)

                    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                        self.check_decorators(node)
                        self.generic_visit(node)

                    def visit_ClassDef(self, node: ast.ClassDef) -> None:
                        self.check_decorators(node)
                        self.generic_visit(node)

                    def check_decorators(
                        self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
                    ) -> None:
                        for dec in node.decorator_list:
                            if should_remove(dec):
                                decorators_to_remove.append(dec)

                FindVisitor().visit(tree)
                if not decorators_to_remove:
                    continue

                to_delete: set[int] = set()

                for node in decorators_to_remove:
                    start_line = node.lineno
                    end_line = getattr(node, "end_lineno", None) or start_line
                    first_idx = start_line - 1
                    last_idx = end_line - 1
                    original_line = lines[first_idx]

                    if dry_run:
                        rel_p = os.path.relpath(path, bundle_path)
                        snippet = original_line.strip()
                        if end_line > start_line:
                            snippet += f" ... (spans {end_line - start_line + 1} lines)"
                        print(f"    [DryRun] {rel_p}: L{start_line}-{end_line}: {snippet}")
                        continue

                    for idx in range(first_idx, last_idx + 1):
                        to_delete.add(idx)

                if dry_run:
                    continue

                new_lines: list[str] = []
                for i, line in enumerate(lines):
                    if i in to_delete:
                        continue
                    new_lines.append(line)

                with open(path, "w", encoding="utf-8") as f:
                    f.write("".join(new_lines))

            except Exception as e:
                errors.append(f"{rel_path}: {e}")

    if errors:
        raise RuntimeError(
            f"Failed stripping {label} due to parse/rewrite errors:\n"
            + "\n".join(f"  {err}" for err in errors)
        )

    print(f"  Done: Stripped {label} from bundle.")


def strip_main_thread_only_decorators(bundle_path: str, dry_run: bool = False) -> None:
    """Remove ``@main_thread_only`` decorators from python files."""
    _strip_matching_decorators(
        bundle_path,
        label="main_thread_only decorators",
        needle="main_thread_only",
        should_remove=lambda dec: isinstance(dec, ast.Name) and dec.id == "main_thread_only",
        dry_run=dry_run,
    )


def strip_deal_decorators(bundle_path: str, dry_run: bool = False) -> None:
    """Remove ``@deal.*`` decorators; keep ``deal_shim`` imports.

    Measured 2026-08-10: ~364 decorators / ~34 KB under ``plugin/`` (excluding tests).
    Retail already no-ops via ``deal_shim``; stripping skips def-time wrapper application
    and shrinks the OXT. Does not strip ``deal_shim.py`` or bare ``import deal``.
    """
    _strip_matching_decorators(
        bundle_path,
        label="@deal.* decorators (~364 sites / ~34 KB as of 2026-08-10)",
        needle="deal.",
        should_remove=_is_deal_decorator,
        dry_run=dry_run,
    )


THREAD_GUARD_RELEASE_STUB: str = '''# Minimal stubs for production/release bundles to remove runtime check overhead.
import threading
from typing import Any

GUARD_ON = False

# Imported by uno_listeners; matches thread_guard.py.
THREAD_VIOLATION_MARK = "UNO thread violation"

_bg = threading.local()
_sync_host = threading.local()

class sync_host_dispatch:
    _prev: bool

    def __init__(self) -> None:
        self._prev = False

    def __enter__(self) -> None:
        self._prev = getattr(_sync_host, "active", False)
        _sync_host.active = True

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        _sync_host.active = self._prev

def in_sync_host_dispatch() -> bool:
    return getattr(_sync_host, "active", False)

def assert_main_thread(what: str) -> None:
    pass

def main_thread_only(fn: Any) -> Any:
    return fn

def background(fn: Any) -> Any:
    return fn

# Release keeps the tag: release_verify runs UNO tests under Policy.test_inline, where an untagged Dummy makes main.call() inline document binding off-main; in production only the log tag changes.
class background_if_dummy_thread:
    _name: str
    _prev: str | None
    _active: bool

    def __init__(self, name: str) -> None:
        self._name = name
        self._prev = None
        self._active = False

    def __enter__(self) -> None:
        if isinstance(threading.current_thread(), threading._DummyThread):
            self._prev = get_background_task_name()
            set_background_task(self._name)
            self._active = True

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        if self._active:
            set_background_task(self._prev)

def set_background_task(name: str | None) -> None:
    try:
        _bg.task_name = name
    except Exception:
        pass

def get_background_task_name() -> str | None:
    return getattr(_bg, "task_name", None)

# No-op under GUARD_ON=False; bootstrap_ui_hooks still imports and calls it.
def set_thread_violation_ui(fn: Any) -> None:
    pass

# In release bundles untagged Dummy-N is not current so linguistic worker Dummy-21 does not skip PE2I posts.
UNTAGGED_DUMMY_IS_CURRENT = False


# Release guard_uno never wraps, so no object is a proxy and unwrap_uno
# returns its argument unchanged (unwrap_uno(doc) is doc).
def is_guard_proxy(obj: Any) -> bool:
    return False

def unwrap_uno(obj: Any) -> Any:
    return obj

def guard_uno(obj: Any) -> Any:
    return obj

__all__ = [
    "guard_uno",
    "assert_main_thread",
    "main_thread_only",
    "background",
    "background_if_dummy_thread",
    "sync_host_dispatch",
    "in_sync_host_dispatch",
    "set_background_task",
    "get_background_task_name",
    "set_thread_violation_ui",
    "UNTAGGED_DUMMY_IS_CURRENT",
    "is_guard_proxy",
    "unwrap_uno",
    "GUARD_ON",
    "THREAD_VIOLATION_MARK",
]
'''


def replace_thread_guard_implementation(bundle_path: str, dry_run: bool = False) -> None:
    """Replace plugin/framework/thread_guard.py with a minimal, no-op stub implementation."""
    target_file = os.path.join(bundle_path, "plugin", "framework", "thread_guard.py")
    if not os.path.exists(target_file):
        return

    stubs = THREAD_GUARD_RELEASE_STUB
    action = "Dry run: would replace" if dry_run else "Replacing"
    print(f"  {action} {target_file} with minimal stubs...")
    if not dry_run:
        with open(target_file, "w", encoding="utf-8") as f:
            f.write(stubs)


DEBUG_ONLY_PLUGIN_MODULES = (
    "plugin/chatbot/sidebar_test_hooks.py",
    "plugin/framework/eval_config_overrides.py",
)


def omit_debug_only_modules(bundle_path: str, dry_run: bool = False) -> None:
    """Delete debug-only modules from release trees (no stub left behind)."""
    for rel_path in DEBUG_ONLY_PLUGIN_MODULES:
        target_file = os.path.join(bundle_path, *rel_path.split("/"))
        if not os.path.exists(target_file):
            continue
        action = "Dry run: would delete" if dry_run else "Deleting"
        print(f"  {action} {target_file} (debug-only module)")
        if not dry_run:
            os.remove(target_file)


def strip_production_code(bundle_path: str, dry_run: bool = False) -> None:
    """Release-bundle entry point: strip asserts/obs/debug/info/print/deal, ``main_thread_only``, stub ``thread_guard``, omit debug-only modules."""
    strip_assert_statements(bundle_path, dry_run=dry_run)
    strip_grammar_obs_calls(bundle_path, dry_run=dry_run)
    strip_log_debug_info_calls(bundle_path, dry_run=dry_run)
    strip_print_calls(bundle_path, dry_run=dry_run)
    strip_main_thread_only_decorators(bundle_path, dry_run=dry_run)
    strip_deal_decorators(bundle_path, dry_run=dry_run)
    replace_thread_guard_implementation(bundle_path, dry_run=dry_run)
    omit_debug_only_modules(bundle_path, dry_run=dry_run)


def main() -> int:
    parser = argparse.ArgumentParser(description="Strip debugging and observation features from python files in a directory.")
    parser.add_argument("bundle_path", help="Path to the directory containing python files to strip")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be stripped without deleting")
    args = parser.parse_args()

    if not os.path.isdir(args.bundle_path):
        print(f"Error: {args.bundle_path} is not a valid directory.", file=sys.stderr)
        return 1

    try:
        strip_production_code(args.bundle_path, dry_run=args.dry_run)
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
