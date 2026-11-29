"""``from com.sun.star…`` imports in plugin/ must live at module top.

PyUNO's ``_uno_import`` (``pyuno/source/module/uno.py:_uno_import``) keeps the
caught ``ImportError`` in ``py_import_exc``, so every function-level
``from com.sun.star`` import leaves a frame cycle holding that function's
locals and UNO proxies until the next cyclic GC (documented close-time
SalAbort risk in ``docs/framework/uno-test-lifecycle.md``).
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

ALLOWED: set[str] = {
    # Parked calc analysis tool (ToolBaseDummy).
    "plugin/calc/analysis.py::SolverTool.execute",
    # Parked draw transform engine (transform_document_structure).
    "plugin/draw/transform_engine.py::SlideCommandEngine._uno_props_from_dict",
    # CrossHair imports these modules without PyUNO (crosshair-deep.yml has no LibreOffice).
    "plugin/framework/async_stream.py::_new_xcallback",
    "plugin/framework/queue_executor.py::MainThread._make_callback_instance",
    # URP test-runner client imports uno lazily.
    "plugin/testing_runner.py::_connect_uno_accept",
}


def _find_function_level_uno_imports() -> set[str]:
    found: set[str] = set()
    for path in sorted((ROOT / "plugin").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(("plugin/contrib/", "plugin/lib/")):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        _visit(tree, rel, [], found)
    return found


def _visit(node: ast.AST, rel: str, scope: list[tuple[str, bool]], found: set[str]) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            _visit(child, rel, [*scope, (child.name, False)], found)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _visit(child, rel, [*scope, (child.name, True)], found)
        elif isinstance(child, ast.ImportFrom) and child.module and child.module.startswith("com.sun.star"):
            if any(is_fn for _, is_fn in scope):
                qual = ".".join(name for name, _ in scope)
                found.add(f"{rel}::{qual}")
        else:
            _visit(child, rel, scope, found)


def test_uno_imports_at_module_top() -> None:
    found = _find_function_level_uno_imports()
    assert found - ALLOWED == set()
