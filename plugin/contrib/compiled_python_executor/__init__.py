# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
# SPDX-License-Identifier: GPL-3.0-or-later
"""Runs Python scripts as compiled code with the sandbox policy built in as guards.

Public names are loaded lazily on attribute access so importing ``policy`` alone stays cheap
(only ``policy`` and ``_modules`` load). Every import inside the package is relative: the
folder works as ``plugin.contrib.compiled_python_executor`` and as a top-level
``compiled_python_executor``.

``_gates.py`` and ``_modules.py`` derive from Hugging Face smolagents and are under Apache-2.0
(``LICENSE``).
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._gates import CodeError, CodeTimeout
    from .executor import Executor, Result, Runner
    from .policy import Allow, Block, Policy
    from .smolagents import CompiledPythonExecutor

__all__ = [
    "Allow",
    "Block",
    "CodeError",
    "CodeTimeout",
    "CompiledPythonExecutor",
    "Executor",
    "Policy",
    "Result",
    "Runner",
]

_EXPORTS: dict[str, str] = {
    "Allow": ".policy",
    "Block": ".policy",
    "CodeError": "._gates",
    "CodeTimeout": "._gates",
    "CompiledPythonExecutor": ".smolagents",
    "Executor": ".executor",
    "Policy": ".policy",
    "Result": ".executor",
    "Runner": ".executor",
}


def __getattr__(name: str) -> Any:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value
