#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Audit verification tests and update verification_status.json."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
STATUS_FILE = ROOT_DIR / "verification_status.json"


def _iter_module_entries(data: dict[str, Any], prefix: str = "") -> list[tuple[str, str, dict[str, Any]]]:
    entries: list[tuple[str, str, dict[str, Any]]] = []
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        if "functions_contracted" in value:
            entries.append((prefix, key, value))
        else:
            child_prefix = f"{prefix}/{key}" if prefix else key
            entries.extend(_iter_module_entries(value, child_prefix))
    return entries


def _module_path(root: Path, prefix: str, mod_name: str) -> Path:
    if prefix == "scripts":
        return root / "scripts" / mod_name
    if prefix == "framework":
        return root / "plugin" / "framework" / mod_name
    if prefix.startswith("modules/"):
        return root / "plugin" / prefix.removeprefix("modules/") / mod_name
    return root / prefix / mod_name


def _defined_symbols(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    symbols: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.add(node.name)
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        symbols.add(f"{node.name}.{item.name}")
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            symbols.add(node.target.id)
    return symbols


def find_missing_entries(data: dict[str, Any], root: Path = ROOT_DIR) -> list[str]:
    """Return human-readable problems for missing modules or symbols in *data*."""
    problems: list[str] = []
    symbol_cache: dict[Path, set[str]] = {}
    for prefix, mod_name, info in _iter_module_entries(data):
        py_path = _module_path(root, prefix, mod_name)
        rel = py_path.relative_to(root).as_posix()
        if not py_path.is_file():
            problems.append(f"Missing module file: {rel}")
            continue
        symbols = symbol_cache.get(py_path)
        if symbols is None:
            symbols = _defined_symbols(py_path)
            symbol_cache[py_path] = symbols
        for name in info.get("functions_contracted", []):
            if name not in symbols:
                problems.append(f"Missing symbol {name!r} in {rel}")
    return problems


def update_status(status_file: Path = STATUS_FILE, root: Path = ROOT_DIR) -> int:
    if not status_file.exists():
        print(f"Error: {status_file} not found")
        return 1

    with open(status_file, "r", encoding="utf-8") as f:
        data = json.load(f)

    entries = _iter_module_entries(data)
    total_modules = len(entries)
    total_verified_functions = sum(len(info.get("functions_contracted", [])) for _p, _m, info in entries)

    print("Verification Audit Summary:")
    print(f"  Tracked Modules: {total_modules}")
    print(f"  Contracted Functions: {total_verified_functions}")

    problems = find_missing_entries(data, root=root)
    if problems:
        for problem in problems:
            print(f"Error: {problem}", file=sys.stderr)
        return 1

    with open(status_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")

    rel_status = status_file.relative_to(root) if status_file.is_relative_to(root) else status_file
    print(f"Updated {rel_status}")
    return 0


if __name__ == "__main__":
    sys.exit(update_status())
