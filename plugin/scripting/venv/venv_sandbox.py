# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Venv worker sandbox: runs user code on the script engine (``SandboxExecutor``).

Used by worker_harness.py (venv child adds repo root to sys.path for ``plugin.*`` imports).
Import policy is default-allow plus overrides against a short blocklist—no find_spec pre-checks.

Trusted host helpers (vision, embeddings, …) use ``run_trusted_action`` via the worker
harness / ``trusted_action_registry`` — not string stubs through this sandbox.
"""

from __future__ import annotations

import ast
import calendar
import copy
from collections import OrderedDict
from dataclasses import dataclass
import decimal
import hashlib
import logging
import math
import os
import symtable
import sys
import threading
import time
import types
import warnings
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from plugin.scripting.venv.sandbox_request import SandboxRequest

from plugin.contrib.compiled_python_executor._gates import (
    ExecutionTimeoutError,
    InterpreterError,
    USER_CODE_FILE,
    clear_import_warning_filters,
    decouple_mpl_rcparams_lists,
    import_warning_filters,
    print_outputs_from_state,
    record_import_warning_filters,
)
from plugin.contrib.compiled_python_executor import audit
from plugin.scripting.session_key import (
    SessionKey,
    SessionKind,
)
from plugin.scripting.payload_codec import (
    ForceBinary,
    describe_wire_value,
    find_image_payloads,
    is_calc_range_payload,
    is_multi_data,
    is_split_grid,
    pack_multi_data_envelope,
)
from plugin.scripting.calc_range import materialize_inputs
from plugin.scripting.excel_xl import make_xl
from plugin.scripting.named_scripts import named_scripts_for
from plugin.scripting.venv.to_wire import (
    UnsupportedResultTypeError,
    WireConversionError,
    plot_image_payload,
    to_wire,
)
from plugin.scripting.venv import optional_import
from plugin.contrib.compiled_python_executor.executor import SandboxExecutor, format_user_traceback
from plugin.contrib.compiled_python_executor._validate import refused_import
from plugin.scripting.venv.doc_settings import DocSettings, reset_doc_settings, set_doc_settings
from plugin.framework.ipc import UserStopped
from plugin.framework.constants import auto_imports
from plugin.scripting.venv.results import error_result
from plugin.scripting.venv.script_runner import RUNNER
from plugin.scripting.sandbox_imports import NAME_HINTS, install_alias_authorizer, parse_extra_modules
from plugin.contrib.compiled_python_executor.policy import (
    FILE_BLOCKED_MODULES,
    NETWORK_BLOCKED_MODULES,
    PROCESS_MODULES,
    SandboxPolicy,
    build_sandbox_policy,
    context_store,
)

log = logging.getLogger(__name__)

install_alias_authorizer()

# ``_gates.timeout()`` needs an int ≥ 1.
# ``child_runtime.Deadline.run_for()`` returns a float; ceil with a one-second floor matches alarm semantics.
_EXECUTOR_ALARM_MIN_SEC = 1.0
_MAX_ISOLATED_INIT_SNAPSHOTS = 32
_INIT_SCRIPT_FILE = "<init script>"


@dataclass
class SessionRecord:
    executor: SandboxExecutor | None = None
    init_script_hash: str | None = None
    # What the init script left in its state, by name. Its functions can rebind those names later.
    init_state: dict[str, Any] | None = None
    # Process-global library settings changed by an isolated init script, reapplied only to its workbook's cells.
    init_library_overrides: _IsolatedLibraryOverrides | None = None
    seeded_digest: str | None = None


class SessionStore:
    """Persistent sandbox executors and init metadata keyed by session wire id."""

    def __init__(self) -> None:
        # Lock order: this lock before DuckDB duckdb_sql._SESSION_LOCK.
        self._lock: threading.Lock = threading.Lock()
        self._records: dict[SessionKey, SessionRecord] = {}
        self._isolated_init_lru: OrderedDict[SessionKey, None] = OrderedDict()

    @staticmethod
    def _policy_current(rec: SessionRecord | None, policy: SandboxPolicy) -> bool:
        # No cached executor means nothing was built under another policy.
        if rec is None or rec.executor is None:
            return True
        return rec.executor.policy == policy

    def _drop_if_policy_mismatch_unlocked(
        self, key: SessionKey, policy: SandboxPolicy
    ) -> None:
        if not self._policy_current(self._records.get(key), policy):
            self._drop_unlocked(key)

    def _maybe_drop_record(self, key: SessionKey) -> None:
        rec = self._records.get(key)
        if rec is None:
            return
        if (
            rec.executor is None
            and rec.init_script_hash is None
            and rec.seeded_digest is None
        ):
            self._records.pop(key, None)

    def _forget_cell_unlocked(self, cell_key: SessionKey) -> None:
        cell_rec = self._records.get(cell_key)
        if cell_rec is not None:
            cell_rec.executor = None
            cell_rec.seeded_digest = None
            self._maybe_drop_record(cell_key)

    def executor(self, session_id: str) -> SandboxExecutor | None:
        with self._lock:
            rec = self._records.get(SessionKey.parse(session_id))
            return rec.executor if rec else None

    def seeded_digest(self, session_id: str) -> str | None:
        with self._lock:
            rec = self._records.get(SessionKey.parse(session_id))
            return rec.seeded_digest if rec else None

    def init_is_current(
        self,
        init_session_id: str,
        script_digest: str,
        policy: SandboxPolicy,
    ) -> bool:
        """Return True when init already ran for *script_digest* (refresh isolated LRU)."""
        with self._lock:
            key = SessionKey.parse(init_session_id)
            prior = self._records.get(key)
            prior_hash = prior.init_script_hash if prior else None
            cached_exec = prior.executor if prior else None
            hash_stale = prior_hash is not None and prior_hash != script_digest
            if hash_stale or not self._policy_current(prior, policy):
                self._clear_init_unlocked(key)
                return False
            if prior_hash == script_digest and cached_exec is not None:
                if key.kind is SessionKind.ISOLATED:
                    self._note_isolated_access_unlocked(key)
                return True
            return False

    def commit_init(self, init_session_id: str, script_digest: str) -> None:
        with self._lock:
            key = SessionKey.parse(init_session_id)
            rec = self._records.setdefault(key, SessionRecord())
            rec.init_script_hash = script_digest
            rec.init_state = dict(rec.executor.state) if rec.executor is not None else None
            rec.init_library_overrides = None
            if key.kind is SessionKind.ISOLATED:
                self._note_isolated_access_unlocked(key)

    def set_init_library_overrides(
        self,
        init_session_id: str,
        overrides: _IsolatedLibraryOverrides | None,
    ) -> None:
        with self._lock:
            rec = self._records.get(SessionKey.parse(init_session_id))
            if rec is not None:
                rec.init_library_overrides = overrides

    def init_library_overrides(self, init_session_id: str) -> _IsolatedLibraryOverrides | None:
        with self._lock:
            rec = self._records.get(SessionKey.parse(init_session_id))
            return rec.init_library_overrides if rec is not None else None

    def restore_init_state(self, init_session_id: str) -> None:
        """Undo what cells rebound with ``global`` in functions of the init script.

        The init session serves more than one cell, and in the compute service more than one workbook.
        """
        with self._lock:
            rec = self._records.get(SessionKey.parse(init_session_id))
            if rec is not None and rec.executor is not None and rec.init_state is not None:
                state = rec.executor.state
                state.clear()
                state.update(rec.init_state)

    def drop_committed_init(self, init_session_id: str) -> None:
        """Clear a committed init and its cell companion, as a changed init script does.

        A caller that names *init_session_id* with no script says the document has no
        init script now. A session that never committed an init keeps its cell executor
        and DuckDB catalog.
        """
        with self._lock:
            key = SessionKey.parse(init_session_id)
            rec = self._records.get(key)
            if rec is not None and rec.init_script_hash is not None:
                self._clear_init_unlocked(key)

    def abort_init(self, init_session_id: str) -> None:
        with self._lock:
            self._clear_init_unlocked(SessionKey.parse(init_session_id))

    def get_or_create(
        self,
        session_id: str,
        *,
        policy: SandboxPolicy,
    ) -> tuple[SandboxExecutor, bool]:
        with self._lock:
            key = SessionKey.parse(session_id)
            self._drop_if_policy_mismatch_unlocked(key, policy)
            rec = self._records.get(key)
            executor = rec.executor if rec else None

            created = False
            if executor is None:
                executor = _new_executor(policy=policy)
                if rec is None:
                    rec = SessionRecord()
                    self._records[key] = rec
                rec.executor = executor
                created = True
            return executor, created

    def set_seeded_digest(self, session_id: str, digest: str) -> None:
        with self._lock:
            key = SessionKey.parse(session_id)
            rec = self._records.setdefault(key, SessionRecord())
            rec.seeded_digest = digest

    def _note_isolated_access_unlocked(self, key: SessionKey) -> None:
        self._isolated_init_lru[key] = None
        self._isolated_init_lru.move_to_end(key)
        while len(self._isolated_init_lru) > _MAX_ISOLATED_INIT_SNAPSHOTS:
            # Take the least recently used slot out first, then drop what it
            # cached through the same path as an explicit reset (executor,
            # init digest, DuckDB catalog and the cell companion).
            oldest_key = self._isolated_init_lru.popitem(last=False)[0]
            self._clear_init_unlocked(oldest_key)

    def _clear_init_unlocked(self, key: SessionKey) -> None:
        cell_sid = key.without_init().wire() if key.init else None
        rec = self._records.get(key)
        if rec is not None:
            rec.executor = None
            rec.init_script_hash = None
            rec.init_state = None
            rec.init_library_overrides = None
            if key.kind is SessionKind.ISOLATED:
                self._isolated_init_lru.pop(key, None)
            self._maybe_drop_record(key)
        _close_session_duckdb(key.wire())
        if cell_sid:
            self._forget_cell_unlocked(key.without_init())
            # Init-hash change drops the workbook kernel; DuckDB tables must go too.
            _close_session_duckdb(cell_sid)

    def _drop_unlocked(self, key: SessionKey) -> None:
        # Desktop workbooks use calc:… and compute uses the raw Online session id;
        # both store the init executor at {id}:init. Reset drops both.
        if key.init:
            self._clear_init_unlocked(key)
        else:
            self._forget_cell_unlocked(key)
            self._clear_init_unlocked(key.with_init_suffix())

    def reset(self, session_id: str) -> dict[str, Any]:
        """Drop cached executors for *session_id* and reset DuckDB tables.

        Also clears the ``{id}:init`` companion when *session_id* is a cell id,
        and clears the cell session companion when *session_id* is an init id.
        ``_clear_init_unlocked`` closes DuckDB for this id and for the
        :init companion. Do not close again after the lock.
        """
        # The harness and the compute child refuse a blank id before calling.
        with self._lock:
            self._drop_unlocked(SessionKey.parse(session_id))
        return {"status": "ok"}

    def drop_if_policy_mismatch(self, session_id: str, policy: SandboxPolicy) -> None:
        with self._lock:
            self._drop_if_policy_mismatch_unlocked(
                SessionKey.parse(session_id), policy
            )


SESSIONS = SessionStore()


@dataclass(frozen=True)
class SandboxRun:
    """Host-bound execution record for the current sandboxed execute.

    ``session_id`` is the cell / RPS session for this execute; isolated runs leave it
    ``None`` so DuckDB and similar caches stay per-request, and init-only ids are not
    stored here (``calc:…:init`` would otherwise leak a catalog across isolated cells).
    ``scoped_dir`` comes from the host ``bindings`` argument, never from ``executor.state``,
    so a cell assignment to ``scoped_dir`` cannot retarget the DuckDB jail.
    ``active`` distinguishes sandboxed executes (including isolated ones) from host callers:
    DuckDB ignores a cell's own folder and a foreign session id while ``active`` is true.
    """

    active: bool = True
    session_id: str | None = None
    scoped_dir: str | None = None


# A script's thread or an empty Context must stay under the run's jail, so keyless callers of
# _keyed_run get the active run's record instead of host rights (see current_sandbox_run for a
# thread that outlives its run). Passing outside= relies on one run being active per process.
_keyed_run, _applied_run = context_store("sandbox_run", SandboxRun(), outside=SandboxRun(active=False))


def current_sandbox_run() -> SandboxRun:
    """The run this code acts for. A script's thread that outlives its run gets no session and no folder,
    because the newest run in the store can be another workbook's. This also applies to a thread or pool
    kept from an earlier cell of the same workbook."""
    return SandboxRun() if audit.on_ended_run_thread() else _keyed_run()


_DUCKDB_HELPER_NAMES = ("session_duckdb", "invalidate_session_tables", "run_sql", "query_folder_df")


def _duckdb_sql_module() -> Any | None:
    """Return the venv duckdb_sql module, or None when omitted (LibrePy / compute bundle)."""
    try:
        from plugin.scripting.venv import duckdb_sql
    except ImportError:
        return None
    return duckdb_sql


def _close_session_duckdb(session_id: str) -> None:
    """Close the session's DuckDB catalog for *session_id* (LibrePy has no module)."""
    mod = _duckdb_sql_module()
    if mod is not None:
        mod.close_session_duckdb(session_id)


def _host_scoped_dir(bindings: dict[str, Any] | None) -> str | None:
    if not isinstance(bindings, dict):
        return None
    raw_folder = bindings.get("scoped_dir")
    if isinstance(raw_folder, str) and raw_folder.strip():
        return raw_folder
    return None


def _inject_session_duckdb(executor: SandboxExecutor) -> None:
    """Bind ``session_duckdb`` / ``run_sql`` / ``invalidate_session_tables`` / ``query_folder_df`` when DuckDB helpers ship.

    LibrePy and the compute bundle ship this file without ``venv/duckdb_sql.py``, hence the
    ``None`` arm. The folder comes from ``current_sandbox_run().scoped_dir`` inside ``duckdb_sql``.
    """
    mod = _duckdb_sql_module()
    if mod is None:
        return

    helpers = {name: getattr(mod, name) for name in _DUCKDB_HELPER_NAMES}
    executor.send_variables(helpers)
    executor.custom_tools.update(helpers)


_CELL_OWNED_NAMES = (
    "result",
    "data",
    "ranges",
    "xl",
    "scoped_dir",
    *_DUCKDB_HELPER_NAMES,
)
_INIT_STATE_SKIP_KEYS = frozenset(_CELL_OWNED_NAMES)


class CellNamespace:
    """Namespace builder for sandboxed execution: fresh, seed, bind."""

    executor: SandboxExecutor

    def __init__(self, executor: SandboxExecutor) -> None:
        self.executor = executor

    @classmethod
    def fresh(
        cls,
        policy: SandboxPolicy,
    ) -> CellNamespace:
        return cls(_new_executor(policy=policy))

    def seed(self, init_session_id: str, *, copy_values: bool = False) -> None:
        _seed_executor_from_init(self.executor, init_session_id, copy_values=copy_values)

    def seed_shared(
        self,
        session_id: str,
        init_session_id: str,
        init_script_hash: str | None,
    ) -> None:
        """Copy init bindings into a shared executor once per init digest.

        ``send_variables`` is ``state.update``, so seeding on every cell would
        overwrite a name the cell rebound (init ``FACTOR = 10``, cell ``FACTOR = 99``).
        Init-script edits already drop the cell executor in
        ``SessionStore._clear_init_unlocked``, so a new digest seeds a fresh one.
        Isolated cells have no ``session_id`` and still seed on every run.
        """
        digest = init_script_hash or ""
        if SESSIONS.seeded_digest(session_id) == digest:
            return
        _seed_executor_from_init(self.executor, init_session_id)
        SESSIONS.set_seeded_digest(session_id, digest)

    def bind(
        self,
        *,
        code: str = "",
        data: Any = None,
        bindings: dict[str, Any] | None = None,
    ) -> None:
        inject_auto_imports(self.executor, code)
        ranges = _inject_data(self.executor, data)
        _inject_excel_xl(self.executor, ranges)
        self.executor.state.pop("scoped_dir", None)
        _inject_bindings(self.executor, bindings)
        _inject_session_duckdb(self.executor)


def _code_says_imported(code: str, module_name: str) -> bool:
    return f"import {module_name}" in code or f"from {module_name}" in code


def _auto_import_alias(module_name: str, import_stmt: str) -> str:
    if " as " in import_stmt:
        return import_stmt.rsplit(" as ", 1)[-1].strip()
    return module_name


def _missing_auto_imports(code: str) -> Iterator[tuple[str, str, str]]:
    """Yield ``(module_name, alias, import_stmt)`` for each AUTO_IMPORTS entry *code* does not bind or import.

    The callers decide whether the module is installed (``optional_module``)
    so ``inject_auto_imports`` can skip pyplot before importing it.
    """
    scanned = _scan_user_code(code)
    bound: set[str] = scanned[0] if scanned is not None else set()
    for module_name, import_stmt in auto_imports().items():
        alias = _auto_import_alias(module_name, import_stmt)
        if alias in bound:
            continue
        # A cell that fails to parse never runs, but the executor is reused,
        # so its imports fall back to a substring test.
        imported_already = (
            _code_says_imported(code, module_name)
            if scanned is None
            else _code_imports_module(scanned[1], module_name)
        )
        if not imported_already:
            yield module_name, alias, import_stmt


def apply_auto_imports(code: str) -> tuple[str, int]:
    """Prepend imports from AUTO_IMPORTS if missing and available. Returns (new_code, lines_added)."""
    prepended_lines = [
        import_stmt
        for module_name, _alias, import_stmt in _missing_auto_imports(code)
        if optional_import.optional_module(module_name) is not None
    ]
    if not prepended_lines:
        return code, 0
    return "\n".join(prepended_lines) + "\n" + code, len(prepended_lines)


_ANONYMOUS_COMP_SCOPES = frozenset({"genexpr", "listcomp", "setcomp", "dictcomp"})


def _is_anonymous_scope(table: symtable.SymbolTable) -> bool:
    name = table.get_name()
    if name == "lambda":
        return True
    return name in _ANONYMOUS_COMP_SCOPES and isinstance(table, symtable.Function) and ".0" in table.get_parameters()


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _named_lambda(node: ast.AST) -> tuple[str, ast.Lambda] | None:
    if (
        isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Lambda)
    ):
        return node.targets[0].id, node.value
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Lambda):
        return node.target.id, node.value
    return None


def _collect_ast_uses(roots: Iterable[ast.AST]) -> tuple[set[str], set[str], list[tuple[str, ast.Lambda]]]:
    """Collect ``(names, attrs, named_lambdas)`` executed directly by *roots*.

    Function bodies, class bodies, annotations and lambdas bound straight to a name wait until
    their scope or binding name is entered. Generator expressions and other lambdas count where
    they are written, because the caller may iterate or invoke them through a builtin or helper.
    """
    used: set[str] = set()
    attrs: set[str] = set()
    named_lambdas: list[tuple[str, ast.Lambda]] = []
    pending = list(roots)
    while pending:
        node = pending.pop()
        bound = _named_lambda(node)
        if bound is not None:
            name, fn = bound
            named_lambdas.append((name, fn))
            pending.extend(fn.args.defaults)
            pending.extend(default for default in fn.args.kw_defaults if default is not None)
            continue
        if isinstance(node, ast.FunctionDef):
            pending.extend(node.args.defaults)
            pending.extend(default for default in node.args.kw_defaults if default is not None)
            continue
        if isinstance(node, ast.ClassDef):
            pending.extend(node.bases)
            pending.extend(kw.value for kw in node.keywords)
            continue
        if isinstance(node, ast.AnnAssign):
            if node.value is not None:
                pending.append(node.value)
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.isidentifier():
            attrs.add(node.value)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            used.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            attrs.add(node.attr)
        pending.extend(ast.iter_child_nodes(node))
    return used, attrs, named_lambdas


def _called_global_stores(code: str, tree: ast.Module) -> set[str]:
    """Names that class bodies of *code*, and the functions and classes the cell uses, declare ``global`` and store.

    A function or method the cell never uses does not count: its store would make an old ``result`` the value of
    the cell or hide an auto-import. When in doubt the scan counts the store so a running store is not missed.
    """
    def direct_globals(table: symtable.SymbolTable) -> set[str]:
        return {symbol.get_name() for symbol in table.get_symbols() if symbol.is_declared_global() and symbol.is_assigned()}

    ast_nodes: dict[tuple[str, int], list[ast.FunctionDef | ast.ClassDef]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            ast_nodes.setdefault((node.name, node.lineno), []).append(node)

    def node_body(table: symtable.SymbolTable) -> list[ast.stmt]:
        matches = ast_nodes.get((table.get_name(), table.get_lineno()))
        return [stmt for match in (matches or ()) for stmt in match.body]

    used, used_attrs, waiting_lambdas = _collect_ast_uses(tree.body)
    root = symtable.symtable(code, "<cell>", "exec")
    stored: set[str] = set()
    waiting_funcs: list[symtable.SymbolTable] = []
    waiting_methods: list[tuple[str, set[str], set[str], symtable.SymbolTable]] = []
    pending_running: list[symtable.SymbolTable] = []

    def absorb_uses(nodes: Iterable[ast.AST]) -> tuple[set[str], set[str]]:
        names, attrs, lambdas = _collect_ast_uses(nodes)
        used.update(names)
        used_attrs.update(attrs)
        waiting_lambdas.extend(lambdas)
        return names, attrs

    def enter_class(cls: symtable.Class) -> tuple[set[str], set[str]]:
        stored.update(direct_globals(cls))
        own_refs, own_attrs = absorb_uses(node_body(cls))
        for child in cls.get_children():
            if isinstance(child, symtable.Class):
                nested_refs, nested_attrs = enter_class(child)
                own_refs |= nested_refs
                own_attrs |= nested_attrs
            elif _is_anonymous_scope(child):
                pending_running.append(child)
            else:
                waiting_methods.append((cls.get_name(), own_refs, own_attrs, child))
        return own_refs, own_attrs

    def enter_scope(table: symtable.SymbolTable) -> None:
        stored.update(direct_globals(table))
        absorb_uses(node_body(table))
        for child in table.get_children():
            if isinstance(child, symtable.Class):
                enter_class(child)
            elif _is_anonymous_scope(child):
                pending_running.append(child)
            else:
                waiting_funcs.append(child)

    for child in root.get_children():
        if isinstance(child, symtable.Class):
            enter_class(child)
        elif not _is_anonymous_scope(child):
            waiting_funcs.append(child)

    while True:
        while pending_running:
            enter_scope(pending_running.pop())
        progressed = False
        for table in list(waiting_funcs):
            if table.get_name() in used:
                waiting_funcs.remove(table)
                pending_running.append(table)
                progressed = True
        for method_entry in list(waiting_methods):
            cls_name, own_refs, own_attrs, method = method_entry
            method_name = method.get_name()
            if (
                method_name in own_refs
                or method_name in own_attrs
                or (cls_name in used and (method_name in used_attrs or _is_dunder(method_name)))
            ):
                waiting_methods.remove(method_entry)
                pending_running.append(method)
                progressed = True
        for lambda_entry in list(waiting_lambdas):
            lambda_name, fn = lambda_entry
            if lambda_name in used or lambda_name in used_attrs:
                waiting_lambdas.remove(lambda_entry)
                absorb_uses([fn.body])
                progressed = True
        if not progressed:
            break
    return stored


def _scan_user_code(code_str: str) -> tuple[set[str], set[str]] | None:
    """Module-scope bound names and imported module strings from one parse.

    ``None`` when the code does not parse, or is nested too deeply to scan; the engine then reports the error.
    """
    bound: set[str] = set()
    imported: set[str] = set()

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(child.name)
                # Bodies run in their own namespace. ``_called_global_stores`` finds what they store through ``global``.
                continue
            if isinstance(child, ast.Lambda):
                continue
            if isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                # Only the iter runs on the module state (e.g. [x for x in (r := 5)]).
                for comp in child.generators:
                    visit(comp.iter)
                continue
            # ``result: int`` does not store when there is no value; do not
            # walk the annotation either (the engine does not evaluate it).
            if isinstance(child, ast.AnnAssign) and child.value is None:
                continue
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                bound.add(child.id)
                continue
            if isinstance(child, ast.Import):
                for alias in child.names:
                    bound.add(alias.asname or alias.name.split(".")[0])
                    imported.add(alias.name)
                continue
            if isinstance(child, ast.ImportFrom):
                if child.module:
                    imported.add(child.module)
                for alias in child.names:
                    bound.add(alias.asname or alias.name)
                continue
            visit(child)

    try:
        tree = ast.parse(code_str)
        visit(tree)
        if "global" in code_str:
            bound |= _called_global_stores(code_str, tree)
    except (SyntaxError, RecursionError, ValueError):
        return None
    return bound, imported


def _code_imports_module(imported: set[str], module_name: str) -> bool:
    prefix = module_name + "."
    return any(name == module_name or name.startswith(prefix) for name in imported)


def inject_auto_imports(executor: SandboxExecutor, code: str) -> None:
    """Inject auto imports into executor state if not already bound or imported in code."""
    bindings: dict[str, Any] = {}
    for module_name, alias, _import_stmt in _missing_auto_imports(code):
        # A name an earlier cell left in the reused executor stays as it is.
        if alias in executor.state:
            continue
        # pyplot costs seconds (font cache) on first import. Bind plt only when
        # the code names it or pyplot is already loaded.
        if module_name == "matplotlib.pyplot" and alias not in code and module_name not in sys.modules:
            continue
        mod = record_import_warning_filters(lambda name=module_name: optional_import.optional_module(name))
        if mod is not None:
            bindings[alias] = mod
    if bindings:
        executor.send_variables(bindings)


def serialize_result(
    obj: Any,
    *,
    force: ForceBinary = "auto",
    image_formats: tuple[str, ...] | None = None,
) -> Any:
    """Convert numpy/pandas and containers to JSON-safe values (split_grid for large numeric/mixed arrays).

    DataFrames (and named Series) are returned as a dataframe envelope with 'columns' and 'data'
    (a split_grid envelope when large enough, else nested lists), so a large frame takes the
    binary grid fast path instead of a list of row dicts.
    *image_formats* ``None`` leaves a nested matplotlib figure as SVG.
    """
    return to_wire(obj, force=force, image_formats=image_formats)


def _figure_is_blank(fig: Any) -> bool:
    """True when nothing is drawn on *fig*: FigureBase.get_children() lists only its background patch."""
    return len(fig.get_children()) == 1


def _figures_payload(figs: list[Any]) -> dict[str, Any]:
    """One image per figure, in order: a single image envelope, or a multi_data envelope of them."""
    items = [plot_image_payload(fig) for fig in figs]
    return items[0] if len(items) == 1 else pack_multi_data_envelope(items)


def _capture_open_figures_payload() -> tuple[dict[str, Any] | None, str]:
    """Return (image payload from open pyplot figures, optional stdout note).

    A blank figure is left out while another open figure has a drawing. Without
    this, Anaconda's ``fig = plt.figure()`` before ``sns.catplot(...)``, which
    makes its own figure, adds an empty picture.
    """
    # No figure can be open before something imported pyplot; importing it
    # here would cost the multi-second font cache load on non-plot cells.
    plt_mod = _loaded_pyplot()
    if plt_mod is None:
        return None, ""
    fignums = plt_mod.get_fignums()
    if not fignums:
        return None, ""

    try:
        figs = [plt_mod.figure(num) for num in fignums]
        figs = [fig for fig in figs if not _figure_is_blank(fig)] or figs
        note = f"Captured {len(figs)} open figures.\n" if len(figs) > 1 else ""
        return _figures_payload(figs), note
    finally:
        # Close even when rendering raises or figure(num) fails; a figure left
        # open would be what the next cell returns.
        _close_open_figures()


def _new_executor(
    policy: SandboxPolicy,
) -> SandboxExecutor:
    # The base tools have no open; additional_functions adds it to them.
    additional_functions: dict[str, Callable[..., Any]] | None = {"open": open} if policy.files else None
    # timeout_seconds uses the vendored default until _arm_alarm writes it before each run.
    return SandboxExecutor(
        additional_authorized_imports=[],
        additional_functions=additional_functions,
        policy=policy,
        runner=RUNNER,
    )


def _snapshot_init_bindings(init_session_id: str) -> dict[str, Any]:
    """Copy user-visible names from the init executor (references, not deep copies)."""
    executor = SESSIONS.executor(init_session_id)
    if executor is None:
        return {}
    # The '_' prefix test also keeps __name__ out of the next cell.
    return {
        key: value
        for key, value in executor.state.items()
        if (
            isinstance(key, str)
            and key not in _INIT_STATE_SKIP_KEYS
            and not key.startswith("_")
        )
    }


def _snapshot_init_custom_tools(init_session_id: str) -> dict[str, Any]:
    """Copy user-defined helper functions (custom tools) from the init executor."""
    executor = SESSIONS.executor(init_session_id)
    if executor is None:
        return {}
    return dict(executor.custom_tools)


def _copy_isolated_seed_value(value: Any) -> Any:
    """Duplicate an init binding so a cell cannot mutate that copied object.

    Without deepcopy, mutating a container (such as ``items.append(...)``)
    would affect every later isolated cell on this worker. Functions and modules
    stay shared: deepcopy rejects them, and a smolagents function closes over
    the init executor state. ``def add(x): items.append(x)`` therefore mutates
    the seed, and the next isolated cell sees that change. Lambdas and methods
    on init-defined classes do the same. Shared-kernel seeding does not use
    this — that workbook is one namespace.

    A lazy copy-on-demand or size guard would be too complex and prone to edge
    cases, so a simple deepcopy is used here on every cell execution for safety.
    """
    if callable(value) or isinstance(value, types.ModuleType):
        return value
    try:
        return copy.deepcopy(value)
    except Exception:
        return value


def _seed_executor_from_init(
    executor: SandboxExecutor,
    init_session_id: str,
    *,
    copy_values: bool = False,
) -> None:
    SESSIONS.restore_init_state(init_session_id)
    bindings = _snapshot_init_bindings(init_session_id)
    if copy_values and bindings:
        bindings = {key: _copy_isolated_seed_value(value) for key, value in bindings.items()}
    if bindings:
        executor.send_variables(bindings)
    # custom_tools go to executor.custom_tools only, not into executor state,
    # so an init lambda in custom_tools does not become the next cell's printed result.
    custom_tools = _snapshot_init_custom_tools(init_session_id)
    if custom_tools:
        executor.custom_tools.update(custom_tools)


def _resolve_init_digest(init_script: str | None, init_script_hash: str | None) -> str:
    """Digest that decides whether the init session must re-run.

    A caller-supplied hash still wins, so the host and child stay on the
    same digest. When the hash is omitted, hash the stripped script — the
    same bytes ``document_scripts.init_script_hash`` hashes. An empty
    stand-in would match the next edit and ``_ensure_init_executed`` would
    return early, leaving the shared cell executor uncleared. Both the init
    map and the cell-seed map store this digest, so a later call that starts
    passing the host hash does not look like a change and reseed over a
    cell rebind.
    """
    provided = (init_script_hash or "").strip()
    if provided:
        return provided
    script = (init_script or "").strip()
    if not script:
        return ""
    return hashlib.sha256(script.encode("utf-8")).hexdigest()


def reset_sandbox_session(session_id: str) -> dict[str, Any]:
    """Forward to SessionStore.reset."""
    return SESSIONS.reset(session_id)


def _timeout_message(timeout_sec: int) -> str:
    return f"Code execution exceeded the maximum execution time of {timeout_sec} seconds"


def _time_left(deadline: float) -> float:
    return max(deadline - time.monotonic(), 0.0)


def _arm_alarm(executor: SandboxExecutor, deadline: float, timeout_sec: int) -> dict[str, Any] | None:
    """Sole writer of executor.timeout_seconds before each init and cell run; returns the budget-spent error when the deadline has passed."""
    left = deadline - time.monotonic()
    if left <= 0:
        return error_result("EXECUTION_TIMEOUT", _timeout_message(timeout_sec))
    executor.timeout_seconds = math.ceil(max(left, _EXECUTOR_ALARM_MIN_SEC))
    return None


def _format_conversion_error(exc: Exception, message: str) -> str:
    """Include the exception type unless *exc* already carries a plain wire message."""
    if isinstance(exc, (UnsupportedResultTypeError, WireConversionError)):
        return message
    exc_type = type(exc).__name__
    return f"{exc_type}: {message}" if message and message != exc_type else exc_type


def _format_base_exception(executor: SandboxExecutor, exc: BaseException, deadline: float, timeout_sec: int) -> tuple[str | None, str]:
    """Format an escaped exception safely, bounding script ``__str__`` to the remaining request time."""
    if isinstance(exc, ExecutionTimeoutError):
        return "EXECUTION_TIMEOUT", _timeout_message(timeout_sec)
    try:
        with executor.time_limited(_time_left(deadline)):
            # sys.exit() has no text, so an exit is named.
            return None, str(exc) if isinstance(exc, Exception) else f"{type(exc).__name__}: {exc}"
    except ExecutionTimeoutError:
        return "EXECUTION_TIMEOUT", _timeout_message(timeout_sec)
    except BaseException:
        # A __str__ that fails must not keep the cell from being cleaned up.
        return None, type(exc).__name__


def _ensure_init_executed(
    init_session_id: str,
    init_script: str,
    *,
    timeout_sec: int,
    deadline: float,
    init_script_hash: str,
    policy: SandboxPolicy,
) -> dict[str, Any] | None:
    """Run *init_script* once in the persistent init session. Returns error dict or None."""
    script = init_script.strip()

    if SESSIONS.init_is_current(init_session_id, init_script_hash, policy):
        return None

    init_executor, _unused = SESSIONS.get_or_create(init_session_id, policy=policy)
    # Init shares the request deadline with the cell. A full budget for each
    # could outlast the host's single read, and the host would then kill this
    # worker and every other workbook's session on it. The first import of a
    # library can take seconds, so the time left is read after it.
    inject_auto_imports(init_executor, script)
    spent = _arm_alarm(init_executor, deadline, timeout_sec)
    if spent is not None:
        return spent
    result = _run_on_executor(
        init_executor, script, timeout_sec=timeout_sec, deadline=deadline, result_optional=True, filename=_INIT_SCRIPT_FILE
    )
    if result.get("status") != "ok":
        SESSIONS.abort_init(init_session_id)
        return result

    SESSIONS.commit_init(init_session_id, init_script_hash)
    return None


def _inject_excel_xl(executor: SandboxExecutor, ranges: tuple[Any, ...] | None = None) -> None:
    """Inject binding-only Excel ``xl()`` closed over *ranges* (may be empty)."""
    executor.send_variables({"xl": make_xl(ranges)})


def _inject_data(executor: SandboxExecutor, data: Any | None) -> tuple[Any, ...]:
    """Inject ``ranges`` (always a list) and polymorphic ``data``.

    * One formula arg: ``data`` is that ``CalcRange``; ``ranges == [data]``.
    * Two or more: ``data`` is the same list object as ``ranges``.

    Returns the materialized ranges tuple (empty when *data* is None) so callers
    can bind Excel ``xl()`` to the same ranges.
    """
    if data is None:
        executor.send_variables({"data": None, "ranges": []})
        return ()

    if is_split_grid(data) or is_calc_range_payload(data) or is_multi_data(data):
        log.debug("venv_sandbox injecting data %s", describe_wire_value(data))

    ranges = materialize_inputs(data)

    ranges_list = list(ranges)
    if len(ranges_list) == 1:
        data_var: Any = ranges_list[0]
    elif len(ranges_list) >= 2:
        # Same object so ``data is ranges`` under multi-range.
        data_var = ranges_list
    else:
        data_var = None
    executor.send_variables({"data": data_var, "ranges": ranges_list})
    return ranges


def _inject_bindings(executor: SandboxExecutor, bindings: dict[str, Any] | None) -> None:
    """Inject host-provided named values (e.g. selected image bytes) into the sandbox namespace."""
    if not bindings:
        return
    executor.send_variables(dict(bindings))


_RESULT_MISSING = object()
# Intentional check-then-set with no lock: LibrePy/WriterAgent venv workers are
# one thread per process (execution is serialized; ``SessionStore._lock`` is for
# session state, not this). ``matplotlib.use("Agg")`` twice is harmless. Do not
# add a threading.Lock here unless the worker becomes multi-threaded; then this
# flag needs a lock (or to move under ``SessionStore._lock``).
_MPL_AGG_SET = False
_MPL_AGG_FAILED = False


def _ensure_mpl_agg() -> None:
    global _MPL_AGG_SET, _MPL_AGG_FAILED
    if _MPL_AGG_SET or _MPL_AGG_FAILED:
        return
    mpl = optional_import.optional_module("matplotlib")
    if mpl is not None:
        try:
            mpl.use("Agg")
            _MPL_AGG_SET = True
        except Exception:
            # Remember the failed switch; retrying it on every execution can hang.
            _MPL_AGG_FAILED = True


# Isolated cells share one worker process. Global library settings live on
# those modules (and in decimal's contextvar), so a later isolated cell would
# otherwise inherit them until the worker recycled. Shared sessions keep them.
_NUMPY_DEFAULT_ERR: dict[str, str] = {
    "divide": "warn",
    "over": "warn",
    "under": "ignore",
    "invalid": "warn",
}
_NUMPY_DEFAULT_PRINTOPTIONS: dict[str, Any] = {
    "edgeitems": 3,
    "threshold": 1000,
    "floatmode": "maxprec",
    "precision": 8,
    "suppress": False,
    "linewidth": 75,
    "nanstr": "nan",
    "infstr": "inf",
    "sign": "-",
    "formatter": None,
    "legacy": False,
    "override_repr": None,
}
_NUMPY_DEFAULT_BUFSIZE = 8192


@dataclass(frozen=True)
class _IsolatedLibrarySnapshot:
    pandas_options: dict[str, Any] | None
    mpl_params: dict[str, Any] | None
    numpy_err: dict[str, str] | None
    numpy_printoptions: dict[str, Any] | None
    numpy_bufsize: int | None
    numpy_errcall: Any
    scipy_special_err: dict[str, str] | None
    sklearn_config: dict[str, Any] | None
    decimal_live_context: decimal.Context
    decimal_context: decimal.Context
    decimal_default_context: decimal.Context
    decimal_basic_context: decimal.Context
    decimal_extended_context: decimal.Context
    warning_filters: list[Any]
    calendar_firstweekday: int


_UNSET = object()


@dataclass(frozen=True)
class _IsolatedLibraryOverrides:
    """Subset of process-global library settings changed by an isolated init script."""

    pandas_options: dict[str, Any] | None = None
    mpl_params: dict[str, Any] | None = None
    numpy_err: dict[str, str] | None = None
    numpy_printoptions: dict[str, Any] | None = None
    numpy_bufsize: int | None = None
    numpy_errcall: Any = _UNSET
    scipy_special_err: dict[str, str] | None = None
    sklearn_config: dict[str, Any] | None = None
    decimal_context: decimal.Context | None = None
    decimal_default_context: decimal.Context | None = None
    decimal_basic_context: decimal.Context | None = None
    decimal_extended_context: decimal.Context | None = None
    warning_filters: list[Any] | None = None
    calendar_firstweekday: int | None = None


_ISOLATED_LIBRARY_SNAPSHOT: _IsolatedLibrarySnapshot | None = None


def _snapshot_pandas_options(pd_mod: Any) -> dict[str, Any]:
    found: dict[str, Any] = {}

    def walk(node: Any, prefix: str) -> None:
        for name in dir(node):
            if name.startswith("_"):
                continue
            child = getattr(node, name)
            key = f"{prefix}.{name}" if prefix else name
            # Nested option groups share the type of pd.options; leaves are the option values.
            if isinstance(child, type(pd_mod.options)):
                walk(child, key)
            else:
                found[key] = child

    walk(pd_mod.options, "")
    return found


def _dict_differs_by_id(current: dict[str, Any], target: dict[str, Any]) -> bool:
    """Compare two option dicts by identity so custom objects with raising __ne__ cannot fail restore."""
    if current.keys() != target.keys():
        return True
    for key, expected in target.items():
        actual = current[key]
        if isinstance(expected, dict) and isinstance(actual, dict):
            if _dict_differs_by_id(actual, expected):
                return True
        elif actual is not expected:
            return True
    return False


def _restore_decimal_context(target: decimal.Context, saved: decimal.Context) -> None:
    target.prec = saved.prec
    target.rounding = saved.rounding
    target.Emin = saved.Emin
    target.Emax = saved.Emax
    target.capitals = saved.capitals
    target.clamp = saved.clamp
    # SignalDict forbids clear(), so overwrite every signal key in place.
    target.flags.update(saved.flags)
    target.traps.update(saved.traps)


def _sklearn_default_config(sklearn_mod: Any) -> dict[str, Any]:
    """Read sklearn's real defaults (including SKLEARN_* env vars) from a fresh thread."""
    box: list[dict[str, Any]] = []

    def read() -> None:
        box.append(dict(sklearn_mod.get_config()))

    # sklearn stores active config per thread, so a new thread sees the import-time defaults.
    thread = threading.Thread(target=read, name="sklearn-default-config")  # nosemgrep: raw-uno-thread-ban
    thread.start()
    thread.join()
    return box[0]


def _decimal_context_differs(current: decimal.Context, saved: decimal.Context) -> bool:
    return (
        current.prec != saved.prec
        or current.rounding != saved.rounding
        or current.Emin != saved.Emin
        or current.Emax != saved.Emax
        or current.capitals != saved.capitals
        or current.clamp != saved.clamp
        or current.flags != saved.flags
        or current.traps != saved.traps
    )


def _capture_isolated_library_snapshot() -> _IsolatedLibrarySnapshot:
    """Capture current stdlib and already-loaded third-party library settings."""
    pandas_options = None
    pd_mod = sys.modules.get("pandas")
    if pd_mod is not None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            pandas_options = _snapshot_pandas_options(pd_mod)
    mpl_params = None
    mpl_mod = sys.modules.get("matplotlib")
    if mpl_mod is not None:
        decouple_mpl_rcparams_lists(mpl_mod)
        mpl_params = {k: list(v) if isinstance(v, list) else v for k, v in mpl_mod.rcParams.copy().items()}
    numpy_err = None
    numpy_printoptions = None
    numpy_bufsize = None
    numpy_errcall = None
    np_mod = sys.modules.get("numpy")
    if np_mod is not None:
        numpy_err = dict(np_mod.geterr())
        numpy_printoptions = {
            k: dict(v) if isinstance(v, dict) else v
            for k, v in np_mod.get_printoptions().items()
        }
        numpy_bufsize = np_mod.getbufsize()
        numpy_errcall = np_mod.geterrcall()
    scipy_special_err = None
    scipy_special_mod = sys.modules.get("scipy.special")
    if scipy_special_mod is not None:
        scipy_special_err = dict(scipy_special_mod.geterr())
    sklearn_config = None
    sklearn_mod = sys.modules.get("sklearn")
    if sklearn_mod is not None:
        sklearn_config = dict(sklearn_mod.get_config())
    live_decimal_ctx = decimal.getcontext()
    return _IsolatedLibrarySnapshot(
        pandas_options=pandas_options,
        mpl_params=mpl_params,
        numpy_err=numpy_err,
        numpy_printoptions=numpy_printoptions,
        numpy_bufsize=numpy_bufsize,
        numpy_errcall=numpy_errcall,
        scipy_special_err=scipy_special_err,
        sklearn_config=sklearn_config,
        decimal_live_context=live_decimal_ctx,
        decimal_context=live_decimal_ctx.copy(),
        decimal_default_context=decimal.DefaultContext.copy(),
        decimal_basic_context=decimal.BasicContext.copy(),
        decimal_extended_context=decimal.ExtendedContext.copy(),
        warning_filters=list(warnings.filters),
        calendar_firstweekday=calendar.firstweekday(),
    )


def _begin_isolated_library_guard() -> _IsolatedLibrarySnapshot:
    """Remember stdlib and already-loaded library settings before an isolated cell runs."""
    global _ISOLATED_LIBRARY_SNAPSHOT
    clear_import_warning_filters()
    snapshot = _capture_isolated_library_snapshot()
    _ISOLATED_LIBRARY_SNAPSHOT = snapshot
    return snapshot


def _diff_isolated_library_snapshots(
    pre: _IsolatedLibrarySnapshot,
    post: _IsolatedLibrarySnapshot,
) -> _IsolatedLibraryOverrides | None:
    """Compute the process-global library settings changed between *pre* and *post*."""
    pandas_options: dict[str, Any] | None = None
    if post.pandas_options is not None:
        if pre.pandas_options is None:
            pandas_options = dict(post.pandas_options)
        else:
            changed_pd = {k: v for k, v in post.pandas_options.items() if v is not pre.pandas_options.get(k)}
            pandas_options = changed_pd or None

    mpl_params: dict[str, Any] | None = None
    if post.mpl_params is not None:
        mpl_mod = sys.modules.get("matplotlib")
        base_mpl = mpl_mod.rcParamsOrig if pre.mpl_params is None and mpl_mod is not None else (pre.mpl_params or {})
        changed_mpl: dict[str, Any] = {}
        for key, value in post.mpl_params.items():
            if key == "backend":
                continue
            base_val = base_mpl.get(key)
            if isinstance(value, list) and isinstance(base_val, list):
                if value != base_val:
                    changed_mpl[key] = list(value)
            elif value is not base_val:
                changed_mpl[key] = list(value) if isinstance(value, list) else value
        mpl_params = changed_mpl or None

    numpy_err: dict[str, str] | None = None
    if post.numpy_err is not None:
        base_err = _NUMPY_DEFAULT_ERR if pre.numpy_err is None else pre.numpy_err
        if _dict_differs_by_id(post.numpy_err, base_err):
            numpy_err = dict(post.numpy_err)

    numpy_printoptions: dict[str, Any] | None = None
    if post.numpy_printoptions is not None:
        base_opts = (
            {k: v for k, v in _NUMPY_DEFAULT_PRINTOPTIONS.items() if k in post.numpy_printoptions}
            if pre.numpy_printoptions is None
            else pre.numpy_printoptions
        )
        if _dict_differs_by_id(post.numpy_printoptions, base_opts):
            numpy_printoptions = {
                k: dict(v) if isinstance(v, dict) else v
                for k, v in post.numpy_printoptions.items()
            }

    numpy_bufsize: int | None = None
    if post.numpy_bufsize is not None:
        base_buf = _NUMPY_DEFAULT_BUFSIZE if pre.numpy_bufsize is None else pre.numpy_bufsize
        if post.numpy_bufsize != base_buf:
            numpy_bufsize = post.numpy_bufsize

    numpy_errcall: Any = _UNSET
    if post.numpy_errcall is not pre.numpy_errcall:
        numpy_errcall = post.numpy_errcall

    scipy_special_err: dict[str, str] | None = None
    if post.scipy_special_err is not None:
        base_sc = (
            {k: "raise" if k == "memory" else "ignore" for k in post.scipy_special_err}
            if pre.scipy_special_err is None
            else pre.scipy_special_err
        )
        if any(post.scipy_special_err.get(k) != v for k, v in base_sc.items()):
            scipy_special_err = dict(post.scipy_special_err)

    sklearn_config: dict[str, Any] | None = None
    if post.sklearn_config is not None:
        sklearn_mod = sys.modules.get("sklearn")
        base_sk = (
            _sklearn_default_config(sklearn_mod)
            if pre.sklearn_config is None and sklearn_mod is not None
            else (pre.sklearn_config or {})
        )
        changed_sk = {k: v for k, v in post.sklearn_config.items() if base_sk.get(k) is not v}
        sklearn_config = changed_sk or None

    dec_ctx = post.decimal_context.copy() if _decimal_context_differs(post.decimal_context, pre.decimal_context) else None
    dec_default = (
        post.decimal_default_context.copy()
        if _decimal_context_differs(post.decimal_default_context, pre.decimal_default_context)
        else None
    )
    dec_basic = (
        post.decimal_basic_context.copy()
        if _decimal_context_differs(post.decimal_basic_context, pre.decimal_basic_context)
        else None
    )
    dec_ext = (
        post.decimal_extended_context.copy()
        if _decimal_context_differs(post.decimal_extended_context, pre.decimal_extended_context)
        else None
    )

    import_added = import_warning_filters()
    base_filters = [*import_added, *pre.warning_filters] if import_added else pre.warning_filters
    warning_filters = (
        list(post.warning_filters)
        if len(post.warning_filters) != len(base_filters)
        or any(cur is not old for cur, old in zip(post.warning_filters, base_filters))
        else None
    )

    firstweekday = post.calendar_firstweekday if post.calendar_firstweekday != pre.calendar_firstweekday else None

    if (
        pandas_options is None
        and mpl_params is None
        and numpy_err is None
        and numpy_printoptions is None
        and numpy_bufsize is None
        and numpy_errcall is _UNSET
        and scipy_special_err is None
        and sklearn_config is None
        and dec_ctx is None
        and dec_default is None
        and dec_basic is None
        and dec_ext is None
        and warning_filters is None
        and firstweekday is None
    ):
        return None
    return _IsolatedLibraryOverrides(
        pandas_options=pandas_options,
        mpl_params=mpl_params,
        numpy_err=numpy_err,
        numpy_printoptions=numpy_printoptions,
        numpy_bufsize=numpy_bufsize,
        numpy_errcall=numpy_errcall,
        scipy_special_err=scipy_special_err,
        sklearn_config=sklearn_config,
        decimal_context=dec_ctx,
        decimal_default_context=dec_default,
        decimal_basic_context=dec_basic,
        decimal_extended_context=dec_ext,
        warning_filters=warning_filters,
        calendar_firstweekday=firstweekday,
    )


def _apply_isolated_library_overrides(overrides: _IsolatedLibraryOverrides) -> None:
    """Apply an isolated init script's saved library setting overrides for its workbook's cell."""
    if overrides.pandas_options is not None:
        pd_mod = sys.modules.get("pandas")
        if pd_mod is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                for key, value in overrides.pandas_options.items():
                    if pd_mod.get_option(key) is not value:
                        pd_mod.set_option(key, value)
    if overrides.mpl_params is not None:
        mpl_mod = sys.modules.get("matplotlib")
        if mpl_mod is not None:
            current = mpl_mod.rcParams
            for key, value in overrides.mpl_params.items():
                if current[key] is not value:
                    current[key] = list(value) if isinstance(value, list) else value
    np_mod = sys.modules.get("numpy")
    if np_mod is not None:
        if overrides.numpy_err is not None and _dict_differs_by_id(np_mod.geterr(), overrides.numpy_err):
            np_mod.seterr(**overrides.numpy_err)
        if overrides.numpy_printoptions is not None and _dict_differs_by_id(np_mod.get_printoptions(), overrides.numpy_printoptions):
            np_mod.set_printoptions(**overrides.numpy_printoptions)
        if overrides.numpy_bufsize is not None:
            np_mod.setbufsize(overrides.numpy_bufsize)
        if overrides.numpy_errcall is not _UNSET and np_mod.geterrcall() is not overrides.numpy_errcall:
            np_mod.seterrcall(overrides.numpy_errcall)
    if overrides.scipy_special_err is not None:
        scipy_special_mod = sys.modules.get("scipy.special")
        if scipy_special_mod is not None:
            current_sc_err = scipy_special_mod.geterr()
            sc_changes = {k: v for k, v in overrides.scipy_special_err.items() if current_sc_err.get(k) != v}
            if sc_changes:
                scipy_special_mod.seterr(**sc_changes)
    if overrides.sklearn_config is not None:
        sklearn_mod = sys.modules.get("sklearn")
        if sklearn_mod is not None:
            current_config = sklearn_mod.get_config()
            changes = {k: v for k, v in overrides.sklearn_config.items() if current_config.get(k) is not v}
            if changes:
                sklearn_mod.set_config(**changes)
    if overrides.decimal_context is not None:
        _restore_decimal_context(decimal.getcontext(), overrides.decimal_context)
    if overrides.decimal_default_context is not None:
        _restore_decimal_context(decimal.DefaultContext, overrides.decimal_default_context)
    if overrides.decimal_basic_context is not None:
        _restore_decimal_context(decimal.BasicContext, overrides.decimal_basic_context)
    if overrides.decimal_extended_context is not None:
        _restore_decimal_context(decimal.ExtendedContext, overrides.decimal_extended_context)
    if overrides.warning_filters is not None:
        current_filters = cast("list[Any]", warnings.filters)
        warnings.resetwarnings()
        current_filters[:] = overrides.warning_filters
    if overrides.calendar_firstweekday is not None and calendar.firstweekday() != overrides.calendar_firstweekday:
        calendar.setfirstweekday(overrides.calendar_firstweekday)


def _restore_isolated_library_settings() -> None:
    """Put process-global library settings back after an isolated cell.

    A third-party library that was not imported when the cell started is reset
    if the cell imported it: pandas options, numpy error/print/buffer/errcall
    settings, scipy.special error settings, and scikit-learn config to their
    defaults, matplotlib rcParams to the settings loaded at import. Nothing is
    imported just to reset.
    """
    snapshot = _ISOLATED_LIBRARY_SNAPSHOT
    if snapshot is None or RUNNER.still_running():
        # A timed-out script can still be importing a library on the fallback thread; drain restores once it has ended.
        return
    pandas_options = snapshot.pandas_options
    mpl_params = snapshot.mpl_params
    pd_mod = sys.modules.get("pandas")
    if pd_mod is not None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            if pandas_options is None:
                # Skip plotting.matplotlib: its callback imports matplotlib, and it
                # registers pandas' date converters for the rest of the process.
                pd_mod.reset_option(r"^(?!plotting\.matplotlib\.)")
            else:
                for key, value in pandas_options.items():
                    if pd_mod.get_option(key) is not value:
                        pd_mod.set_option(key, value)
    mpl_mod = sys.modules.get("matplotlib")
    if mpl_mod is not None:
        if mpl_params is None:
            # rcParamsOrig holds the settings matplotlib loaded at import, before MPLBACKEND
            # selected Agg, so its backend is not restored.
            mpl_params = {
                k: list(v) if isinstance(v, list) else v
                for k, v in mpl_mod.rcParamsOrig.items()
                if k != "backend"
            }
        current = mpl_mod.rcParams
        for key, value in mpl_params.items():
            if current[key] is not value:
                current[key] = list(value) if isinstance(value, list) else value
    np_mod = sys.modules.get("numpy")
    if np_mod is not None:
        target_err = _NUMPY_DEFAULT_ERR if snapshot.numpy_err is None else snapshot.numpy_err
        if _dict_differs_by_id(np_mod.geterr(), target_err):
            np_mod.seterr(**target_err)
        current_opts = np_mod.get_printoptions()
        if snapshot.numpy_printoptions is None:
            target_opts = {k: v for k, v in _NUMPY_DEFAULT_PRINTOPTIONS.items() if k in current_opts}
        else:
            target_opts = snapshot.numpy_printoptions
        if _dict_differs_by_id(current_opts, target_opts):
            np_mod.set_printoptions(**target_opts)
        target_bufsize = _NUMPY_DEFAULT_BUFSIZE if snapshot.numpy_bufsize is None else snapshot.numpy_bufsize
        np_mod.setbufsize(target_bufsize)
        # Compare by identity so a custom error handler with a raising __ne__ cannot fail restore.
        if np_mod.geterrcall() is not snapshot.numpy_errcall:
            np_mod.seterrcall(snapshot.numpy_errcall)
    scipy_special_mod = sys.modules.get("scipy.special")
    if scipy_special_mod is not None:
        current_sc_err = scipy_special_mod.geterr()
        if snapshot.scipy_special_err is None:
            # Defaults are "ignore" for every category except "memory"; a fresh thread cannot
            # supply them because the settings are per thread only from scipy 1.16.
            target_sc_err = {k: "raise" if k == "memory" else "ignore" for k in current_sc_err}
        else:
            target_sc_err = snapshot.scipy_special_err
        sc_changes = {k: v for k, v in target_sc_err.items() if current_sc_err.get(k) != v}
        if sc_changes:
            scipy_special_mod.seterr(**sc_changes)
    sklearn_mod = sys.modules.get("sklearn")
    if sklearn_mod is not None:
        current_config = sklearn_mod.get_config()
        target_config = (
            _sklearn_default_config(sklearn_mod)
            if snapshot.sklearn_config is None
            else snapshot.sklearn_config
        )
        # Pass only changed keys so array_api_dispatch is not re-validated unless a cell changed it.
        changes = {k: v for k, v in target_config.items() if current_config.get(k) is not v}
        if changes:
            sklearn_mod.set_config(**changes)
    # Restore the original live Context object so shared sessions holding getcontext() keep working,
    # and copy saved values into it so the snapshot is never mutated (e.g. by an exception's __str__).
    decimal.setcontext(snapshot.decimal_live_context)
    _restore_decimal_context(snapshot.decimal_live_context, snapshot.decimal_context)
    _restore_decimal_context(decimal.DefaultContext, snapshot.decimal_default_context)
    _restore_decimal_context(decimal.BasicContext, snapshot.decimal_basic_context)
    _restore_decimal_context(decimal.ExtendedContext, snapshot.decimal_extended_context)
    saved_filters = snapshot.warning_filters
    import_added = import_warning_filters()
    target_filters = [*import_added, *saved_filters] if import_added else saved_filters
    # Typeshed annotates warnings.filters as Sequence, though CPython stores a mutable list
    # referenced directly by the C _warnings module.
    current_filters = cast("list[Any]", warnings.filters)
    if len(current_filters) != len(target_filters) or any(
        cur is not old for cur, old in zip(current_filters, target_filters)
    ):
        # resetwarnings() empties the list in place and bumps the version so CPython drops its per-module "already warned" cache.
        warnings.resetwarnings()
        current_filters[:] = target_filters
    if calendar.firstweekday() != snapshot.calendar_firstweekday:
        calendar.setfirstweekday(snapshot.calendar_firstweekday)


def _clear_isolated_library_guard() -> None:
    global _ISOLATED_LIBRARY_SNAPSHOT
    _ISOLATED_LIBRARY_SNAPSHOT = None
    clear_import_warning_filters()


def _sync_custom_tools(executor: SandboxExecutor) -> None:
    """Copy user callables from state into custom_tools for named-library eval.

    A script looks a name up in ``executor.state`` before ``custom_tools``, so
    the cell itself finds a ``def`` without this copy.
    Named libraries evaluate with a fresh state and read ``custom_tools`` when
    called, so a later ``def`` replaces the earlier copy and a cached library
    calls the newest helper from the next cell on.

    Injected helpers (``session_duckdb``, ``run_sql``, ...) and other
    cell-owned names are in ``_INIT_STATE_SKIP_KEYS``, so a user ``def`` of the
    same name never replaces them. Cell-owned names such as ``result`` also stay
    out, because init ``custom_tools`` are seeded into every isolated cell.
    """
    for key in list(executor.custom_tools):
        if not isinstance(key, str) or key in _INIT_STATE_SKIP_KEYS or key.startswith("_"):
            continue
        if not callable(executor.state.get(key)):
            del executor.custom_tools[key]
    for key, value in executor.state.items():
        if not isinstance(key, str) or key in _INIT_STATE_SKIP_KEYS or key.startswith("_"):
            continue
        if callable(value):
            executor.custom_tools[key] = value


def _is_non_value_result(obj: Any) -> bool:
    """True for a function or class the executor returns as the cell value.

    A ``def`` or ``class`` statement evaluates to the object it created.
    Those objects cannot cross the LibreOffice pickle boundary. Nulling
    them keeps a helper-only script successful.
    Instances stay values: a cell that ends on an instance errors when no pyplot
    figure is open. Import statements already return None, so a module
    expression also errors when no pyplot figure is open.
    """
    return isinstance(
        obj,
        (
            types.FunctionType,
            types.BuiltinFunctionType,
            types.BuiltinMethodType,
            types.MethodType,
            type,
        ),
    )


def _returned_figures(obj: Any) -> list[Any]:
    """The figures a cell returned by name, in its order, or [] when it named none.

    A Figure with a drawing stands for itself, even after plt.close. A seaborn PairGrid,
    FacetGrid, JointGrid or ClusterGrid is not a matplotlib artist and stands for its
    ``.figure``. A list or tuple counts only when every item is one of those. An artist
    (Line2D, Text, Axes) or a blank figure names no figure, so _is_mpl_artist_result then
    captures every open figure.
    """
    fig_mod = sys.modules.get("matplotlib.figure")
    if fig_mod is None:
        return []
    # matplotlib.figure imports matplotlib.artist.
    artist = sys.modules["matplotlib.artist"].Artist
    figs: list[Any] = []
    for item in obj if isinstance(obj, (list, tuple)) else (obj,):
        fig = item if isinstance(item, artist) else getattr(item, "figure", None)
        if not isinstance(fig, fig_mod.Figure) or _figure_is_blank(fig):
            return []
        figs.append(fig)
    return figs


def _cell_figure(result: Any) -> Any | None:
    """The one figure an =PY() cell shows, picked as Excel's Python in Excel does, or None.

    A Figure stands for itself; an Axes, any other artist, a SubFigure and a seaborn grid
    stand for the root figure they draw on (each exposes ``.figure``), except that an Axes
    or artist on a SubFigure exposes the SubFigure rather than a Figure and so falls to
    the current-figure rule. Anything else, including a list of figures or a blank figure,
    shows the current pyplot figure when it has a drawing. None means the cell shows its
    value, and a value that holds figures still shows each of them.
    """
    fig_mod = sys.modules.get("matplotlib.figure")
    if fig_mod is None:
        return None
    own = getattr(result, "figure", None)
    if isinstance(own, fig_mod.Figure) and not _figure_is_blank(own):
        return own
    plt_mod = _loaded_pyplot()
    # gcf() would create a figure when none is open.
    if plt_mod is None or not plt_mod.get_fignums():
        return None
    current = plt_mod.gcf()
    return None if _figure_is_blank(current) else current


def _is_mpl_artist_result(obj: Any) -> bool:
    """True for a pyplot artist, or a non-empty list, tuple or object ndarray of them (plt.plot's
    Line2D list, plt.title's Text, an Axes, the Axes array plt.subplots(2, 2) returns), or a list or
    tuple mixing both, such as the `(fig, axs)` that `plt.subplots(1, 2)` returns.

    Checks one level deep only; recursion would overflow on a self-referential list that `to_wire` reports cleanly.
    """
    artist_mod = sys.modules.get("matplotlib.artist")
    if artist_mod is None:
        return False
    artist = artist_mod.Artist
    # matplotlib imports numpy, so numpy is loaded whenever matplotlib.artist is.
    ndarray = sys.modules["numpy"].ndarray

    def holds_artists(item: Any) -> bool:
        if isinstance(item, ndarray):
            return item.dtype == object and item.size > 0 and all(isinstance(element, artist) for element in item.flat)
        return isinstance(item, artist)

    items = obj if isinstance(obj, (list, tuple)) else (obj,)
    return bool(items) and all(holds_artists(item) for item in items)


def _loaded_pyplot() -> Any | None:
    if "matplotlib.pyplot" not in sys.modules:
        return None
    return optional_import.optional_module("matplotlib.pyplot")


def _close_open_figures() -> None:
    plt_mod = _loaded_pyplot()
    if plt_mod is None:
        return
    try:
        if plt_mod.get_fignums():
            plt_mod.close("all")
    except Exception:
        # Swallowed: called from finally blocks, where a close failure must not replace the payload or the render error.
        log.debug("failed to close pyplot figures", exc_info=True)


def _serialize_cell_result(
    result: Any,
    *,
    force: ForceBinary = "auto",
    one_figure: bool = False,
    image_formats: tuple[str, ...] | None = None,
) -> tuple[Any, str]:
    """Serialize *result*, swapping in matplotlib figures when that is the output.

    A cell that ends in a ``def`` or ``class`` evaluates to that object; those non-values are
    nulled so they can cross the pickle boundary. With *one_figure* (an ``=PY()`` cell)
    one figure, chosen by ``_cell_figure``, is shown; when it picks none, the value is
    serialized as is, so a value that holds figures still shows each of them. Otherwise a
    returned figure or seaborn grid, or a list of them, becomes
    those images in that order, and every other open figure is closed without being
    shown. Otherwise an artist (plt.plot's lines, plt.title's Text, an Axes or an Axes
    array) or a blank figure shows every open figure that has a drawing. Artists and
    returned figures are handled before serialize_result so a `(fig, axs)` tuple does
    not render `fig` twice and a bare blank figure is replaced by open figures that have
    drawings. Every open figure is closed afterwards; a figure left open would be what
    the next cell returns.

    Otherwise a non-image value is replaced when a figure is still open. That includes
    `result = 42`, and a value with no wire form, such as the tuple `plt.hist` returns,
    the dict `plt.boxplot` returns, or a Colorbar. With no open figure that value is an
    error.

    *image_formats* ``None`` keeps SVG for the one figure this cell shows and for a
    figure nested in the value. A list renders that plot in its first format.
    """
    if _is_non_value_result(result):
        result = None

    if one_figure:
        fig = _cell_figure(result)
        serialized = (
            plot_image_payload(fig, formats=image_formats)
            if fig is not None
            else serialize_result(result, force=force, image_formats=image_formats)
        )
        _close_open_figures()
        return serialized, ""

    extra_stdout = ""
    figures = _returned_figures(result)
    if figures:
        serialized = _figures_payload(figures)
        _close_open_figures()
    elif _is_mpl_artist_result(result):
        captured, note = _capture_open_figures_payload()
        if captured is None:
            serialized = serialize_result(result, force=force)
        else:
            serialized = captured
            extra_stdout = note
    else:
        serialized = None
        unsupported: UnsupportedResultTypeError | None = None
        try:
            serialized = serialize_result(result, force=force)
        except UnsupportedResultTypeError as e:
            unsupported = e
        if not find_image_payloads(serialized):
            captured, note = _capture_open_figures_payload()
            if captured is not None:
                serialized = captured
                extra_stdout = note
            elif unsupported is not None:
                raise unsupported
        else:
            _close_open_figures()
    return serialized, extra_stdout


_ERROR_FIX_HINTS: tuple[tuple[str, str], ...] = (
    (
        "unsupported operand type(s) for +: 'int' and 'list'",
        "builtin sum() over 2-D data (one list per row) adds whole rows; use np.sum(data), or np.sum(data, axis=0) per column",
    ),
    (
        "The axis argument to unique is not supported for dtype object",
        "cells that mix text and numbers make an object array; for unique rows use data.to_pandas().drop_duplicates()",
    ),
    (
        "not supported between instances of",
        "cells of different types (text, numbers, blanks as None) cannot be compared; use data.to_pandas() (drop_duplicates / sort_values) or filter the values first",
    ),
    (
        "Forbidden access to type: function",
        "function type objects are refused; use callable(x) or inspect.isfunction(x) instead of type(x) or isinstance(x, types.FunctionType)",
    ),
    (
        "Another thread is running a script on this runner",
        "a named library (wa.scripts / wa.doc) cannot load for the first time on a thread the cell started; use it once before starting the threads",
    ),
)


def _matches_module(name: str, modules: tuple[str, ...] | frozenset[str] | set[str]) -> bool:
    return any(name == m or name.startswith(m + ".") for m in modules)


def _blocked_import_hint(module: str) -> str:
    """Return the Settings category hint for a single blocked module (never dumps the blocklist)."""
    if _matches_module(module, NETWORK_BLOCKED_MODULES):
        return "networking modules are blocked unless 'Allow network access' is on in Settings"
    if _matches_module(module, FILE_BLOCKED_MODULES):
        return "file access modules are blocked unless 'Allow file access' is on in Settings"
    if _matches_module(module, PROCESS_MODULES):
        return "running programs is blocked unless 'Allow OS access' is on in Settings"
    return "this module is blocked in the sandbox"


def _with_fix_hint(message: str) -> tuple[str, str]:
    """Return ``(hinted_message, hint_suffix)`` when a sandbox error has a known remedy.

    The model sees only this error message, so naming the fix or Settings
    toggle directly avoids repeated trial-and-error.
    """
    hint = ""
    if not any(name_hint in message for name_hint in NAME_HINTS.values()):
        for needle, entry in _ERROR_FIX_HINTS:
            if needle in message:
                hint = f"{entry}."
                break
        else:
            module = refused_import(message)
            if module is not None:
                hint = f"{_blocked_import_hint(module)}."
    if not hint:
        return message, ""
    return f"{message.rstrip('.')} — {hint}", hint


def _clean_up_failed_cell(executor: SandboxExecutor, prior_result: Any, deadline: float) -> None:
    """Restore the pre-cell ``result`` and close the figures the cell left open."""
    _restore_prior_result(executor, prior_result)
    # Closing a figure can call a script's close_event callback.
    try:
        with executor.time_limited(_time_left(deadline)):
            _close_open_figures()
    except BaseException:
        log.debug("venv_sandbox _close_open_figures failed during cell cleanup", exc_info=True)
    # Restore waits until drain: a timed-out script on the fallback thread
    # can still be importing pandas or matplotlib, and touching a half-imported
    # library from this thread would break the timeout reply and later imports.
    _restore_isolated_library_settings()


def _fail_cell(
    executor: SandboxExecutor,
    prior_result: Any,
    message: str,
    *,
    code: str | None = None,
    stdout: str = "",
    include_traceback: bool = False,
    user_traceback: str = "",
    deadline: float,
) -> dict[str, Any]:
    """Restore the pre-cell ``result``, close figures, and return an error dict.

    *user_traceback* holds only the user's frames, never a host path, so
    ``compute_service`` may forward it; *include_traceback* is for local
    diagnostics only.
    """
    _clean_up_failed_cell(executor, prior_result, deadline)
    if include_traceback:
        # traceback.format_exc() can call the __str__ of a script's exception.
        try:
            with executor.time_limited(_time_left(deadline)):
                out = error_result(code, message, stdout=stdout, with_traceback=True)
        except BaseException:
            out = error_result(code, message, stdout=stdout, with_traceback=False)
    else:
        out = error_result(code, message, stdout=stdout, with_traceback=False)
    if user_traceback:
        out["user_traceback"] = user_traceback
    return out


def _run_on_executor(
    executor: SandboxExecutor,
    code: str,
    *,
    timeout_sec: int,
    deadline: float,
    force: ForceBinary = "auto",
    result_optional: bool = False,
    filename: str = USER_CODE_FILE,
    one_figure: bool = False,
    image_formats: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Run *code* and build the reply. *deadline* is when the request's *timeout_sec* are over."""

    def timed_out(exc: ExecutionTimeoutError) -> dict[str, Any]:
        # The engine names the seconds it was armed with, which is the rest of the request's limit.
        message = _timeout_message(timeout_sec)
        # A script left on the fallback thread can still finish the statement it was in after _fail_cell has cleaned up.
        # That can store ``result`` or open figures. pyplot is shared by all sessions, so the next cell of any of them
        # would return such a figure as its value. The cleanup therefore runs again once the script has ended.
        executor.runner.when_drained(lambda: _clean_up_failed_cell(executor, prior_result, deadline))
        return _fail_cell(
            executor,
            prior_result,
            message,
            code="EXECUTION_TIMEOUT",
            stdout=print_outputs_from_state(executor.state),
            user_traceback=exc.user_traceback.replace(str(exc), message),
            deadline=deadline,
        )

    # Keep ``result`` in the namespace. Egress uses it when this cell stored
    # the name. Popping it after every cell would make ``result * 2`` in a
    # later cell a NameError, and a leftover binding would also be the egress
    # of a later last-expression cell. Identity misses interned singletons
    # (``result = 5`` then ``pass``) and in-place ``result += [2]`` (the same
    # list is stored again). A module-scope Store covers those. Identity still
    # covers writes the visitor does not see, such as ``except Exception as result``.
    # On failure, restore the pre-cell value.
    prior_result = executor.state.get("result", _RESULT_MISSING)
    try:
        with named_scripts_for(executor):
            try:
                executor.deadline = deadline
                code_output = executor(code, filename=filename)
            finally:
                executor.deadline = None
        _sync_custom_tools(executor)

        current = executor.state.get("result", _RESULT_MISSING)
        if current is not _RESULT_MISSING and (current is not prior_result or executor.runner.last_result_stored):
            result = current
        else:
            result = code_output.output

        if result_optional:
            # The caller discards the init script's value, so it is not converted. Figures left open would be what the next cell returns.
            try:
                with executor.time_limited(_time_left(deadline)):
                    _close_open_figures()
            except BaseException:
                log.debug("venv_sandbox _close_open_figures failed for init script", exc_info=True)
            serialized, extra_stdout = None, ""
        else:
            # A value of a script's own class runs its methods here.
            # Return conversion errors without an internal traceback, matching InterpreterError.
            try:
                with executor.time_limited(_time_left(deadline)):
                    serialized, extra_stdout = _serialize_cell_result(
                        result,
                        force=force,
                        one_figure=one_figure,
                        image_formats=image_formats,
                    )
            except Exception as e:
                if not isinstance(e, UnsupportedResultTypeError):
                    log.exception(
                        "venv_sandbox result conversion failed for value %s",
                        type(result).__name__,
                    )
                err_code, message = _format_base_exception(executor, e, deadline, timeout_sec)
                user_tb = ""
                if err_code is None:
                    message = _format_conversion_error(e, message)
                    message, hint = _with_fix_hint(message)
                    user_tb = format_user_traceback(e, code)
                    if not user_tb and e.__cause__ is not None:
                        user_tb = format_user_traceback(e.__cause__, code)
                    if user_tb and hint:
                        user_tb = f"{user_tb}\nHint: {hint}"
                return _fail_cell(
                    executor,
                    prior_result,
                    message,
                    code=err_code,
                    stdout=print_outputs_from_state(executor.state),
                    user_traceback=user_tb,
                    deadline=deadline,
                )

        if is_split_grid(serialized):
            log.debug("venv_sandbox worker result %s", describe_wire_value(serialized))
        stdout = (code_output.logs or "") + extra_stdout
        return {
            "status": "ok",
            "result": serialized,
            "stdout": stdout,
        }
    except UserStopped as e:
        # UserStopped is BaseException, so a script's ``except Exception`` does not swallow it.
        # Wrapping host USER_STOPPED in RuntimeError lets the script keep
        # issuing wa.* calls after Stop.
        return _fail_cell(executor, prior_result, str(e) or "Stopped by user.", code="USER_STOPPED", deadline=deadline)
    except ExecutionTimeoutError as e:
        # ExecutionTimeoutError is BaseException; this arm must stay above
        # except BaseException. The child is still alive, so the code is
        # EXECUTION_TIMEOUT (budget spent), not the host's VENV_TIMEOUT
        # (child killed); Calc shows the same timeout guidance for both.
        return timed_out(e)
    except InterpreterError as e:
        raw_message = str(e)
        user_tb = e.user_traceback
        if user_tb and not raw_message.startswith("Code execution failed"):
            # Keep static-rejection messages to the single header line since user_tb already carries the source line.
            # Runtime messages ("Code execution failed...") are left alone: the text of the script's exception can
            # span several lines.
            raw_message = raw_message.partition("\n")[0]
        hinted_message, hint = _with_fix_hint(raw_message)
        if user_tb and hint:
            user_tb = f"{user_tb}\nHint: {hint}"
        return _fail_cell(
            executor,
            prior_result,
            hinted_message,
            stdout=print_outputs_from_state(executor.state),
            user_traceback=user_tb,
            deadline=deadline,
        )
    except BaseException as e:
        # Conversion errors are handled around _serialize_cell_result above. What
        # reaches here is an unexpected host exception or SystemExit,
        # KeyboardInterrupt, GeneratorExit, or a script's own BaseException subclass,
        # which the executor does not catch.
        # They must not leave run_sandboxed_code: after EXEC_STARTED a process
        # death is not replayed, and every shared session on that worker is
        # dropped. compute_service calls run_sandboxed_code directly, so this
        # catch is required even with the harness backstop. A GeneratorExit is
        # always the script's own raise: closing a generator raises it inside
        # the generator, and close() consumes it.
        # The cell's prints are already in _print_outputs; pass them as stdout
        # or they are lost.
        err_code, message = _format_base_exception(executor, e, deadline, timeout_sec)
        return _fail_cell(
            executor,
            prior_result,
            message,
            code=err_code,
            stdout=print_outputs_from_state(executor.state),
            include_traceback=err_code is None,
            deadline=deadline,
        )


def _restore_prior_result(executor: SandboxExecutor, prior_result: Any) -> None:
    """Drop a failed cell's partial ``result``; keep the last successful assignment."""
    if prior_result is _RESULT_MISSING:
        executor.state.pop("result", None)
    else:
        executor.state["result"] = prior_result


# Same wording as _blocked_import_hint, which is not wrapped in _() either.
_AUDIT_REASONS = {
    "files": "file access is blocked unless 'Allow file access' is on in Settings",
    "process": "running programs is blocked unless 'Allow OS access' is on in Settings",
    "network": "networking is blocked unless 'Allow network access' is on in Settings",
}


def run_sandboxed_code(
    req: SandboxRequest,
    *,
    force: ForceBinary = "auto",
) -> dict[str, Any]:
    """Run ``req.code`` in a ``SandboxExecutor``.

    Without ``req.session_id``, each call uses a new namespace. With ``req.session_id``,
    reuse one executor per id (shared kernel / workbook session).

    When ``req.init_script`` is set, it runs once in ``req.init_session_id``
    (typically ``calc:…:init``). When ``req.init_session_id`` is set and
    ``req.init_script`` is empty or whitespace, a committed init on that id is
    dropped together with the shared session it seeded. Isolated cell runs seed a
    fresh executor from a copy of that snapshot; shared kernel seeds the workbook
    session executor once, then reuses it for cell code. A missing
    ``req.init_script_hash`` is filled from the stripped script text in this
    process. ``req.timeout_sec`` is already bounded by the sender; ``req.data``,
    ``req.bindings``, and ``req.sandbox_policy`` supply the cell payload, extra
    bindings, and sandbox import/capability flags.
    """
    deadline = time.monotonic() + float(req.timeout_sec)

    if req.sandbox_policy is not None and not isinstance(req.sandbox_policy, dict):
        return error_result(message="sandbox_policy must be a dict", stdout="")
    policy_dict = req.sandbox_policy or {}
    try:
        raw_extra = policy_dict.get("extra_modules") or ""
        if not isinstance(raw_extra, str):
            return error_result(message="sandbox_policy.extra_modules must be a comma-separated string", stdout="")
        policy = build_sandbox_policy(
            network=bool(policy_dict.get("network", False)),
            files=bool(policy_dict.get("files", False)),
            os_=bool(policy_dict.get("os", False)),
            extra=parse_extra_modules(raw_extra),
        )
    except ValueError as e:
        return error_result(message=str(e), stdout="")

    # Force non-interactive backend so plt.show() doesn't block in the subprocess.
    # Before matplotlib is loaded, MPLBACKEND makes any later import (plt binding,
    # pandas .plot, seaborn) start on Agg without paying the import here.
    if "matplotlib" in sys.modules:
        _ensure_mpl_agg()
    else:
        os.environ["MPLBACKEND"] = "Agg"

    audit.install(_AUDIT_REASONS)
    # Bind before init and execution so both init scripts and the timeout fallback's copy_context() carry the run record.
    with _applied_run(SandboxRun(session_id=req.session_id, scoped_dir=_host_scoped_dir(req.bindings))), audit.window(policy):
        return _run_request(req, policy, force=force, deadline=deadline)


def _run_request(
    req: SandboxRequest,
    policy: SandboxPolicy,
    *,
    force: ForceBinary,
    deadline: float,
) -> dict[str, Any]:
    # The calc.* helpers read the calling document's settings from this variable. Set here, before
    # the init script and the timeout fallback's copy_context(), so both see the same settings.
    settings = DocSettings.from_wire(req.calc_settings)
    settings_token = set_doc_settings(settings)
    # Drain of a previous isolated timeout restores from this snapshot; the next
    # request must not reuse it, or a shared cell's cleanup would undo that cell.
    _clear_isolated_library_guard()
    # Snapshot before init, seeding (__deepcopy__), and bind so a failing or
    # succeeding init script cannot leak process-global library settings across
    # isolated workbooks.
    pre_snapshot = _begin_isolated_library_guard() if not req.session_id else None

    try:
        init_sid = req.init_session_id if isinstance(req.init_session_id, str) and req.init_session_id.strip() else None
        # An init script can compute values from the settings (a date from the null date), so
        # its snapshot is keyed on them too: the same script under other settings runs again.
        init_digest = settings.init_digest(_resolve_init_digest(req.init_script, req.init_script_hash))

        if req.session_id:
            SESSIONS.drop_if_policy_mismatch(req.session_id, policy)

        if init_sid and not (req.init_script or "").strip():
            # The caller named an init session but sent no script: the document's init
            # script was removed or blanked. Drop the old init namespace and the shared
            # session it seeded, as a changed script does; nothing is seeded below.
            SESSIONS.drop_committed_init(init_sid)
            init_sid = None

        if init_sid:
            init_was_current = SESSIONS.init_is_current(init_sid, init_digest, policy)
            init_err = _ensure_init_executed(
                init_sid,
                req.init_script or "",
                timeout_sec=req.timeout_sec,
                deadline=deadline,
                init_script_hash=init_digest,
                policy=policy,
            )
            if init_err is not None:
                return init_err
            if pre_snapshot is not None:
                if init_was_current:
                    init_overrides = SESSIONS.init_library_overrides(init_sid)
                    if init_overrides is not None:
                        _apply_isolated_library_overrides(init_overrides)
                else:
                    post_snapshot = _capture_isolated_library_snapshot()
                    SESSIONS.set_init_library_overrides(
                        init_sid,
                        _diff_isolated_library_snapshots(pre_snapshot, post_snapshot),
                    )

        if req.session_id:
            executor, created = SESSIONS.get_or_create(
                req.session_id, policy=policy
            )
            ns = CellNamespace(executor)
            if init_sid:
                ns.seed_shared(req.session_id, init_sid, init_digest)
        else:
            ns = CellNamespace.fresh(policy)
            executor = ns.executor
            created = False
            if init_sid:
                try:
                    # Copying a value of an init script's class can run its __deepcopy__.
                    with executor.time_limited(_time_left(deadline)):
                        ns.seed(init_sid, copy_values=True)
                except BaseException as exc:
                    # SystemExit or a script BaseException from __deepcopy__ must not leave run_sandboxed_code.
                    err_code, message = _format_base_exception(executor, exc, deadline, req.timeout_sec)
                    return error_result(err_code, message, with_traceback=isinstance(exc, Exception))

        # The bind can import a library for the first time, which takes seconds, so the time left is read after it.
        ns.bind(code=req.code, data=req.data, bindings=req.bindings)
        if not req.session_id:
            mpl_mod = sys.modules.get("matplotlib")
            if mpl_mod is not None:
                decouple_mpl_rcparams_lists(mpl_mod)
        spent = _arm_alarm(executor, deadline, req.timeout_sec)
        if spent is not None:
            if req.session_id:
                spent["namespace_created"] = created
            return spent

        raw = _run_on_executor(
            executor,
            req.code,
            timeout_sec=req.timeout_sec,
            deadline=deadline,
            force=force,
            one_figure=req.one_figure,
            image_formats=req.image_formats,
        )
        if req.session_id:
            raw["namespace_created"] = created
        return raw
    finally:
        if not req.session_id:
            _restore_isolated_library_settings()
            # A fallback-thread timeout still owns the snapshot until drain restores again.
            if not RUNNER.still_running():
                _clear_isolated_library_guard()
        reset_doc_settings(settings_token)
