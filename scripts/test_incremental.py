#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run pytest or UNO tests incrementally on changed test files and module-matched tests.

Used by ``make test-bot``, ``make test-uno``, and ``make test`` to scope pytest (or ``--uno`` for
``testing_runner.py``) to branch changes relative to ``origin/master`` (falling back to
``master``, then uncommitted changes) plus staged, unstaged, and untracked files:
- Changed ``test_*.py`` files under ``tests/`` (excluding ``*_uno.py`` in pytest
  mode; selecting only ``test_*_uno.py`` in ``--uno`` mode) run directly.
- Changed non-test ``.py`` modules (e.g. ``plugin/a/b/foo.py``) map by filename
  stem to ``tests/**/test_<stem>.py`` and ``tests/**/test_<stem>_*.py`` (or
  ``test_<stem>_uno.py`` and ``test_<stem>_*_uno.py`` in ``--uno`` mode).
  A package ``__init__.py`` matches only the exact package test
  (``test_<pkg>.py`` or ``test_<pkg>_uno.py``), not ``test_<pkg>_*`` submodules.
- Changed non-Python files (fixtures, prompts, YAML) select the test files whose
  text contains the file's name, unless the name is one many files share
  (``module.yaml``, ``README.md``...).
- Exits with ``EXIT_FALLBACK_FULL`` (10) when uncommitted changes touch
  ``pyproject.toml``, ``Makefile``, any ``conftest.py``, or any shared test
  helper under ``tests/`` so the ``Makefile`` can fall back to the full target.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugin.testing_runner import PROBE_DIR_PREFIX  # noqa: E402
from scripts.typecheck_incremental import (  # noqa: E402
    EXIT_FALLBACK_FULL,
    _git_z_paths,
    _normalize_rel_path,
    get_changed_files,
)

_BASE_REFS = ("origin/master", "master")

_FULL_RUN_CONFIGS = frozenset({"pyproject.toml", "Makefile"})
# Keep in sync with _USER_PROFILE_ONLY_UNO | _DEMO_ONLY_UNO in plugin/testing_runner.py:
# make test-uno skips these without --user-profile / WRITERAGENT_DEMO=1, so passing
# them as FILTER would trigger a discovery miss failure.
_EXCLUDED_UNO_FILES = frozenset(
    {
        "test_mock_llm_sidebar_uno.py",
        "test_mock_llm_peer_sidebar_uno.py",
        "test_demo_video_uno.py",
    }
)


def _is_eligible_pytest_file(rel: str) -> bool:
    """Return True if ``rel`` is a non-UNO pytest file under ``tests/``."""
    if not rel.startswith("tests/") or not rel.endswith(".py"):
        return False
    if rel.startswith("tests/semgrep/"):
        return False
    name = Path(rel).name
    return name.startswith("test_") and not name.endswith("_uno.py")


def _is_eligible_uno_file(rel: str) -> bool:
    """Return True if ``rel`` is a standard UNO test file under ``tests/``."""
    if not rel.startswith("tests/") or not rel.endswith(".py"):
        return False
    # uno-probe.sh copies throwaway probes into tests/_wa_probe_<tag>/ during a run
    # and refuses to run them directly (uno-probe.sh:71-72); selecting a sibling
    # probe's untracked copy would make test-bot exit 2.
    if rel.startswith("tests/semgrep/") or rel.startswith(f"tests/{PROBE_DIR_PREFIX}"):
        return False
    name = Path(rel).name
    if name in _EXCLUDED_UNO_FILES:
        return False
    return name.startswith("test_") and name.endswith("_uno.py")


def find_full_fallback_trigger(changed: Iterable[str]) -> tuple[str, str] | None:
    """Return ``(reason, rel_path)`` if a change requires a full pytest run."""
    for raw in changed:
        rel = _normalize_rel_path(raw)
        if not rel:
            continue
        if rel in _FULL_RUN_CONFIGS:
            return ("config", rel)
        name = Path(rel).name
        if name == "conftest.py":
            return ("conftest", rel)
        if (
            rel.startswith("tests/")
            and rel.endswith(".py")
            and not rel.startswith("tests/semgrep/")
            and name != "__init__.py"
            and not name.startswith("test_")
            and not name.endswith("_uno.py")
        ):
            return ("shared test helper", rel)
    return None


def _collect_test_files(
    repo_root: Path, pattern: str, is_eligible: Callable[[str], bool]
) -> list[str]:
    """Return sorted repo-relative paths of eligible test files under ``tests/``."""
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return []
    found: list[str] = []
    for path in tests_dir.rglob(pattern):
        if not path.is_file():
            continue
        rel = _normalize_rel_path(path.relative_to(repo_root).as_posix())
        if is_eligible(rel):
            found.append(rel)
    return sorted(found)


def _collect_pytest_files(repo_root: Path) -> list[str]:
    """Return sorted repo-relative paths of all non-UNO pytest files under ``tests/``."""
    return _collect_test_files(repo_root, "test_*.py", _is_eligible_pytest_file)


def _collect_uno_files(repo_root: Path) -> list[str]:
    """Return sorted repo-relative paths of all standard UNO test files under ``tests/``."""
    return _collect_test_files(repo_root, "test_*_uno.py", _is_eligible_uno_file)


def _module_stem(rel: str) -> str | None:
    """Return the module name stem used to match ``test_<stem>.py`` files."""
    path = Path(rel)
    if path.suffix != ".py":
        return None
    if path.stem != "__init__":
        return path.stem
    parent_name = path.parent.name
    if not parent_name or parent_name == ".":
        return None
    return parent_name


# Non-Python file names too common to say which tests read them.
_GENERIC_DATA_NAMES = frozenset(
    {
        "README.md",
        "AGENTS.md",
        "module.yaml",
        "plugin.yaml",
        "__init__.py",
        "uv.lock",
        ".gitignore",
    }
)


def _files_naming_data(
    repo_root: Path, test_files: list[str], data_names: Iterable[str]
) -> set[str]:
    """Return test files whose text contains any filename in ``data_names``."""
    names = list(data_names)
    if not names:
        return set()
    hits: set[str] = set()
    for test_rel in test_files:
        try:
            text = (repo_root / test_rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(name in text for name in names):
            hits.add(test_rel)
    return hits


def _git_stdout(repo_root: Path, args: list[str]) -> str | None:
    """Return stripped git stdout, or None if the command failed."""
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def merge_base(repo_root: Path, refs: tuple[str, ...] = _BASE_REFS) -> str | None:
    """Return the merge-base of HEAD and the first existing base ref."""
    for ref in refs:
        if _git_stdout(repo_root, ["rev-parse", "--verify", ref]) is None:
            continue
        base = _git_stdout(repo_root, ["merge-base", "HEAD", ref])
        if base:
            return base
    return None


def get_branch_changed_files(repo_root: Path = REPO_ROOT) -> list[str]:
    """Return repo-relative paths changed on this branch plus uncommitted/untracked files.

    Uses ``git diff --diff-filter=ACMR`` against the merge-base with
    ``origin/master`` (falling back to ``master``, then to ``get_changed_files``
    for uncommitted/untracked files only) so branch diffs exclude later commits on
    the base ref and omit deleted paths.
    """
    paths: set[str] = set()
    base = merge_base(repo_root)
    if base is not None:
        paths.update(_git_z_paths(repo_root, ["diff", "-z", "--name-only", "--diff-filter=ACMR", base]))
        paths.update(_git_z_paths(repo_root, ["ls-files", "-z", "--others", "--exclude-standard"]))
    else:
        paths.update(get_changed_files(repo_root))
    return sorted(paths)


def _stem_matches(
    rels: Iterable[str],
    by_name: dict[str, list[str]],
    matches_stem: Callable[[str, str, bool], bool],
) -> set[str]:
    hits: set[str] = set()
    for rel in rels:
        stem = _module_stem(rel)
        if not stem:
            continue
        # Package __init__.py matches only exact test_<pkg>[_uno].py so editing
        # a package init does not pull in every test_<pkg>_*.py in the domain.
        exact = Path(rel).stem == "__init__"
        for test_name, test_rels in by_name.items():
            if matches_stem(test_name, stem, exact):
                hits.update(test_rels)
    return hits


def _select_test_files(
    changed: Iterable[str],
    repo_root: Path,
    all_test_files: list[str],
    is_eligible: Callable[[str], bool],
    matches_stem: Callable[[str, str, bool], bool],
) -> list[str]:
    """Map changed files to sorted, existing test files."""
    by_name: dict[str, list[str]] = {}
    for test_rel in all_test_files:
        by_name.setdefault(Path(test_rel).name, []).append(test_rel)

    selected: set[str] = set()
    changed_non_test_py: list[str] = []
    changed_data_names: list[str] = []
    for raw in changed:
        rel = _normalize_rel_path(raw)
        if not rel or not (repo_root / rel).is_file():
            continue
        if not rel.endswith(".py"):
            name = Path(rel).name
            if name not in _GENERIC_DATA_NAMES:
                changed_data_names.append(name)
            continue
        if rel.startswith("tests/"):
            if is_eligible(rel):
                selected.add(rel)
            continue
        changed_non_test_py.append(rel)

    if changed_data_names:
        selected.update(_files_naming_data(repo_root, all_test_files, changed_data_names))
    if changed_non_test_py:
        selected.update(_stem_matches(changed_non_test_py, by_name, matches_stem))

    return sorted(selected)


def _matches_pytest_stem(test_name: str, stem: str, exact: bool = False) -> bool:
    if test_name == f"test_{stem}.py":
        return True
    return not exact and test_name.startswith(f"test_{stem}_")


def _matches_uno_stem(test_name: str, stem: str, exact: bool = False) -> bool:
    if test_name == f"test_{stem}_uno.py":
        return True
    return not exact and test_name.startswith(f"test_{stem}_") and test_name.endswith("_uno.py")


def select_pytest_files(
    changed: Iterable[str],
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Map changed files to sorted, existing non-UNO pytest files."""
    return _select_test_files(
        changed,
        repo_root,
        _collect_pytest_files(repo_root),
        _is_eligible_pytest_file,
        _matches_pytest_stem,
    )


def select_uno_files(
    changed: Iterable[str],
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Map changed files to sorted, existing standard UNO test files."""
    return _select_test_files(
        changed,
        repo_root,
        _collect_uno_files(repo_root),
        _is_eligible_uno_file,
        _matches_uno_stem,
    )


def main(argv: list[str] | None = None, repo_root: Path = REPO_ROOT) -> int:
    """CLI entry point for incremental pytest or UNO test selection."""
    parser = argparse.ArgumentParser(description="Run pytest or UNO tests incrementally on changed files/modules.")
    parser.add_argument("--uno", action="store_true", help="Select *_uno.py tests instead of unit pytest tests.")
    parser.add_argument(
        "--print-filter",
        action="store_true",
        help="Print space-separated selected files to stdout instead of running a command.",
    )
    parser.add_argument("cmd", nargs=argparse.REMAINDER, help="Base command after '--'")
    args = parser.parse_args(argv)

    base_cmd = list(args.cmd)
    if base_cmd and base_cmd[0] == "--":
        base_cmd = base_cmd[1:]
    if not args.print_filter and not base_cmd:
        print("test-bot: missing base command after '--'", file=sys.stderr)
        return 2

    label = "UNO" if args.uno else "pytest"
    status_stream = sys.stderr if args.print_filter else sys.stdout

    uncommitted = get_changed_files(repo_root)
    changed = get_branch_changed_files(repo_root)
    if not changed and not uncommitted:
        print(f"test-bot: no changed files — nothing to test ({label})", file=status_stream, flush=True)
        return 0

    # Check only uncommitted changes for full-suite triggers so a committed
    # conftest/Makefile change does not force full runs on later commits.
    fallback = find_full_fallback_trigger(uncommitted)
    if fallback is not None:
        reason, rel = fallback
        print(
            f"test-bot: {reason} changed ({rel}) — falling back to full {label}",
            file=status_stream,
            flush=True,
        )
        return EXIT_FALLBACK_FULL

    selector = select_uno_files if args.uno else select_pytest_files
    selected = selector(changed, repo_root)
    if not selected:
        print(f"test-bot: no matching {label} files — nothing to test", file=status_stream, flush=True)
        return 0

    print(
        f"test-bot: running {label} on {len(selected)} file(s): {', '.join(selected)}",
        file=status_stream,
        flush=True,
    )
    if args.print_filter:
        print(" ".join(selected), flush=True)
        return 0

    proc = subprocess.run([*base_cmd, *selected], cwd=repo_root, check=False)
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
