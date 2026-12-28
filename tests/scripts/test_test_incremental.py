# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/test_incremental.py."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts import test_incremental as tst
from scripts.typecheck_incremental import EXIT_FALLBACK_FULL
from tests.scripts.script_test_support import git


def _touch(root: Path, rel: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x = 1\n", encoding="utf-8")


def _init_repo(root: Path) -> None:
    _touch(root, "plugin/base.py")
    _touch(root, "tests/test_base.py")
    git(root, "init", "-b", "master")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.com")
    git(root, "add", ".")
    git(root, "commit", "-m", "base")


@pytest.mark.parametrize(
    ("changed_path", "expected_reason"),
    [
        ("pyproject.toml", "config"),
        ("Makefile", "config"),
    ],
)
def test_find_full_fallback_trigger_matches_config(
    changed_path: str, expected_reason: str
) -> None:
    hit = tst.find_full_fallback_trigger([changed_path])
    assert hit == (expected_reason, changed_path)


def test_find_full_fallback_trigger_ignores_normal_tests_helpers_uno_and_semgrep() -> None:
    assert (
        tst.find_full_fallback_trigger(
            [
                "plugin/a/foo.py",
                "tests/a/test_foo.py",
                "tests/a/test_foo_uno.py",
                "tests/__init__.py",
                "tests/semgrep/uno_thread_safety.ok.py",
                "tests/uno_fakes.py",
                "tests/framework/stream_test_helpers.py",
                "tests/edit_checks/writer_actions.py",
                "README.md",
            ]
        )
        is None
    )


def test_select_pytest_files_maps_modules_and_excludes_uno(tmp_path: Path) -> None:
    for rel in (
        "plugin/a/b/foo.py",
        "plugin/pkg/__init__.py",
        "tests/a/test_foo.py",
        "tests/a/test_foo_edge.py",
        "tests/a/test_foo_uno.py",
        "tests/a/test_foobar.py",
        "tests/pkg/test_pkg.py",
        "tests/other/test_direct.py",
        "tests/other/test_direct_uno.py",
    ):
        _touch(tmp_path, rel)

    selected = tst.select_pytest_files(
        [
            "plugin/a/b/foo.py",
            "plugin/pkg/__init__.py",
            "tests/other/test_direct.py",
            "tests/other/test_direct_uno.py",
            "tests/other/test_deleted.py",
            "README.md",
        ],
        repo_root=tmp_path,
    )
    assert selected == [
        "tests/a/test_foo.py",
        "tests/a/test_foo_edge.py",
        "tests/other/test_direct.py",
        "tests/pkg/test_pkg.py",
    ]


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_select_narrow_ignores_module_importers_and_package_wildcards(tmp_path: Path) -> None:
    _write(tmp_path, "plugin/draw/__init__.py", "from plugin.draw import shapes\n")
    _write(tmp_path, "plugin/draw/shapes.py", "def add():\n    return 1\n")
    _write(tmp_path, "plugin/draw/placeholders.py", "from plugin.draw.shapes import add\n")
    _write(tmp_path, "plugin/calc/__init__.py", "x = 1\n")
    _write(tmp_path, "plugin/writer/__init__.py", "x = 1\n")
    _write(tmp_path, "plugin/framework/tool.py", "x = 1\n")
    _write(tmp_path, "plugin/chatbot/tool_loop.py", "x = 1\n")

    _write(tmp_path, "tests/draw/test_shapes.py", "import plugin.draw.shapes\n")
    _write(tmp_path, "tests/draw/test_shapes_uno.py", "import plugin.draw.shapes\n")
    _write(tmp_path, "tests/draw/test_draw_shapes_extra.py", "from plugin.draw.shapes import add\n")
    _write(tmp_path, "tests/draw/test_draw_tables.py", "import plugin.draw.tables\n")
    _write(tmp_path, "tests/draw/test_draw_uno.py", "from plugin.draw.shapes import add\n")
    _write(tmp_path, "tests/draw/test_draw_forms_uno.py", "from plugin.draw.shapes import add\n")
    _write(tmp_path, "tests/draw/test_placeholders.py", "import plugin.draw.placeholders\n")
    _write(tmp_path, "tests/draw/test_placeholders_uno.py", "import plugin.draw.placeholders\n")
    _write(tmp_path, "tests/framework/test_tool.py", 'PATCH = "plugin.draw.shapes.add"\n')
    _write(tmp_path, "tests/framework/test_tool_extra.py", "x = 1\n")
    _write(tmp_path, "tests/chatbot/test_tool_loop.py", "x = 1\n")
    _write(tmp_path, "tests/chatbot/test_tool_loop_actions.py", "x = 1\n")
    _write(tmp_path, "tests/chatbot/test_tool_loop_uno.py", "x = 1\n")
    _write(tmp_path, "tests/calc/test_calc_utils.py", "import plugin.calc.utils\n")
    _write(tmp_path, "tests/calc/test_calc_uno.py", "import plugin.calc.cells\n")
    _write(tmp_path, "tests/calc/test_calc_analysis_uno.py", "import plugin.calc.analysis\n")
    _write(tmp_path, "tests/writer/test_writer_module_registration.py", "import plugin.writer\n")
    _write(tmp_path, "tests/notebook/test_writer_importer_uno.py", "import plugin.writer.search\n")

    assert tst.select_pytest_files(["plugin/draw/shapes.py"], repo_root=tmp_path) == [
        "tests/draw/test_shapes.py",
    ]
    assert tst.select_uno_files(["plugin/draw/shapes.py"], repo_root=tmp_path) == [
        "tests/draw/test_shapes_uno.py",
    ]
    # Prefix matches claimed by a longer existing module stem stay with that module.
    assert tst.select_pytest_files(["plugin/framework/tool.py"], repo_root=tmp_path) == [
        "tests/framework/test_tool.py",
        "tests/framework/test_tool_extra.py",
    ]
    assert tst.select_uno_files(["plugin/framework/tool.py"], repo_root=tmp_path) == []
    # Package __init__.py selects only exact test_<pkg>[_uno].py, not domain-wide test_<pkg>_*.py.
    assert tst.select_pytest_files(["plugin/draw/__init__.py"], repo_root=tmp_path) == []
    assert tst.select_uno_files(["plugin/draw/__init__.py"], repo_root=tmp_path) == [
        "tests/draw/test_draw_uno.py",
    ]
    assert tst.select_pytest_files(["plugin/calc/__init__.py"], repo_root=tmp_path) == []
    assert tst.select_uno_files(["plugin/calc/__init__.py"], repo_root=tmp_path) == [
        "tests/calc/test_calc_uno.py",
    ]
    assert tst.select_pytest_files(["plugin/writer/__init__.py"], repo_root=tmp_path) == []
    assert tst.select_uno_files(["plugin/writer/__init__.py"], repo_root=tmp_path) == []


def test_select_pytest_files_maps_data_files_by_name(tmp_path: Path) -> None:
    _write(tmp_path, "plugin/writer/prompts/summary_prompt.md", "prompt\n")
    _write(tmp_path, "plugin/writer/module.yaml", "x: 1\n")
    _write(tmp_path, "tests/w/test_reads_prompt.py", 'NAME = "summary_prompt.md"\n')
    _write(tmp_path, "tests/w/test_reads_yaml.py", 'NAME = "module.yaml"\n')
    _write(tmp_path, "tests/w/test_unrelated.py", "x = 1\n")

    selected = tst.select_pytest_files(
        ["plugin/writer/prompts/summary_prompt.md", "plugin/writer/module.yaml"], repo_root=tmp_path
    )
    assert selected == ["tests/w/test_reads_prompt.py"]


def test_main_exits_zero_when_no_changed_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)

    rc = tst.main(["--", sys.executable, "-c", "raise SystemExit(9)"], repo_root=tmp_path)
    assert rc == 0
    assert "no changed files" in capsys.readouterr().out


def test_main_exits_zero_when_nothing_maps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    _touch(tmp_path, "plugin/untested_mod.py")
    _touch(tmp_path, "tests/test_only_uno.py")

    rc = tst.main(["--", sys.executable, "-c", "raise SystemExit(9)"], repo_root=tmp_path)
    assert rc == 0
    assert "no matching pytest files" in capsys.readouterr().out


def test_conftest_change_selects_only_pytest_files_directly_beside_it(tmp_path: Path) -> None:
    for rel in (
        "tests/conftest.py",
        "tests/test_root.py",
        "tests/test_root_uno.py",
        "tests/writer/conftest.py",
        "tests/writer/test_writer.py",
        "tests/writer/test_writer_uno.py",
        "tests/writer/math/test_math.py",
    ):
        _touch(tmp_path, rel)

    assert tst.find_full_fallback_trigger(["tests/conftest.py"], repo_root=tmp_path) is None
    assert tst.find_full_fallback_trigger(["tests/writer/conftest.py"], repo_root=tmp_path) is None
    assert tst.select_pytest_files(["tests/conftest.py"], repo_root=tmp_path) == ["tests/test_root.py"]
    assert tst.select_pytest_files(["tests/writer/conftest.py"], repo_root=tmp_path) == [
        "tests/writer/test_writer.py"
    ]
    assert tst.select_uno_files(["tests/conftest.py"], repo_root=tmp_path) == []
    assert tst.select_uno_files(["tests/writer/conftest.py"], repo_root=tmp_path) == []


def test_main_returns_fallback_code_on_makefile_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    _touch(tmp_path, "Makefile")

    rc = tst.main(["--", sys.executable, "-c", "raise SystemExit(9)"], repo_root=tmp_path)
    assert rc == EXIT_FALLBACK_FULL
    assert "falling back to full pytest" in capsys.readouterr().out


def test_main_runs_pytest_command_on_selected_files_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    _touch(tmp_path, "plugin/alpha.py")
    _touch(tmp_path, "tests/test_alpha.py")
    _touch(tmp_path, "tests/test_alpha_extra.py")
    _touch(tmp_path, "tests/test_alpha_uno.py")
    git(tmp_path, "add", "plugin/alpha.py", "tests/test_alpha.py", "tests/test_alpha_extra.py", "tests/test_alpha_uno.py")
    git(tmp_path, "commit", "-m", "committed alpha")

    # Dirty change to plugin/alpha.py (unstaged) and tests/test_beta.py (untracked)
    (tmp_path / "plugin/alpha.py").write_text("x = 2\n", encoding="utf-8")
    _touch(tmp_path, "tests/test_beta.py")

    marker = tmp_path / "seen.txt"
    rc = tst.main(
        [
            "--",
            sys.executable,
            "-c",
            f"import pathlib, sys; pathlib.Path({str(marker)!r}).write_text('\\n'.join(sys.argv[1:]))",
        ],
        repo_root=tmp_path,
    )
    assert rc == 0
    assert marker.read_text(encoding="utf-8").splitlines() == [
        "tests/test_alpha.py",
        "tests/test_alpha_extra.py",
        "tests/test_beta.py",
    ]
    out = capsys.readouterr().out
    assert "running pytest on 3 file(s)" in out


def test_select_uno_files_maps_modules_and_excludes_non_uno_and_user_profile(tmp_path: Path) -> None:
    for rel in (
        "plugin/a/b/foo.py",
        "plugin/pkg/__init__.py",
        "tests/a/test_foo.py",
        "tests/a/test_foo_uno.py",
        "tests/a/test_foo_edge_uno.py",
        "tests/a/test_foobar_uno.py",
        "tests/pkg/test_pkg_uno.py",
        "tests/other/test_direct.py",
        "tests/other/test_direct_uno.py",
        "tests/chatbot/test_mock_llm_sidebar_uno.py",
        "tests/demo/test_demo_video_uno.py",
    ):
        _touch(tmp_path, rel)

    selected = tst.select_uno_files(
        [
            "plugin/a/b/foo.py",
            "plugin/pkg/__init__.py",
            "tests/other/test_direct.py",
            "tests/other/test_direct_uno.py",
            "tests/chatbot/test_mock_llm_sidebar_uno.py",
            "tests/demo/test_demo_video_uno.py",
            "tests/other/test_deleted_uno.py",
            "README.md",
        ],
        repo_root=tmp_path,
    )
    assert selected == [
        "tests/a/test_foo_edge_uno.py",
        "tests/a/test_foo_uno.py",
        "tests/other/test_direct_uno.py",
        "tests/pkg/test_pkg_uno.py",
    ]


def test_main_uno_exits_zero_when_nothing_maps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    _touch(tmp_path, "plugin/untested_mod.py")
    _touch(tmp_path, "tests/test_only_unit.py")

    rc = tst.main(["--uno", "--", sys.executable, "-c", "raise SystemExit(9)"], repo_root=tmp_path)
    assert rc == 0
    assert "no matching UNO files" in capsys.readouterr().out


def test_main_uno_returns_fallback_code_on_makefile_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    _touch(tmp_path, "Makefile")

    rc = tst.main(["--uno", "--", sys.executable, "-c", "raise SystemExit(9)"], repo_root=tmp_path)
    assert rc == EXIT_FALLBACK_FULL
    assert "falling back to full UNO" in capsys.readouterr().out


def test_branch_changed_files_drop_squash_merged_parent_files(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    git(tmp_path, "update-ref", "refs/remotes/origin/master", "master")
    git(tmp_path, "checkout", "-b", "parent")
    _write(tmp_path, "tests/doc_stubs.py", "x = 2\n")
    git(tmp_path, "add", "tests/doc_stubs.py")
    git(tmp_path, "commit", "-m", "parent")
    git(tmp_path, "checkout", "-b", "child")
    _write(tmp_path, "tests/test_child.py", "x = 1\n")
    git(tmp_path, "add", "tests/test_child.py")
    git(tmp_path, "commit", "-m", "child")

    # The parent lands on master as a squash commit, so it is not an ancestor of the child.
    git(tmp_path, "checkout", "master")
    git(tmp_path, "merge", "--squash", "parent")
    git(tmp_path, "commit", "-m", "parent squashed")
    git(tmp_path, "update-ref", "refs/remotes/origin/master", "master")
    git(tmp_path, "checkout", "child")

    assert tst.get_branch_changed_files(tmp_path) == ["tests/test_child.py"]


def test_main_uno_runs_command_on_selected_files_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    _touch(tmp_path, "plugin/alpha.py")
    _touch(tmp_path, "tests/test_alpha.py")
    _touch(tmp_path, "tests/test_alpha_uno.py")
    _touch(tmp_path, "tests/test_alpha_extra_uno.py")
    git(tmp_path, "add", "plugin/alpha.py", "tests/test_alpha.py", "tests/test_alpha_uno.py", "tests/test_alpha_extra_uno.py")
    git(tmp_path, "commit", "-m", "committed alpha")

    (tmp_path / "plugin/alpha.py").write_text("x = 2\n", encoding="utf-8")
    _touch(tmp_path, "tests/test_beta_uno.py")

    marker = tmp_path / "seen_uno.txt"
    rc = tst.main(
        [
            "--uno",
            "--",
            sys.executable,
            "-c",
            f"import pathlib, sys; pathlib.Path({str(marker)!r}).write_text('\\n'.join(sys.argv[1:]))",
        ],
        repo_root=tmp_path,
    )
    assert rc == 0
    assert marker.read_text(encoding="utf-8").splitlines() == [
        "tests/test_alpha_extra_uno.py",
        "tests/test_alpha_uno.py",
        "tests/test_beta_uno.py",
    ]
    assert "running UNO on 3 file(s)" in capsys.readouterr().out


def test_main_uno_print_filter_outputs_space_separated_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    _touch(tmp_path, "plugin/alpha.py")
    _touch(tmp_path, "tests/test_alpha_uno.py")
    _touch(tmp_path, "tests/test_beta_uno.py")

    rc = tst.main(["--uno", "--print-filter"], repo_root=tmp_path)
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "tests/test_alpha_uno.py tests/test_beta_uno.py"
    assert "running UNO on 2 file(s)" in captured.err


def test_main_uno_print_filter_empty_stdout_when_nothing_maps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    _touch(tmp_path, "tests/test_only_unit.py")

    rc = tst.main(["--uno", "--print-filter"], repo_root=tmp_path)
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no matching UNO files" in captured.err


def test_select_does_not_expand_importers_and_keeps_direct_test_edits(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "plugin/a/helper.py", "def fn():\n    return 1\n")
    _write(tmp_path, "plugin/a/consumer.py", "from .helper import fn\n")
    _write(tmp_path, "tests/a/test_helper.py", "x = 1\n")
    _write(tmp_path, "tests/a/test_helper_uno.py", "x = 1\n")
    _write(tmp_path, "tests/a/test_consumer.py", "import plugin.a.helper\n")
    _write(tmp_path, "tests/a/test_consumer_uno.py", "import plugin.a.helper\n")
    _write(tmp_path, "tests/b/test_edited.py", "x = 1\n")
    _write(tmp_path, "tests/b/test_edited_uno.py", "x = 1\n")

    assert tst.select_pytest_files(["plugin/a/helper.py", "tests/b/test_edited.py"], repo_root=tmp_path) == [
        "tests/a/test_helper.py",
        "tests/b/test_edited.py",
    ]
    assert tst.select_uno_files(["plugin/a/helper.py", "tests/b/test_edited_uno.py"], repo_root=tmp_path) == [
        "tests/a/test_helper_uno.py",
        "tests/b/test_edited_uno.py",
    ]


def test_main_includes_committed_branch_changes_vs_master_and_origin_master(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    git(tmp_path, "checkout", "-b", "feature")
    _write(tmp_path, "plugin/branch_mod.py", "x = 1\n")
    _write(tmp_path, "tests/test_branch_mod.py", "x = 1\n")
    git(tmp_path, "add", "plugin/branch_mod.py", "tests/test_branch_mod.py")
    git(tmp_path, "commit", "-m", "committed feature work")

    rc = tst.main(["--print-filter"], repo_root=tmp_path)
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "tests/test_branch_mod.py"
    assert "running pytest on 1 file(s)" in captured.err

    # origin/master is preferred over master when both exist.
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout.strip()
    git(tmp_path, "update-ref", "refs/remotes/origin/master", head_sha)
    rc2 = tst.main(["--print-filter"], repo_root=tmp_path)
    assert rc2 == 0
    assert capsys.readouterr().out == ""


def test_main_fallback_is_not_sticky_after_makefile_commit_and_handles_no_base_ref(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    git(tmp_path, "checkout", "-b", "feature")
    _write(tmp_path, "Makefile", "all:\n")
    git(tmp_path, "add", "Makefile")
    git(tmp_path, "commit", "-m", "commit Makefile")

    _write(tmp_path, "plugin/alpha.py", "x = 1\n")
    _write(tmp_path, "tests/test_alpha.py", "x = 1\n")
    rc = tst.main(["--print-filter"], repo_root=tmp_path)
    assert rc == 0
    assert capsys.readouterr().out.strip() == "tests/test_alpha.py"

    # When neither origin/master nor master exists, falls back to uncommitted changes.
    git(tmp_path, "branch", "-D", "master")
    assert tst.get_branch_changed_files(tmp_path) == ["plugin/alpha.py", "tests/test_alpha.py"]


def test_select_helper_imports_relative_plugin_tests_patch_and_transitive(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "tests/conftest.py", "from tests.harness.global_hook import setup\n")
    _write(tmp_path, "tests/harness/global_hook.py", "from .global_dep import val\ndef setup(): return val\n")
    _write(tmp_path, "tests/harness/global_dep.py", "val = 1\n")
    _write(tmp_path, "tests/edit_checks/base.py", "def helper(): return 1\n")
    _write(tmp_path, "tests/edit_checks/mid.py", "from . import base\n")
    _write(tmp_path, "tests/edit_checks/unused.py", "x = 1\n")
    _write(tmp_path, "tests/edit_checks/calc.py", "x = 1\n")
    _write(tmp_path, "tests/edit_checks/test_direct_from.py", "from tests.edit_checks import base\n")
    _write(tmp_path, "tests/edit_checks/test_direct_import.py", "import tests.edit_checks.base\n")
    _write(tmp_path, "tests/edit_checks/test_relative.py", "from .base import helper\n")
    _write(tmp_path, "tests/edit_checks/test_plugin_prefix.py", "from plugin.tests.edit_checks.base import helper\n")
    _write(tmp_path, "tests/edit_checks/test_patch_ref.py", 'TARGET = "tests.edit_checks.base.helper"\n')
    _write(tmp_path, "tests/edit_checks/test_transitive.py", "from tests.edit_checks.mid import base\n")
    _write(tmp_path, "tests/edit_checks/test_transitive_uno.py", "from tests.edit_checks import mid\n")
    _write(tmp_path, "tests/calc/test_calc_unrelated.py", "x = 1\n")
    _write(tmp_path, "tests/sub/conftest.py", "from tests.edit_checks.base import helper\n")
    _write(tmp_path, "tests/sub/test_via_conftest.py", "x = 1\n")
    _write(tmp_path, "tests/sub/test_via_conftest_uno.py", "x = 1\n")

    # Helper used (directly or transitively) by root tests/conftest.py still triggers full fallback.
    assert tst.find_full_fallback_trigger(["tests/harness/global_hook.py"], repo_root=tmp_path) == (
        "conftest helper",
        "tests/harness/global_hook.py",
    )
    assert tst.find_full_fallback_trigger(["tests/harness/global_dep.py"], repo_root=tmp_path) == (
        "conftest helper",
        "tests/harness/global_dep.py",
    )
    assert tst.find_full_fallback_trigger(["tests/edit_checks/base.py"], repo_root=tmp_path) is None

    assert tst.select_pytest_files(["tests/edit_checks/base.py"], repo_root=tmp_path) == [
        "tests/edit_checks/test_direct_from.py",
        "tests/edit_checks/test_direct_import.py",
        "tests/edit_checks/test_patch_ref.py",
        "tests/edit_checks/test_plugin_prefix.py",
        "tests/edit_checks/test_relative.py",
        "tests/edit_checks/test_transitive.py",
        "tests/sub/test_via_conftest.py",
    ]
    assert tst.select_uno_files(["tests/edit_checks/base.py"], repo_root=tmp_path) == [
        "tests/edit_checks/test_transitive_uno.py",
    ]
    # Unreferenced helpers select nothing extra and do not stem-match unrelated packages.
    assert tst.select_pytest_files(["tests/edit_checks/unused.py"], repo_root=tmp_path) == []
    assert tst.select_pytest_files(["tests/edit_checks/calc.py"], repo_root=tmp_path) == []


def test_main_committed_helper_selects_users_without_fallback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    _write(tmp_path, "tests/edit_checks/writer_actions.py", "def act(): return 1\n")
    _write(tmp_path, "tests/edit_checks/test_writer_actions.py", "from tests.edit_checks import writer_actions\n")
    _write(tmp_path, "tests/edit_checks/test_actions_uno.py", "from tests.edit_checks.writer_actions import act\n")
    _write(tmp_path, "tests/test_unrelated.py", "x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "add edit check helper and tests")

    git(tmp_path, "checkout", "-b", "feature")
    _write(tmp_path, "tests/edit_checks/writer_actions.py", "def act(): return 2\n")
    git(tmp_path, "add", "tests/edit_checks/writer_actions.py")
    git(tmp_path, "commit", "-m", "update helper")

    rc = tst.main(["--print-filter"], repo_root=tmp_path)
    assert rc == 0
    assert capsys.readouterr().out.strip() == "tests/edit_checks/test_writer_actions.py"

    rc_uno = tst.main(["--uno", "--print-filter"], repo_root=tmp_path)
    assert rc_uno == 0
    assert capsys.readouterr().out.strip() == "tests/edit_checks/test_actions_uno.py"


def test_merge_base_prefers_descendant_when_origin_master_is_stale(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    git(tmp_path, "update-ref", "refs/remotes/origin/master", "master")

    # Feature branch touches its own UNO test.
    git(tmp_path, "checkout", "-b", "feature")
    _write(tmp_path, "tests/writer/test_branch_uno.py", "x = 1\n")
    git(tmp_path, "add", "tests/writer/test_branch_uno.py")
    git(tmp_path, "commit", "-m", "branch uno")

    # Local master advances while origin/master stays stale at the base commit.
    git(tmp_path, "checkout", "master")
    _write(tmp_path, "tests/calc/test_master_uno.py", "x = 1\n")
    git(tmp_path, "add", "tests/calc/test_master_uno.py")
    git(tmp_path, "commit", "-m", "master uno")

    git(tmp_path, "checkout", "feature")
    git(tmp_path, "merge", "--no-edit", "master")

    assert tst.get_branch_changed_files(tmp_path) == ["tests/writer/test_branch_uno.py"]
    assert tst.select_uno_files(tst.get_branch_changed_files(tmp_path), repo_root=tmp_path) == [
        "tests/writer/test_branch_uno.py",
    ]


def test_merge_base_keeps_unpushed_commit_on_local_master(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    git(tmp_path, "update-ref", "refs/remotes/origin/master", "master")

    _write(tmp_path, "plugin/alpha.py", "x = 1\n")
    _write(tmp_path, "tests/test_alpha.py", "x = 1\n")
    git(tmp_path, "add", "plugin/alpha.py", "tests/test_alpha.py")
    git(tmp_path, "commit", "-m", "unpushed commit on local master")

    assert tst.get_branch_changed_files(tmp_path) == ["plugin/alpha.py", "tests/test_alpha.py"]


def test_main_treats_pytest_exit_5_as_success(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo(tmp_path)
    git(tmp_path, "checkout", "-b", "feature")
    _write(tmp_path, "plugin/alpha.py", "x = 1\n")
    _write(tmp_path, "tests/test_alpha.py", "def test_a(): pass\n")
    git(tmp_path, "add", "plugin/alpha.py", "tests/test_alpha.py")
    git(tmp_path, "commit", "-m", "add alpha")

    rc = tst.main(["--", sys.executable, "-c", "raise SystemExit(5)"], repo_root=tmp_path)
    assert rc == 0
    assert "no selected pytest tests ran (deselected by tier, or none collected)" in capsys.readouterr().out
