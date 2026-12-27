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
import sys
import textwrap
import time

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
    rc = up.run_lo_uno_files(files, lo_python=sys.executable, repo_root=tmp_path)
    assert rc == 0

    rows = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["args"] == [str(tmp_path / rel) for rel in files]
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
    assert len(rows) == UNO_SHARD_COUNT
    tmpdirs = [Path(row["tmpdir"]) for row in rows]
    assert len(set(tmpdirs)) == UNO_SHARD_COUNT
    assert all(not path.exists() for path in tmpdirs)
    assert set(killed_under) == set(tmpdirs)
    assert unrelated_dir.is_dir()

    counts = sorted(len(row["args"]) for row in rows)
    assert counts == [2, 2, 3]
    seen_files = sorted(arg for row in rows for arg in row["args"])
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
    assert len(killed_under) == UNO_SHARD_COUNT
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


def test_main_all_launches_runner_shards_without_file_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    seen_args = sorted(json.loads(p.read_text(encoding="utf-8"))["args"] for p in sync_dir.glob("*.json"))
    assert seen_args == [["--shard", str(idx)] for idx in range(1, UNO_SHARD_COUNT + 1)]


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

    orig_wait = up.subprocess.Popen.wait

    def _interrupt_after_ready(self, timeout=None):  # type: ignore[no-untyped-def]
        if timeout is None:
            deadline = time.monotonic() + 10.0
            while len(list(ready_dir.iterdir())) < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
            raise KeyboardInterrupt()
        return orig_wait(self, timeout=timeout)

    monkeypatch.setattr(up.subprocess.Popen, "wait", _interrupt_after_ready)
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


def test_uno_worker_chunks_threshold() -> None:
    six = [f"tests/writer/test_f{idx}_uno.py" for idx in range(6)]
    assert up.uno_worker_chunks(six) == [six]

    seven = [f"tests/writer/test_f{idx}_uno.py" for idx in range(7)]
    chunks = up.uno_worker_chunks(seven)
    assert len(chunks) == UNO_SHARD_COUNT
    assert sorted(path for chunk in chunks for path in chunk) == sorted(seven)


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
