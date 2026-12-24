# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""The one ``Runner`` of a worker process.

A cell can call functions that the init script's executor made, and those have to stop at the cell's
deadline, so every executor of the process shares this runner. The worker loops call ``RUNNER.drain()``
after each request, hence ``drain_on_timeout=False``.

It is not in ``sandbox_imports.py`` because the LibreOffice process imports that module and must not load
the script engine.
"""

from __future__ import annotations

from plugin.contrib.compiled_python_executor.executor import Runner

RUNNER = Runner(drain_on_timeout=False)
