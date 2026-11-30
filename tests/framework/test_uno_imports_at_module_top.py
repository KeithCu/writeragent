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
    # CrossHair imports this module without PyUNO (crosshair-deep.yml has no LibreOffice).
    "plugin/framework/queue_executor.py::make_xcallback",
    # URP test-runner client imports uno lazily.
    "plugin/testing_runner.py::_connect_uno_accept",
}


ALLOWED_UNO_MODULE: set[str] = {
    # CrossHair imports these modules without PyUNO (crosshair-deep.yml has no LibreOffice).
    "plugin/framework/async_stream.py::_new_xcallback",
    "plugin/framework/queue_executor.py::make_xcallback",
    # URP test-runner client imports uno lazily.
    "plugin/testing_runner.py::_uno_resolver_for_local_ctx",
    "plugin/testing_runner.py::_open_keeper",
    # Host boundary: embeddings venv child imports this module without PyUNO.
    "plugin/writer/locale/grammar_proofread_locale.py::uno_locales_for_tags",
    # Host boundary: child processes and compute bundles import i18n for _() without loading uno.
    "plugin/framework/i18n.py::get_lo_locale",
}


ALLOWED_UNO_TEST_IMPORTS: set[str] = {
    # In-flight HALIGN-FLAKE edits tests/draw/test_shapes_uno.py; keep untouched here.
    "tests/draw/test_shapes_uno.py::test_writer_inline_shape_align_distribute_uno",
    "tests/draw/test_shapes_uno.py::test_writer_inline_shape_upsert_x_refused_uno",
    "tests/draw/test_shapes_uno.py::test_writer_delete_grouped_text_boxes_uno",
}


def _find_function_level_uno_imports(base: Path, pattern: str = "*.py") -> tuple[set[str], set[str]]:
    css_found: set[str] = set()
    mod_found: set[str] = set()
    for path in sorted(base.rglob(pattern)):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(("plugin/contrib/", "plugin/lib/")):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        _visit(tree, rel, [], css_found, mod_found)
    return css_found, mod_found


def _visit(
    node: ast.AST,
    rel: str,
    scope: list[tuple[str, bool]],
    css_found: set[str],
    mod_found: set[str],
) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            _visit(child, rel, [*scope, (child.name, False)], css_found, mod_found)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _visit(child, rel, [*scope, (child.name, True)], css_found, mod_found)
        elif isinstance(child, ast.ImportFrom) and child.module and child.module.startswith("com.sun.star"):
            if any(is_fn for _, is_fn in scope):
                qual = ".".join(name for name, _ in scope)
                css_found.add(f"{rel}::{qual}")
        elif isinstance(child, ast.Import) and any(a.name in ("uno", "unohelper") for a in child.names):
            if any(is_fn for _, is_fn in scope):
                qual = ".".join(name for name, _ in scope)
                mod_found.add(f"{rel}::{qual}")
        else:
            _visit(child, rel, scope, css_found, mod_found)


def test_uno_imports_at_module_top() -> None:
    css_found, mod_found = _find_function_level_uno_imports(ROOT / "plugin")
    assert css_found - ALLOWED == set()
    assert mod_found - ALLOWED_UNO_MODULE == set()


def test_uno_tests_css_imports_at_module_top() -> None:
    css_found, _mod_found = _find_function_level_uno_imports(ROOT / "tests", "*_uno.py")
    assert css_found - ALLOWED_UNO_TEST_IMPORTS == set()


def test_uno_tests_no_bare_close() -> None:
    """Extra docs in *_uno.py must close through TestingFactory.close_doc or close_scratch_document."""
    bare: list[str] = []
    for path in sorted((ROOT / "tests").rglob("*_uno.py")):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "close"
                and len(node.args) == 1
                and not node.keywords
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value is True
            ):
                bare.append(f"{rel}:{node.lineno}")
    assert bare == []
