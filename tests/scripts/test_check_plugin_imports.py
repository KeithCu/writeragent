# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for scripts/check_plugin_imports.py."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_check(tmp_path: Path, *, block_modules: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    block_code = "".join(f"sys.modules[{m!r}] = None; " for m in block_modules)
    code = (
        "from pathlib import Path; import sys; "
        f"{block_code}"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r}); "
        "from scripts.check_plugin_imports import check_plugin_imports; "
        f"checked, failures = check_plugin_imports(Path({str(tmp_path / 'plugin')!r}), Path({str(tmp_path)!r})); "
        "print(f'CHECKED={checked}'); "
        "[print(f'FAIL:{n}:{e}') for n, e in failures]; "
        "sys.exit(1 if failures else 0)"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )


def _write_module(tmp_path: Path, rel: str, source: str) -> None:
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")


def test_uno_imports_and_skipped_dirs_pass(tmp_path: Path) -> None:
    _write_module(tmp_path, "plugin/__init__.py", "")
    _write_module(
        tmp_path,
        "plugin/sample_uno.py",
        (
            "import uno\n"
            "import unohelper\n"
            "from com.sun.star.uno import RuntimeException\n"
            "from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK\n"
            "from com.sun.star.awt import XActionListener, XWindow\n"
            "class Handler(unohelper.Base, XWindow, XActionListener):\n"
            "    pass\n"
            "assert issubclass(RuntimeException, Exception)\n"
        ),
    )
    _write_module(tmp_path, "plugin/tests/bad.py", "def broken(:\n")
    _write_module(tmp_path, "plugin/scripting/samples/bad.py", "def broken(:\n")
    _write_module(tmp_path, "plugin/lib/bad.py", "def broken(:\n")

    proc = _run_check(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CHECKED=2" in proc.stdout


def test_import_error_and_missing_unknown_module_fail(tmp_path: Path) -> None:
    _write_module(tmp_path, "plugin/__init__.py", "")
    _write_module(tmp_path, "plugin/bad_typing.py", "from typing import not_in_this_python\n")
    _write_module(tmp_path, "plugin/bad_stdlib.py", "import nonexistent_future_stdlib_mod\n")

    proc = _run_check(tmp_path)
    assert proc.returncode == 1
    assert "FAIL:plugin.bad_typing:ImportError:" in proc.stdout
    assert "FAIL:plugin.bad_stdlib:ModuleNotFoundError:" in proc.stdout


def test_numpy_module_skips_import_but_still_checks_syntax(tmp_path: Path) -> None:
    _write_module(tmp_path, "plugin/__init__.py", "")
    _write_module(tmp_path, "plugin/scripting/__init__.py", "")
    _write_module(tmp_path, "plugin/scripting/venv/__init__.py", "")
    _write_module(tmp_path, "plugin/scripting/venv/calc_functions_ok.py", "import numpy as np\n")
    _write_module(tmp_path, "plugin/scripting/venv/calc_functions_bad.py", "import numpy as np\ndef broken(:\n")
    _write_module(tmp_path, "plugin/writer_bad_numpy.py", "import numpy as np\n")

    proc = _run_check(tmp_path, block_modules=("numpy",))
    assert proc.returncode == 1
    assert "calc_functions_ok" not in proc.stdout
    assert "FAIL:plugin/scripting/venv/calc_functions_bad.py:SyntaxError:" in proc.stdout
    assert "FAIL:plugin.writer_bad_numpy:ModuleNotFoundError:" in proc.stdout
