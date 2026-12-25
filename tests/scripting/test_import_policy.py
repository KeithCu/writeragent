# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from plugin.framework.constants import AUTO_IMPORTS
from plugin.scripting.import_policy import (
    format_matplotlib_plot_hint,
    format_venv_import_policy_for_prompt,
)
from plugin.contrib.compiled_python_executor.policy import (
    build_sandbox_policy,
    policy_blocked_imports,
)


def test_network_blocked_unless_enabled():
    from plugin.contrib.compiled_python_executor.policy import build_sandbox_policy, policy_allowlist, policy_blocked_imports
    from plugin.scripting.sandbox_imports import import_authorized

    assert "requests" in tuple(sorted(policy_blocked_imports(build_sandbox_policy())))
    network_policy = build_sandbox_policy(network=True)
    assert "requests" not in policy_blocked_imports(network_policy)
    assert import_authorized("requests", policy_allowlist(network_policy)) is True


def test_venv_policy_auto_imports_match_constants():
    compact = format_venv_import_policy_for_prompt(compact=True)
    full = format_venv_import_policy_for_prompt(compact=False)
    aliases: list[str] = []
    for module_name, import_stmt in AUTO_IMPORTS.items():
        marker = " as "
        alias = import_stmt.rsplit(marker, 1)[-1].strip() if marker in import_stmt else module_name
        aliases.append(alias)
        for policy in (compact, full):
            assert alias in policy
    expected_list = f"{', '.join(aliases)}."
    assert expected_list in compact
    assert expected_list in full


def test_matplotlib_plot_hint_impress_matches_draw():
    assert format_matplotlib_plot_hint(doc_type="impress") == format_matplotlib_plot_hint(doc_type="draw")


def test_matplotlib_plot_hint_unknown_empty():
    assert format_matplotlib_plot_hint(doc_type="unknown") == ""


def test_venv_policy_has_no_cross_app_plot_branches():
    policy = format_venv_import_policy_for_prompt(compact=False)
    assert "image_insert" not in policy
    assert "PLOTS:" not in policy

def test_venv_policy_does_not_advertise_duckdb():
    """LLM-facing =PY / Calc policy blurbs must not steer agents toward DuckDB."""
    from plugin.framework.prompts import (
        CALC_WORKFLOW,
        python_specialized_sub_agent_hint,
    )

    compact = format_venv_import_policy_for_prompt(compact=True)
    full = format_venv_import_policy_for_prompt(compact=False)
    from plugin.framework.prompts import CALC_FORMULA_SYNTAX_TEMPLATE
    from plugin.scripting.import_policy import python_venv_auto_imports_note

    calc_syntax = CALC_FORMULA_SYNTAX_TEMPLATE.replace("{venv_policy}", compact)
    surfaces = (
        compact,
        full,
        calc_syntax,
        python_venv_auto_imports_note(),
        CALC_WORKFLOW,
        python_specialized_sub_agent_hint("Calc"),
        python_specialized_sub_agent_hint("Writer"),
    )
    for text in surfaces:
        lower = text.lower()
        assert "query_folder_sql" not in lower
        assert "session_duckdb" not in lower
        assert "run_sql" not in lower
        assert "duckdb" not in lower
    assert "duckdb" not in tuple(sorted(policy_blocked_imports(build_sandbox_policy())))


def test_venv_policy_omits_internal_writeragent_modules() -> None:
    from plugin.scripting.sandbox_imports import import_authorized

    policy = format_venv_import_policy_for_prompt(compact=False)
    for internal in (
        "writeragent.framework",
        "payload_codec",
        "writeragent_api",
        "writeragent_namespace",
        "plugin.scripting.analysis",
    ):
        assert internal not in policy

    assert import_authorized("writeragent.scripting.analysis", ()) is True
    assert import_authorized("writeragent.framework.config", ()) is False


def test_extra_modules_override_every_blocked_entry() -> None:
    from plugin.contrib.compiled_python_executor.policy import build_sandbox_policy, policy_blocked_imports
    from plugin.scripting.sandbox_imports import import_authorized

    for e in policy_blocked_imports(build_sandbox_policy()):
        assert import_authorized(e, ()) is False
        assert import_authorized(e, (e,)) is True
        assert import_authorized(e + ".child", (e,)) is True


def test_python_sub_agent_uses_compact_import_policy() -> None:
    from plugin.framework.prompts import python_specialized_sub_agent_hint

    compact = format_venv_import_policy_for_prompt(compact=True)
    for app in ("Writer", "Calc", "Draw"):
        hint = python_specialized_sub_agent_hint(app)
        assert compact in hint
        assert "Blocked networking" not in hint


def test_import_policy_does_not_load_the_engine() -> None:
    """The host imports it on LibreOffice's own Python, and ``_gates`` does not load on 3.9 (LibreOffice 24.8)."""
    code = "import sys, plugin.scripting.import_policy; print('plugin.contrib.compiled_python_executor._gates' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parents[2], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_venv_policy_lists_blocked_syntax() -> None:
    import ast
    from plugin.contrib.compiled_python_executor._gates import BASE_SYNTAX
    from plugin.contrib.compiled_python_executor.policy import BLOCKED_SYNTAX_LABELS
    from plugin.contrib.compiled_python_executor.executor import EXTRA_SYNTAX

    def _subclasses(cls: type[ast.AST]) -> set[type[ast.AST]]:
        subs: set[type[ast.AST]] = set()
        for sub in cls.__subclasses__():
            subs.add(sub)
            subs.update(_subclasses(sub))
        return subs

    blocked_nodes = {
        c.__name__
        for c in (_subclasses(ast.stmt) | _subclasses(ast.expr))
        if c not in BASE_SYNTAX and c not in EXTRA_SYNTAX and c is not ast.ExceptHandler and not issubclass(c, ast.Constant)
    }
    assert blocked_nodes <= set(BLOCKED_SYNTAX_LABELS)
    assert {n for n in BLOCKED_SYNTAX_LABELS if hasattr(ast, n)} == blocked_nodes

    compact = format_venv_import_policy_for_prompt(compact=True)
    full = format_venv_import_policy_for_prompt(compact=False)
    for node_name in blocked_nodes:
        compact_label, full_label = BLOCKED_SYNTAX_LABELS[node_name]
        assert compact_label in compact
        assert full_label in full
    assert "@decorators" in compact
    assert "@decorators" in full
