# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
# SPDX-License-Identifier: GPL-3.0-or-later
"""Runs Python scripts as compiled code with the sandbox policy built in as guards.

Import the submodules directly: ``executor`` (``CompiledPythonExecutor``), ``policy`` and the
private ``_gates``, ``_validate`` and ``_modules``. This file imports none of them, so loading
``policy`` alone stays cheap. Every import inside the package is relative: the folder works as
``plugin.contrib.compiled_python_executor`` and as a top-level ``compiled_python_executor``.

``_gates.py`` and ``_modules.py`` derive from Hugging Face smolagents and are under Apache-2.0
(``LICENSE``). The other files carry their own licence headers.
"""
