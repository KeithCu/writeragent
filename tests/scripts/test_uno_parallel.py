# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/uno_parallel.py."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import sys
import textwrap

import pytest

from plugin.testing_runner import UNO_SHARD_COUNT
from scripts import lo_kill
from scripts import uno_parallel as up


def _write_fake_runner(root: Path, body: str) -> None:
    """Create a minimal ``plugin/testing_runner.py`` runnable via ``python -m plugin.testing_runner``."""
    pkg = root / "plugin"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "testing_runner.py").write_text(textwrap.dedent(body), encoding="utf-8")


def test_run_lo_uno_files_uses_single_process_at_threshold_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = tmp_path / "runs.jsonl"
    unrelated_dir = tmp_path / "keep-other-profile"
    unrelated_dir.mkdir()
    _write_fake_runner(
        tmp_path,
        f"""\
        import json, os, sys
        from pathlib import Path
        with open({str(record)!r}, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({{
                "pid": os.getpid(),
                "tmpdir": os.environ.get("TMPDIR"),
                "temp": os.environ.get("TEMP"),
                "tmp": os.environ.get("TMP"),
                "args": sys.argv[1:],
            }}) + "\\n")
        """,
    )

    killed_under: list[Path] = []
    monkeypatch.setattr(up, "reap_stale_worker_dirs", lambda: None)
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda path: (killed_under.append(Path(path)), [])[1])

    files = [f"tests/writer/test_f{idx}_uno.py" for idx in range(up.UNO_PARALLEL_THRESHOLD)]
    files[0] = f"./{files[0]}"
    rc = up.run_lo_uno_files(files, lo_python=sys.executable, repo_root=tmp_path)
    assert rc == 0

    rows = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["args"] == ["--tier", "all", *(str(tmp_path / rel) for rel in files)]
    worker_tmp = Path(rows[0]["tmpdir"])
    assert rows[0]["temp"] == rows[0]["tmpdir"]
    assert rows[0]["tmp"] == rows[0]["tmpdir"]
    assert not worker_tmp.exists()
    assert killed_under == [worker_tmp]
    assert unrelated_dir.is_dir()


def test_run_lo_uno_files_runs_three_parallel_workers_above_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    unrelated_dir = tmp_path / "keep-other-profile"
    unrelated_dir.mkdir()

    # Each worker writes its metadata file, then waits until all 3 workers are live at once.
    _write_fake_runner(
        tmp_path,
        f"""\
        import json, os, sys, time
        from pathlib import Path
        sync = Path({str(sync_dir)!r})
        pid = os.getpid()
        tmp = os.environ["TMPDIR"]
        (Path(tmp) / "marker.txt").write_text("owned", encoding="utf-8")
        (sync / f"{{pid}}.json").write_text(
            json.dumps({{"pid": pid, "tmpdir": tmp, "args": sys.argv[1:]}}),
            encoding="utf-8",
        )
        deadline = time.monotonic() + 10.0
        while len(list(sync.glob("*.json"))) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        if len(list(sync.glob("*.json"))) < 3:
            print("did not observe 3 concurrent workers", file=sys.stderr)
            raise SystemExit(2)
        print(f"worker pid={{pid}} ran {{len(sys.argv) - 1}} files")
        """,
    )

    killed_under: list[Path] = []
    monkeypatch.setattr(up, "reap_stale_worker_dirs", lambda: None)
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda path: (killed_under.append(Path(path)), [])[1])

    files = [f"tests/writer/test_f{idx}_uno.py" for idx in range(up.UNO_PARALLEL_THRESHOLD + 1)]
    rc = up.run_lo_uno_files(files, lo_python=sys.executable, repo_root=tmp_path)
    assert rc == 0

    rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(sync_dir.glob("*.json"))]
    assert len(rows) == up.UNO_DEFAULT_WORKERS
    tmpdirs = [Path(row["tmpdir"]) for row in rows]
    assert len(set(tmpdirs)) == up.UNO_DEFAULT_WORKERS
    assert all(not path.exists() for path in tmpdirs)
    assert set(killed_under) == set(tmpdirs)
    assert unrelated_dir.is_dir()

    for row in rows:
        assert row["args"][:2] == ["--tier", "all"]
    counts = sorted(len(row["args"]) - 2 for row in rows)
    assert counts == [2, 2, 3]
    seen_files = sorted(arg for row in rows for arg in row["args"][2:])
    assert seen_files == sorted(str(tmp_path / rel) for rel in files)

    out = capsys.readouterr().out
    assert "worker 1/3" in out
    assert "worker 2/3" in out
    assert "worker 3/3" in out
    assert "all 3 worker(s) passed" in out


def test_run_lo_uno_files_aggregates_failure_keeps_logs_and_cleans_only_own_office(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_fake_runner(
        tmp_path,
        """\
        import sys
        target = [arg for arg in sys.argv[1:] if "test_f1_uno.py" in arg]
        if target:
            print("boom in worker for test_f1_uno.py")
            raise SystemExit(7)
        print("ok worker")
        """,
    )

    killed_under: list[Path] = []
    killed_pids: list[int] = []

    def _fake_pids(path: Path | str) -> list[int]:
        killed_under.append(Path(path))
        return [4200 + len(killed_under)]

    monkeypatch.setattr(up, "reap_stale_worker_dirs", lambda: None)
    monkeypatch.setattr(lo_kill, "office_pids_under", _fake_pids)
    monkeypatch.setattr(lo_kill, "kill", killed_pids.extend)

    files = [f"tests/writer/test_f{idx}_uno.py" for idx in range(8)]
    rc = up.run_lo_uno_files(files, lo_python=sys.executable, repo_root=tmp_path)
    assert rc == 7
    assert len(killed_under) == up.UNO_DEFAULT_WORKERS
    assert all(not path.exists() for path in killed_under)
    assert killed_pids == [4201, 4202, 4203]

    captured = capsys.readouterr()
    assert "boom in worker for test_f1_uno.py" in captured.out
    assert "failed (exit 7)" in captured.err
    assert "tests/writer/test_f1_uno.py" in captured.err

    # Worker log files live outside worker_tmp and survive failure for inspection.
    log_lines = [line for line in captured.err.splitlines() if " log: " in line]
    assert len(log_lines) == 1
    log_path = Path(log_lines[0].split(" log: ", 1)[1].strip())
    try:
        assert log_path.is_file()
        assert "boom in worker for test_f1_uno.py" in log_path.read_text(encoding="utf-8")
    finally:
        shutil.rmtree(log_path.parent, ignore_errors=True)


def test_main_all_packs_discovered_files_across_default_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = [f"tests/writer/test_a{idx}_uno.py" for idx in range(7)]
    for rel in files:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    _write_fake_runner(
        tmp_path,
        f"""\
        import json, os, sys
        from pathlib import Path
        (Path({str(sync_dir)!r}) / f"{{os.getpid()}}.json").write_text(
            json.dumps({{"args": sys.argv[1:]}}),
            encoding="utf-8",
        )
        """,
    )
    monkeypatch.setattr(up, "reap_stale_worker_dirs", lambda: None)
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda _path: [])

    assert up.main(["--lo-python", sys.executable, "--all"], repo_root=tmp_path) == 0
    rows = [json.loads(p.read_text(encoding="utf-8"))["args"] for p in sorted(sync_dir.glob("*.json"))]
    assert len(rows) == up.UNO_DEFAULT_WORKERS
    for args in rows:
        assert args[:2] == ["--tier", "all"]
    seen = sorted(arg for args in rows for arg in args[2:])
    assert seen == sorted(str(tmp_path / rel) for rel in files)


def test_main_all_with_workers_packs_discovered_tier_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nightly_files = [f"tests/edit_checks/test_n{idx}_uno.py" for idx in range(5)]
    pr_file = "tests/writer/test_pr_only_uno.py"
    for rel in (*nightly_files, pr_file):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    _write_fake_runner(
        tmp_path,
        f"""\
        import json, os, sys
        from pathlib import Path
        (Path({str(sync_dir)!r}) / f"{{os.getpid()}}.json").write_text(
            json.dumps({{"args": sys.argv[1:]}}),
            encoding="utf-8",
        )
        """,
    )
    monkeypatch.setattr(up, "reap_stale_worker_dirs", lambda: None)
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda _path: [])

    assert (
        up.main(["--lo-python", sys.executable, "--all", "--workers", "2", "--tier", "nightly"], repo_root=tmp_path)
        == 0
    )
    rows = [json.loads(p.read_text(encoding="utf-8"))["args"] for p in sorted(sync_dir.glob("*.json"))]
    assert len(rows) == 2
    seen: list[str] = []
    for args in rows:
        assert args[:2] == ["--tier", "nightly"]
        seen.extend(args[2:])
    assert sorted(seen) == sorted(str(tmp_path / rel) for rel in nightly_files)

    # --tier all is still forwarded explicitly so an exported WRITERAGENT_UNO_TIER
    # cannot make workers drop nightly files discovered by the parent.
    for path in sync_dir.glob("*.json"):
        path.unlink()
    monkeypatch.setenv("WRITERAGENT_UNO_TIER", "pr")
    assert (
        up.main(["--lo-python", sys.executable, "--all", "--workers", "2", "--tier", "all"], repo_root=tmp_path)
        == 0
    )
    rows_all = [json.loads(p.read_text(encoding="utf-8"))["args"] for p in sorted(sync_dir.glob("*.json"))]
    assert len(rows_all) == 2
    seen_all: list[str] = []
    for args in rows_all:
        assert args[:2] == ["--tier", "all"]
        seen_all.extend(args[2:])
    assert sorted(seen_all) == sorted(str(tmp_path / rel) for rel in (*nightly_files, pr_file))


def test_run_workers_dumps_surviving_logs_and_stops_children_on_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cleaned: list[int] = []
    ready_dir = tmp_path / "ready"
    ready_dir.mkdir()

    worker_script = textwrap.dedent(
        f"""\
        import os, sys, time
        from pathlib import Path
        idx = sys.argv[1]
        print(f"worker {{idx}} started before interrupt", flush=True)
        (Path({str(ready_dir)!r}) / idx).write_text(str(os.getpid()), encoding="utf-8")
        time.sleep(30)
        """
    )

    specs = [
        up.WorkerSpec(
            index=idx,
            files=[f"tests/test_{idx}_uno.py"],
            cmd=[sys.executable, "-u", "-c", worker_script, str(idx)],
            env=os.environ.copy(),
            cwd=tmp_path,
            cleanup=lambda i=idx: cleaned.append(i),
        )
        for idx in (1, 2)
    ]

    orig_sleep = up.time.sleep
    interrupted = False

    def _interrupt_after_ready(seconds: float) -> None:
        nonlocal interrupted
        if not interrupted and len(list(ready_dir.iterdir())) >= 2:
            interrupted = True
            raise KeyboardInterrupt()
        orig_sleep(seconds)

    monkeypatch.setattr(up.time, "sleep", _interrupt_after_ready)
    with pytest.raises(KeyboardInterrupt):
        up.run_workers(specs, label="test-int")

    assert sorted(cleaned) == [1, 2]
    child_pids = [int((ready_dir / str(idx)).read_text(encoding="utf-8").strip()) for idx in (1, 2)]
    if sys.platform != "win32":
        for pid in child_pids:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)

    captured = capsys.readouterr()
    assert "worker 1 started before interrupt" in captured.err
    assert "worker 2 started before interrupt" in captured.err
    log_dir_line = next(line for line in captured.out.splitlines() if "(logs: " in line)
    log_dir = Path(log_dir_line.split("(logs: ", 1)[1].rstrip(")"))
    try:
        assert (log_dir / "worker-1.log").is_file()
        assert (log_dir / "worker-2.log").is_file()
    finally:
        shutil.rmtree(log_dir, ignore_errors=True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PID liveness check")
def test_reap_stale_worker_dirs_removes_dead_pid_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = tmp_path / "writeragent-uno-worker-99999999-1-abc"
    live = tmp_path / f"writeragent-uno-worker-{os.getpid()}-1-def"
    unrelated = tmp_path / "other-profile-dir"
    for path in (stale, live, unrelated):
        path.mkdir()

    killed_under: list[Path] = []
    monkeypatch.setattr(up, "_pid_is_dead", lambda pid: pid == 99999999)
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda path: (killed_under.append(Path(path)), [])[1])

    up.reap_stale_worker_dirs(tmp_path)
    assert not stale.exists()
    assert killed_under == [stale]
    assert live.is_dir()
    assert unrelated.is_dir()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks require privilege on Windows")
def test_reap_stale_worker_dirs_skips_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "writeragent-uno-worker-99999999-1-x"
    link.symlink_to(target)

    killed_under: list[Path] = []
    monkeypatch.setattr(up, "_pid_is_dead", lambda pid: pid == 99999999)
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda path: (killed_under.append(Path(path)), [])[1])

    up.reap_stale_worker_dirs(tmp_path)
    assert killed_under == []
    assert link.is_symlink()
    assert target.is_dir()


def test_make_lo_worker_spec_coverage_command_and_data_file(tmp_path: Path) -> None:
    """--coverage-dir wraps coverage run and gives each worker an absolute data file outside its temp dir."""
    coverage_dir = tmp_path / "coverage-data"
    coverage_dir.mkdir()
    spec = up._make_lo_worker_spec(
        2,
        lo_python="lo-python",
        base_env={"KEEP": "1"},
        repo_root=tmp_path,
        runner_args=["--tier", "pr", "tests/writer/test_a_uno.py"],
        files=["tests/writer/test_a_uno.py"],
        coverage_dir=coverage_dir,
    )
    try:
        assert spec.cmd == [
            "lo-python",
            "-u",
            "-m",
            "coverage",
            "run",
            "-m",
            "plugin.testing_runner",
            "--tier",
            "pr",
            "tests/writer/test_a_uno.py",
        ]
        data_file = Path(spec.env["COVERAGE_FILE"])
        worker_tmp = Path(spec.env["TMPDIR"])
        assert data_file.is_absolute()
        assert data_file == (coverage_dir / ".coverage.uno-2").resolve()
        assert worker_tmp not in data_file.parents
        assert data_file.parent == coverage_dir.resolve()
    finally:
        if spec.cleanup is not None:
            spec.cleanup()

    plain = up._make_lo_worker_spec(
        1,
        lo_python="lo-python",
        base_env={"KEEP": "1"},
        repo_root=tmp_path,
        runner_args=["--tier", "pr", "tests/writer/test_a_uno.py"],
        files=["tests/writer/test_a_uno.py"],
    )
    try:
        assert plain.cmd == [
            "lo-python",
            "-u",
            "-m",
            "plugin.testing_runner",
            "--tier",
            "pr",
            "tests/writer/test_a_uno.py",
        ]
        assert "COVERAGE_FILE" not in plain.env
    finally:
        if plain.cleanup is not None:
            plain.cleanup()


def test_run_lo_uno_files_coverage_dir_gives_each_worker_its_own_data_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With --coverage-dir, parallel workers record distinct absolute COVERAGE_FILE paths outside TMPDIR."""
    records_dir = tmp_path / "records"
    records_dir.mkdir()
    coverage_dir = tmp_path / "coverage-data"
    _write_fake_runner(
        tmp_path,
        f"""\
        import json, os, sys
        from pathlib import Path
        Path({str(records_dir)!r}, f"{{os.getpid()}}.json").write_text(
            json.dumps({{
                "coverage_file": os.environ.get("COVERAGE_FILE"),
                "tmpdir": os.environ.get("TMPDIR"),
                "argv": sys.argv,
            }}),
            encoding="utf-8",
        )
        """,
    )
    monkeypatch.setattr(up, "reap_stale_worker_dirs", lambda: None)
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda _path: [])

    files = [f"tests/writer/test_f{idx}_uno.py" for idx in range(up.UNO_PARALLEL_THRESHOLD + 1)]
    rc = up.run_lo_uno_files(
        files,
        lo_python=sys.executable,
        repo_root=tmp_path,
        coverage_dir=coverage_dir,
    )
    assert rc == 0
    rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(records_dir.glob("*.json"))]
    assert len(rows) == up.UNO_DEFAULT_WORKERS
    data_files = [Path(row["coverage_file"]) for row in rows]
    assert len(set(data_files)) == up.UNO_DEFAULT_WORKERS
    for row, data_file in zip(rows, data_files, strict=True):
        worker_tmp = Path(row["tmpdir"])
        assert data_file.is_absolute()
        assert data_file.parent == coverage_dir.resolve()
        assert worker_tmp not in data_file.parents
        assert data_file.name.startswith(".coverage.uno-")
        assert not worker_tmp.exists()


def test_uno_worker_chunks_threshold() -> None:
    six = [f"tests/writer/test_f{idx}_uno.py" for idx in range(6)]
    assert up.uno_worker_chunks(six) == [six]

    seven = [f"tests/writer/test_f{idx}_uno.py" for idx in range(7)]
    chunks = up.uno_worker_chunks(seven)
    assert len(chunks) == up.UNO_DEFAULT_WORKERS
    assert sorted(path for chunk in chunks for path in chunk) == sorted(seven)


def test_main_shard_workers_partitions_pr_tier_and_isolates_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--shard N --workers 4 --tier pr splits PR suites evenly, excludes nightly/profile-only, and isolates env."""
    pr_files = [
        *(f"tests/writer/test_p{idx:02d}_uno.py" for idx in range(14)),
        "tests/writer/test_html_import_uno.py",
    ]
    nightly_files = [
        "tests/edit_checks/test_alpha_uno.py",
        "tests/edit_checks/test_beta_uno.py",
    ]
    excluded_profile_files = [
        "tests/chatbot/test_mock_llm_sidebar_uno.py",
        "tests/demo/test_demo_video_uno.py",
    ]
    for rel in (*pr_files, *nightly_files, *excluded_profile_files):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

    records_dir = tmp_path / "records"
    records_dir.mkdir()
    _write_fake_runner(
        tmp_path,
        f"""\
        import json, os, sys
        from pathlib import Path
        out = Path({str(records_dir)!r}) / f"{{os.getpid()}}.json"
        out.write_text(json.dumps({{
            "args": sys.argv[1:],
            "tmpdir": os.environ.get("TMPDIR"),
            "temp": os.environ.get("TEMP"),
            "tmp": os.environ.get("TMP"),
            "mpl_dir": os.environ.get("MPLCONFIGDIR"),
            "mpl_backend": os.environ.get("MPLBACKEND"),
            "roundtrip_full": os.environ.get("WRITERAGENT_ROUNDTRIP_FULL"),
        }}), encoding="utf-8")
        """,
    )

    mpl_dir = tmp_path / "mpl"
    monkeypatch.setenv("MPLCONFIGDIR", str(mpl_dir))
    monkeypatch.setenv("MPLBACKEND", "Agg")
    monkeypatch.setenv("WRITERAGENT_ROUNDTRIP_FULL", "1")

    killed_under: list[Path] = []
    monkeypatch.setattr(up, "reap_stale_worker_dirs", lambda: None)
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda path: (killed_under.append(Path(path)), [])[1])

    all_seen_files: list[str] = []
    for shard in range(1, UNO_SHARD_COUNT + 1):
        for old in records_dir.glob("*.json"):
            old.unlink()
        killed_under.clear()
        rc = up.main(
            ["--lo-python", sys.executable, "--shard", str(shard), "--workers", "4", "--tier", "pr"],
            repo_root=tmp_path,
        )
        assert rc == 0
        rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(records_dir.glob("*.json"))]
        assert len(rows) == 4
        tmpdirs = [Path(row["tmpdir"]) for row in rows]
        assert len(set(tmpdirs)) == 4
        assert set(killed_under) == set(tmpdirs)
        assert all(not path.exists() for path in tmpdirs)
        for row in rows:
            assert row["temp"] == row["tmpdir"]
            assert row["tmp"] == row["tmpdir"]
            assert row["mpl_dir"] == str(mpl_dir)
            assert row["mpl_backend"] == "Agg"
            assert row["roundtrip_full"] == "1"
            assert row["args"][:2] == ["--tier", "pr"]
            all_seen_files.extend(row["args"][2:])

    assert len(all_seen_files) == len(set(all_seen_files))
    assert sorted(all_seen_files) == sorted(str(tmp_path / rel) for rel in pr_files)


def test_report_worker_results_preserves_timing_and_names_failed_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Wait for all workers, keep SUITE/TEST timing lines on success, and name failed tests."""
    slow_ok_marker = tmp_path / "fast_fail_done"
    _write_fake_runner(
        tmp_path,
        f"""\
        import sys, time
        from pathlib import Path
        marker = Path({str(slow_ok_marker)!r})
        if "fail" in sys.argv[-1]:
            print("SUITE start writer.bad_uno", flush=True)
            print("TEST call writer.bad_uno.test_boom", flush=True)
            print("TEST end writer.bad_uno.test_boom FAIL assertion error", flush=True)
            print("SUITE end writer.bad_uno passed=0 failed=1", flush=True)
            marker.write_text("done", encoding="utf-8")
            raise SystemExit(1)
        deadline = time.monotonic() + 10.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        print("SUITE start writer.good_uno", flush=True)
        print("TEST call writer.good_uno.test_ok", flush=True)
        print("TEST end writer.good_uno.test_ok OK", flush=True)
        print("SUITE end writer.good_uno passed=1 failed=0", flush=True)
        """,
    )
    monkeypatch.setattr(up, "reap_stale_worker_dirs", lambda: None)
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda _path: [])

    rc = up.run_lo_uno_files(
        ["tests/writer/test_good_uno.py", "tests/writer/test_fail_uno.py"],
        lo_python=sys.executable,
        repo_root=tmp_path,
        workers=2,
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert "SUITE start writer.good_uno" in captured.out
    assert "TEST call writer.good_uno.test_ok" in captured.out
    assert "TEST end writer.good_uno.test_ok OK" in captured.out
    assert "SUITE end writer.good_uno passed=1 failed=0" in captured.out
    assert "worker 2/2 failures:" in captured.err or "worker 1/2 failures:" in captured.err
    assert "TEST end writer.bad_uno.test_boom FAIL assertion error" in captured.err

    log_line = next(line for line in captured.err.splitlines() if " log: " in line)
    log_path = Path(log_line.split(" log: ", 1)[1].strip())
    try:
        assert log_path.is_file()
    finally:
        shutil.rmtree(log_path.parent, ignore_errors=True)


def test_run_workers_emits_heartbeat_with_latest_progress_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(up, "_HEARTBEAT_INTERVAL_SEC", 0.05)
    # Keep both workers alive until the parent has read worker 1's line (the one asserted below), however late it is scheduled.
    seen = tmp_path / "progress_seen"
    orig_last_progress_line = up._last_progress_line

    def _note_progress(path: Path) -> str:
        line = orig_last_progress_line(path)
        if path.name == "worker-1.log" and line.startswith("TEST call"):
            seen.touch()
        return line

    monkeypatch.setattr(up, "_last_progress_line", _note_progress)
    script = textwrap.dedent(
        f"""\
        import time
        from pathlib import Path
        seen = Path({str(seen)!r})
        print("SUITE start writer.slow_uno", flush=True)
        print("TEST call writer.slow_uno.test_long", flush=True)
        deadline = time.monotonic() + 10.0
        while not seen.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        print("TEST end writer.slow_uno.test_long OK", flush=True)
        """
    )
    specs = [
        up.WorkerSpec(
            index=idx,
            files=[f"tests/writer/test_{idx}_uno.py"],
            cmd=[sys.executable, "-u", "-c", script],
            env=os.environ.copy(),
            cwd=tmp_path,
        )
        for idx in (1, 2)
    ]
    results, log_dir = up.run_workers(specs, label="test-hb")
    try:
        assert [res.returncode for res in results] == [0, 0]
        out = capsys.readouterr().out
        assert "running (worker 1: TEST call writer.slow_uno.test_long" in out
    finally:
        if log_dir is not None:
            shutil.rmtree(log_dir, ignore_errors=True)


def test_run_workers_reports_launch_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    specs = [
        up.WorkerSpec(
            index=1,
            files=["tests/writer/test_ok_uno.py"],
            cmd=[sys.executable, "-c", "print('ok')"],
            env=os.environ.copy(),
            cwd=tmp_path,
        ),
        up.WorkerSpec(
            index=2,
            files=["tests/writer/test_missing_uno.py"],
            cmd=[str(tmp_path / "does-not-exist-lo-python")],
            env=os.environ.copy(),
            cwd=tmp_path,
        ),
    ]
    results, log_dir = up.run_workers(specs, label="test-launch")
    rc = up.report_worker_results(results, label="test-launch", log_dir=log_dir)
    try:
        assert rc == 1
        captured = capsys.readouterr()
        assert "failed to launch worker 2" in captured.out
        assert "worker 2/2 failed (exit 1)" in captured.err
        assert "tests/writer/test_missing_uno.py" in captured.err
    finally:
        if log_dir is not None:
            shutil.rmtree(log_dir, ignore_errors=True)


def test_main_shard_cli_validation(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        up.main(["--lo-python", sys.executable, "--all", "--shard", "1"], repo_root=tmp_path)
    assert (
        up.main(
            ["--lo-python", sys.executable, "--shard", "1", "tests/writer/test_a_uno.py"],
            repo_root=tmp_path,
        )
        == 2
    )
    assert (
        up.main(["--lo-python", sys.executable, "--workers", "-1"], repo_root=tmp_path) == 2
    )
    assert (
        up.main(["--lo-python", sys.executable, "--shard", "1", "--tier", "pr"], repo_root=tmp_path)
        == 1
    )


@pytest.mark.parametrize(
    ("log_text", "expected_err"),
    [
        (
            "SUITE start writer.test_x_uno t=0.10\nSUITE end writer.test_x_uno passed=0 failed=1 t=1.20\n",
            "SUITE end writer.test_x_uno passed=0 failed=1 t=1.20",
        ),
        (
            "SUITE start writer.test_y_uno t=0.10\nTEST call writer.test_y_uno.test_boom t=0.20\nFatal Python error: Segmentation fault\n",
            "last progress: TEST call writer.test_y_uno.test_boom t=0.20",
        ),
        (
            "ERROR: officehelper module is not available; run with LibreOffice's Python.\n",
            "ERROR: officehelper module is not available",
        ),
        (
            "TEST end writer.t.test_a FAIL AssertionError: x t=3.45\n",
            "TEST end writer.t.test_a FAIL AssertionError: x t=3.45",
        ),
        (
            "TEST end writer.a.test_1 FAIL AssertionError: x t=1.00\nSUITE end writer.a passed=0 failed=1 t=1.10\nSUITE start writer.b t=1.20\nTEST call writer.b.test_boom t=1.30\nFatal Python error: Segmentation fault\n",
            "last progress: TEST call writer.b.test_boom t=1.30",
        ),
    ],
)
def test_report_worker_results_names_setup_crash_and_officehelper_failures(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    log_text: str,
    expected_err: str,
) -> None:
    log_path = tmp_path / "worker-1.log"
    log_path.write_text(log_text, encoding="utf-8")
    res = up.WorkerResult(index=1, files=["tests/writer/test_x_uno.py"], returncode=1, log_path=log_path)
    assert up.report_worker_results([res], label="test-uno") == 1
    assert expected_err in capsys.readouterr().err


def test_run_workers_ignores_second_sigterm_during_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prev_handler = signal.getsignal(signal.SIGTERM)
    cleaned: list[int] = []
    fired = False

    def _cleanup(idx: int) -> None:
        if idx == 1:
            signal.raise_signal(signal.SIGTERM)
        cleaned.append(idx)

    orig_sleep = up.time.sleep

    def _sigterm_once(seconds: float) -> None:
        nonlocal fired
        if not fired:
            fired = True
            signal.raise_signal(signal.SIGTERM)
        orig_sleep(seconds)

    monkeypatch.setattr(up.time, "sleep", _sigterm_once)
    specs = [
        up.WorkerSpec(
            index=idx,
            files=[f"tests/test_{idx}_uno.py"],
            cmd=[sys.executable, "-c", "import time; time.sleep(30)"],
            env=os.environ.copy(),
            cwd=tmp_path,
            cleanup=lambda i=idx: _cleanup(i),
        )
        for idx in (1, 2)
    ]

    log_dir: Path | None = None
    try:
        with pytest.raises(SystemExit) as exc:
            up.run_workers(specs, label="test-sigterm2")
        captured = capsys.readouterr()
        log_dir_line = next(line for line in captured.out.splitlines() if "(logs: " in line)
        log_dir = Path(log_dir_line.split("(logs: ", 1)[1].rstrip(")"))
        assert exc.value.code == 143
        assert cleaned == [1, 2]
        assert captured.err.count("interrupted (last") == 2
        assert signal.getsignal(signal.SIGTERM) == prev_handler
    finally:
        signal.signal(signal.SIGTERM, prev_handler)
        if log_dir is not None:
            shutil.rmtree(log_dir, ignore_errors=True)


def test_report_worker_results_lists_unfinished_files_and_timed_out_tests(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_path = tmp_path / "worker-1.log"
    log_path.write_text(
        textwrap.dedent(
            """\
            SUITE start writer.test_done_uno
            TEST call writer.test_done_uno.test_ok
            TEST end writer.test_done_uno.test_ok OK
            SUITE end writer.test_done_uno passed=1 failed=0
            SUITE start writer.test_wd_uno
            TEST call writer.test_wd_uno.test_slow
            TIMEOUT writer.test_wd_uno.test_slow after 240s: stopping soffice
            TEST end writer.test_wd_uno.test_slow FAIL timeout
            SUITE end writer.test_wd_uno passed=0 failed=1
            SUITE start writer.test_hung_uno
            TEST call writer.test_hung_uno.test_stuck
            """
        ),
        encoding="utf-8",
    )
    files = [
        "tests/writer/test_done_uno.py",
        "tests/writer/test_wd_uno.py",
        "tests/writer/test_hung_uno.py",
        "tests/writer/test_never_started_uno.py",
    ]
    res = up.WorkerResult(
        index=1,
        files=files,
        returncode=124,
        log_path=log_path,
        timeout_label="900s",
    )
    assert up.report_worker_results([res], label="test-bot") == 124
    err = capsys.readouterr().err
    assert "timed out after 900s (exit 124)" in err
    assert "timed out test(s): tests/writer/test_wd_uno.py::test_slow" in err
    assert "in-flight test(s): tests/writer/test_hung_uno.py::test_stuck" in err
    assert "unfinished file(s):" in err
    unfinished_section = err.split("unfinished file(s):\n", 1)[1]
    assert unfinished_section.splitlines() == [
        "  tests/writer/test_wd_uno.py",
        "  tests/writer/test_hung_uno.py",
        "  tests/writer/test_never_started_uno.py",
    ]

    # Per-test watchdog timeout reported even when worker exits non-124.
    res_wd = up.WorkerResult(
        index=1,
        files=files,
        returncode=1,
        log_path=log_path,
    )
    assert up.report_worker_results([res_wd], label="test-bot") == 1
    err_wd = capsys.readouterr().err
    assert "timed out test(s): tests/writer/test_wd_uno.py::test_slow" in err_wd


def test_report_worker_results_finished_suite_after_timeout_is_not_unfinished(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A suite that times out once and then finishes is not listed as unfinished."""
    log_path = tmp_path / "worker-1.log"
    log_path.write_text(
        textwrap.dedent(
            """\
            SUITE start edit_checks.test_edit_checks_uno
            TEST call edit_checks.test_edit_checks_uno.test_a
            TIMEOUT edit_checks.test_edit_checks_uno.test_a after 180s: stopping soffice
            TEST end edit_checks.test_edit_checks_uno.test_a FAIL timeout
            TEST call edit_checks.test_edit_checks_uno.test_b
            TEST end edit_checks.test_edit_checks_uno.test_b OK
            SUITE end edit_checks.test_edit_checks_uno passed=1 failed=1
            """
        ),
        encoding="utf-8",
    )
    files = ["tests/edit_checks/test_edit_checks_uno.py"]
    res = up.WorkerResult(
        index=1,
        files=files,
        returncode=124,
        log_path=log_path,
        timeout_label="900s",
    )
    assert up.report_worker_results([res], label="test-bot") == 124
    err = capsys.readouterr().err
    assert "timed out test(s): tests/edit_checks/test_edit_checks_uno.py::test_a" in err
    assert "unfinished file(s):" not in err
