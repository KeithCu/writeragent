#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify runtime modules under plugin/ compile and import on the oldest supported Python.

The dev venv and the other CI steps run 3.13, where code such as ``Generator[Any]``
is fine; on 3.10, the LibreOffice 25.2 runtime, a 3.11-only stdlib name raises at
import and stops the module loading in LibreOffice.

Run with Python 3.10 (and 3.11) after ``make manifest`` (and optionally ``make vendor``).
Uses lightweight stubs for PyUNO (``uno``, ``unohelper``, ``com.sun.star.*``) so
the check runs without LibreOffice and still executes module bodies past UNO imports.
Skips ``plugin/lib``, ``plugin/scripting/samples`` and ``plugin/tests`` entirely;
compiles ``plugin/scripting/venv/calc_functions*.py`` without requiring ``numpy``.
"""

from __future__ import annotations

import importlib
import importlib.machinery
from pathlib import Path
import sys
import types

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    # Allow importing scripts.plugin_import_graph when run directly as a script.
    sys.path.insert(0, str(REPO_ROOT))

from scripts.plugin_import_graph import dotted_module_name

# Vendored wheels (lib), sample scripts (samples), and test modules (tests) are not plugin runtime code.
_SKIP_PARTS: frozenset[str] = frozenset({"lib", "samples", "tests"})


class _MockUnoBase:
    pass


class _MockImplementationHelper:
    def addImplementation(self, *args: object, **kwargs: object) -> None:
        return None


class _StubUnoModule(types.ModuleType):
    __path__: list[str] = []

    def __getattr__(self, name: str) -> type[object]:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        bases: tuple[type[object], ...] = (Exception,) if name.endswith("Exception") else ()
        cls: type[object] = type(name, bases, {})
        setattr(self, name, cls)
        return cls


class _ComStarFinder:
    def find_spec(
        self,
        fullname: str,
        path: object,
        target: object = None,
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname == "com" or fullname.startswith("com."):
            return importlib.machinery.ModuleSpec(fullname, self, is_package=True)
        return None

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> _StubUnoModule:
        return _StubUnoModule(spec.name)

    def exec_module(self, module: types.ModuleType) -> None:
        pass


def _install_uno_stubs() -> None:
    uno = types.ModuleType("uno")
    uno.getComponentContext = lambda: None  # type: ignore[attr-defined]
    uno.getConstantByName = lambda _name: 0  # type: ignore[attr-defined]
    uno.Enum = lambda _name, val: val  # type: ignore[attr-defined]
    uno.Any = lambda _type, val: val  # type: ignore[attr-defined]
    uno.getTypeByName = lambda _name: None  # type: ignore[attr-defined]
    uno.createUnoStruct = lambda _name, *_args, **kwargs: types.SimpleNamespace(**kwargs)  # type: ignore[attr-defined]
    uno.fileUrlToSystemPath = lambda url: url  # type: ignore[attr-defined]
    uno.systemPathToFileUrl = lambda path: path  # type: ignore[attr-defined]
    sys.modules["uno"] = uno

    unohelper = types.ModuleType("unohelper")
    unohelper.Base = _MockUnoBase  # type: ignore[attr-defined]
    unohelper.ImplementationHelper = _MockImplementationHelper  # type: ignore[attr-defined]
    sys.modules["unohelper"] = unohelper

    sys.meta_path.insert(0, _ComStarFinder())


def check_plugin_imports(plugin_dir: Path, repo_root: Path) -> tuple[int, list[tuple[str, str]]]:
    """Compile and import every runtime module under *plugin_dir*.

    Returns ``(checked_count, failures)`` where each failure is ``(name, error)``.
    """
    vendor_dir = repo_root / "vendor"
    if vendor_dir.is_dir():
        sys.path.insert(0, str(vendor_dir))
    sys.path.insert(0, str(repo_root))
    _install_uno_stubs()

    checked = 0
    failures: list[tuple[str, str]] = []
    for path in sorted(plugin_dir.rglob("*.py")):
        rel_plugin = path.relative_to(plugin_dir)
        if any(part in _SKIP_PARTS for part in rel_plugin.parts):
            continue
        checked += 1
        rel_repo = path.relative_to(repo_root).as_posix()
        try:
            compile(path.read_bytes(), str(path), "exec")
        except SyntaxError as exc:
            failures.append((rel_repo, f"{type(exc).__name__}: {exc.msg} (line {exc.lineno})"))
            continue

        mod_name = dotted_module_name(rel_repo)
        if mod_name is None:
            continue
        try:
            importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            # User-venv calc_functions*.py modules import numpy unconditionally; compile()
            # already checked their syntax, so allow missing numpy only for those modules.
            if exc.name == "numpy" and mod_name.startswith("plugin.scripting.venv.calc_functions"):
                continue
            failures.append((mod_name, f"{type(exc).__name__}: {exc}"))
        except Exception as exc:
            failures.append((mod_name, f"{type(exc).__name__}: {exc}"))

    return checked, failures


def main() -> int:
    checked, failures = check_plugin_imports(REPO_ROOT / "plugin", REPO_ROOT)
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if failures:
        sys.stderr.write(f"plugin/ import check failed on Python {version}: {len(failures)}/{checked} module(s)\n")
        for name, error in failures:
            sys.stderr.write(f"  {name}: {error}\n")
        return 1
    print(f"plugin/ import check OK on Python {version}: {checked} module(s) checked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
