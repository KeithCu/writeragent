# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
import pytest

_REPO = Path(__file__).resolve().parents[2]


def _child_modules_after(import_stmt: str) -> set[str]:
    env = {**os.environ, "PYTHONPATH": str(_REPO)}
    # Fresh interpreter: parent pytest already imported huggingface in this process.
    code = import_stmt + "; import sys; print('\\n'.join(sorted(sys.modules)))"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return {line for line in proc.stdout.splitlines() if line}


def test_sandbox_policy_import_does_not_load_huggingface_hub() -> None:
    mods = _child_modules_after("import plugin.contrib.compiled_python_executor.policy")
    leaked = {m for m in mods if m.split(".")[0] == "huggingface_hub" or m.startswith("plugin.contrib.smolagents")}
    assert not leaked


def test_sandbox_import_does_not_load_smolagents() -> None:
    """LibreHarper ships sandbox.py without the executor package, so importing it must not load that."""
    mods = _child_modules_after("import plugin.scripting.sandbox")
    assert not {m for m in mods if m.startswith(("plugin.contrib.smolagents", "plugin.contrib.compiled_python_executor", "plugin.scripting.sandbox_"))}


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("import compute_service.worker_base", id="test_worker_base_import_does_not_load_huggingface_hub"),
        # formula_worker.py imports worker_base + payload_codec.
        pytest.param("import compute_service.formula_worker, compute_service.worker_base, "
        "plugin.scripting.payload_codec", id="test_formula_worker_import_does_not_load_huggingface_hub"),
    ],
)
def test_worker_base_import_does_not_load_huggingface_hub(value) -> None:
    from tests.harness.strip_bundle import skip_if_release_build

    skip_if_release_build("compute_service/ not in stripped release tree")
    mods = _child_modules_after(value)
    leaked = {m for m in mods if m == "huggingface_hub" or m.startswith("huggingface_hub.")}
    assert not leaked
    assert "plugin.contrib.smolagents.tools" not in mods
