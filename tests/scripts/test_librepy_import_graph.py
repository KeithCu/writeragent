"""LibrePy allowlist must cover top-level plugin imports of shipped modules."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.build_librepy_oxt import stage_librepy_plugin_tree  # noqa: E402
from scripts.build_oxt import sync_vendor_into_lib  # noqa: E402
from scripts.librepy_bundle_paths import (  # noqa: E402
    LIBREPY_VENDOR_PACKAGES,
    collect_librepy_plugin_paths,
)


from scripts.plugin_import_graph import (  # noqa: E402
    _is_shipped_plugin_module,
    _module_level_import_nodes,
    _plugin_mod_to_candidates,
    _resolved_import_from_module,
)


def _get_shipped_paths() -> set[str]:
    return set(collect_librepy_plugin_paths(str(_REPO_ROOT)))


def _imported_plugin_modules(path: Path, tree: ast.AST) -> list[str]:
    pkg_parts = path.relative_to(_REPO_ROOT).with_suffix("").parts
    parent_pkg = pkg_parts[:-1]
    found: list[str] = []
    for node in _module_level_import_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "plugin" or alias.name.startswith("plugin."):
                    found.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.level > len(parent_pkg):
                    continue
                rel_base = parent_pkg[: len(parent_pkg) - node.level + 1]
                if node.module:
                    mods = [".".join(rel_base + tuple(node.module.split(".")))]
                else:
                    mods = [
                        ".".join(rel_base + (alias.name,))
                        for alias in node.names
                        if alias.name != "*"
                    ]
            else:
                mods = [node.module] if node.module else []
            for mod in mods:
                if mod == "plugin" or mod.startswith("plugin."):
                    found.append(mod)
            if node.module and mods and (mods[0] == "plugin" or mods[0].startswith("plugin.")):
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub = f"{mods[0]}.{alias.name}"
                    # Only record real submodules; imported functions/classes are attributes of mod.
                    if any(
                        (_REPO_ROOT / cand).is_file()
                        for cand in _plugin_mod_to_candidates(sub)
                    ):
                        found.append(sub)
    return found


_BROAD_HANDLERS = frozenset({"Exception", "BaseException", "bare"})
_IMPORT_HANDLERS = frozenset({"ImportError", "ModuleNotFoundError"})


def _ast_parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for n in ast.walk(tree):
        for child in ast.iter_child_nodes(n):
            parents[child] = n
    return parents


def _unshipped_import_from(path: Path, node: ast.ImportFrom, shipped: set[str]) -> str | None:
    """Return the ``plugin.*`` module this import names when neither it nor any imported submodule is shipped."""
    full_mod = _resolved_import_from_module(path, node, _REPO_ROOT)
    if not full_mod or not full_mod.startswith("plugin."):
        return None
    if _is_shipped_plugin_module(full_mod, shipped):
        return None
    for alias in node.names:
        if any(c in shipped for c in _plugin_mod_to_candidates(f"{full_mod}.{alias.name}")):
            return None
    return full_mod


def _is_guarded_import(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    curr = node
    while curr in parents:
        par = parents[curr]
        if isinstance(par, ast.If):
            test = par.test
            if (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
                isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
            ):
                if curr in par.body:
                    return True
        elif isinstance(par, ast.Try):
            if curr in par.body:
                names: set[str] = set()
                for h in par.handlers:
                    if h.type is None:
                        names.add("bare")
                    elif isinstance(h.type, ast.Name):
                        names.add(h.type.id)
                    elif isinstance(h.type, ast.Tuple):
                        names.update(
                            elt.id for elt in h.type.elts if isinstance(elt, ast.Name)
                        )
                # A handler naming ImportError is an explicit fallback for a missing module.
                # A broad handler (Exception, BaseException, bare) catches ImportError too, so
                # the innermost such try decides: it counts only when the import's statement is
                # body[0], avoiding half-done writes before a late import (nested compound
                # blocks like `with` are not split).
                if names & _IMPORT_HANDLERS:
                    return True
                if names & _BROAD_HANDLERS:
                    return par.body[0] is curr
        curr = par
    return False


def test_librepy_shipped_toplevel_plugin_imports_are_bundled():
    shipped = _get_shipped_paths()
    missing: list[str] = []
    for rel in sorted(shipped):
        if not rel.endswith(".py"):
            continue
        path = _REPO_ROOT / rel
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for mod in _imported_plugin_modules(path, tree):
            if not _is_shipped_plugin_module(mod, shipped):
                missing.append(f"{rel} -> {mod} (not in LibrePy allowlist)")
    assert missing == []


def test_librepy_shipped_function_level_imports_are_safe():
    """Verify that any function-level import of unbundled modules in shipped files is safely guarded."""
    shipped = _get_shipped_paths()
    known_special_cases = {
        # WriterAgent-only API helper in config (get_api_config for LlmClient)
        "plugin/framework/config.py",
        # WriterAgent-only core handler registration (register_core_handlers is not called in LibrePy)
        "plugin/framework/main_shared.py",
        # Venv worker trusted dispatch for domains only registered in WriterAgent
        "plugin/scripting/venv/trusted_dispatch.py",
        "plugin/scripting/venv/worker_harness.py",
        # Image insert page style resolution
        "plugin/writer/images/image_tools.py",
        # Undo manager title helper in html_import (next_agent_edit_undo_title)
        "plugin/writer/html_import.py",
    }

    unexpected: list[tuple[str, int, str]] = []
    for rel in sorted(shipped):
        if not rel.endswith(".py"):
            continue
        if rel in known_special_cases:
            continue
        path = _REPO_ROOT / rel
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        parents = _ast_parents(tree)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("plugin."):
                        if not _is_shipped_plugin_module(alias.name, shipped):
                            if not _is_guarded_import(node, parents):
                                unexpected.append((rel, node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom):
                full_mod = _unshipped_import_from(path, node, shipped)
                if full_mod is not None and not _is_guarded_import(node, parents):
                    unexpected.append((rel, node.lineno, full_mod))

    assert unexpected == []


@pytest.mark.parametrize(
    "code, expected",
    [
        pytest.param(
            """
def f():
    try:
        para_styles.insertByName(n, s)
        from plugin.writer.style_copy import keep_style_alive
    except Exception:
        return False
""",
            False,
            id="dn9-broad-not-first",
        ),
        pytest.param(
            """
def f():
    try:
        from plugin.writer.style_copy import keep_style_alive
        para_styles.insertByName(n, s)
    except Exception:
        return False
""",
            True,
            id="broad-first",
        ),
        pytest.param(
            """
def f():
    try:
        para_styles.insertByName(n, s)
        from plugin.writer.style_copy import keep_style_alive
    except ImportError:
        return False
""",
            True,
            id="import-error-not-first",
        ),
        pytest.param(
            """
def f():
    try:
        try:
            para_styles.insertByName(n, s)
            from plugin.writer.style_copy import keep_style_alive
        except Exception:
            return False
    except ImportError:
        return False
""",
            False,
            id="inner-broad-blocks-outer-import-error",
        ),
    ],
)
def test_broad_except_guards_unshipped_import_only_as_first_statement(
    code: str, expected: bool
):
    tree = ast.parse(code)
    parents = _ast_parents(tree)
    imp = next(n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom))
    assert _is_guarded_import(imp, parents) is expected


@pytest.mark.parametrize(
    "stmt, expected",
    [
        pytest.param("from .a import f", None, id="relative-shipped"),
        pytest.param("from .b import f", "plugin.writer.b", id="relative-unshipped"),
        pytest.param("from .pkg import sub", None, id="unshipped-pkg-shipped-sub"),
        pytest.param("from .pkg import other", "plugin.writer.pkg", id="unshipped-pkg-other"),
        pytest.param("from os import path", None, id="non-plugin"),
        pytest.param("from ...... import x", None, id="level-too-deep"),
    ],
)
def test_unshipped_import_from(stmt: str, expected: str | None):
    path = _REPO_ROOT / "plugin" / "writer" / "x.py"
    shipped = {"plugin/writer/a.py", "plugin/writer/pkg/sub.py"}
    node = ast.parse(stmt).body[0]
    assert isinstance(node, ast.ImportFrom)
    assert _unshipped_import_from(path, node, shipped) == expected


# Cases probe _REPO_ROOT for real submodules (plugin/framework/client/llm_client.py) vs attributes (enum_has_more in plugin/framework/uno_context.py).
@pytest.mark.parametrize(
    "stmt, expected",
    [
        pytest.param(
            "from plugin.framework.client import llm_client",
            ["plugin.framework.client", "plugin.framework.client.llm_client"],
            id="absolute-submodule",
        ),
        pytest.param(
            "from plugin.framework.client import *",
            ["plugin.framework.client"],
            id="absolute-star",
        ),
        pytest.param(
            "from plugin.framework.uno_context import enum_has_more",
            ["plugin.framework.uno_context"],
            id="absolute-attribute",
        ),
        pytest.param(
            "from .client import llm_client",
            ["plugin.framework.client", "plugin.framework.client.llm_client"],
            id="relative-submodule",
        ),
        pytest.param(
            "from . import *",
            [],
            id="relative-star",
        ),
    ],
)
def test_imported_plugin_modules_includes_submodules(stmt: str, expected: list[str]):
    path = _REPO_ROOT / "plugin" / "framework" / "x.py"
    assert _imported_plugin_modules(path, ast.parse(stmt)) == expected


def test_librepy_writer_all_plugin_imports_resolve_to_shipped_files():
    """All import statements in LibrePy-shipped plugin/writer and plugin/notebook files must resolve to shipped files."""
    shipped = _get_shipped_paths()
    # WriterAgent-only modules that LibrePy-shipped writer files import lazily (review tracking, page, and style helpers).
    # plugin/notebook/ imports nothing lazily from outside the bundle.
    allowed_lazy_by_prefix: dict[str, frozenset[str]] = {
        "plugin/writer/": frozenset(
            {
                "plugin.writer.recorded_edit",
                "plugin.writer.page",
                "plugin.writer.paragraph_style_apply",
                "plugin.writer.review_authors",
                "plugin.writer.style_values",
                "plugin.writer.style_copy",
            }
        ),
        "plugin/notebook/": frozenset(),
    }
    scoped_shipped: list[tuple[str, frozenset[str]]] = []
    for rel in sorted(shipped):
        if not rel.endswith(".py"):
            continue
        for prefix, allowed_lazy in allowed_lazy_by_prefix.items():
            if rel.startswith(prefix):
                scoped_shipped.append((rel, allowed_lazy))
                break
    missing: list[str] = []
    for rel, allowed_lazy in scoped_shipped:
        path = _REPO_ROOT / rel
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("plugin.") and not _is_shipped_plugin_module(alias.name, shipped):
                        if alias.name not in allowed_lazy:
                            missing.append(f"{rel}:{node.lineno} -> {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                full_mod = _unshipped_import_from(path, node, shipped)
                if full_mod is not None and full_mod not in allowed_lazy:
                    missing.append(f"{rel}:{node.lineno} -> {full_mod}")
    assert missing == []


_NUMPY_VENV_CALC_FUNCTIONS = frozenset(
    {
        "plugin/scripting/venv/calc_functions.py",
        "plugin/scripting/venv/calc_functions_a_c.py",
        "plugin/scripting/venv/calc_functions_d_h.py",
        "plugin/scripting/venv/calc_functions_i_m.py",
        "plugin/scripting/venv/calc_functions_n_s.py",
        "plugin/scripting/venv/calc_functions_t_z.py",
        "plugin/scripting/venv/calc_functions_util.py",
    }
)


def _stage_librepy_bundle(tmp_path: Path) -> Path:
    staged = tmp_path / "staged"
    stage_librepy_plugin_tree(str(_REPO_ROOT), str(staged))

    (staged / "plugin" / "_manifest.py").write_text(
        '"""Slim LibrePy test manifest."""\nMODULES = {}\n',
        encoding="utf-8",
    )

    sync_vendor_into_lib(
        str(_REPO_ROOT / "vendor"),
        str(staged / "plugin" / "lib"),
        prune_websockets=False,
        only=LIBREPY_VENDOR_PACKAGES,
    )

    # In production LibrePy builds, thread_guard is replaced with release stubs.
    from scripts.strip_code import replace_thread_guard_implementation

    replace_thread_guard_implementation(str(staged))
    return staged


_STAGED_VENV_PREAMBLE = """
import os
import sys

staged = sys.argv[1]
repo_real = os.path.realpath(sys.argv[2])

sys.meta_path = [
    finder for finder in sys.meta_path
    if "editable" not in finder.__class__.__name__.lower()
    and "writeragent" not in str(finder).lower()
]
sys.path_hooks = [
    h for h in sys.path_hooks
    if "editable" not in h.__class__.__name__.lower()
    and "writeragent" not in str(h).lower()
]
filtered = []
for p in sys.path:
    if not p:
        continue
    if os.path.realpath(p) == repo_real or "editable" in p.lower():
        continue
    filtered.append(p)
sys.path = [staged, os.path.join(staged, "plugin", "lib")] + filtered
"""


def _run_in_staged_librepy_venv(staged: Path, body: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _STAGED_VENV_PREAMBLE + "\n" + body, str(staged), str(_REPO_ROOT)],
        cwd=str(staged),
        capture_output=True,
        text=True,
        check=False,
    )


def test_librepy_staged_bundle_imports_without_writeragent(tmp_path: Path):
    """Verify that every shipped LibrePy module imports cleanly in an isolated tree."""
    staged = _stage_librepy_bundle(tmp_path)

    # Start from the shared staged-tree isolation preamble, then drop site-packages
    # to mirror LibreOffice's embedded Python (no third-party packages like numpy).
    script = _STAGED_VENV_PREAMBLE + r"""
import importlib
import types

sys.path = [p for p in sys.path if "site-packages" not in p]

# Set up UNO mocks in the isolated child process
uno = types.ModuleType("uno")
unohelper = types.ModuleType("unohelper")
class _Base: pass
class _ImplementationHelper:
    def addImplementation(self, *args, **kwargs): return None
unohelper.Base = _Base
unohelper.ImplementationHelper = _ImplementationHelper
sys.modules["uno"] = uno
sys.modules["unohelper"] = unohelper

for name in (
    "com", "com.sun", "com.sun.star",
    "com.sun.star.awt", "com.sun.star.awt.FontSlant", "com.sun.star.awt.grid", "com.sun.star.awt.tree",
    "com.sun.star.beans", "com.sun.star.container", "com.sun.star.datatransfer",
    "com.sun.star.datatransfer.clipboard",
    "com.sun.star.document", "com.sun.star.drawing", "com.sun.star.drawing.FillStyle",
    "com.sun.star.drawing.LineStyle", "com.sun.star.frame",
    "com.sun.star.lang", "com.sun.star.sheet", "com.sun.star.sheet.FormulaResult",
    "com.sun.star.style", "com.sun.star.style.BreakType",
    "com.sun.star.system",
    "com.sun.star.table", "com.sun.star.table.CellContentType", "com.sun.star.table.CellHoriJustify",
    "com.sun.star.task", "com.sun.star.text",
    "com.sun.star.text.ControlCharacter", "com.sun.star.text.TextContentAnchorType",
    "com.sun.star.ui", "com.sun.star.ui.ContextMenuInterceptorAction",
    "com.sun.star.uno", "com.sun.star.util", "com.sun.star.view", "com.sun.star.xml",
):
    mod = types.ModuleType(name)
    mod.__path__ = []
    sys.modules[name] = mod

for name in list(sys.modules):
    if "." in name and name.startswith("com."):
        parent_name, child_name = name.rsplit(".", 1)
        if parent_name in sys.modules:
            setattr(sys.modules[parent_name], child_name, sys.modules[name])

def _iface(mod_name, attr):
    cls = type(attr, (), {})
    setattr(sys.modules[mod_name], attr, cls)

for mod_name in list(sys.modules):
    if mod_name.startswith("com.sun.star"):
        for attr in (
            "AS_CHARACTER", "AT_CHARACTER", "AT_PARAGRAPH", "AT_PAGE", "AT_FRAME", "PARAGRAPH_BREAK", "APPEND_PARAGRAPH",
            "DisposedException", "NoSuchElementException", "IllegalArgumentException",
            "RuntimeException", "Exception",
            "XDispatch", "XDispatchProvider", "XInitialization", "XServiceInfo",
            "XJob", "XJobExecutor", "XModifyListener", "XCloseListener",
            "XTerminateListener", "DispatchDescriptor", "PropertyValue", "NamedValue",
            "XControlModel", "XControl", "XWindow", "XActionListener", "XItemListener",
            "XTextListener", "XTextComponent", "XListBox", "XComboBox", "XCheckBox", "XRadioButton",
            "XDialog", "XDialogProvider2", "XTopWindow", "XTopWindowListener",
            "XSidebarPanel", "XToolPanel", "XUIElement", "XUIElementFactory",
            "Size", "Point", "FontWeight",
            "NONE", "OBLIQUE", "ITALIC",
            "EMPTY", "VALUE", "TEXT", "FORMULA", "ERROR",
            "CENTER", "LEFT", "RIGHT", "BLOCK", "STANDARD",
            "EmptyUndoStackException", "MalformedNumberFormatException", "NotNumericException",
            "BorderLineStyle", "CellRangeAddress", "TableSortField",
            "ActionTriggerSeparatorType", "XContextMenuInterceptor", "IGNORED", "CONTINUE_MODIFIED",
            "AttributeData", "SystemShellExecuteFlags", "XTransferable", "DataFlavor",
            "XUndoAction", "XUndoManagerListener", "ImageType", "Rectangle",
        ):
            _iface(mod_name, attr)

paths = sys.argv[3:]
errors = []
for p in paths:
    if p.endswith(".py"):
        rel = p[:-3].replace("/", ".")
        if rel.endswith(".__init__"):
            rel = rel[:-9]
        try:
            importlib.import_module(rel)
        except Exception as e:
            errors.append((rel, f"{type(e).__name__}: {e}"))

if errors:
    print(f"FAILED_IMPORTS: {len(errors)}")
    for rel, err in errors:
        print(f"  {rel}: {err}")
    sys.exit(1)
"""
    paths = collect_librepy_plugin_paths(str(_REPO_ROOT))
    assert _NUMPY_VENV_CALC_FUNCTIONS <= set(paths)
    # This subprocess drops site-packages from sys.path (so numpy is unavailable), while
    # the staged venv tests below keep site-packages and exercise these seven modules.
    paths_without_numpy = [p for p in paths if p not in _NUMPY_VENV_CALC_FUNCTIONS]
    proc = subprocess.run(
        [sys.executable, "-c", script, str(staged), str(_REPO_ROOT), *paths_without_numpy],
        cwd=str(staged),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr


def test_librepy_staged_calc_sumif(tmp_path: Path):
    """Staged LibrePy bundle runs converted formula code using auto-imported calc.sumif."""
    staged = _stage_librepy_bundle(tmp_path)
    body = """
from plugin.framework.uno_bootstrap import register_alias_importer
from plugin.scripting.sandbox_imports import install_alias_authorizer
from plugin.scripting.venv.sandbox_request import SandboxRequest
from plugin.scripting.venv.venv_sandbox import run_sandboxed_code

register_alias_importer()
install_alias_authorizer()
res = run_sandboxed_code(
    SandboxRequest(code='result = calc.sumif([1, 2, 3, 4], ">2", [10, 20, 30, 40])', timeout_sec=10)
)
assert res.get("status") == "ok", res
assert res.get("result") == 70, res
"""
    proc = _run_in_staged_librepy_venv(staged, body)
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr


def test_librepy_staged_universal_sample(tmp_path: Path):
    """Staged LibrePy bundle resolves its own Universal Sample and runs it in the sandbox."""
    staged = _stage_librepy_bundle(tmp_path)
    body = """
from plugin.framework.config_schema import resolve_default
from plugin.scripting.venv.sandbox_request import SandboxRequest
from plugin.scripting.venv.venv_sandbox import run_sandboxed_code

code = resolve_default("saved_python_scripts")["Universal Sample"]
res = run_sandboxed_code(SandboxRequest(code=code, timeout_sec=10))
assert res.get("status") == "ok", res
assert res["result"][0] == ["n", "square"], res
"""
    proc = _run_in_staged_librepy_venv(staged, body)
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr


def test_librepy_staged_vba_alias_and_converter(tmp_path: Path):
    """Staged LibrePy bundle translates VBA and runs code importing writeragent.scripting.vba."""
    staged = _stage_librepy_bundle(tmp_path)
    body = """
from plugin.calc.vba_import.parser import parse_module
from plugin.calc.vba_import.scope import Project
from plugin.calc.vba_import.translate import TranslatedFunction, translate
from plugin.framework.uno_bootstrap import register_alias_importer
from plugin.scripting.sandbox_imports import install_alias_authorizer
from plugin.scripting.venv.sandbox_request import SandboxRequest
from plugin.scripting.venv.venv_sandbox import run_sandboxed_code

register_alias_importer()
install_alias_authorizer()

mod = parse_module("M", "Function Fee(x): Fee = x * 2: End Function")
translated = translate(Project([mod]))["fee"]
assert isinstance(translated, TranslatedFunction), translated

code = "import writeragent.scripting.vba as vba\\n" + translated.code + "\\nresult = fee(vba.number(True))"
res = run_sandboxed_code(SandboxRequest(code=code, timeout_sec=10))
assert res.get("status") == "ok", res
assert res.get("result") == -2, res
"""
    proc = _run_in_staged_librepy_venv(staged, body)
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr


def test_librepy_staged_translate_formula_and_run(tmp_path: Path):
    """Staged LibrePy bundle translates a Calc formula and executes the emitted code."""
    staged = _stage_librepy_bundle(tmp_path)
    body = """
from plugin.calc.spreadsheet_import.translate import translate_formula
from plugin.framework.uno_bootstrap import register_alias_importer
from plugin.scripting.payload_codec import pack_multi_data_envelope
from plugin.scripting.sandbox_imports import install_alias_authorizer
from plugin.scripting.venv.sandbox_request import SandboxRequest
from plugin.scripting.venv.venv_sandbox import run_sandboxed_code

register_alias_importer()
install_alias_authorizer()

tr = translate_formula('=SUMIF(A1:A4;">2";B1:B4)', "C1")
assert tr.ok and tr.code, tr
data = pack_multi_data_envelope([[[1], [2], [3], [4]], [[10], [20], [30], [40]]])
res = run_sandboxed_code(SandboxRequest(code=f"result = {tr.code}", data=data, timeout_sec=10))
assert res.get("status") == "ok", res
assert res.get("result") == 70, res
"""
    proc = _run_in_staged_librepy_venv(staged, body)
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
