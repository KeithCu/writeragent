# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/coverage_all.py."""

from __future__ import annotations

import sys
from pathlib import Path

from coverage import CoverageData
import pytest

from scripts.coverage_all import (
    REPO_ROOT,
    UNIT_DATA_NAME,
    coverage_pin_version,
    finish,
    prepare,
)
from scripts.uno_parallel import uno_coverage_data_path

_MEASURED = str((REPO_ROOT / "plugin" / "__init__.py").resolve())


@pytest.fixture(autouse=True)
def _isolate_step_summary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "step-summary.md"))


def _write_coverage_data(path: Path, lines: set[int]) -> None:
    data = CoverageData(basename=str(path))
    data.add_lines({_MEASURED: lines})
    data.write()


def _write_lo_python(path: Path, version: str) -> str:
    script = path / "lo-python"
    script.write_text(
        "#!/usr/bin/env python3\n"
        f"print({version!r})\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


def test_finish_unit_failure_still_writes_report(tmp_path: Path) -> None:
    """A failed unit run still publishes the combined report and exits non-zero."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    html_dir = tmp_path / "htmlcov"
    _write_coverage_data(data_dir / UNIT_DATA_NAME, {1, 18})
    _write_coverage_data(uno_coverage_data_path(data_dir, 1), {19, 20})

    rc = finish(data_dir, workers=1, unit_rc=1, uno_rc=0, html_dir=html_dir)

    assert rc == 1
    assert (html_dir / "index.html").is_file()
    assert (data_dir / UNIT_DATA_NAME).is_file()


def test_finish_missing_uno_worker_writes_unit_only_report(tmp_path: Path) -> None:
    """A missing UNO worker still publishes unit HTML and exits non-zero."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    html_dir = tmp_path / "htmlcov"
    _write_coverage_data(data_dir / UNIT_DATA_NAME, {1, 18, 19})
    _write_coverage_data(uno_coverage_data_path(data_dir, 1), {20})

    rc = finish(data_dir, workers=2, unit_rc=0, uno_rc=1, html_dir=html_dir)

    assert rc != 0
    html = (html_dir / "index.html").read_text(encoding="utf-8")
    assert "UNO data missing for worker 2" in html
    assert "unit + UNO" not in html
    assert (data_dir / UNIT_DATA_NAME).is_file()


def test_finish_stray_unit_file_keeps_unit_data(tmp_path: Path) -> None:
    """A leftover unreadable unit sibling must not delete the good .coverage.unit file."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    html_dir = tmp_path / "htmlcov"
    unit_file = data_dir / UNIT_DATA_NAME
    _write_coverage_data(unit_file, {1, 18, 19, 20})
    (data_dir / f"{UNIT_DATA_NAME}.host.1.stray").write_bytes(b"truncated")
    _write_coverage_data(uno_coverage_data_path(data_dir, 1), {21})

    rc = finish(data_dir, workers=1, unit_rc=0, uno_rc=0, html_dir=html_dir)

    assert rc == 0
    assert unit_file.is_file()
    assert unit_file.stat().st_size > 0
    assert (html_dir / "index.html").is_file()


def test_finish_no_unit_data_is_not_labelled_unit_plus_uno(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """UNO-only data must not be published under a unit + UNO label."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    html_dir = tmp_path / "htmlcov"
    _write_coverage_data(uno_coverage_data_path(data_dir, 1), {1, 18, 19})

    rc = finish(data_dir, workers=1, unit_rc=3, uno_rc=0, html_dir=html_dir)
    captured = capsys.readouterr()

    assert rc != 0
    assert (html_dir / "index.html").is_file()
    assert "unit + UNO" not in captured.out
    assert "unit + UNO" not in (html_dir / "index.html").read_text(encoding="utf-8")
    summary = (tmp_path / "step-summary.md").read_text(encoding="utf-8")
    assert "unit + UNO" not in summary


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX executable stub")
def test_prepare_leaves_unrelated_files_and_rejects_wrong_coverage_version(
    tmp_path: Path,
) -> None:
    """prepare must not wipe a mistaken data directory and must require the uv.lock pin."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    keep = data_dir / "important.txt"
    keep.write_text("keep me\n", encoding="utf-8")
    coveragerc = data_dir / ".coveragerc"
    coveragerc.write_text("[run]\n", encoding="utf-8")
    leftover = data_dir / ".coverage.old"
    leftover.write_text("stale\n", encoding="utf-8")

    pinned = coverage_pin_version()
    good = _write_lo_python(tmp_path, pinned)
    assert prepare(good, data_dir) == 0
    assert keep.read_text(encoding="utf-8") == "keep me\n"
    assert coveragerc.read_text(encoding="utf-8") == "[run]\n"
    assert not leftover.exists()

    bad_dir = tmp_path / "bad-python"
    bad_dir.mkdir()
    bad = _write_lo_python(bad_dir, "6.5.0")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "important.txt").write_text("keep me\n", encoding="utf-8")
    assert prepare(bad, victim) == 1
    assert (victim / "important.txt").is_file()
