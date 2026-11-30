#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the branch's selected UNO tests through isolated uno-probe.sh.

Used by ``make test-bot`` after incremental pytest. Collects files changed
relative to the merge-base with ``origin/master`` (committed, staged, unstaged,
and untracked) and selects matching ``tests/**/test_*_uno.py`` files via
``select_uno_files`` (direct UNO test edits, stem-matched UNO tests, UNO tests
naming changed modules, and transitive importers), excluding user-profile and
demo-only suites. Invokes ``UNO_PROBE`` (default
``~/Desktop/Python/wa-pipeline-scripts/uno-probe.sh``) once with every selected
file so LibreOffice starts only once. Skips (exit 0) when the probe is not
installed, when ``SKIP_UNO=1``, or when run in the main WriterAgent checkout.
Fails the process if the probe reports a test failure.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.test_incremental import (  # noqa: E402
    get_branch_changed_files,
    select_uno_files,
)

DEFAULT_PROBE = Path.home() / "Desktop/Python/wa-pipeline-scripts/uno-probe.sh"
MAIN_CHECKOUT = Path.home() / "Desktop/Python/writeragent"
# All-or-nothing cap so foundation modules (e.g. errors.py, uno_context.py) fall
# back to their direct UNO tests rather than running 80+ files in one local probe;
# CI runs the remaining importers.
UNO_MAX_EXPANDED_FILES = 40
# Minimum 600s matches uno-probe.sh's default; 25s/file prevents false 124
# timeouts on multi-file runs without letting a hung soffice run for 40m.
_PROBE_BASE_TIMEOUT = 600
_PROBE_SECONDS_PER_FILE = 25
# Per-test watchdog floor for local test-bot runs (uno-probe.sh defaults to 60s
# when unset); gives slow multi-case UNO tests headroom on a loaded machine.
# Deliberately looser than CI's 30s default, so slow tests still need @native_test(timeout=...).
_TEST_BOT_UNO_TEST_TIMEOUT_SEC = 120


def is_main_checkout(repo_root: Path, main: Path = MAIN_CHECKOUT) -> bool:
    """True when ``repo_root`` is the main WriterAgent checkout, not a worktree."""
    try:
        return repo_root.resolve() == main.resolve()
    except OSError:
        return False


def list_branch_uno_files(repo_root: Path) -> list[str]:
    """Return eligible UNO test files for this branch's changes."""
    changed = get_branch_changed_files(repo_root)
    expanded = select_uno_files(changed, repo_root, include_importers=True)
    if len(expanded) <= UNO_MAX_EXPANDED_FILES:
        return expanded
    direct = select_uno_files(changed, repo_root, include_importers=False)
    print(
        f"test-bot: {len(expanded)} UNO files exceed cap ({UNO_MAX_EXPANDED_FILES}); "
        f"running {len(direct)} direct UNO file(s) and leaving {len(expanded) - len(direct)} to CI",
        file=sys.stderr,
        flush=True,
    )
    return direct


def resolve_probe(env: dict[str, str] | None = None) -> Path:
    """Return the configured probe path, which may not exist."""
    environ = os.environ if env is None else env
    raw = environ.get("UNO_PROBE") or str(DEFAULT_PROBE)
    return Path(raw).expanduser()


def _probe_timeout_seconds(file_count: int) -> int:
    """Scale uno-probe.sh timeout with the number of UNO test files."""
    return max(_PROBE_BASE_TIMEOUT, file_count * _PROBE_SECONDS_PER_FILE)


def main(argv: list[str] | None = None, repo_root: Path = REPO_ROOT) -> int:
    """CLI entry point for ``make test-bot``'s isolated UNO step."""
    parser = argparse.ArgumentParser(description="Run the branch's selected UNO tests via uno-probe.sh.")
    parser.add_argument(
        "--print-files",
        action="store_true",
        help="Print selected UNO test paths, one per line, and exit without running them.",
    )
    args = parser.parse_args(argv)

    if os.environ.get("SKIP_UNO") == "1":
        print("test-bot: SKIP_UNO=1 — skipping isolated UNO tests", flush=True)
        return 0

    if is_main_checkout(repo_root):
        print(
            "test-bot: skipping isolated UNO tests in the main checkout; use a worktree",
            flush=True,
        )
        return 0

    files = list_branch_uno_files(repo_root)
    if args.print_files:
        for rel in files:
            print(rel, flush=True)
        return 0

    if not files:
        print(
            "test-bot: no matching UNO tests vs merge-base; skipping isolated UNO tests",
            flush=True,
        )
        return 0

    probe = resolve_probe()
    if not probe.is_file() or not os.access(probe, os.X_OK):
        print(
            f"test-bot: uno-probe.sh not found at {probe}; skipping isolated UNO tests",
            flush=True,
        )
        return 0

    user_timeout = os.environ.get("UNO_PROBE_TIMEOUT")
    if user_timeout:
        timeout_label = f"UNO_PROBE_TIMEOUT={user_timeout}s"
        timeout_args: list[str] = []
        timeout_sec_msg = f"{user_timeout}s"
    else:
        timeout_sec = _probe_timeout_seconds(len(files))
        timeout_label = f"timeout {timeout_sec}s"
        timeout_args = ["--timeout", str(timeout_sec)]
        timeout_sec_msg = f"{timeout_sec}s"

    print(
        f"test-bot: running {len(files)} UNO file(s) via {probe} ({timeout_label}): {', '.join(files)}",
        flush=True,
    )
    cmd = [str(probe), *timeout_args, *[str(repo_root / rel) for rel in files]]
    env = os.environ.copy()
    env.setdefault("WRITERAGENT_UNO_TEST_TIMEOUT", str(_TEST_BOT_UNO_TEST_TIMEOUT_SEC))
    proc = subprocess.run(cmd, cwd=repo_root, env=env, check=False)
    if proc.returncode != 0:
        if proc.returncode == 124:
            print(
                f"test-bot: UNO probe timed out after {timeout_sec_msg} (exit 124)",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(f"test-bot: UNO tests failed (exit {proc.returncode})", file=sys.stderr, flush=True)
        print("test-bot: UNO files in this run:", file=sys.stderr, flush=True)
        for rel in files:
            print(f"  {rel}", file=sys.stderr, flush=True)
        return int(proc.returncode) or 1
    print("test-bot: UNO tests passed", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
