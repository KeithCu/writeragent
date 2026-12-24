# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Tests for plugin.scripting.sandbox_imports (public plugin modules, writeragent aliases, extra modules)."""

from __future__ import annotations

import pytest

from plugin.contrib.compiled_python_executor import CodeError, Executor
from plugin.contrib.compiled_python_executor._gates import InterpreterError
from plugin.contrib.compiled_python_executor._modules import BASE_BUILTIN_MODULES
from plugin.contrib.compiled_python_executor.executor import CompiledPythonExecutor
from plugin.scripting.sandbox_imports import PUBLIC_PLUGIN_IMPORTS, import_authorized, parse_extra_modules
from plugin.contrib.compiled_python_executor.policy import build_sandbox_policy, policy_allowlist


def test_import_authorized_alias_uses_plugin_allowlist() -> None:
    """writeragent.X follows plugin.X. A blanket writeragent.* is ignored and public aliases are gated separately."""
    allowed = [
        "plugin.scripting.analysis",
        "writeragent.*",
        "duckdb",
        "duckdb.*",
    ]
    assert import_authorized("writeragent.scripting.analysis", allowed) is True
    assert import_authorized("plugin.scripting.analysis", allowed) is True
    assert import_authorized("writeragent.framework.config", allowed) is False
    assert import_authorized("writeragent.framework.client.llm_client", allowed) is False
    assert import_authorized("plugin.framework.config", allowed) is False
    assert import_authorized("plugin.framework.client.llm_client", allowed) is False
    assert import_authorized("duckdb", allowed) is True
    assert import_authorized("duckdb.duckdb", allowed) is True


def test_import_authorized_explicit_alias_without_plugin_entry() -> None:
    assert import_authorized("writeragent.vision", ()) is True
    assert import_authorized("writeragent.scripting.duckdb_sql", ()) is True
    assert import_authorized("writeragent.vision.venv.vision", ()) is False
    assert import_authorized("plugin.vision", ()) is False
    assert import_authorized("plugin.scripting.duckdb_sql", ()) is False
    assert import_authorized("writeragent.framework.config", ()) is False


def test_public_plugin_imports_gate_aliases() -> None:
    assert not any("*" in e for e in PUBLIC_PLUGIN_IMPORTS)
    for entry in PUBLIC_PLUGIN_IMPORTS:
        if entry.startswith("plugin."):
            mirror = "writeragent." + entry[len("plugin."):]
            assert mirror not in PUBLIC_PLUGIN_IMPORTS
    assert import_authorized("import-not-used", ()) is True
    assert import_authorized("subprocess", ()) is False
    assert import_authorized("writeragent.framework.config", ()) is False
    assert import_authorized("writeragent.framework.client.llm_client", ()) is False
    assert import_authorized("writeragent.scripting.analysis", ()) is True
    assert import_authorized("writeragent.vision", ()) is True
    assert import_authorized("writeragent.scripting.duckdb_sql", ()) is True
    assert import_authorized("duckdb", ()) is True
    assert import_authorized("duckdb.functional", ()) is True
    assert import_authorized("plugin.scripting.duckdb_sql", ()) is False
    assert import_authorized("plugin.vision.venv.vision", ()) is False


def test_unlisted_packages_pass_default_blocklist() -> None:
    for name in (
        "numpy",
        "pandas.io.formats",
        "matplotlib.pyplot",
        "duckdb",
        "spacy",
        "json",
        "copy",
        "platform",
        "writeragent",
    ):
        assert import_authorized(name, BASE_BUILTIN_MODULES) is True, name
    assert import_authorized("requests", BASE_BUILTIN_MODULES) is False
    assert import_authorized("plugin.framework.config", BASE_BUILTIN_MODULES) is False


def test_public_plugin_module_children_refused() -> None:
    assert import_authorized("writeragent.scripting.calc_functions", ()) is True
    assert import_authorized("plugin.scripting.writeragent_api", ()) is True
    assert import_authorized("plugin.scripting.calc_functions.anything", ()) is False
    assert import_authorized("writeragent.scripting.writeragent_namespace.anything", ()) is False


def test_import_authorized_intermediate_nodes_rejected() -> None:
    """Intermediate nodes (plugin, plugin.scripting, writeragent.scripting) must not be authorized."""
    assert import_authorized("plugin", ()) is False
    assert import_authorized("plugin.scripting", ()) is False
    assert import_authorized("writeragent.scripting", ()) is False
    assert import_authorized("plugin.scripting.analysis", ()) is True
    assert import_authorized("writeragent.scripting.analysis", ()) is True

    # Wildcard prefix tests: 'a.b.*' must allow 'a.b' and 'a.b.x' but reject 'a' or 'a.bc'.
    policy = ["a.b.*"]
    blocked = ["a"]
    assert import_authorized("a", policy, blocked_imports=blocked) is False
    assert import_authorized("a.b", policy, blocked_imports=blocked) is True
    assert import_authorized("a.b.c", policy, blocked_imports=blocked) is True
    assert import_authorized("a.b.c.d", policy, blocked_imports=blocked) is True
    assert import_authorized("a.bc", policy, blocked_imports=blocked) is False


def test_import_authorized_ignores_bare_star_and_allows_future_and_collections_abc() -> None:
    assert import_authorized("__future__", BASE_BUILTIN_MODULES) is True
    assert import_authorized("collections.abc", BASE_BUILTIN_MODULES) is True
    assert import_authorized("collections", BASE_BUILTIN_MODULES) is True
    assert import_authorized("concurrent.futures", BASE_BUILTIN_MODULES) is True
    assert import_authorized("json.tool", BASE_BUILTIN_MODULES) is True
    assert import_authorized("sys", BASE_BUILTIN_MODULES) is True
    assert import_authorized("io", BASE_BUILTIN_MODULES) is True
    assert import_authorized("pathlib", BASE_BUILTIN_MODULES) is True
    assert import_authorized("pickle", BASE_BUILTIN_MODULES) is False
    assert import_authorized("subprocess", BASE_BUILTIN_MODULES) is False
    assert import_authorized("subprocess", ["*"]) is False
    assert import_authorized("plugin.framework.config", ["*"]) is False
    assert import_authorized("math", ["*", "math"]) is True
    assert import_authorized("matplotlib.pyplot", ["matplotlib"]) is True
    assert import_authorized("matplotlib.pyplot", ["matplotlib.*"]) is True


def test_writeragent_alias_authorization_matches_mirrored_plugin_entry() -> None:
    for entry in PUBLIC_PLUGIN_IMPORTS:
        if not entry.startswith("plugin."):
            continue
        alias = "writeragent." + entry[len("plugin.") :]
        assert import_authorized(alias, ()) == import_authorized(
            entry, ()
        )
    assert import_authorized("writeragent.vision", ()) is True
    assert import_authorized("plugin.vision", ()) is False
    assert import_authorized("writeragent.scripting.duckdb_sql", ()) is True
    assert import_authorized("plugin.scripting.duckdb_sql", ()) is False


def test_parse_extra_modules_validation() -> None:
    for listed in ("os", "os.path", "posix", "nt", "socket", "subprocess.run", "multiprocessing"):
        assert parse_extra_modules(listed) == (listed,)

    bad_names = [
        "*",
        "writeragent.*",
        "bad-token",
        "foo..bar",
        "123bad",
        "a" * 63,
    ]
    for bad in bad_names:
        with pytest.raises(ValueError):
            parse_extra_modules(bad)

    valid_62 = "a" * 62
    assert parse_extra_modules(valid_62) == (valid_62,)


def test_import_authorized_default_allows_safe_stdlib() -> None:
    for safe_mod in (
        "io",
        "logging",
        "glob",
        "zipfile",
        "gzip",
        "bz2",
        "lzma",
        "asyncio",
        "inspect",
        "sys",
        "signal",
        "concurrent.futures",
        "pathlib",
    ):
        assert import_authorized(safe_mod, ()) is True

    for blocked_mod in (
        "subprocess",
        "pickle",
        "importlib",
        "builtins",
        "ctypes",
        "_imp",
        "_interpreters",
        "_interpqueues",
        "_interpchannels",
        "_xxsubinterpreters",
        "_xxinterpchannels",
        "concurrent.interpreters",
        "concurrent.futures.interpreter",
    ):
        assert import_authorized(blocked_mod, ()) is False


def test_extra_modules_override_name_star() -> None:
    assert import_authorized("subprocess", ()) is False
    assert import_authorized("subprocess.run", ["subprocess"]) is True
    assert import_authorized("subprocess", ["subprocess"]) is True

    assert import_authorized("a", ["a.b"], blocked_imports=["a"]) is False
    assert import_authorized("a.b", ["a.b"], blocked_imports=["a"]) is True
    assert import_authorized("a.b.c", ["a.b"], blocked_imports=["a"]) is True


def test_plugin_public_alias_allowed_but_framework_blocked() -> None:
    assert import_authorized("plugin.scripting.analysis", ()) is True
    assert import_authorized("writeragent.scripting.analysis", ()) is True
    assert import_authorized("plugin.framework.config", ()) is False
    assert import_authorized("writeragent.framework.config", ()) is False


def test_import_authorized_follows_network_allowlist() -> None:
    allowed = policy_allowlist(build_sandbox_policy(network=True))
    assert import_authorized("socket", allowed) is True
    assert import_authorized("http.client", allowed) is True
    assert import_authorized("urllib.request", allowed) is True
    assert import_authorized("ssl", allowed) is True
    assert import_authorized("requests", allowed) is True
    assert import_authorized("httpx", allowed) is True


def test_import_authorized_follows_files_allowlist() -> None:
    allowed = policy_allowlist(build_sandbox_policy(files=True))
    assert import_authorized("os", allowed) is True
    assert import_authorized("os.path", allowed) is True
    assert import_authorized("posixpath", allowed) is True
    assert import_authorized("pathlib", allowed) is True
    assert import_authorized("pathlib.Path", allowed) is True
    assert import_authorized("shutil", allowed) is True
    assert import_authorized("io", allowed) is True
    assert import_authorized("tempfile", allowed) is True
    assert import_authorized("sqlite3", allowed) is True
    assert import_authorized("glob", allowed) is True
    assert import_authorized("subprocess", allowed) is False


def test_import_authorized_follows_os_allowlist() -> None:
    allowed = policy_allowlist(build_sandbox_policy(os_=True))
    assert import_authorized("os", allowed) is True
    assert import_authorized("os.path", allowed) is True
    assert import_authorized("subprocess", allowed) is True
    assert import_authorized("subprocess.run", allowed) is True
    assert import_authorized("multiprocessing", allowed) is True
    assert import_authorized("multiprocessing.pool", allowed) is True
    assert import_authorized("pty", allowed) is True


def test_import_authorized_follows_extra_modules() -> None:
    extra = parse_extra_modules("requests")
    assert extra == ("requests",)
    allowed = policy_allowlist(build_sandbox_policy(extra=extra))
    assert import_authorized("requests", allowed) is True
    assert import_authorized("requests.adapters", allowed) is True


def test_disposal_raised_inside_a_script_call_passes_through_the_engine() -> None:
    """A UNO disposal reaches the caller as itself, not as a script failure, so document tools can re-raise it."""
    class DisposedException(Exception):
        pass

    def gone() -> None:
        raise DisposedException("document closed")

    executor = CompiledPythonExecutor([])
    executor.send_tools({})
    executor.send_variables({"gone": gone})
    with pytest.raises(DisposedException):
        executor("gone()")


def test_host_rule_does_not_answer_for_a_public_executor() -> None:
    """A public Executor uses its own Policy import rule even after WriterAgent installs its Host."""
    with pytest.raises(CodeError, match="Import of json is not allowed"):
        Executor().run("import json")


def test_extra_plugin_does_not_open_the_executor_package() -> None:
    """Extra modules = plugin still refuses the executor package and keeps DANGEROUS_MODULES immutable."""
    policy = build_sandbox_policy(extra=("plugin",))
    executor = CompiledPythonExecutor(["plugin"], policy=policy)
    executor.send_tools({})
    with pytest.raises(InterpreterError, match="not allowed"):
        executor("import plugin.contrib.compiled_python_executor._modules")
    with pytest.raises(InterpreterError, match="not allowed"):
        executor("from plugin.contrib.compiled_python_executor import policy")
    with pytest.raises(InterpreterError, match="AttributeError"):
        executor("from plugin.scripting.import_policy import DANGEROUS_MODULES\nDANGEROUS_MODULES.clear()")
    assert executor("import plugin.scripting.units\nplugin.scripting.units.__name__").output == "plugin.scripting.units"
