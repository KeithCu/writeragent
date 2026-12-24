# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the shared CrossHair helper and the directives it depends on."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.harness import crosshair

_PLUGIN_ROOT = Path(__file__).resolve().parents[2] / "plugin"


def _fake_crosshair(monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str = "", stderr: str = "") -> None:
    monkeypatch.setattr(crosshair, "find_crosshair", lambda: "crosshair")
    monkeypatch.setattr(
        crosshair.subprocess,
        "run",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, returncode, stdout, stderr),
    )


@pytest.mark.parametrize("returncode", [1, 2, -9])
def test_crash_without_error_line_fails(monkeypatch: pytest.MonkeyPatch, returncode: int) -> None:
    """A target that crashes while loading prints a traceback but no ``: error:`` line."""
    _fake_crosshair(monkeypatch, returncode, stderr="Traceback (most recent call last):\nInvalidDirective: ...")
    with pytest.raises(pytest.fail.Exception, match="did not finish"):
        crosshair.assert_crosshair_clean("some.target")


def test_counterexample_fails_even_on_exit_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_crosshair(monkeypatch, 0, stdout="mod.py:3: error: false when calling f(0)")
    with pytest.raises(AssertionError, match="counterexamples"):
        crosshair.assert_crosshair_clean("some.target")


def test_clean_run_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_crosshair(monkeypatch, 0, stdout="mod.py:3: info: Confirmed over all paths.")
    crosshair.assert_crosshair_clean("some.target")


def test_plugin_directives_parse() -> None:
    """One malformed ``# crosshair:`` line stops CrossHair for its whole module."""
    codeconfig = pytest.importorskip("crosshair.codeconfig")
    bad: list[str] = []
    for path in sorted(_PLUGIN_ROOT.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "crosshair" not in source:
            continue
        for directive in codeconfig.get_directives(source):
            try:
                codeconfig.parse_directives([directive])
            except codeconfig.InvalidDirective as exc:
                bad.append(f"{path.relative_to(_PLUGIN_ROOT.parent)}:{directive[0]}: {exc}")
    assert not bad, "Malformed CrossHair directives:\n" + "\n".join(bad)
