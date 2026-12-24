# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
# SPDX-License-Identifier: GPL-3.0-or-later
"""The executor package stands alone: it imports nothing from WriterAgent or smolagents."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

_CONTRIB = Path(__file__).resolve().parents[2] / "plugin" / "contrib"
_PACKAGE = _CONTRIB / "compiled_python_executor"


def test_package_imports_only_itself_and_the_standard_library() -> None:
    """Every import is relative or names a standard-library module, in any scope of any file."""
    paths = sorted(_PACKAGE.glob("*.py"))
    assert paths
    foreign: list[str] = []
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            foreign += [f"{path.name}:{node.lineno} {name}" for name in names if name.split(".")[0] not in sys.stdlib_module_names]
    assert foreign == []


_STANDALONE_SCRIPT = """
import sys
from compiled_python_executor._gates import InterpreterError
from compiled_python_executor.executor import CompiledPythonExecutor

executor = CompiledPythonExecutor([])
executor.send_tools({})
run = executor("import math\\ntotal = sum(n * n for n in range(10))\\nprint('printed')\\nmath.sqrt(total)")
assert run.output == 285 ** 0.5, run.output
assert run.logs == "printed\\n", run.logs
try:
    executor("import subprocess")
except InterpreterError as exc:
    assert "Import of subprocess is not allowed" in str(exc), exc
else:
    raise AssertionError("import subprocess ran")
try:
    executor("dir()")
except InterpreterError as exc:
    assert "wa." not in str(exc), exc
else:
    raise AssertionError("dir() ran")
loaded = sorted(name for name in sys.modules if name.split(".")[0] in ("plugin", "smolagents"))
assert loaded == [], loaded
"""


def test_package_runs_a_script_as_a_top_level_package(tmp_path: Path) -> None:
    """With only plugin/contrib on the path the folder is ``compiled_python_executor`` and runs a script."""
    script = tmp_path / "standalone.py"
    script.write_text(f"import sys\nsys.path.insert(0, {str(_CONTRIB)!r})\n" + _STANDALONE_SCRIPT, encoding="utf-8")
    # -I drops PYTHONPATH and the script's own folder, so the repository root is not importable.
    proc = subprocess.run([sys.executable, "-I", str(script)], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
