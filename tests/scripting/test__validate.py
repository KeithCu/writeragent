# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for _validate (parse + static validation LRU)."""

from __future__ import annotations

import ast
import sys
from collections import OrderedDict
from typing import cast
from unittest.mock import patch

import pytest

from plugin.contrib.compiled_python_executor._gates import ALLOWED_DUNDER_ATTRIBUTES
from plugin.contrib.compiled_python_executor._modules import BASE_BUILTIN_MODULES
from plugin.contrib.compiled_python_executor import _validate as hot_cache
from plugin.contrib.compiled_python_executor._validate import get_hot_entry, refused_import, validate_sandbox_ast
from plugin.contrib.compiled_python_executor.policy import BLOCKED_SYNTAX_LABELS, Allow, Block, Policy, SandboxPolicy, applied
from tests.scripting.sandbox_support import sandbox_run


@pytest.fixture(autouse=True)
def _fresh_hot_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    # get_hot_entry reads the module-level _cache on each call, so an empty
    # OrderedDict gives this test its own cache; monkeypatch restores the shared one.
    monkeypatch.setattr(hot_cache, "_cache", OrderedDict())


def test_get_hot_entry_returns_same_module_object() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    e1 = get_hot_entry("result = 1 + 2", imports)
    e2 = get_hot_entry("result = 1 + 2", imports)
    assert e1.error is None
    assert e2.error is None
    assert e1.module is e2.module


def test_different_imports_fingerprint_separate_entries() -> None:
    code = "result = 1"
    a = get_hot_entry(code, ["math"])
    b = get_hot_entry(code, ["json"])
    assert a.module is not b.module


def test_different_blocked_policies_separate_entries() -> None:
    code = "result = 1"
    imports = ["math"]
    with applied(SandboxPolicy()):
        e1 = get_hot_entry(code, imports)
    with applied(SandboxPolicy(network=True)):
        e2 = get_hot_entry(code, imports)

    assert e1.module is not e2.module


def test_blocked_import_cached_error() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    code = "import subprocess\nresult = 1"
    e1 = get_hot_entry(code, imports)
    assert e1.error is not None
    assert "subprocess" in e1.error
    with patch("ast.parse", wraps=ast.parse) as mock_parse:
        e2 = get_hot_entry(code, imports)
        mock_parse.assert_not_called()
    assert e2.error == e1.error


def test_syntax_error_cached() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    code = "result = ("
    e1 = get_hot_entry(code, imports)
    assert e1.error is not None
    assert e1.module is None
    with patch("ast.parse", wraps=ast.parse) as mock_parse:
        e2 = get_hot_entry(code, imports)
        mock_parse.assert_not_called()
    assert e2.error == e1.error


def test_lru_eviction() -> None:
    original_max = hot_cache._DEFAULT_MAX_ENTRIES
    hot_cache._DEFAULT_MAX_ENTRIES = 2
    try:
        imports = list(BASE_BUILTIN_MODULES)
        key_old = hot_cache._cache_key("result = 1", imports)
        get_hot_entry("result = 1", imports)
        get_hot_entry("result = 2", imports)
        get_hot_entry("result = 3", imports)
        assert key_old not in hot_cache._cache
        assert len(hot_cache._cache) == 2
    finally:
        hot_cache._DEFAULT_MAX_ENTRIES = original_max


def test_ast_parse_skipped_on_cache_hit() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    code = "result = 40 + 2"
    with patch("plugin.contrib.compiled_python_executor._validate.ast.parse", wraps=ast.parse) as mock_parse:
        get_hot_entry(code, imports)
        get_hot_entry(code, imports)
    assert mock_parse.call_count == 1


def test_fresh_namespace_after_hot_cache_hit() -> None:
    r1 = sandbox_run("x = 41\nresult = x + 1", None)
    assert r1["status"] == "ok"
    r2 = sandbox_run("result = x + 1", None)
    assert r2["status"] == "error"


def test_validate_sandbox_ast_rejects_global() -> None:
    module = ast.parse("global x\nresult = 1")
    err = validate_sandbox_ast(module, list(BASE_BUILTIN_MODULES))
    assert err == ("Global is not supported on line 1.", 1)

    entry = get_hot_entry("y = 1\nglobal x\nresult = 2", list(BASE_BUILTIN_MODULES))
    assert entry.error is not None
    assert "Global is not supported on line 2." in entry.error
    assert "global x" in entry.error

    yield_entry = get_hot_entry("def f():\n    x = 1\n    yield x", list(BASE_BUILTIN_MODULES))
    assert yield_entry.error is not None
    assert "yield is not supported on line 3." in yield_entry.error
    assert "yield x" in yield_entry.error


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Type parameters are syntax from Python 3.12 on")
@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("def f[T](x: T) -> T:\n    return x", "TypeVar"),
        ("class A[**P]: pass", "ParamSpec"),
        ("class A[*Ts]: pass", "TypeVarTuple"),
    ],
)
def test_type_parameters_are_refused(code: str, kind: str) -> None:
    assert validate_sandbox_ast(ast.parse(code), list(BASE_BUILTIN_MODULES)) == (f"{kind} is not supported on line 1.", 1)


def test_extra_syntax_is_part_of_the_cached_answer() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    code = "def f():\n    global x\n    x = 1"
    assert get_hot_entry(code, imports, frozenset({ast.Global})).error is None
    refused = get_hot_entry(code, imports).error
    assert refused is not None
    assert refused.startswith("Global is not supported on line 2.")


def test_validate_sandbox_ast_writeragent_star_still_blocks_secrets() -> None:
    """A passed-in writeragent.* must not authorize config or LlmClient."""
    allowed = ["writeragent.*", "plugin.scripting.analysis", "duckdb", "duckdb.*"]
    config_err = validate_sandbox_ast(ast.parse("import writeragent.framework.config"), allowed)
    assert config_err is not None
    assert "writeragent.framework.config" in config_err[0]
    llm_err = validate_sandbox_ast(
        ast.parse("from writeragent.framework.client.llm_client import LlmClient"),
        allowed,
    )
    assert llm_err is not None
    assert "llm_client" in llm_err[0]
    assert validate_sandbox_ast(
        ast.parse("from writeragent.scripting.analysis import run_analysis"),
        allowed,
    ) is None
    assert validate_sandbox_ast(ast.parse("import duckdb"), allowed) is None
    assert validate_sandbox_ast(ast.parse("import duckdb.functional"), allowed) is None


def test_validate_sandbox_ast_allows_future_and_collections_abc() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    assert validate_sandbox_ast(ast.parse("from __future__ import annotations\nresult = 1\n"), imports) is None
    assert validate_sandbox_ast(ast.parse("import collections.abc\n"), imports) is None
    assert validate_sandbox_ast(ast.parse("from collections.abc import Mapping\n"), imports) is None
    assert validate_sandbox_ast(ast.parse("import subprocess\n"), ["*"]) == (
        "Import of subprocess is not allowed on line 1.",
        1,
    )


def test_recursion_error_is_parse_error() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    with patch("ast.parse", side_effect=RecursionError("too deep")) as mock_parse:
        e1 = get_hot_entry("1+1", imports)
        assert e1.module is None
        assert e1.error is not None
        assert "deeply nested" in e1.error

        e2 = get_hot_entry("1+1", imports)
        assert mock_parse.call_count == 1
        assert e2.error == e1.error


def test_long_source_is_not_cached() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    code = "result = 1\n" + " " * 70000
    with patch("ast.parse", wraps=ast.parse) as mock_parse:
        e1 = get_hot_entry(code, imports)
        assert e1.error is None
        key = hot_cache._cache_key(code, imports)
        assert key not in hot_cache._cache

        e2 = get_hot_entry(code, imports)
        assert mock_parse.call_count == 2
        assert e2.error is None


def test_value_error_from_parse_is_cached_parse_error() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    with patch(
        "ast.parse",
        side_effect=ValueError("source code string cannot contain null bytes"),
    ) as mock_parse:
        e1 = get_hot_entry("result = 1", imports)
        assert e1.module is None
        assert (
            e1.error
            == "Code parsing failed due to: ValueError: source code string cannot contain null bytes"
        )

        e2 = get_hot_entry("result = 1", imports)
        assert mock_parse.call_count == 1
        assert e2.error == e1.error


def test_syntax_error_caret_is_under_offset() -> None:
    entry = get_hot_entry("def f(:", list(BASE_BUILTIN_MODULES))
    assert entry.error is not None
    assert entry.error.startswith("Code parsing failed on line 1 due to: SyntaxError:")
    assert "<unknown>" not in entry.error
    assert entry.error.endswith("def f(:\n" + (" " * 6) + "^")
    assert "line None" not in entry.error


def test_syntax_error_last_line_without_newline() -> None:
    entry = get_hot_entry("x = 1\ny = (", list(BASE_BUILTIN_MODULES))
    assert entry.error is not None
    assert entry.error.startswith("Code parsing failed on line 2 due to: SyntaxError:")
    assert entry.error.endswith("y = (\n" + (" " * 4) + "^")


def test_null_byte_source_is_parse_error() -> None:
    source = "result = 1\0"
    try:
        ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        expected = f"Code parsing failed due to: {type(exc).__name__}: {exc}"
    else:
        raise AssertionError("ast.parse accepted a null byte")
    entry = get_hot_entry(source, list(BASE_BUILTIN_MODULES))
    assert entry.module is None
    assert entry.error == expected
    assert "line None" not in entry.error
    assert "\n" not in entry.error


def test_blocked_entries_fit_cache_key() -> None:
    from plugin.contrib.compiled_python_executor._modules import DANGEROUS_MODULES
    from plugin.contrib.compiled_python_executor.policy import FILE_BLOCKED_MODULES, NETWORK_BLOCKED_MODULES
    from plugin.scripting.sandbox_imports import PUBLIC_PLUGIN_IMPORTS

    for seq in (
        DANGEROUS_MODULES,
        NETWORK_BLOCKED_MODULES,
        FILE_BLOCKED_MODULES,
        BASE_BUILTIN_MODULES,
        PUBLIC_PLUGIN_IMPORTS,
    ):
        for name in seq:
            assert "\0" not in name
            assert "\n" not in name


def test_validate_sandbox_ast_rejects_importfrom_forbidden_dunder() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    assert validate_sandbox_ast(ast.parse("from re import __loader__"), imports) == (
        "Forbidden access to dunder attribute: __loader__ on line 1.",
        1,
    )
    assert validate_sandbox_ast(ast.parse("from re import __spec__"), imports) == (
        "Forbidden access to dunder attribute: __spec__ on line 1.",
        1,
    )
    assert validate_sandbox_ast(ast.parse("from re import __dict__"), imports) == (
        "Forbidden access to dunder attribute: __dict__ on line 1.",
        1,
    )
    assert validate_sandbox_ast(ast.parse("from re import __version__"), imports) is None
    assert validate_sandbox_ast(ast.parse("from collections.abc import Mapping"), imports) is None


def test_get_hot_entry_top_level_signals_cache_syntax_error() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    for code in ("return 5", "break", "continue", "yield 1"):
        entry = get_hot_entry(code, imports)
        assert entry.module is None
        assert entry.error is not None
        assert "SyntaxError" in entry.error
    assert get_hot_entry("from __future__ import annotations\nx = 1", imports).error is None


def test_sandbox_ast_validation_denylist_table() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    denied = [
        "def f(): yield 1",
        "def f():\n    yield from [1]",
        "@dec\ndef f(): pass",
        "@dec\nclass C: pass",
    ]
    if hasattr(ast, "TryStar"):
        denied.append("try:\n    pass\nexcept* Exception:\n    pass")

    for code in denied:
        entry = get_hot_entry(code, imports)
        assert entry.error is not None

    allowed = [
        "def f(): return 1",
        "class C:\n    pass",
        "try:\n    pass\nexcept Exception:\n    pass",
    ]
    for code in allowed:
        entry = get_hot_entry(code, imports)
        assert entry.error is None
        assert entry.module is not None


def test_all_ast_stmt_and_expr_subclasses_covered() -> None:
    from plugin.contrib.compiled_python_executor._gates import BASE_SYNTAX

    def get_subclasses(cls: type[ast.AST]) -> set[type[ast.AST]]:
        subclasses: set[type[ast.AST]] = set()
        for sub in cls.__subclasses__():
            subclasses.add(sub)
            subclasses.update(get_subclasses(sub))
        return subclasses

    all_nodes = get_subclasses(ast.stmt) | get_subclasses(ast.expr)
    imports = list(BASE_BUILTIN_MODULES)

    for node_cls in sorted(all_nodes, key=lambda c: c.__name__):
        if node_cls in BASE_SYNTAX or node_cls is ast.ExceptHandler or issubclass(node_cls, ast.Constant):
            continue
        instance = node_cls.__new__(node_cls)
        instance.lineno = 1
        mod = ast.Module(body=[cast("ast.stmt", instance)], type_ignores=[])
        err = validate_sandbox_ast(mod, imports)
        label = BLOCKED_SYNTAX_LABELS.get(node_cls.__name__, (node_cls.__name__,))[0]
        assert err is not None and f"{label} is not supported" in err[0]


@pytest.mark.verification
def test_validate_sandbox_ast_safe_code() -> None:
    code = "import math\nx = math.sin(1.0)"
    module = ast.parse(code)
    error = validate_sandbox_ast(module, ["math"])
    assert error is None


@pytest.mark.verification
@pytest.mark.parametrize(
    "value, value_2",
    [
        pytest.param("x = obj.__code__", "Forbidden access to dunder attribute", id="test_validate_sandbox_ast_forbidden_dunder"),
        pytest.param("import subprocess", "Import of subprocess is not allowed", id="test_validate_sandbox_ast_unauthorized_import"),
    ],
)
def test_validate_sandbox_ast_forbidden_dunder(value, value_2) -> None:
    code = value
    module = ast.parse(code)
    error = validate_sandbox_ast(module, ["math"])
    assert error is not None
    assert value_2 in error[0]


@pytest.mark.verification
@pytest.mark.parametrize(
    "attr",
    (
        "__code__",
        "__globals__",
        "__subclasses__",
        "__builtins__",
        "__class__",
        "__dict__",
        "__mro__",
    ),
)
def test_validate_sandbox_ast_forbidden_dunder_attributes(attr: str) -> None:
    module = ast.parse(f"x = obj.{attr}")
    error = validate_sandbox_ast(module, ["math"])
    assert error is not None
    assert "Forbidden access to dunder attribute" in error[0]


@pytest.mark.verification
@pytest.mark.parametrize("attr", (*sorted(ALLOWED_DUNDER_ATTRIBUTES), "foo", "value"))
def test_validate_sandbox_ast_allowed_attributes(attr: str) -> None:
    module = ast.parse(f"x = obj.{attr}")
    assert validate_sandbox_ast(module, ["math"]) is None


def test_import_failure_messages_short_and_hide_blocklist():
    """Import failure messages must not dump the whole blocklist or expose duckdb."""
    allowed = ["math", "duckdb", "duckdb.*"]

    err_import = validate_sandbox_ast(ast.parse("import subprocess"), allowed)
    assert err_import == ("Import of subprocess is not allowed on line 1.", 1)

    err_from = validate_sandbox_ast(ast.parse("from subprocess import run"), allowed)
    assert err_from == ("Import from subprocess is not allowed on line 1.", 1)

    err_rel = validate_sandbox_ast(ast.parse("from . import helper"), allowed)
    assert err_rel == ("Relative imports are not allowed on line 1.", 1)

    err_rel_dotted = validate_sandbox_ast(ast.parse("from .numpy import foo"), allowed)
    assert err_rel_dotted == ("Relative imports are not allowed on line 1.", 1)


def test_import_and_dunder_refusals_include_line_numbers_and_context() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    cases = (
        ("x = 1\nimport subprocess", "Import of subprocess is not allowed on line 2.\nimport subprocess"),
        ("x = 1\nfrom subprocess import run", "Import from subprocess is not allowed on line 2.\nfrom subprocess import run"),
        ("x = 1\nfrom . import helper", "Relative imports are not allowed on line 2.\nfrom . import helper"),
        ("x = 1\nx.__code__", "Forbidden access to dunder attribute: __code__ on line 2.\nx.__code__"),
    )
    for code, expected in cases:
        assert get_hot_entry(code, imports).error == expected


def test_blocked_statement_context_uses_python_physical_lines() -> None:
    imports = list(BASE_BUILTIN_MODULES)
    assert (
        get_hot_entry("s = 'a\u2028b'\nglobal x", imports).error
        == "Global is not supported on line 2.\nglobal x"
    )
    assert (
        get_hot_entry("x = 1\n\x0cy = 2\nglobal z", imports).error
        == "Global is not supported on line 3.\nglobal z"
    )
    assert (
        get_hot_entry("x = 1\rglobal z", imports).error
        == "Global is not supported on line 2.\nglobal z"
    )


def test_rejection_lineno_preserves_header_across_non_lf_separators() -> None:
    from plugin.contrib.compiled_python_executor._validate import rejection_lineno

    for sep in ("\f", "\x85", "\u2028"):
        assert rejection_lineno(f"Forbidden{sep}name on line 4.\ncode") == 4
    assert rejection_lineno("") is None


def test_unknown_helper_node_without_lineno_fails_closed() -> None:
    class FutureHelper(ast.AST):
        _fields = ()

    mod = ast.Module(body=[ast.Expr(value=cast("ast.expr", FutureHelper()), lineno=1, col_offset=0)], type_ignores=[])
    err = validate_sandbox_ast(mod, list(BASE_BUILTIN_MODULES))
    assert err == ("FutureHelper is not supported.", None)


@pytest.mark.parametrize("code", ["import socket", "x = 1\nfrom socket import socket"])
def test_refused_import_reads_the_validators_own_message(code: str) -> None:
    error = validate_sandbox_ast(ast.parse(code), [])
    assert error is not None
    assert refused_import(error[0]) == "socket"


@pytest.mark.parametrize("code", ["from . import helper", "x.__globals__", "@f\ndef g(): pass"])
def test_refused_import_is_none_for_other_refusals(code: str) -> None:
    error = validate_sandbox_ast(ast.parse(code), [])
    assert error is not None
    assert refused_import(error[0]) is None


def test_same_source_under_two_import_rules() -> None:
    """The parse/validation cache keys on Policy so opposite import rules do not share a verdict."""
    pairs = [
        (Policy(imports=Allow("fractions")), Policy(imports=Block(extra=["fractions"]))),
        (Policy(imports=Block(extra=["fractions"])), Policy(imports=Allow("fractions"))),
        (Policy(imports=Block()), Policy(imports=Allow())),
        (Policy(imports=Allow()), Policy(imports=Block())),
    ]
    code = "import json"
    for first, second in pairs:
        hot_cache._cache.clear()
        for policy in (first, second):
            with applied(policy):
                entry = get_hot_entry(code, [])
            if policy.allows("json"):
                assert entry.error is None, policy
            else:
                assert entry.error is not None
                assert "Import of json is not allowed on line 1." in entry.error
