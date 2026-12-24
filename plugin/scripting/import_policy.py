# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Venv / in-process Python sandbox import policy for LLM prompts.

Derived from ``DANGEROUS_MODULES``, ``NETWORK_BLOCKED_MODULES``, and
``FILE_BLOCKED_MODULES`` — single source of truth for agent-facing import guidance.
"""

from __future__ import annotations

from plugin.contrib.smolagents.local_python_executor import DANGEROUS_MODULES
from plugin.framework.constants import AUTO_IMPORTS
from plugin.scripting.sandbox_policy import FILE_BLOCKED_MODULES, NETWORK_BLOCKED_MODULES, PROCESS_MODULES

PYTHON_VENV_SANDBOX_CONTEXT_PREFIX = (
    "PYTHON VENV SANDBOX: You are running in a Python sandbox (AST import blocklist) inside a "
    "same-user venv subprocess — not a second OS account, and not LibreOffice/UNO. "
    "Pass inputs via data/data_range; assign outputs (any type: string, list, NumPy array, "
    "or dictionary with structured keys) to the 'result' variable. Prefer NumPy arrays in 'result' for faster serialization."
)

_ALLOW_ALL_NOTE = (
    "All other non-internal imports are allowed. Extra modules in Settings override this list; "
    "each also allows name.*."
)
# Maps every AST stmt/expr node type that is absent from local_python_executor.BASE_SYNTAX
# and from compiled_executor.EXTRA_SYNTAX to (compact_label, full_label). Tested against AST subclasses in test_import_policy.
BLOCKED_SYNTAX_LABELS: dict[str, tuple[str, str]] = {
    "Yield": ("yield", "yield"),
    "YieldFrom": ("yield from", "yield from"),
    "AsyncFunctionDef": ("async/await", "async / await (async def, async for, async with, await)"),
    "AsyncFor": ("async/await", "async / await (async def, async for, async with, await)"),
    "AsyncWith": ("async/await", "async / await (async def, async for, async with, await)"),
    "Await": ("async/await", "async / await (async def, async for, async with, await)"),
    "Match": ("match", "match"),
    "NamedExpr": (":=", "walrus (:=)"),
    "TryStar": ("except*", "except* (TryStar)"),
    "TypeAlias": ("type aliases", "type aliases (TypeAlias)"),
}


def _format_blocked_syntax(*, compact: bool) -> str:
    idx = 0 if compact else 1
    items = list(dict.fromkeys(pair[idx] for pair in BLOCKED_SYNTAX_LABELS.values()))
    items.append("@decorators")
    prefix = "Blocked syntax" if compact else "Blocked Python syntax"
    return f"{prefix}: {', '.join(items[:-1])}, and {items[-1]}."


def format_venv_import_policy_for_prompt(*, compact: bool = False) -> str:
    """Sandbox context prefix first, then import rules for LLM prompts."""
    aliases: list[str] = []
    # List only AUTO_IMPORTS; the calc helper that auto_imports() adds is bound in cells
    # (skipped when absent, as in the compute bundle) and is not advertised in prompts.
    for module_name, import_stmt in AUTO_IMPORTS.items():
        marker = " as "
        if marker in import_stmt:
            aliases.append(import_stmt.rsplit(marker, 1)[-1].strip())
        else:
            aliases.append(module_name)
    alias_list = ", ".join(aliases)
    auto_imports_blurb = (
        f"Pre-imported (no import line needed; importing them again is harmless): {alias_list}. "
        "Prefer np/sp/pd/st and scipy over hand-rolled Python; use dt for dates, plt for plots."
    )

    parts = [PYTHON_VENV_SANDBOX_CONTEXT_PREFIX, auto_imports_blurb]

    if compact:
        parts.append(
            "Host-escape modules, running programs, networking, and file read/write access are blocked "
            f"unless enabled in Settings; a blocked import's error names the setting. {_ALLOW_ALL_NOTE}"
        )
        parts.append(_format_blocked_syntax(compact=True))
    else:
        host_escape = (
            ", ".join(
                m
                for m in DANGEROUS_MODULES
                if m not in ("plugin", "writeragent.framework") and m not in PROCESS_MODULES
            )
            + "; plugin internals"
        )
        processes = ", ".join(m for m in DANGEROUS_MODULES if m in PROCESS_MODULES)
        networking = ", ".join(NETWORK_BLOCKED_MODULES)
        file_writes = ", ".join(FILE_BLOCKED_MODULES)
        parts.append(f"Blocked host escape (by default): {host_escape}.")
        parts.append(f"Blocked running programs (unless Allow OS access): {processes}, raw os.")
        parts.append(f"Blocked networking (unless Allow network access): {networking}.")
        parts.append(
            f"Blocked file read/write access (unless Allow file access): {file_writes}, "
            "open (builtin, io, codecs, _pyio), pathlib reads and mutations, and os file reads (listdir, scandir, stat, walk)."
        )
        parts.append(_ALLOW_ALL_NOTE)
        parts.append(_format_blocked_syntax(compact=False))

    return " ".join(parts)


_DRAW_PLOT_HINT = (
    "PLOTS: plt.plot(...) or result=fig; then insert the returned image_path with image_insert(path=...)."
)

_MATPLOTLIB_PLOT_HINTS: dict[str | None, str] = {
    "calc": (
        "PLOTS: plt.plot(...) or result=fig; chart inserts on the active sheet automatically. "
        "Do not call image_insert. Use data_range for sheet data."
    ),
    "writer": (
        "PLOTS: plt.plot(...) or result=fig; then insert the returned image_path with image_insert(path=...). "
        "Use document tools for text/data."
    ),
    "draw": _DRAW_PLOT_HINT,
    "impress": _DRAW_PLOT_HINT,
}


def format_matplotlib_plot_hint(*, doc_type: str | None = None) -> str:
    """Return a single-sentence plot egress hint for the active app, or \"\" if unknown."""
    return _MATPLOTLIB_PLOT_HINTS.get(doc_type, "")


def format_units_helper_hint() -> str:
    """Return guidance to prefer trusted units helpers over raw pint imports."""
    return (
        "For unit conversion and dimensional analysis, use Run Python Script Units Helpers "
        "or the run_units helper."
    )


def python_venv_auto_imports_note() -> str:
    """Compact venv import policy for Calc tool notes (filled at call time, not import)."""
    return format_venv_import_policy_for_prompt(compact=True) + " "
