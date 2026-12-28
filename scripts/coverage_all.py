#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare, combine, and report coverage data for ``make coverage-all``.

``prepare`` empties the data directory and stops if LibreOffice's Python cannot
import the coverage version pinned in ``uv.lock``. ``finish`` refuses to write
HTML when a UNO worker left no data file, otherwise combines unit and UNO data,
writes ``htmlcov/`` and the term-missing table, and prints both totals.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import lo_paths  # noqa: E402
from scripts.uno_parallel import uno_coverage_data_path  # noqa: E402

UNIT_DATA_NAME = ".coverage.unit"
COMBINED_DATA_NAME = ".coverage.combined"
HTML_DIR = REPO_ROOT / "htmlcov"


def coverage_pin_version(repo_root: Path = REPO_ROOT) -> str:
    """Return the coverage version pinned in ``uv.lock``."""
    lock = tomllib.loads((repo_root / "uv.lock").read_text(encoding="utf-8"))
    for package in lock["package"]:
        if package["name"] == "coverage":
            return str(package["version"])
    raise RuntimeError("uv.lock has no coverage package pin")


def _coverage_install_hint(lo_python: str, version: str) -> str:
    return (
        f"error: LibreOffice Python {lo_python} cannot import coverage.\n"
        "UNO coverage runs under that interpreter, and lo_paths.build_child_env drops PYTHONPATH,\n"
        "so the project .venv copy is not visible. Install the uv.lock pin:\n"
        f"  uv pip install --python {lo_python} --break-system-packages coverage=={version}"
    )


def lo_python_has_coverage(lo_python: str) -> bool:
    """True when *lo_python* can import coverage with the UNO worker environment."""
    env = lo_paths.build_child_env(lo_python)
    probe = subprocess.run(
        [lo_python, "-c", "import coverage"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0


def prepare(lo_python: str, data_dir: Path, repo_root: Path = REPO_ROOT) -> int:
    """Empty *data_dir* and require coverage on LibreOffice's Python."""
    version = coverage_pin_version(repo_root)
    if not lo_python.strip():
        print("error: LO_PYTHON is empty", file=sys.stderr, flush=True)
        return 1
    if not lo_python_has_coverage(lo_python):
        print(_coverage_install_hint(lo_python, version), file=sys.stderr, flush=True)
        return 1
    resolved = data_dir.expanduser().resolve()
    if resolved.exists():
        shutil.rmtree(resolved)
    resolved.mkdir(parents=True, exist_ok=True)
    return 0


def _unit_data_files(data_dir: Path) -> list[Path]:
    files = [
        path
        for path in sorted(data_dir.glob(f"{UNIT_DATA_NAME}*"))
        if path.is_file() and not path.name.endswith("-journal")
    ]
    return files


def _run_coverage(python: str, args: list[str], *, data_file: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if data_file is not None:
        env["COVERAGE_FILE"] = str(data_file)
    return subprocess.run(
        [python, "-m", "coverage", *args],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )


def _combine(python: str, sources: list[Path], dest: Path) -> int:
    if dest.exists():
        dest.unlink()
    proc = _run_coverage(
        python,
        ["combine", "--keep", *[str(path) for path in sources]],
        data_file=dest,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        return proc.returncode or 1
    return 0


def _report_total(python: str, data_file: Path) -> tuple[int, str]:
    proc = _run_coverage(python, ["report", "--format=total"], data_file=data_file)
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        return proc.returncode or 1, ""
    return 0, proc.stdout.strip()


def _append_step_summary(lines: list[str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with Path(summary_path).open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _missing_uno_files(data_dir: Path, workers: int) -> list[Path]:
    missing: list[Path] = []
    for idx in range(1, workers + 1):
        path = uno_coverage_data_path(data_dir, idx)
        if not path.is_file():
            missing.append(path)
    return missing


def finish(python: str, data_dir: Path, *, workers: int, unit_rc: int, uno_rc: int) -> int:
    """Combine existing data, write the report, and return a non-zero status on failure."""
    resolved = data_dir.expanduser().resolve()
    status = 0
    if unit_rc != 0:
        print(f"error: unit tests failed (exit {unit_rc})", file=sys.stderr, flush=True)
        status = unit_rc
    if uno_rc != 0:
        print(f"error: UNO tests failed (exit {uno_rc})", file=sys.stderr, flush=True)
        status = status or uno_rc

    unit_sources = _unit_data_files(resolved)
    unit_combined = resolved / UNIT_DATA_NAME
    unit_pct = ""
    if not unit_sources:
        print(f"error: no unit coverage data files under {resolved}", file=sys.stderr, flush=True)
        status = status or 1
    else:
        if len(unit_sources) > 1 or unit_sources[0] != unit_combined:
            if _combine(python, unit_sources, unit_combined) != 0:
                status = status or 1
        rc, unit_pct = _report_total(python, unit_combined)
        if rc != 0:
            status = status or rc
        elif unit_pct:
            print(f"Coverage total (unit only): {unit_pct}%", flush=True)

    missing = _missing_uno_files(resolved, workers)
    if missing:
        print(
            "error: UNO worker coverage data missing; refusing to publish a report that silently drops a worker:",
            file=sys.stderr,
            flush=True,
        )
        for path in missing:
            print(f"  missing {path}", file=sys.stderr, flush=True)
        return status or 1

    uno_files = [uno_coverage_data_path(resolved, idx) for idx in range(1, workers + 1)]
    combine_sources = ([unit_combined] if unit_combined.is_file() else []) + uno_files
    combined = resolved / COMBINED_DATA_NAME
    if _combine(python, combine_sources, combined) != 0:
        return status or 1

    html = _run_coverage(python, ["html", "-d", str(HTML_DIR)], data_file=combined)
    sys.stdout.write(html.stdout)
    sys.stderr.write(html.stderr)
    if html.returncode != 0:
        return status or html.returncode or 1

    report = _run_coverage(
        python,
        ["report", "--show-missing", "--skip-covered"],
        data_file=combined,
    )
    sys.stdout.write(report.stdout)
    sys.stderr.write(report.stderr)
    if report.returncode != 0:
        return status or report.returncode or 1

    rc, combined_pct = _report_total(python, combined)
    if rc != 0:
        return status or rc
    print(f"Coverage total (unit + UNO): {combined_pct}%", flush=True)
    print(f"HTML report: {HTML_DIR / 'index.html'}", flush=True)

    summary_lines = ["## Coverage totals", ""]
    if unit_pct:
        summary_lines.append(f"- Unit only: {unit_pct}%")
    summary_lines.append(f"- Unit + UNO: {combined_pct}%")
    _append_step_summary(summary_lines)
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Helpers for make coverage-all.")
    parser.add_argument("--python", default=sys.executable, help="Project interpreter that has coverage installed.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    prepare_p = sub.add_parser("prepare")
    prepare_p.add_argument("--lo-python", required=True)
    prepare_p.add_argument("--data-dir", required=True, type=Path)

    finish_p = sub.add_parser("finish")
    finish_p.add_argument("--data-dir", required=True, type=Path)
    finish_p.add_argument("--workers", required=True, type=int)
    finish_p.add_argument("--unit-rc", required=True, type=int)
    finish_p.add_argument("--uno-rc", required=True, type=int)

    args = parser.parse_args(argv)
    if args.cmd == "prepare":
        return prepare(args.lo_python, args.data_dir)
    return finish(
        args.python,
        args.data_dir,
        workers=args.workers,
        unit_rc=args.unit_rc,
        uno_rc=args.uno_rc,
    )


if __name__ == "__main__":
    raise SystemExit(main())
