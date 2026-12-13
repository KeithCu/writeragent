#!/usr/bin/env python3
"""Helpers for walking and validating plugin package import graphs."""

from __future__ import annotations

import ast
from pathlib import Path


def _plugin_mod_to_candidates(mod: str) -> tuple[str, ...]:
    rel = mod.replace(".", "/")
    return (rel + ".py", rel + "/__init__.py")


def _is_shipped_plugin_module(mod: str, shipped: set[str]) -> bool:
    if mod in ("plugin._manifest", "plugin._manifest_librepy", "plugin._manifest_libreharper"):
        return True
    cands = _plugin_mod_to_candidates(mod)
    return any(c in shipped for c in cands)


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _module_level_import_nodes(tree: ast.AST) -> list[ast.AST]:
    nodes: list[ast.AST] = []

    def walk(body: list[ast.stmt]) -> None:
        for stmt in body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                nodes.append(stmt)
            elif isinstance(stmt, ast.If):
                if not _is_type_checking_if(stmt):
                    walk(stmt.body)
                walk(stmt.orelse)
            elif isinstance(stmt, ast.Try):
                handler_names = []
                for handler in stmt.handlers:
                    if handler.type is None:
                        handler_names.append("bare")
                    elif isinstance(handler.type, ast.Name):
                        handler_names.append(handler.type.id)
                    elif isinstance(handler.type, ast.Tuple):
                        handler_names.extend(
                            elt.id for elt in handler.type.elts if isinstance(elt, ast.Name)
                        )
                # Optional imports (Cython accelerator, generated manifest, etc.)
                if "ImportError" in handler_names or "ModuleNotFoundError" in handler_names:
                    walk(stmt.orelse)
                    walk(stmt.finalbody)
                    continue
                walk(stmt.body)
                for handler in stmt.handlers:
                    walk(handler.body)
                walk(stmt.orelse)
                walk(stmt.finalbody)
            elif isinstance(stmt, ast.With):
                walk(stmt.body)

    walk(getattr(tree, "body", []))
    return nodes


def _resolved_import_from_module(
    path: Path | str, node: ast.ImportFrom, repo_root: Path | str | None = None
) -> str | None:
    p = Path(path).resolve()
    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[1]
    )
    try:
        pkg_parts = p.relative_to(root).with_suffix("").parts
    except ValueError:
        return node.module
    parent_pkg = pkg_parts[:-1]
    if node.level:
        if node.level > len(parent_pkg):
            return None
        rel_base = parent_pkg[: len(parent_pkg) - node.level + 1]
        if node.module:
            return ".".join(rel_base + tuple(node.module.split(".")))
        return ".".join(rel_base)
    return node.module


def dotted_module_name(rel: str) -> str | None:
    """Return the dotted import name of a repo-relative ``.py`` file ``rel``."""
    path = Path(rel)
    if path.suffix != ".py":
        return None
    parts = list(path.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    if not parts or not all(part.isidentifier() for part in parts):
        return None
    return ".".join(parts)


def _collect_imports(
    path: Path | str, repo_root: Path | str | None, *, any_scope: bool
) -> set[str]:
    p = Path(path)
    try:
        tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"), filename=str(p))
    except (OSError, SyntaxError, ValueError):
        return set()
    nodes = ast.walk(tree) if any_scope else _module_level_import_nodes(tree)
    mods: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = _resolved_import_from_module(p, node, repo_root)
            if mod:
                mods.add(mod)
                for alias in node.names:
                    if alias.name != "*":
                        mods.add(f"{mod}.{alias.name}")
    return mods


def module_level_imports(path: Path | str, repo_root: Path | str | None = None) -> set[str]:
    """Return dotted module names imported at module level in ``path``.

    Uses ``_module_level_import_nodes`` (which skips ``if TYPE_CHECKING:``
    bodies while keeping ``else:`` branches, and skips ``try`` bodies guarded by
    ``ImportError``/``ModuleNotFoundError``) and resolves relative imports.
    """
    return _collect_imports(path, repo_root, any_scope=False)


def plugin_imports_any_scope(path: Path | str, repo_root: Path | str | None = None) -> set[str]:
    """Return dotted ``plugin.*`` module names imported at any scope in ``path``."""
    return {
        m
        for m in _collect_imports(path, repo_root, any_scope=True)
        if m == "plugin" or m.startswith("plugin.")
    }


def missing_module_level_plugin_imports(
    repo_root: Path | str, shipped: set[str] | list[str]
) -> list[str]:
    root = Path(repo_root)
    # collect_files returns os.sep paths; module candidates use "/".
    shipped_set = {str(s).replace("\\", "/") for s in shipped}
    missing: list[str] = []

    for rel in sorted(shipped_set):
        if not rel.endswith(".py"):
            continue
        path = root / rel
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in _module_level_import_nodes(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("plugin.") and not _is_shipped_plugin_module(
                        alias.name, shipped_set
                    ):
                        missing.append(f"{rel} -> import {alias.name}")
                continue
            if not isinstance(node, ast.ImportFrom):
                continue
            mod = _resolved_import_from_module(path, node, root)
            if not mod or not (mod == "plugin" or mod.startswith("plugin.")):
                continue
            if not _is_shipped_plugin_module(mod, shipped_set):
                missing.append(f"{rel} -> from {mod}")
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                sub = f"{mod}.{alias.name}"
                if not any((root / cand).is_file() for cand in _plugin_mod_to_candidates(sub)):
                    continue  # attribute, not submodule
                if not _is_shipped_plugin_module(sub, shipped_set):
                    missing.append(f"{rel} -> from {mod} import {alias.name}")

    return missing


def missing_dual_install_imports(
    repo_root: Path | str, shipped: set[str] | list[str]
) -> list[str]:
    root = Path(repo_root)
    shipped_set = set(shipped)
    init_path = root / "plugin" / "chatbot" / "__init__.py"
    if not init_path.is_file():
        return []
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename="plugin/chatbot/__init__.py")
    missing: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if not (node.module == "plugin" or node.module.startswith("plugin.")):
            continue
        for alias in node.names:
            if alias.name == "*":
                continue
            rel = node.module.replace(".", "/") + "/" + alias.name + ".py"
            pkg = node.module.replace(".", "/") + "/" + alias.name + "/__init__.py"
            file_mod = node.module.replace(".", "/") + ".py"
            if rel not in shipped_set and pkg not in shipped_set and file_mod not in shipped_set:
                missing.append(f"plugin/chatbot/__init__.py -> from {node.module} import {alias.name}")
    return missing
