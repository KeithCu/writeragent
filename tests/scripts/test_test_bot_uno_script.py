# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/test_bot_uno.py."""

from __future__ import annotations

import json
import shutil
import sys
import textwrap
from pathlib import Path

import pytest

from scripts import test_bot_uno as tbu
from tests.scripts.script_test_support import git


def _touch(root: Path, rel: str, text: str = "x = 1\n") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _init_repo(root: Path) -> None:
    _touch(root, "plugin/base.py")
    _touch(root, "tests/writer/test_base_uno.py")
    git(root, "init", "-b", "master")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.com")
    git(root, "add", ".")
    git(root, "commit", "-m", "base")


def test_list_branch_uno_files_selects_committed_and_dirty_changes(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    _touch(tmp_path, "tests/writer/test_new_uno.py")
    git(tmp_path, "checkout", "-b", "feature")
    git(tmp_path, "add", "tests/writer/test_new_uno.py")
    git(tmp_path, "commit", "-m", "add uno")
    _touch(tmp_path, "tests/writer/test_base_uno.py", "x = 2\n")
    _touch(tmp_path, "tests/writer/test_dirty_uno.py")
    _touch(tmp_path, "tests/writer/test_plain.py")
    _touch(tmp_path, "plugin/base.py", "x = 2\n")
    _touch(tmp_path, "tests/chatbot/test_mock_llm_sidebar_uno.py")
    selected = tbu.list_branch_uno_files(tmp_path)
    assert selected == [
        "tests/writer/test_base_uno.py",
        "tests/writer/test_dirty_uno.py",
        "tests/writer/test_new_uno.py",
    ]


def test_list_branch_uno_files_omits_deleted_uno_tests(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    git(tmp_path, "checkout", "-b", "feature")
    git(tmp_path, "rm", "tests/writer/test_base_uno.py")
    git(tmp_path, "commit", "-m", "remove uno")
    assert tbu.list_branch_uno_files(tmp_path) == []


def test_main_print_files_and_skip_when_probe_missing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("SKIP_UNO", raising=False)
    monkeypatch.delenv("WRITERAGENT_UNO_TIER", raising=False)
    _init_repo(tmp_path)
    _touch(tmp_path, "tests/writer/test_new_uno.py")
    git(tmp_path, "checkout", "-b", "feature")
    git(tmp_path, "add", "tests/writer/test_new_uno.py")
    git(tmp_path, "commit", "-m", "add uno")
    monkeypatch.setattr(tbu, "is_main_checkout", lambda repo_root, main=None: False)
    printed: list[str] = []

    def _fake_print(*args: object, **kwargs: object) -> None:
        printed.append(" ".join(str(a) for a in args))

    monkeypatch.setattr("builtins.print", _fake_print)
    assert tbu.main(["--print-files"], repo_root=tmp_path) == 0
    assert printed == ["tests/writer/test_new_uno.py"]

    monkeypatch.setenv("UNO_PROBE", str(tmp_path / "missing-uno-probe.sh"))
    printed.clear()
    assert tbu.main([], repo_root=tmp_path) == 0
    assert any("uno-probe.sh not found" in line for line in printed)


def test_main_skip_uno_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SKIP_UNO", "1")
    monkeypatch.setattr(tbu, "is_main_checkout", lambda repo_root, main=None: False)
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: printed.append(" ".join(str(x) for x in a)))
    assert tbu.main([], repo_root=tmp_path) == 0
    assert printed == ["test-bot: SKIP_UNO=1 — skipping isolated UNO tests"]


def test_list_branch_uno_files_selects_stem_only_without_importer_expansion(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    _touch(tmp_path, "plugin/doc/text_helpers.py", "def clean():\n    return ''\n")
    _touch(tmp_path, "plugin/writer/search.py", "from plugin.doc.text_helpers import clean\n")
    _touch(tmp_path, "tests/doc/test_text_helpers_uno.py", "x = 1\n")
    _touch(tmp_path, "tests/writer/test_search_uno.py", "x = 1\n")
    _touch(tmp_path, "tests/writer/test_uses_helpers_uno.py", "import plugin.doc.text_helpers\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "add doc and writer modules")

    git(tmp_path, "checkout", "-b", "feature")
    _touch(tmp_path, "plugin/doc/text_helpers.py", "def clean():\n    return 'v2'\n")
    git(tmp_path, "add", "plugin/doc/text_helpers.py")
    git(tmp_path, "commit", "-m", "edit text_helpers")

    assert tbu.list_branch_uno_files(tmp_path) == ["tests/doc/test_text_helpers_uno.py"]


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX executable probe stub")
def test_main_scales_timeout_honours_env_and_reports_124(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.delenv("SKIP_UNO", raising=False)
    monkeypatch.delenv("UNO_PROBE_TIMEOUT", raising=False)
    monkeypatch.delenv("WRITERAGENT_UNO_TEST_TIMEOUT", raising=False)
    monkeypatch.delenv("WRITERAGENT_UNO_TIER", raising=False)
    monkeypatch.setattr(tbu, "is_main_checkout", lambda repo_root, main=None: False)
    monkeypatch.setattr(
        tbu,
        "list_branch_uno_files",
        lambda repo_root: [f"tests/writer/test_f{idx}_uno.py" for idx in range(6)],
    )
    record = tmp_path / "probe-calls.jsonl"
    probe = tmp_path / "uno-probe.py"
    probe.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys
            with open({str(record)!r}, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({{
                    "args": sys.argv[1:],
                    "per_test_timeout": os.environ.get("WRITERAGENT_UNO_TEST_TIMEOUT"),
                    "tier": os.environ.get("WRITERAGENT_UNO_TIER"),
                }}) + "\\n")
            raise SystemExit(int(os.environ["FAKE_PROBE_RC"]))
            """
        ),
        encoding="utf-8",
    )
    probe.chmod(0o755)
    monkeypatch.setenv("UNO_PROBE", str(probe))

    assert tbu._TEST_BOT_UNO_TEST_TIMEOUT_SEC == 240
    assert tbu._probe_timeout_seconds(6) == 900
    assert tbu._probe_timeout_seconds(37) == 925

    monkeypatch.setenv("FAKE_PROBE_RC", "124")
    assert tbu.main([], repo_root=tmp_path) == 124
    assert "timed out after 900s (exit 124)" in capsys.readouterr().err

    monkeypatch.setenv("FAKE_PROBE_RC", "75")
    assert tbu.main([], repo_root=tmp_path) == 75
    assert "worker 1/1 failed (exit 75)" in capsys.readouterr().err

    monkeypatch.setenv("UNO_PROBE_TIMEOUT", "1200")
    monkeypatch.setenv("WRITERAGENT_UNO_TEST_TIMEOUT", "300")
    monkeypatch.setenv("FAKE_PROBE_RC", "0")
    assert tbu.main([], repo_root=tmp_path) == 0

    rows = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3
    assert rows[0]["args"][:2] == ["--timeout", "900"]
    assert rows[0]["per_test_timeout"] == "240"
    assert rows[0]["tier"] == "pr"
    assert "--timeout" not in rows[2]["args"]
    assert rows[2]["per_test_timeout"] == "300"
    assert rows[2]["tier"] == "pr"


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX executable probe stub")
def test_main_runs_three_parallel_probes_above_six_files_and_aggregates_failure(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.delenv("SKIP_UNO", raising=False)
    monkeypatch.delenv("UNO_PROBE_TIMEOUT", raising=False)
    monkeypatch.delenv("WRITERAGENT_UNO_TEST_TIMEOUT", raising=False)
    monkeypatch.delenv("WRITERAGENT_UNO_TIER", raising=False)
    monkeypatch.setattr(tbu, "is_main_checkout", lambda repo_root, main=None: False)
    files = [f"tests/writer/test_f{idx}_uno.py" for idx in range(8)]
    monkeypatch.setattr(tbu, "list_branch_uno_files", lambda repo_root: list(files))

    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    probe = tmp_path / "fake-uno-probe.py"
    probe.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys, time
            from pathlib import Path
            sync = Path({str(sync_dir)!r})
            pid = os.getpid()
            args = sys.argv[1:]
            (sync / f"{{pid}}.json").write_text(
                json.dumps({{
                    "args": args,
                    "per_test_timeout": os.environ.get("WRITERAGENT_UNO_TEST_TIMEOUT"),
                }}),
                encoding="utf-8",
            )
            deadline = time.monotonic() + 10.0
            while len(list(sync.glob("*.json"))) < 3 and time.monotonic() < deadline:
                time.sleep(0.05)
            if len(list(sync.glob("*.json"))) < 3:
                print("workers did not overlap", file=sys.stderr)
                raise SystemExit(2)
            fail_target = os.environ.get("FAKE_FAIL_FILE", "")
            if fail_target and any(fail_target in a for a in args):
                print(f"failing on {{fail_target}}")
                raise SystemExit(int(os.environ.get("FAKE_FAIL_RC", "1")))
            print(f"probe ok pid={{pid}}")
            """
        ),
        encoding="utf-8",
    )
    probe.chmod(0o755)
    monkeypatch.setenv("UNO_PROBE", str(probe))

    assert tbu.main([], repo_root=tmp_path) == 0
    rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(sync_dir.glob("*.json"))]
    assert len(rows) == 3
    for row in rows:
        assert row["args"][:2] == ["--timeout", "900"]
        assert row["per_test_timeout"] == "240"
    file_counts = sorted(len(row["args"]) - 2 for row in rows)
    assert file_counts == [2, 3, 3]
    seen_files = sorted(arg for row in rows for arg in row["args"][2:])
    assert seen_files == sorted(str(tmp_path / rel) for rel in files)
    assert "all 3 worker(s) passed" in capsys.readouterr().out

    # Failure in any one worker fails the whole run and keeps its log file.
    for path in sync_dir.glob("*.json"):
        path.unlink()
    monkeypatch.setenv("FAKE_FAIL_FILE", "test_f2_uno.py")
    monkeypatch.setenv("FAKE_FAIL_RC", "124")
    assert tbu.main([], repo_root=tmp_path) == 124
    captured = capsys.readouterr()
    assert "failing on test_f2_uno.py" in captured.out
    assert "timed out after 900s (exit 124)" in captured.err
    assert "tests/writer/test_f2_uno.py" in captured.err
    log_lines = [line for line in captured.err.splitlines() if " log: " in line]
    assert len(log_lines) == 1
    log_path = Path(log_lines[0].split(" log: ", 1)[1].strip())
    try:
        assert log_path.is_file()
    finally:
        shutil.rmtree(log_path.parent, ignore_errors=True)


def test_main_tier_defaults_to_pr_and_skips_nightly_files(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("SKIP_UNO", raising=False)
    monkeypatch.delenv("WRITERAGENT_UNO_TIER", raising=False)
    monkeypatch.setattr(tbu, "is_main_checkout", lambda repo_root, main=None: False)

    nightly_rel = "tests/edit_checks/test_slow_uno.py"
    pr_rel = "tests/writer/test_fast_uno.py"
    mixed_rel = "tests/writer/test_mixed_uno.py"
    _touch(tmp_path, nightly_rel, "def test_a(ctx): pass\n")
    _touch(tmp_path, pr_rel, "def test_b(ctx): pass\n")
    _touch(tmp_path, mixed_rel, "def test_plain(ctx): pass\n@native_test(nightly=True)\ndef test_c(ctx): pass\n")
    monkeypatch.setattr(tbu, "list_branch_uno_files", lambda repo_root: [nightly_rel, pr_rel, mixed_rel])

    # Default (pr) omits NIGHTLY_UNO_PATHS in --print-files and skips cleanly when only nightly changed.
    assert tbu.main(["--print-files"], repo_root=tmp_path) == 0
    assert capsys.readouterr().out.splitlines() == [pr_rel, mixed_rel]

    assert tbu.main(["--print-files", "--tier", "all"], repo_root=tmp_path) == 0
    assert capsys.readouterr().out.splitlines() == [nightly_rel, pr_rel, mixed_rel]

    assert tbu.main(["--print-files", "--tier", "nightly"], repo_root=tmp_path) == 0
    assert capsys.readouterr().out.splitlines() == [nightly_rel, mixed_rel]

    # Env override works and CLI --tier takes precedence over env.
    monkeypatch.setenv("WRITERAGENT_UNO_TIER", "all")
    assert tbu.main(["--print-files"], repo_root=tmp_path) == 0
    assert capsys.readouterr().out.splitlines() == [nightly_rel, pr_rel, mixed_rel]

    assert tbu.main(["--print-files", "--tier", "pr"], repo_root=tmp_path) == 0
    assert capsys.readouterr().out.splitlines() == [pr_rel, mixed_rel]

    # Only nightly file with default tier=pr prints skip notice and exits 0 without invoking probe.
    monkeypatch.delenv("WRITERAGENT_UNO_TIER", raising=False)
    monkeypatch.setattr(tbu, "list_branch_uno_files", lambda repo_root: [nightly_rel])
    monkeypatch.setenv("UNO_PROBE", str(tmp_path / "should-not-run.sh"))
    assert tbu.main([], repo_root=tmp_path) == 0
    out = capsys.readouterr().out
    assert f"skipping 1 UNO test file(s) outside tier=pr: {nightly_rel}" in out
    assert "no matching UNO tests vs merge-base for tier=pr" in out

    # Invalid WRITERAGENT_UNO_TIER fails loudly via argparse.
    monkeypatch.setenv("WRITERAGENT_UNO_TIER", "bogus")
    with pytest.raises(SystemExit) as exc:
        tbu.main([], repo_root=tmp_path)
    assert exc.value.code == 2
    assert "invalid WRITERAGENT_UNO_TIER" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX executable probe stub")
def test_main_forwards_tier_env_to_probe_and_omits_tier_cli_flag(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("SKIP_UNO", raising=False)
    monkeypatch.delenv("WRITERAGENT_UNO_TIER", raising=False)
    monkeypatch.setattr(tbu, "is_main_checkout", lambda repo_root, main=None: False)
    monkeypatch.setattr(tbu, "list_branch_uno_files", lambda repo_root: ["tests/edit_checks/test_slow_uno.py"])

    record = tmp_path / "probe-env.json"
    probe = tmp_path / "uno-probe.py"
    probe.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys
            with open({str(record)!r}, "w", encoding="utf-8") as handle:
                json.dump({{"args": sys.argv[1:], "tier": os.environ.get("WRITERAGENT_UNO_TIER")}}, handle)
            """
        ),
        encoding="utf-8",
    )
    probe.chmod(0o755)
    monkeypatch.setenv("UNO_PROBE", str(probe))

    assert tbu.main(["--tier", "all"], repo_root=tmp_path) == 0
    row = json.loads(record.read_text(encoding="utf-8"))
    assert "--tier" not in row["args"]
    assert row["tier"] == "all"
