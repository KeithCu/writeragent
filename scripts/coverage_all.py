#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare, combine, and report coverage data for ``make coverage-all``.

``prepare`` clears leftover ``.coverage*`` files in the data directory and
stops if LibreOffice's Python does not import the coverage version pinned in
``uv.lock``. ``finish`` combines the sources that exist, writes the HTML and
the term-missing table, and labels the report from those sources. A missing
UNO worker still yields a unit-only report and a non-zero exit.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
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


def _coverage_install_hint(lo_python: str, pinned: str, found: str | None) -> str:
    found_text = found if found is not None else "not installed"
    return (
        f"error: LibreOffice Python {lo_python} has coverage {found_text}; "
        f"uv.lock pins {pinned}.\n"
        "UNO coverage runs under that interpreter, and lo_paths.build_child_env drops PYTHONPATH,\n"
        "so the project .venv copy is not visible. Install the uv.lock pin:\n"
        f"  uv pip install --python {lo_python} --break-system-packages coverage=={pinned}"
    )


def lo_python_coverage_version(lo_python: str) -> str | None:
    """Return the coverage version LibreOffice's Python imports, or None."""
    env = lo_paths.build_child_env(lo_python)
    probe = subprocess.run(
        [lo_python, "-c", "import coverage; print(coverage.__version__)"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        return None
    version = probe.stdout.strip()
    return version or None


def prepare(lo_python: str, data_dir: Path, repo_root: Path = REPO_ROOT) -> int:
    """Clear leftover coverage files in *data_dir* and require the pinned coverage."""
    pinned = coverage_pin_version(repo_root)
    found = lo_python_coverage_version(lo_python)
    if found != pinned:
        print(_coverage_install_hint(lo_python, pinned, found), file=sys.stderr, flush=True)
        return 1
    resolved = data_dir.expanduser().resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    # Only coverage data is ours to replace; a mistaken COVERAGE_DATA=. must
    # not wipe the checkout.
    for path in resolved.iterdir():
        if path.is_file() and path.name.startswith(".coverage"):
            path.unlink()
    return 0


def _run_coverage(args: list[str], *, data_file: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if data_file is not None:
        env["COVERAGE_FILE"] = str(data_file)
    return subprocess.run(
        [sys.executable, "-m", "coverage", *args],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )


def _combine(sources: list[Path], dest: Path) -> int:
    if dest.exists():
        dest.unlink()
    proc = _run_coverage(
        ["combine", "--keep", *[str(path) for path in sources]],
        data_file=dest,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        return proc.returncode
    return 0


def _report_total(data_file: Path) -> tuple[int, str]:
    proc = _run_coverage(["report", "--format=total"], data_file=data_file)
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        return proc.returncode, ""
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


def _missing_uno_label(missing: list[Path]) -> str:
    indexes = [path.name.removeprefix(".coverage.uno-") for path in missing]
    if len(indexes) == 1:
        return f"Unit only (UNO worker {indexes[0]} data missing)"
    joined = ", ".join(indexes)
    return f"Unit only (UNO workers {joined} data missing)"


def _source_label(*, have_unit: bool, have_uno: bool) -> str:
    if have_unit and have_uno:
        return "unit + UNO"
    if have_unit:
        return "unit only"
    return "UNO only"


def _write_report(data_file: Path, html_dir: Path, label: str) -> tuple[int, str]:
    html = _run_coverage(["html", "-d", str(html_dir), "--title", label], data_file=data_file)
    sys.stdout.write(html.stdout)
    sys.stderr.write(html.stderr)
    if html.returncode != 0:
        return html.returncode, ""

    report = _run_coverage(
        ["report", "--show-missing", "--skip-covered"],
        data_file=data_file,
    )
    sys.stdout.write(report.stdout)
    sys.stderr.write(report.stderr)
    if report.returncode != 0:
        return report.returncode, ""

    return _report_total(data_file)


def finish(
    data_dir: Path,
    *,
    workers: int,
    unit_rc: int,
    uno_rc: int,
    html_dir: Path = HTML_DIR,
) -> int:
    """Write the report from the sources that exist and return a non-zero status on failure."""
    resolved = data_dir.expanduser().resolve()
    html_dir = html_dir.expanduser().resolve()
    status = 0
    if unit_rc != 0:
        print(f"error: unit tests failed (exit {unit_rc})", file=sys.stderr, flush=True)
        status = unit_rc
    if uno_rc != 0:
        print(f"error: UNO tests failed (exit {uno_rc})", file=sys.stderr, flush=True)
        status = status or uno_rc

    # pytest-cov already combines xdist workers into .coverage.unit before exit.
    unit_file = resolved / UNIT_DATA_NAME
    have_unit = unit_file.is_file()
    unit_pct = ""
    if not have_unit:
        print(f"error: no unit coverage data under {resolved}", file=sys.stderr, flush=True)
        status = status or 1
    else:
        rc, unit_pct = _report_total(unit_file)
        if rc != 0:
            status = status or rc
        elif unit_pct:
            print(f"Coverage total (unit only): {unit_pct}%", flush=True)

    missing = _missing_uno_files(resolved, workers)
    if missing:
        print(
            "error: UNO worker coverage data missing:",
            file=sys.stderr,
            flush=True,
        )
        for path in missing:
            print(f"  missing {path}", file=sys.stderr, flush=True)
        status = status or 1

    uno_files = [
        path
        for idx in range(1, workers + 1)
        if (path := uno_coverage_data_path(resolved, idx)).is_file()
    ]
    have_uno = bool(uno_files) and not missing

    # A hung or crashed worker must not drop the unit HTML master already publishes.
    if missing:
        sources = [unit_file] if have_unit else []
        label = _missing_uno_label(missing)
    else:
        sources = ([unit_file] if have_unit else []) + uno_files
        label = _source_label(have_unit=have_unit, have_uno=have_uno)

    if not sources:
        return status or 1

    combined = resolved / COMBINED_DATA_NAME
    if len(sources) == 1:
        data_file = sources[0]
    else:
        if _combine(sources, combined) != 0:
            return status or 1
        data_file = combined

    rc, combined_pct = _write_report(data_file, html_dir, label)
    if rc != 0:
        return status or rc
    print(f"Coverage total ({label}): {combined_pct}%", flush=True)
    print(f"HTML report: {html_dir / 'index.html'}", flush=True)

    summary_lines = ["## Coverage totals", ""]
    if unit_pct and label != "unit only" and not missing:
        summary_lines.append(f"- Unit only: {unit_pct}%")
    summary_lines.append(f"- {label}: {combined_pct}%")
    _append_step_summary(summary_lines)
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Helpers for make coverage-all.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("pin")

    prepare_p = sub.add_parser("prepare")
    prepare_p.add_argument("--lo-python", required=True)
    prepare_p.add_argument("--data-dir", required=True, type=Path)

    finish_p = sub.add_parser("finish")
    finish_p.add_argument("--data-dir", required=True, type=Path)
    finish_p.add_argument("--workers", required=True, type=int)
    finish_p.add_argument("--unit-rc", required=True, type=int)
    finish_p.add_argument("--uno-rc", required=True, type=int)

    args = parser.parse_args(argv)
    if args.cmd == "pin":
        print(coverage_pin_version())
        return 0
    if args.cmd == "prepare":
        return prepare(args.lo_python, args.data_dir)
    return finish(
        args.data_dir,
        workers=args.workers,
        unit_rc=args.unit_rc,
        uno_rc=args.uno_rc,
    )


if __name__ == "__main__":
    raise SystemExit(main())
