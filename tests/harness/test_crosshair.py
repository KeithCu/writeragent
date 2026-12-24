# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the shared CrossHair helper and the directives it depends on."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from tests.harness import crosshair, strip_bundle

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


def test_counterexample_is_reported_as_counterexample(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_crosshair(monkeypatch, 1, stdout="mod.py:3: error: false when calling f(0)")
    with pytest.raises(AssertionError, match="counterexamples"):
        crosshair.assert_crosshair_clean("some.target")


@pytest.mark.parametrize(
    "output",
    [
        "WARNING: Targets found, but contain no checkable functions.",
        # One checked contract does not excuse another that was never reached.
        "mod.py:3: info: Confirmed over all paths.\nmod.py:9: info: Unable to meet precondition.",
    ],
)
def test_run_with_unchecked_contracts_fails(monkeypatch: pytest.MonkeyPatch, output: str) -> None:
    """CrossHair exits 0 for both messages, so the exit code alone cannot catch them."""
    _fake_crosshair(monkeypatch, 0, stdout=output)
    with pytest.raises(AssertionError, match="left contracts unchecked"):
        crosshair.assert_crosshair_clean("some.target")


def test_clean_run_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_crosshair(monkeypatch, 0, stdout="mod.py:3: info: Confirmed over all paths.")
    crosshair.assert_crosshair_clean("some.target")


def test_release_build_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stripped bundles have no ``@deal.pre``, so CrossHair reports counterexamples that are not real."""
    monkeypatch.setattr(strip_bundle, "is_release_build", lambda: True)
    _fake_crosshair(monkeypatch, 1, stdout="mod.py:3: error: false when calling f(-1)")
    with pytest.raises(pytest.skip.Exception):
        crosshair.assert_crosshair_clean("some.target")


# Runs in a child interpreter: plugin code branches on ``"crosshair" in sys.modules``
# (plugin/doc/temp_files.py), so importing CrossHair here would change later tests.
_DIRECTIVE_SCAN = """
import sys
from pathlib import Path
from crosshair import codeconfig

root = Path(sys.argv[1])
for path in sorted(root.rglob("*.py")):
    source = path.read_text(encoding="utf-8")
    if "crosshair" not in source:
        continue
    for directive in codeconfig.get_directives(source):
        try:
            codeconfig.parse_directives([directive])
        except codeconfig.InvalidDirective as exc:
            print(f"{path.relative_to(root.parent)}:{directive[0]}: {ascii(exc)}")
"""


def test_plugin_directives_parse() -> None:
    """One malformed ``# crosshair:`` line stops CrossHair for a file target that contains it."""
    if importlib.util.find_spec("crosshair") is None:
        pytest.skip("CrossHair is not installed.")
    result = subprocess.run(
        [sys.executable, "-c", _DIRECTIVE_SCAN, str(_PLUGIN_ROOT)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert not result.stdout, "Malformed CrossHair directives:\n" + result.stdout
