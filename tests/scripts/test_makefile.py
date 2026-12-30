# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Makefile invariants for `make release` stripped-tree UNO tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = PROJECT_ROOT / "Makefile"


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
def test_lo_kill_when_cwd_has_no_makefile(tmp_path: Path) -> None:
    """`make release` runs `make -f $checkout/Makefile test-uno` from a
    stripped /tmp tree (no Makefile). lo-kill must resolve via PROJECT_ROOT
    (the Makefile's directory), not CURDIR.

    Dry-run lo-kill only: `make -n test-uno` still executes recipe lines that
    contain $(MAKE) (GNU make recursive-make exception).
    """
    proc = subprocess.run(
        [
            "make",
            "-n",
            "-C",
            str(tmp_path),
            "-f",
            str(MAKEFILE),
            "lo-kill",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    assert "No rule to make target" not in combined
    assert "lo_kill.py" in combined
    assert "--all" in combined


def _make_dry_run(target: str, *make_args: str, **env_overrides: str) -> str:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "GITHUB_ACTIONS",
            "WRITERAGENT_CI_DEBUG",
            "PYTEST_TIER",
            "WRITERAGENT_UNO_TIER",
            # Strip parent make flags so dry-runs inside `make pytest PYTEST_TIER=pr`
            # do not inherit command-line overrides from the outer invocation.
            "MAKEFLAGS",
            "MFLAGS",
            "GNUMAKEFLAGS",
        }
    }
    env.update(env_overrides)
    proc = subprocess.run(
        ["make", "-n", "-C", str(PROJECT_ROOT), target, *make_args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
def test_make_rdb_core_runs_bash_script_not_ps1() -> None:
    """GHA 33777144412: make rdb-core used rebuild_librepy_rdb.ps1 (missing)."""
    out = _make_dry_run("rdb-core")
    recipes = "\n".join(ln for ln in out.splitlines() if not ln.lstrip().startswith("#"))
    assert "rebuild_librepy_rdb.sh" in recipes
    assert ".ps1" not in recipes


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
def test_make_compile_translations_runs_python_script_not_msgfmt() -> None:
    """Windows CI skipped msgfmt silently; compile must not depend on GNU find."""
    out = _make_dry_run("compile-translations")
    assert "compile_translations.py" in out
    assert "msgfmt" not in out


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
@pytest.mark.parametrize(
    ("env_overrides", "expect_flag"),
    [
        ({}, False),
        ({"GITHUB_ACTIONS": "true"}, True),
        ({"WRITERAGENT_CI_DEBUG": "1"}, True),
    ],
)
def test_make_pytest_disables_worker_restart_on_github_or_ci_debug(
    env_overrides: dict[str, str], expect_flag: bool
) -> None:
    """PR CI must pass --max-worker-restart=0 without requiring ci_debug (#823)."""
    out = _make_dry_run("pytest", **env_overrides)
    assert ("--max-worker-restart=0" in out) is expect_flag


@pytest.mark.skipif(sys.platform != "linux", reason="Linux /usr/bin/python3 probe")
def test_check_lo_python_ignores_path_python3_without_uno(tmp_path: Path) -> None:
    """33456719039: PATH python3 is setup-python 3.13; probe must still pick /usr/bin."""
    probe = subprocess.run(
        ["/usr/bin/python3", "-c", "import uno"],
        check=False,
        capture_output=True,
    )
    if probe.returncode != 0:
        pytest.skip("python3-uno not installed on /usr/bin/python3")
    fake = tmp_path / "python3"
    fake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{tmp_path}{os.pathsep}{env.get('PATH', '')}"
    proc = subprocess.run(
        ["make", "-C", str(PROJECT_ROOT), "_check-lo-python"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    assert "LO_PYTHON=/usr/bin/python3" in combined


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
def test_test_uno_empty_lo_python_fails_loudly() -> None:
    """Empty LO_PYTHON must fail loudly, not launch testing_runner."""
    proc = subprocess.run(
        ["make", "-C", str(PROJECT_ROOT), "test-uno", "LO_PYTHON="],
        check=False,
        capture_output=True,
        text=True,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, combined
    assert "LO_PYTHON is empty" in combined
    assert "plugin.testing_runner" not in combined


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
def test_check_lo_python_rejects_interpreter_without_officehelper(tmp_path: Path) -> None:
    """Do not launch testing_runner when the selected python cannot import UNO.

    Uses a stub executable, not the project .venv: hosting pyuno in that
    CPython segfaults on macOS (CI 33447724981).
    """
    fake = tmp_path / "not-lo-python"
    fake.write_text("#!/bin/sh\necho 'stub interpreter: no officehelper' >&2\nexit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    proc = subprocess.run(
        ["make", "-C", str(PROJECT_ROOT), "_check-lo-python", f"LO_PYTHON={fake}"],
        check=False,
        capture_output=True,
        text=True,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, combined
    assert "cannot import officehelper" in combined
    assert "project .venv" in combined
    assert "-m plugin.testing_runner" not in combined


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
def test_make_test_bot_defaults_to_pr_tier_and_skips_roundtrip_full() -> None:
    """make test-bot defaults pytest and UNO to pr tier without forcing WRITERAGENT_ROUNDTRIP_FULL=1."""
    # Pass PYTHON=true because GNU make still executes recipe lines containing
    # $(MAKE) under -n, which would otherwise recurse into pytest.
    out = _make_dry_run("test-bot", "PYTHON=true")
    assert "not slow and not integration and not nightly" in out
    assert 'PYTEST_TIER="pr"' in out
    assert "WRITERAGENT_ROUNDTRIP_FULL=1" not in out

    out_all = _make_dry_run("test-bot", "PYTHON=true", "PYTEST_TIER=all")
    assert "not nightly" not in out_all
    assert 'PYTEST_TIER="all"' in out_all

    out_nightly = _make_dry_run("test-bot", "PYTHON=true", "PYTEST_TIER=nightly")
    assert "not slow and not integration and nightly" in out_nightly
    assert 'PYTEST_TIER="nightly"' in out_nightly

    out_pytest = _make_dry_run("pytest")
    assert "not nightly" not in out_pytest
    assert "and nightly" not in out_pytest
    assert "--cov" not in out_pytest


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
def test_make_coverage_runs_unit_pytest_with_html_report_and_no_fail_under() -> None:
    """Local and CI coverage must collect plugin/compute_service HTML without a percentage gate."""
    out = _make_dry_run("coverage")
    assert "--cov" in out
    assert "--cov-report=html" in out
    assert "--cov-report=term-missing:skip-covered" in out
    assert "--cov-fail-under" not in out
    assert "not slow and not integration" in out
    assert "--ignore-glob=" in out
    assert "*_uno.py" in out


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
def test_make_coverage_all_recipe_keeps_unit_selection_and_pr_tier_uno() -> None:
    """Nightly coverage-all recipe must keep the unit selection, add PR-tier UNO workers, and skip a percentage gate."""
    out = _make_dry_run("coverage-all")
    assert "--cov" in out
    assert "--cov-report=" in out
    assert "--cov-fail-under" not in out
    assert "not slow and not integration" in out
    assert "*_uno.py" in out
    assert "uno_parallel.py" in out
    assert "--all" in out
    assert "--tier pr" in out
    assert "--workers" in out
    assert "--coverage-dir" in out
    assert "coverage_all.py" in out


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
def test_sidebar_fuzz_and_compute_fuzz_minutes_defaults() -> None:
    """sidebar-fuzz defaults to 5 minutes without changing compute-fuzz's 480-minute default."""
    sidebar_out = _make_dry_run("sidebar-fuzz")
    assert "sidebar_fuzz.py" in sidebar_out
    assert '--minutes "5"' in sidebar_out

    mcp_out = _make_dry_run("mcp-live-fuzz")
    assert "mcp_live_fuzz.py" in mcp_out
    assert '--minutes "5"' in mcp_out

    typing_out = _make_dry_run("mcp-typing-check", "APP=calc", "TOOL=sort_range")
    assert "mcp_typing_check.py" in typing_out
    assert '--app "calc" --tool "sort_range" --mode ""' in typing_out

    compute_out = _make_dry_run("compute-fuzz")
    assert "fuzz_orders.py compute" in compute_out
    assert '--minutes "480"' in compute_out

    chat_out = _make_dry_run("chat-fuzz")
    assert "fuzz_orders.py chat" in chat_out
    assert '--minutes "480"' in chat_out


@pytest.mark.skipif(shutil.which("make") is None, reason="make not on PATH")
def test_typecheck_nice_prefixes_checkers_not_pytest() -> None:
    """Checkers add nice -n 5 in front of NICE; pytest stays on NICE; NICE= clears both."""
    prefix = "nice -n 5 nice -n 10"
    for target in ("bare-underscore-check", "ruff-fix"):
        assert prefix in _make_dry_run(target, "NICE=nice -n 10")
    out = _make_dry_run("pytest", "NICE=nice -n 10")
    assert prefix not in out
    assert "nice -n 10" in out
    for target in ("bare-underscore-check", "ruff-fix", "pytest"):
        out = _make_dry_run(target, "NICE=").replace(str(PROJECT_ROOT), "")
        assert "nice" not in out
