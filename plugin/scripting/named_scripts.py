# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Named My Scripts / This Document libraries for venv code (``wa.scripts`` / ``wa.doc``).

Library bodies are fetched over the existing ``tool_call`` pipe (not
``python_run_script``). Defs are eval'd into a private namespace on the
current ``LocalPythonExecutor`` so later calls do not re-fetch the source.
Across runs the cache lives on that executor — document-keyed shared kernel
when session mode is shared.
``extract_library_source`` is the load-time contract for what a library may contain.
"""

from __future__ import annotations

import ast
import hashlib
import keyword
import logging
import re
import sys
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any, Callable

from plugin.scripting import host_tool_call, writeragent_namespace
from plugin.scripting.domain_registry import SCRIPT_ORIGIN_DOCUMENT, SCRIPT_ORIGIN_USER
from plugin.scripting.host_tool_call import call_host_tool

log = logging.getLogger(__name__)

_NAMED_SCRIPT_MAX_BYTES = 200_000
_IDENT_NON_ALNUM = re.compile(r"[^0-9A-Za-z]+")

# Bind-thread executor for this execute. The timeout pool copies context, and
# self._executor is only for a lookup whose ContextVar was never set.
_current_executor: ContextVar[Any] = ContextVar("named_scripts_executor", default=None)

GET_NAMED_PYTHON_SCRIPT = "get_named_python_script"
LIST_NAMED_PYTHON_SCRIPTS = "list_named_python_scripts"


def python_identifier_from_script_name(name: str) -> str:
    """Turn a picker title into a Python identifier (tweak here, not call sites)."""
    raw = name.strip()
    ident = _IDENT_NON_ALNUM.sub("_", raw).strip("_")
    if not ident:
        ident = "_script"
    if ident[0].isdigit():
        ident = f"_{ident}"
    if keyword.iskeyword(ident):
        ident = f"{ident}_"
    return ident


def script_body_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


# Bodies of these nodes do not run while the library statement is loading.
_NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _import_time_has(node: ast.AST, kinds: tuple[type[ast.AST], ...]) -> bool:
    """True when *node* contains *kinds* outside nested function/class bodies and lambda bodies.

    Lambda defaults run while the library loads and are scanned; lambda bodies stay deferred.
    """
    pending: list[ast.AST] = [node]
    while pending:
        current = pending.pop()
        if isinstance(current, ast.Lambda):
            pending.extend(current.args.defaults)
            pending.extend(d for d in current.args.kw_defaults if d is not None)
            continue
        if isinstance(current, _NESTED_SCOPES):
            continue
        if isinstance(current, kinds):
            return True
        pending.extend(ast.iter_child_nodes(current))
    return False


def _expr_has_load_time_effect(node: ast.AST) -> bool:
    """True when *node* contains calls, awaits, or walrus expressions outside nested scopes."""
    return _import_time_has(node, (ast.Call, ast.Await, ast.NamedExpr))


def _is_name_only_target(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return True
    if isinstance(node, (ast.Tuple, ast.List)):
        if not node.elts:
            return False
        starred_count = sum(1 for elt in node.elts if isinstance(elt, ast.Starred))
        if starred_count > 1:
            return False
        return all(_is_name_only_target(elt) for elt in node.elts)
    if isinstance(node, ast.Starred):
        return _is_name_only_target(node.value)
    return False


def _flag_line(lines: list[int], node: ast.AST | None, *, effect: bool = False) -> None:
    if node is None:
        return
    if effect and not _expr_has_load_time_effect(node):
        return
    lines.append(getattr(node, "lineno", 0))


def _raise_not_library(lines: list[int]) -> None:
    lines_str = ", ".join(str(n) for n in sorted(set(lines)))
    raise ValueError(f"Named script has statements that are not library definitions (lines {lines_str})")


def _function_import_time_call_lines(node: ast.FunctionDef) -> list[int]:
    """Decorators are always rejected; defaults and annotations are rejected when they have a load-time effect."""
    lines: list[int] = []
    for dec in node.decorator_list:
        _flag_line(lines, dec)
    for default in node.args.defaults:
        _flag_line(lines, default, effect=True)
    for kw_default in node.args.kw_defaults:
        _flag_line(lines, kw_default, effect=True)
    _flag_line(lines, node.returns, effect=True)
    for arg in (
        *node.args.posonlyargs,
        *node.args.args,
        *node.args.kwonlyargs,
        node.args.vararg,
        node.args.kwarg,
    ):
        if arg is not None:
            _flag_line(lines, arg.annotation, effect=True)
    return lines


def _class_import_time_call_lines(node: ast.ClassDef) -> list[int]:
    """Lines evaluate_class_def in plugin/contrib/smolagents/local_python_executor.py would execute or reject.

    Allowed statements in class bodies are FunctionDef without decorators or load-time effects,
    AnnAssign with Name/Attribute/Subscript target, Assign with Name/Attribute targets, Pass,
    and a docstring as the first statement. Allowed attribute and subscript targets are scanned
    with that same check, including an AnnAssign that has no value.
    """
    lines: list[int] = []
    for dec in node.decorator_list:
        _flag_line(lines, dec)
    for base in node.bases:
        _flag_line(lines, base, effect=True)
    for kw in node.keywords:
        _flag_line(lines, kw.value, effect=True)
    for stmt in node.body:
        if isinstance(stmt, ast.FunctionDef):
            lines.extend(_function_import_time_call_lines(stmt))
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, (ast.Name, ast.Attribute, ast.Subscript)):
                _flag_line(lines, stmt.value, effect=True)
                _flag_line(lines, stmt.annotation, effect=True)
                # Class-body assignment targets are scanned for load-time calls, matching what evaluate_class_def runs at import.
                _flag_line(lines, stmt.target, effect=True)
            else:
                _flag_line(lines, stmt)
        elif isinstance(stmt, ast.Assign):
            if all(isinstance(t, (ast.Name, ast.Attribute)) for t in stmt.targets):
                _flag_line(lines, stmt.value, effect=True)
                for target in stmt.targets:
                    _flag_line(lines, target, effect=True)
            else:
                _flag_line(lines, stmt)
        elif isinstance(stmt, ast.Pass):
            continue
        elif (
            isinstance(stmt, ast.Expr)
            and stmt is node.body[0]
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            # A docstring: evaluate_class_def in plugin/contrib/smolagents/local_python_executor.py
            continue
        else:
            _flag_line(lines, stmt)
    return lines


def extract_library_source(code: str) -> str:
    """Keep module-level function defs, classes, imports, name assignments, and name-only unpacks.

    Reject every decorator, every load-time async def, a nested class, a
    class-body unpack or subscript assignment, a class-body string that is not
    the first statement, and any call or := that runs while the library loads
    (defaults, annotations, bases, class-body values, class-body assignment
    targets). Calls and := inside def bodies and lambda bodies stay; lambda
    defaults run while the library loads. Omit other module-level expressions
    when a definition remains; raise when those expressions are the whole
    library. pass and an empty body return an empty string.
    """
    try:
        tree = ast.parse(code or "")
    except (SyntaxError, ValueError) as exc:
        raise ValueError(f"Named script is not valid Python: {exc}") from exc
    except RecursionError as exc:
        raise ValueError("Named script is too deeply nested to load as a library") from exc

    keep: list[ast.stmt] = []
    dropped: list[int] = []
    omitted: list[int] = []

    # Filtering matches LocalPythonExecutor import-time rules: name-only unpacks, no
    # decorators/async at module scope, and load-time calls flagged in defaults and annotations.
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            call_lines = _class_import_time_call_lines(node)
            dropped.extend(call_lines)
            if not call_lines:
                keep.append(node)
        elif isinstance(node, ast.AsyncFunctionDef):
            _flag_line(dropped, node)
        elif isinstance(node, ast.FunctionDef):
            call_lines = _function_import_time_call_lines(node)
            dropped.extend(call_lines)
            if not call_lines:
                keep.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            keep.append(node)
        elif isinstance(node, ast.Assign):
            if all(_is_name_only_target(t) for t in node.targets):
                if _expr_has_load_time_effect(node.value):
                    _flag_line(dropped, node)
                else:
                    keep.append(node)
            else:
                _flag_line(dropped, node)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.value is not None:
                if _expr_has_load_time_effect(node.value) or _expr_has_load_time_effect(node.annotation):
                    _flag_line(dropped, node)
                else:
                    keep.append(node)
            else:
                _flag_line(dropped, node)
        elif isinstance(node, ast.Expr):
            if _import_time_has(node, (ast.NamedExpr,)):
                _flag_line(dropped, node)
            else:
                _flag_line(omitted, node)
        elif isinstance(node, ast.Pass):
            continue
        else:
            _flag_line(dropped, node)

    if dropped:
        _raise_not_library(dropped)
    if not keep:
        if omitted:
            _raise_not_library(omitted)
        return ""
    try:
        return ast.unparse(ast.Module(body=keep, type_ignores=[]))
    except RecursionError as exc:
        raise ValueError("Named script is too deeply nested to load as a library") from exc


# Caches stamped on the shared executor have two lifetimes:
# _named_script_checked and _named_script_listing reset on every run in bind_named_scripts_executor;
# _named_script_cache, _named_scripts_library and _named_doc_library persist across runs.
# The libraries are bound to the alias modules only while a cell runs, and the executor keeps its
# own library objects across runs.
def _executor_slot(executor: Any, attr: str, factory: Callable[[], Any]) -> Any:
    value = getattr(executor, attr, None)
    if value is None:
        value = factory()
        setattr(executor, attr, value)
    return value


def _eval_library(executor: Any, source: str, ident: str, filename: str) -> SimpleNamespace:
    # Weight: the vendored executor loads ~70 modules; the host imports this module through document_scripts at start-up.
    from plugin.contrib.smolagents.local_python_executor import evaluate_python_code

    extracted = extract_library_source(source)
    state: dict[str, Any] = {"__name__": ident}
    if extracted.strip():
        # Library functions look helpers up in the executor's own dict when called, so a helper
        # a later cell redefines is the one they call. The evaluator never writes custom_tools;
        # library defs stay in the library state (evaluate_function_def).
        evaluate_python_code(
            extracted,
            static_tools=executor.static_tools or {},
            custom_tools=executor.custom_tools,
            state=state,
            authorized_imports=executor.authorized_imports,
            max_print_outputs_length=executor.max_print_outputs_length,
            timeout_seconds=executor.timeout_seconds,
            filename=filename,
        )
    skip = {"__name__", "_print_outputs", "_operations_count"}
    ns = SimpleNamespace()
    vars(ns).update({key: val for key, val in state.items() if isinstance(key, str) and key not in skip})
    return ns


def load_named_script(origin: str, name: str, executor: Any) -> Any:
    """Return the library namespace for *name*, using *executor*'s cache.

    The returned object is the cached namespace for *executor*, and an
    attribute write on it is visible to later lookups of the same script until
    the body hash changes. That is the shared kernel.
    """
    if not isinstance(name, str) or not name.strip():
        raise AttributeError("Named script title must be a non-empty string")
    name = name.strip()
    cache = _executor_slot(executor, "_named_script_cache", dict)
    checked = _executor_slot(executor, "_named_script_checked", set)
    key = (origin, name)
    # Once per execute (Isolated Run or Shared cell): hash-check. Same execute
    # later (Helpers.add then Helpers.mul) stays local.
    if key in cache and key in checked:
        return cache[key][1]
    known_hash = cache[key][0] if key in cache else None
    payload = call_host_tool(
        GET_NAMED_PYTHON_SCRIPT,
        name=name,
        origin=origin,
        known_hash=known_hash,
    )
    if not isinstance(payload, dict):
        raise RuntimeError(f"Invalid named-script payload for {name!r}")
    if payload.get("unchanged") and key in cache:
        checked.add(key)
        return cache[key][1]
    code = payload.get("code")
    if not isinstance(code, str):
        raise AttributeError(f"No {origin} script named {name!r}")
    # host_get_named_python_script already rejects a body over _NAMED_SCRIPT_MAX_BYTES.
    body_hash = payload["hash"]
    ident = python_identifier_from_script_name(name)
    # Traceback file name, as the cell reaches the library.
    attr = "scripts" if origin == SCRIPT_ORIGIN_USER else "doc"
    ns = _eval_library(executor, code, ident, f"<wa.{attr}.{ident}>")
    cache[key] = (body_hash, ns)
    checked.add(key)
    return ns


class ScriptLibrary:
    """``wa.scripts`` (My Scripts) or ``wa.doc`` (This Document)."""

    _origin: str
    _executor: Any

    def __init__(self, origin: str, executor: Any) -> None:
        self._origin = origin
        self._executor = executor

    def _resolve_executor(self) -> Any:
        """Executor for this lookup: the ContextVar when set, else the executor this library was created for.

        ``writeragent`` is one process-global module, so the library object cannot be the source of truth;
        the timeout pool copies context, and ``self._executor`` covers a lookup whose ContextVar was never set.
        """
        return _current_executor.get() or self._executor

    def _names(self) -> list[str]:
        listing = _executor_slot(
            self._resolve_executor(),
            "_named_script_listing",
            lambda: call_host_tool(LIST_NAMED_PYTHON_SCRIPTS),
        )
        return list(listing.get(self._origin) or [])

    def _ident_map_now(self) -> dict[str, list[str]]:
        mapping: dict[str, list[str]] = {}
        for title in self._names():
            ident = python_identifier_from_script_name(title)
            mapping.setdefault(ident, []).append(title)
        return mapping

    def __getattr__(self, item: str) -> Any:
        if item.startswith("_"):
            raise AttributeError(item)
        mapping = self._ident_map_now()
        titles = mapping.get(item) or []
        if not titles:
            raise AttributeError(f"No {self._origin} script sanitizes to {item!r}")
        if len(titles) > 1:
            raise AttributeError(
                f"Multiple {self._origin} scripts map to {item!r}: {titles!r}. "
                "Use wa.scripts[title] / wa.doc[title] with the stored name."
            )
        return load_named_script(self._origin, titles[0], executor=self._resolve_executor())

    def __getitem__(self, name: str) -> Any:
        return load_named_script(self._origin, name, executor=self._resolve_executor())

    def __dir__(self) -> list[str]:
        mapping = self._ident_map_now()
        titles = [t for row in mapping.values() for t in row]
        return sorted(set(super().__dir__()) | set(mapping) | set(titles))

    def __contains__(self, item: object) -> bool:
        if not isinstance(item, str):
            return False
        mapping = self._ident_map_now()
        return item in mapping or any(item in row for row in mapping.values())

    def __repr__(self) -> str:
        return f"ScriptLibrary(origin={self._origin!r})"


def _library_for_executor(executor: Any, origin: str) -> ScriptLibrary:
    """Library cached on *executor*."""
    attr = "_named_scripts_library" if origin == SCRIPT_ORIGIN_USER else "_named_doc_library"
    existing = getattr(executor, attr, None)
    if existing is not None:
        return existing
    lib = ScriptLibrary(origin, executor)
    setattr(executor, attr, lib)
    return lib


def _library_modules() -> list[Any]:
    mods: list[Any] = [writeragent_namespace]
    api = host_tool_call.writeragent_api_module()
    if api is not None:
        mods.append(api)
    alias = sys.modules.get("writeragent")
    if alias is not None and alias not in mods:
        mods.append(alias)
    return mods


def attach_named_script_libraries(executor: Any) -> None:
    """Bind ``writeragent.scripts`` / ``writeragent.doc`` on the alias modules while a cell runs.

    LibrePy omits ``writeragent_api``; ``import writeragent`` is
    ``writeragent_namespace``. Attach there first so Run Python Script still
    sees ``wa.scripts`` / ``wa.doc``.
    """
    # Each executor owns its libraries; the alias module is pointed at them.
    # A library another run still holds is never retargeted.
    scripts = _library_for_executor(executor, SCRIPT_ORIGIN_USER)
    doc = _library_for_executor(executor, SCRIPT_ORIGIN_DOCUMENT)
    for mod in _library_modules():
        mod.scripts = scripts
        mod.doc = doc


def bind_named_scripts_executor(executor: Any) -> Any:
    """New execute: re-check hashes; keep module cache on the shared executor.

    Returns the ContextVar token so callers can reset it on completion.

    Set the ContextVar only after attach succeeds: a raise in attach then
    leaves no token for the caller's finally to reset.
    """
    executor._named_script_checked = set()
    executor._named_script_listing = None
    attach_named_script_libraries(executor)
    return _current_executor.set(executor)


def reset_named_scripts_executor(token: Any) -> None:
    """Reset the ContextVar and unbind ``scripts`` / ``doc`` from the alias modules.

    Clears the thread-local executor so it is not visible to later code on this
    thread, ensures ``wa.scripts`` / ``wa.doc`` raise the "only available" error
    between runs, and avoids keeping a finished executor and its state alive
    through module attributes.
    """
    _current_executor.reset(token)
    for mod in _library_modules():
        vars(mod).pop("scripts", None)
        vars(mod).pop("doc", None)


def host_list_named_python_scripts(*, user_scripts: dict[str, str], document_scripts: dict[str, str]) -> dict[str, list[str]]:
    # Cycle: document_scripts imports this module at its top, and the venv child imports this module but must not load document_scripts (udprops).
    from plugin.scripting.document_scripts import picker_document_scripts

    return {
        SCRIPT_ORIGIN_USER: sorted(user_scripts.keys()),
        SCRIPT_ORIGIN_DOCUMENT: sorted(picker_document_scripts(document_scripts)),
    }


def host_get_named_python_script(
    *,
    name: str,
    origin: str,
    known_hash: str | None,
    user_scripts: dict[str, str],
    document_scripts: dict[str, str],
) -> dict[str, Any]:
    if origin not in (SCRIPT_ORIGIN_USER, SCRIPT_ORIGIN_DOCUMENT):
        raise RuntimeError(f"Unknown named-script origin {origin!r}")
    if origin == SCRIPT_ORIGIN_DOCUMENT:
        # Cycle: document_scripts imports this module at its top, and the venv child imports this module but must not load document_scripts (udprops).
        from plugin.scripting.document_scripts import is_calc_init_script_name

        # INIT is the workbook init script, not a wa.doc library.
        if is_calc_init_script_name(name):
            raise RuntimeError(f"No {origin} script named {name!r}")
    store = user_scripts if origin == SCRIPT_ORIGIN_USER else document_scripts
    code = store.get(name)
    if not isinstance(code, str):
        raise RuntimeError(f"No {origin} script named {name!r}")
    if len(code.encode("utf-8")) > _NAMED_SCRIPT_MAX_BYTES:
        raise RuntimeError(f"Named script {name!r} is too large to import as a library")
    digest = script_body_hash(code)
    if known_hash == digest:
        return {"unchanged": True, "hash": digest, "name": name, "origin": origin}
    return {"unchanged": False, "hash": digest, "name": name, "origin": origin, "code": code}
