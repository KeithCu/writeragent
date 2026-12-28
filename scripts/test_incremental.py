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
  ``test_<stem>_uno.py`` and ``test_<stem>_*_uno.py`` in ``--uno`` mode),
  skipping ``test_<stem>_<rest>`` when a longer prefix of ``<stem>_<rest>`` is
  an existing module stem (so e.g. ``test_tool_loop*.py`` stays with
  ``tool_loop.py``, not ``tool.py``). A package ``__init__.py`` matches only
  the exact package test (``test_<pkg>.py`` or ``test_<pkg>_uno.py``), not
  ``test_<pkg>_*`` submodules.
- Changed non-``test_`` helper ``.py`` modules under ``tests/`` (excluding
  ``__init__.py``, ``conftest.py``, ``tests/semgrep/``, and probe copies)
  select eligible test files that import or reference them (including
  ``plugin.tests.*``, relative imports, dotted string references, and
  transitive helper imports), plus tests under any subdirectory
  ``conftest.py`` that imports an affected helper in pytest mode. Helpers with
  no referencing tests select nothing extra (leaving broad verification to CI).
- Changed non-Python files (fixtures, prompts, YAML) select the test files whose
  text contains the file's name, unless the name is one many files share
  (``module.yaml``, ``README.md``...).
- Changed ``conftest.py`` selects only the non-UNO ``test_*.py`` files directly
  in that conftest's own folder, not subfolders. ``--uno`` selection ignores
  ``conftest.py`` because ``plugin/testing_runner.py`` does not load it.
- Non-test production module selection is limited to changed tests and
  name-matched tests; production importers are left to CI's full run.
- Exits with ``EXIT_FALLBACK_FULL`` (10) when uncommitted changes touch
  ``pyproject.toml``, ``Makefile``, or any helper under
  ``tests/`` imported (directly or transitively) by ``tests/conftest.py`` so
  the ``Makefile`` can fall back to the full target.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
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
        "test_sidebar_clicks_uno.py",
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


_DOTTED_TEST_REF_RE = re.compile(r"\b(?:plugin\.)?(tests(?:\.[A-Za-z_][A-Za-z0-9_]*)+)")


def _is_test_helper_file(rel: str) -> bool:
    """Return True if ``rel`` is a non-test Python helper module under ``tests/``."""
    if not rel.startswith("tests/") or not rel.endswith(".py"):
        return False
    if rel.startswith("tests/semgrep/") or rel.startswith(f"tests/{PROBE_DIR_PREFIX}"):
        return False
    name = Path(rel).name
    return (
        name not in {"__init__.py", "conftest.py"}
        and not name.startswith("test_")
        and not name.endswith("_uno.py")
    )


def _helper_rel_to_module(rel: str) -> str:
    """Convert ``tests/a/b.py`` to ``tests.a.b``."""
    return rel[:-3].replace("/", ".")


def _normalize_test_module(name: str) -> str:
    """Normalize ``plugin.tests.*`` module paths to ``tests.*``."""
    if name == "plugin.tests" or name.startswith("plugin.tests."):
        return name[len("plugin.") :]
    return name


def _matches_target_module(dotted: str, target_modules: frozenset[str]) -> bool:
    """True if ``dotted`` equals or sits beneath any module in ``target_modules``."""
    cand = dotted
    while True:
        if cand in target_modules:
            return True
        dot = cand.rfind(".")
        if dot == -1:
            return False
        cand = cand[:dot]


def _resolve_import_from_base(file_rel: str, node: ast.ImportFrom) -> str | None:
    """Return the normalized ``tests.*`` base module for an ``ImportFrom`` node."""
    if node.level > 0:
        parts = list(Path(file_rel).parent.parts)
        drop = node.level - 1
        if drop > len(parts):
            return None
        base_parts = parts[: len(parts) - drop]
        if node.module:
            base_parts.extend(node.module.split("."))
        base = ".".join(base_parts)
    else:
        if not node.module:
            return None
        base = _normalize_test_module(node.module)
    if base == "tests" or base.startswith("tests."):
        return base
    return None


def _text_references_modules(
    file_rel: str,
    text: str,
    target_modules: frozenset[str],
    stem_re: re.Pattern[str],
) -> bool:
    """True if Python source *text* imports or references any module in *target_modules*."""
    if not stem_re.search(text):
        return False
    try:
        tree = ast.parse(text, filename=file_rel)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = _normalize_test_module(alias.name)
                if _matches_target_module(name, target_modules):
                    return True
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_import_from_base(file_rel, node)
            if base is None:
                continue
            if _matches_target_module(base, target_modules):
                return True
            for alias in node.names:
                if alias.name != "*" and _matches_target_module(f"{base}.{alias.name}", target_modules):
                    return True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "tests." in node.value:
            for match in _DOTTED_TEST_REF_RE.finditer(node.value):
                if _matches_target_module(match.group(1), target_modules):
                    return True
    return False


def _file_references_modules(
    path: Path,
    file_rel: str,
    target_modules: frozenset[str],
    stem_re: re.Pattern[str],
) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _text_references_modules(file_rel, text, target_modules, stem_re)


def _stem_pattern(helper_rels: Iterable[str]) -> re.Pattern[str]:
    """Compile a word-boundary regex matching any helper module stem."""
    stems = sorted({Path(rel).stem for rel in helper_rels})
    return re.compile(r"\b(?:" + "|".join(re.escape(stem) for stem in stems) + r")\b")


def _collect_helper_texts(repo_root: Path) -> dict[str, str]:
    """Return ``{rel_path: source_text}`` for all helper ``.py`` files under ``tests/``."""
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return {}
    texts: dict[str, str] = {}
    for path in tests_dir.rglob("*.py"):
        if not path.is_file():
            continue
        rel = _normalize_rel_path(path.relative_to(repo_root).as_posix())
        if not _is_test_helper_file(rel):
            continue
        try:
            texts[rel] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return texts


def _expand_test_helpers(
    seed_helpers: Iterable[str],
    helper_texts: dict[str, str],
) -> set[str]:
    """Return the transitive closure of helper files under ``tests/`` depending on *seed_helpers*."""
    affected = set(seed_helpers)
    frontier = set(affected)
    while frontier:
        target_modules = frozenset(_helper_rel_to_module(rel) for rel in frontier)
        stem_re = _stem_pattern(frontier)
        nxt: set[str] = set()
        for rel, text in helper_texts.items():
            if rel in affected:
                continue
            if _text_references_modules(rel, text, target_modules, stem_re):
                nxt.add(rel)
        affected.update(nxt)
        frontier = nxt
    return affected


def find_full_fallback_trigger(
    changed: Iterable[str],
    repo_root: Path = REPO_ROOT,
) -> tuple[str, str] | None:
    """Return ``(reason, rel_path)`` if a change requires a full pytest run."""
    changed_helpers: list[str] = []
    for raw in changed:
        rel = _normalize_rel_path(raw)
        if not rel:
            continue
        if rel in _FULL_RUN_CONFIGS:
            return ("config", rel)
        if _is_test_helper_file(rel):
            changed_helpers.append(rel)

    root_conftest = repo_root / "tests" / "conftest.py"
    if changed_helpers and root_conftest.is_file():
        try:
            conftest_text = root_conftest.read_text(encoding="utf-8", errors="replace")
        except OSError:
            conftest_text = ""
        if conftest_text:
            helper_texts = _collect_helper_texts(repo_root)
            affected = _expand_test_helpers(changed_helpers, helper_texts)
            target_modules = frozenset(_helper_rel_to_module(rel) for rel in affected)
            if _text_references_modules(
                "tests/conftest.py",
                conftest_text,
                target_modules,
                _stem_pattern(affected),
            ):
                return ("conftest helper", ", ".join(changed_helpers))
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


_SKIP_MODULE_DIRS = frozenset({"build", "node_modules", "tests", "vendor", "__pycache__"})


def _collect_module_stems(repo_root: Path) -> frozenset[str]:
    """Return stems of all non-test, non-``__init__`` Python modules in the repo."""
    stems: set[str] = set()
    for root_name in ("plugin", "scripts", "compute_service"):
        base = repo_root / root_name
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            rel_dir = Path(dirpath).relative_to(repo_root).as_posix()
            dirnames[:] = [
                d
                for d in dirnames
                if not d.startswith(".")
                and d not in _SKIP_MODULE_DIRS
                and not (rel_dir == "plugin" and d == "lib")
            ]
            for filename in filenames:
                if filename.endswith(".py") and filename != "__init__.py":
                    stems.add(filename[:-3])
    return frozenset(stems)


def _module_stem(rel: str) -> tuple[str, bool] | None:
    """Return ``(stem, exact)`` for matching ``test_<stem>*.py`` files.

    Package ``__init__.py`` files return ``(parent_name, True)`` so they match
    only the exact ``test_<pkg>[_uno].py`` file, not domain-wide ``test_<pkg>_*.py``.
    """
    path = Path(rel)
    if path.suffix != ".py":
        return None
    if path.stem != "__init__":
        return (path.stem, False)
    parent_name = path.parent.name
    if not parent_name or parent_name == ".":
        return None
    return (parent_name, True)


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
    repo_root: Path, test_files: list[str], data_names: list[str]
) -> set[str]:
    """Return test files whose text contains any filename in ``data_names``."""
    if not data_names:
        return set()
    hits: set[str] = set()
    for test_rel in test_files:
        try:
            text = (repo_root / test_rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(name in text for name in data_names):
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
    """Return the most recent merge-base of HEAD across existing base refs.

    Picking the descendant merge-base avoids pulling in unrelated master changes
    when ``origin/master`` is stale relative to a newer local ``master`` that
    was merged into the branch. A later ref whose merge-base is ``HEAD`` itself
    does not replace an earlier base, so unpushed commits on local ``master``
    stay in the branch diff.
    """
    head = _git_stdout(repo_root, ["rev-parse", "HEAD"])
    best: str | None = None
    for ref in refs:
        if _git_stdout(repo_root, ["rev-parse", "--verify", ref]) is None:
            continue
        base = _git_stdout(repo_root, ["merge-base", "HEAD", ref])
        if not base:
            continue
        if best is None:
            best = base
            continue
        if base != head and _git_stdout(repo_root, ["merge-base", "--is-ancestor", best, base]) is not None:
            best = base
    return best


def get_branch_changed_files(repo_root: Path = REPO_ROOT) -> list[str]:
    """Return repo-relative paths changed on this branch plus uncommitted/untracked files.

    Uses ``git diff --diff-filter=ACMR`` against the most recent merge-base
    across ``origin/master`` and ``master`` (without letting a later ref's
    merge-base of ``HEAD`` replace an earlier base, and falling back to
    ``get_changed_files`` for uncommitted/untracked files only when neither ref
    exists) so branch diffs exclude later commits on the base ref and omit
    deleted paths. Files whose content already matches ``origin/master`` are
    dropped, so a squash-merged stacked parent is not counted as this branch.
    """
    paths: set[str] = set()
    base = merge_base(repo_root)
    if base is not None:
        paths.update(_git_z_paths(repo_root, ["diff", "-z", "--name-only", "--diff-filter=ACMR", base]))
        # A stacked parent that was squash-merged is not an ancestor of master, so the
        # merge-base diff still lists its files. Drop files whose content already
        # matches origin/master; they are not this branch's changes. The filter
        # works until master changes the same file again; merging or rebasing
        # onto master clears it.
        if paths and _git_stdout(repo_root, ["rev-parse", "--verify", "origin/master"]) is not None:
            paths &= set(_git_z_paths(repo_root, ["diff", "-z", "--name-only", "origin/master"]))
        paths.update(_git_z_paths(repo_root, ["ls-files", "-z", "--others", "--exclude-standard"]))
    else:
        paths.update(get_changed_files(repo_root))
    return sorted(paths)


def _claimed_by_longer_stem(test_stem: str, stem: str, existing_stems: frozenset[str]) -> bool:
    """True if ``test_stem`` (starting with ``<stem>_``) belongs to a longer existing module stem."""
    idx = len(stem)
    while True:
        nxt = test_stem.find("_", idx + 1)
        cand = test_stem if nxt == -1 else test_stem[:nxt]
        if cand in existing_stems:
            return True
        if nxt == -1:
            return False
        idx = nxt


def _matches_stem(
    test_name: str,
    stem: str,
    exact: bool,
    suffix: str,
    existing_stems: frozenset[str],
) -> bool:
    if test_name == f"test_{stem}{suffix}":
        return True
    if exact or not (test_name.startswith(f"test_{stem}_") and test_name.endswith(suffix)):
        return False
    test_stem = test_name[len("test_") : -len(suffix)]
    return not _claimed_by_longer_stem(test_stem, stem, existing_stems)


def _stem_matches(
    rels: Iterable[str],
    by_name: dict[str, list[str]],
    suffix: str,
    existing_stems: frozenset[str],
) -> set[str]:
    hits: set[str] = set()
    for rel in rels:
        parsed = _module_stem(rel)
        if parsed is None:
            continue
        stem, exact = parsed
        for test_name, test_rels in by_name.items():
            if _matches_stem(test_name, stem, exact, suffix, existing_stems):
                hits.update(test_rels)
    return hits


def _select_test_files(
    changed: Iterable[str],
    repo_root: Path,
    all_test_files: list[str],
    is_eligible: Callable[[str], bool],
    suffix: str,
    *,
    include_conftest_users: bool = False,
) -> list[str]:
    """Map changed files to sorted, existing test files."""
    by_name: dict[str, list[str]] = {}
    for test_rel in all_test_files:
        by_name.setdefault(Path(test_rel).name, []).append(test_rel)

    selected: set[str] = set()
    changed_non_test_py: list[str] = []
    changed_data_names: list[str] = []
    changed_helpers: list[str] = []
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
            elif _is_test_helper_file(rel):
                changed_helpers.append(rel)
            elif include_conftest_users and Path(rel).name == "conftest.py":
                # A changed nested conftest selects only the non-UNO test files
                # directly in its own folder. pytest applies that conftest to the
                # subtree; CI's full suite covers those nested tests.
                # plugin/testing_runner.py does not load conftest.py
                # (plugin/testing_runner.py:3, no pytest dependency), so a
                # conftest change cannot affect UNO tests.
                parent = Path(rel).parent
                selected.update(t for t in all_test_files if Path(t).parent == parent)
            continue
        changed_non_test_py.append(rel)

    if changed_data_names:
        selected.update(_files_naming_data(repo_root, all_test_files, changed_data_names))
    if changed_non_test_py:
        existing_stems = _collect_module_stems(repo_root)
        selected.update(_stem_matches(changed_non_test_py, by_name, suffix, existing_stems))
    if changed_helpers:
        helper_texts = _collect_helper_texts(repo_root)
        affected_helpers = _expand_test_helpers(changed_helpers, helper_texts)
        target_modules = frozenset(_helper_rel_to_module(rel) for rel in affected_helpers)
        stem_re = _stem_pattern(affected_helpers)
        for test_rel in all_test_files:
            if test_rel in selected:
                continue
            if _file_references_modules(repo_root / test_rel, test_rel, target_modules, stem_re):
                selected.add(test_rel)
        if include_conftest_users:
            tests_dir = repo_root / "tests"
            for conftest_path in tests_dir.rglob("conftest.py"):
                conftest_rel = _normalize_rel_path(conftest_path.relative_to(repo_root).as_posix())
                if conftest_rel == "tests/conftest.py":
                    continue
                if _file_references_modules(conftest_path, conftest_rel, target_modules, stem_re):
                    prefix = f"{Path(conftest_rel).parent.as_posix()}/"
                    for test_rel in all_test_files:
                        if test_rel.startswith(prefix):
                            selected.add(test_rel)

    return sorted(selected)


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
        ".py",
        include_conftest_users=True,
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
        "_uno.py",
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
    # pyproject.toml/Makefile or conftest-helper change does not force full
    # runs on later commits.
    fallback = find_full_fallback_trigger(uncommitted, repo_root=repo_root)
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
    # pytest exits 5 when nothing ran, which is normal when every selected test is nightly.
    if proc.returncode == 5:
        print(
            f"test-bot: no selected {label} tests ran (deselected by tier, or none collected)",
            file=status_stream,
            flush=True,
        )
        return 0
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
