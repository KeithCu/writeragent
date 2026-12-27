#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the branch's selected UNO tests through isolated uno-probe.sh.

Used by ``make test-bot`` after incremental pytest. Collects files changed
relative to the merge-base with ``origin/master`` (committed, staged, unstaged,
and untracked) and selects matching ``tests/**/test_*_uno.py`` files via
``select_uno_files`` (direct UNO test edits, stem-matched UNO tests, and
UNO tests using changed helpers under ``tests/``),
excluding user-profile and demo-only suites. Defaults to the ``pr`` tier
(override with ``--tier`` or ``WRITERAGENT_UNO_TIER``), skipping files outside
that tier before launching LibreOffice and passing ``WRITERAGENT_UNO_TIER`` to
``plugin.testing_runner`` through the probe environment (``uno-probe.sh`` does
not accept ``--tier``). Invokes ``UNO_PROBE`` (default
``~/Desktop/Python/wa-pipeline-scripts/uno-probe.sh``) in one process when 6 or
fewer UNO files are selected, or packs them across ``UNO_DEFAULT_WORKERS`` (3)
parallel ``UNO_PROBE`` workers using the checked-in suite durations when more
than 6 files are selected. Skips (exit 0) when the probe is not installed, when
``SKIP_UNO=1``, or when run in the main WriterAgent checkout. Fails the process
if any worker reports a test failure.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugin.testing_runner import uno_file_in_tier  # noqa: E402
from scripts.test_incremental import (  # noqa: E402
    get_branch_changed_files,
    select_uno_files,
)
from scripts.uno_parallel import (  # noqa: E402
    WorkerSpec,
    report_worker_results,
    run_workers,
    uno_worker_chunks,
)

DEFAULT_PROBE = Path.home() / "Desktop/Python/wa-pipeline-scripts/uno-probe.sh"
MAIN_CHECKOUT = Path.home() / "Desktop/Python/writeragent"
DEFAULT_TIER = "pr"
_VALID_TIERS = ("all", "pr", "nightly")
# Minimum 900s gives multi-file local test-bot runs headroom without waiting for
# hung soffice processes forever; 25s/file still scales larger chunks upward.
_PROBE_BASE_TIMEOUT = 900
_PROBE_SECONDS_PER_FILE = 25
# Per-test watchdog floor for local test-bot runs (uno-probe.sh defaults to 60s
# when unset); gives slow multi-case UNO tests headroom on a loaded machine.
# Deliberately looser than CI's 30s default, so slow tests still need @native_test(timeout=...).
_TEST_BOT_UNO_TEST_TIMEOUT_SEC = 240


def is_main_checkout(repo_root: Path, main: Path = MAIN_CHECKOUT) -> bool:
    """True when ``repo_root`` is the main WriterAgent checkout, not a worktree."""
    try:
        return repo_root.resolve() == main.resolve()
    except OSError:
        return False


def list_branch_uno_files(repo_root: Path) -> list[str]:
    """Return eligible UNO test files for this branch's changes."""
    return select_uno_files(get_branch_changed_files(repo_root), repo_root)


def resolve_probe(env: dict[str, str] | None = None) -> Path:
    """Return the configured probe path, which may not exist."""
    environ = os.environ if env is None else env
    raw = environ.get("UNO_PROBE") or str(DEFAULT_PROBE)
    return Path(raw).expanduser()


def _probe_timeout_seconds(file_count: int) -> int:
    """Scale uno-probe.sh timeout with the number of UNO test files."""
    return max(_PROBE_BASE_TIMEOUT, file_count * _PROBE_SECONDS_PER_FILE)


def _probe_timeout_for(file_count: int, user_timeout: str | None) -> tuple[list[str], str]:
    """Return ``(cli_args, duration_label)`` for one uno-probe invocation."""
    if user_timeout:
        return [], f"{user_timeout}s"
    timeout_sec = _probe_timeout_seconds(file_count)
    return ["--timeout", str(timeout_sec)], f"{timeout_sec}s"


def _resolve_tier(cli_tier: str | None, parser: argparse.ArgumentParser) -> str:
    """Resolve the UNO tier from ``--tier``, ``WRITERAGENT_UNO_TIER``, or ``pr``."""
    if cli_tier is not None:
        return cli_tier
    raw = os.environ.get("WRITERAGENT_UNO_TIER", "").strip()
    if not raw:
        return DEFAULT_TIER
    if raw not in _VALID_TIERS:
        parser.error(f"invalid WRITERAGENT_UNO_TIER {raw!r} (expected {', '.join(_VALID_TIERS)})")
    return raw


def main(argv: list[str] | None = None, repo_root: Path = REPO_ROOT) -> int:
    """CLI entry point for ``make test-bot``'s isolated UNO step."""
    parser = argparse.ArgumentParser(description="Run the branch's selected UNO tests via uno-probe.sh.")
    parser.add_argument(
        "--print-files",
        action="store_true",
        help="Print selected UNO test paths, one per line, and exit without running them.",
    )
    parser.add_argument(
        "--tier",
        choices=_VALID_TIERS,
        default=None,
        help="UNO test tier to run (default: WRITERAGENT_UNO_TIER env var or pr).",
    )
    args = parser.parse_args(argv)
    tier = _resolve_tier(args.tier, parser)

    if os.environ.get("SKIP_UNO") == "1":
        print("test-bot: SKIP_UNO=1 — skipping isolated UNO tests", flush=True)
        return 0

    if is_main_checkout(repo_root):
        print(
            "test-bot: skipping isolated UNO tests in the main checkout; use a worktree",
            flush=True,
        )
        return 0

    selected = list_branch_uno_files(repo_root)
    files = [rel for rel in selected if uno_file_in_tier(str(repo_root), rel, tier)]
    skipped = [rel for rel in selected if rel not in files]
    if args.print_files:
        for rel in files:
            print(rel, flush=True)
        return 0

    if skipped:
        print(
            f"test-bot: skipping {len(skipped)} UNO test file(s) outside tier={tier}: {', '.join(skipped)}",
            flush=True,
        )

    if not files:
        print(
            f"test-bot: no matching UNO tests vs merge-base for tier={tier}; skipping isolated UNO tests",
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
    env = os.environ.copy()
    env.setdefault("WRITERAGENT_UNO_TEST_TIMEOUT", str(_TEST_BOT_UNO_TEST_TIMEOUT_SEC))
    env["WRITERAGENT_UNO_TIER"] = tier

    chunks = uno_worker_chunks(files)
    specs: list[WorkerSpec] = []
    for idx, chunk in enumerate(chunks, start=1):
        timeout_args, timeout_sec_msg = _probe_timeout_for(len(chunk), user_timeout)
        cmd = [str(probe), *timeout_args, *[str(repo_root / rel) for rel in chunk]]
        specs.append(
            WorkerSpec(
                index=idx,
                files=chunk,
                cmd=cmd,
                env=env.copy(),
                cwd=repo_root,
                timeout_label=timeout_sec_msg,
            )
        )
    results, log_dir = run_workers(specs, label="test-bot")
    return report_worker_results(results, label="test-bot", log_dir=log_dir)


if __name__ == "__main__":
    raise SystemExit(main())
