"""``from com.sun.star…`` imports in plugin/ and tests/*_uno.py must live at module top,
and tests/ must not call bare doc.close(True).

PyUNO's ``_uno_import`` (``pyuno/source/module/uno.py:_uno_import``) keeps the
caught ``ImportError`` in ``py_import_exc``, so every function-level
``from com.sun.star`` import leaves a frame cycle holding that function's
locals and UNO proxies until the next cyclic GC (documented close-time
SalAbort risk in ``docs/framework/uno-test-lifecycle.md``).
"""

from __future__ import annotations

import ast
import re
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
    # CrossHair imports this module without PyUNO (crosshair-deep.yml has no LibreOffice).
    "plugin/framework/queue_executor.py::make_xcallback",
    # URP test-runner client imports uno lazily.
    "plugin/testing_runner.py::_uno_resolver_for_local_ctx",
    "plugin/testing_runner.py::_open_keeper",
    # Host boundary: embeddings venv child imports this module without PyUNO.
    "plugin/writer/locale/grammar_proofread_locale.py::uno_locales_for_tags",
    # Host boundary: child processes and compute bundles import i18n for _() without loading uno.
    "plugin/framework/i18n.py::get_lo_locale",
}


ALLOWED_BARE_CLOSE: set[str] = {
    # The close helpers themselves: every other test closes UNO docs through these.
    "tests/testing_utils.py::close_draw_family_doc",
    "tests/testing_utils.py::TestingFactory.close_doc",
    # Mirrors close_draw_family_doc on POSIX while closing on the VCL main thread.
    "tests/edit_checks/impress.py::open_draw_doc",
    # Test stub class, not a UNO document.
    "tests/doc_stubs.py::CalcDocStub.dispose",
}


# Parsing every file costs seconds, so skip files whose text cannot hold a finding.
_INDENTED_UNO_IMPORT_RE = re.compile(r"^.*[ \t;:](?:from\s+com\.sun\.star|import\s.*\buno(?:helper)?\b)", re.MULTILINE)


def _find_function_level_uno_imports(base: Path, pattern: str = "*.py") -> tuple[set[str], set[str]]:
    css_found: set[str] = set()
    mod_found: set[str] = set()
    for path in sorted(base.rglob(pattern)):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(("plugin/contrib/", "plugin/lib/")):
            continue
        source = path.read_text(encoding="utf-8")
        if not _INDENTED_UNO_IMPORT_RE.search(source):
            continue
        _visit(ast.parse(source, filename=rel), rel, [], css_found, mod_found)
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
    assert css_found == set()


_CLOSE_TRUE_RE = re.compile(r"\bclose\s*\(\s*True\b")


def _find_bare_close(
    node: ast.AST,
    rel: str,
    scope: list[str],
    found: list[str],
) -> None:
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            _find_bare_close(child, rel, [*scope, child.name], found)
        else:
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "close"
                and len(child.args) == 1
                and not child.keywords
                and isinstance(child.args[0], ast.Constant)
                and child.args[0].value is True
            ):
                qual = f"{rel}::{'.'.join(scope)}" if scope else rel
                if qual not in ALLOWED_BARE_CLOSE:
                    found.append(f"{rel}:{child.lineno}")
            _find_bare_close(child, rel, scope, found)


def test_uno_tests_no_bare_close() -> None:
    """Extra UNO docs in tests/ must close through TestingFactory.close_doc or close_scratch_document (both pause automatic GC around close(True); see close_scratch_document)."""
    bare: list[str] = []
    for path in sorted((ROOT / "tests").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        if not _CLOSE_TRUE_RE.search(source):
            continue
        _find_bare_close(ast.parse(source, filename=rel), rel, [], bare)
    assert bare == []
