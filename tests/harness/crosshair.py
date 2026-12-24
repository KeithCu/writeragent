# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Shared CrossHair verification helper for ``*_verification.py`` tests."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

CROSSHAIR_ERROR_RE = re.compile(r": error:")


def find_crosshair() -> str | None:
    crosshair_path = shutil.which("crosshair")
    if crosshair_path:
        return crosshair_path
    venv_bin_ch = Path(".venv/bin/crosshair")
    if venv_bin_ch.exists():
        return str(venv_bin_ch)
    return None


def assert_crosshair_clean(target: str, *, timeout: int = 300) -> None:
    """Run ``crosshair check`` on *target* and fail on counterexamples or any non-zero exit."""
    crosshair_path = find_crosshair()
    if not crosshair_path:
        pytest.skip("CrossHair concolic execution engine is not installed.")
    result = subprocess.run(
        [crosshair_path, "check", "-v", "--report_all", target],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    combined = f"{result.stdout}\n{result.stderr}".strip()
    print(f"CrossHair output ({target}):\n{combined}")
    errors = [line for line in combined.splitlines() if CROSSHAIR_ERROR_RE.search(line)]
    assert not errors, "CrossHair counterexamples found:\n" + "\n".join(errors)
    # A crash while loading the target exits 1 with a traceback and no ": error:" line.
    if result.returncode != 0:
        pytest.fail(f"CrossHair did not finish (exit {result.returncode}):\n{combined}")
