# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/uno_parallel.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import textwrap

import pytest

from scripts import lo_kill
from scripts import uno_parallel as up


def _write_fake_runner(root: Path, body: str) -> None:
    """Create a minimal ``plugin/testing_runner.py`` runnable via ``python -m plugin.testing_runner``."""
    pkg = root / "plugin"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "testing_runner.py").write_text(textwrap.dedent(body), encoding="utf-8")


def test_split_files_evenly_balances_counts_and_covers_all_files() -> None:
    assert up.split_files_evenly([]) == []
    for total in (1, 2, 3, 7, 8, 9, 10, 40):
        files = [f"tests/test_{idx}_uno.py" for idx in range(total)]
        chunks = up.split_files_evenly(files, 3)
        assert len(chunks) == min(3, total)
        sizes = [len(chunk) for chunk in chunks]
        assert max(sizes) - min(sizes) <= 1
        flat = [item for chunk in chunks for item in chunk]
        assert sorted(flat) == sorted(files)
        assert len(flat) == len(set(flat))

    with pytest.raises(ValueError):
        up.split_files_evenly(["a.py"], 0)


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
    monkeypatch.setattr(lo_kill, "office_pids_under", lambda path: (killed_under.append(Path(path)), [])[1])

    files = [f"tests/writer/test_f{idx}_uno.py" for idx in range(up.UNO_PARALLEL_THRESHOLD + 1)]
    rc = up.run_lo_uno_files(files, lo_python=sys.executable, repo_root=tmp_path)
    assert rc == 0

    rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(sync_dir.glob("*.json"))]
    assert len(rows) == 3
    tmpdirs = [Path(row["tmpdir"]) for row in rows]
    assert len(set(tmpdirs)) == 3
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
    assert "all 3 workers passed" in out


def test_run_lo_uno_files_aggregates_worker_failure_and_cleans_only_own_office(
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

    monkeypatch.setattr(lo_kill, "office_pids_under", _fake_pids)
    monkeypatch.setattr(lo_kill, "kill", killed_pids.extend)

    files = [f"tests/writer/test_f{idx}_uno.py" for idx in range(8)]
    rc = up.run_lo_uno_files(files, lo_python=sys.executable, repo_root=tmp_path)
    assert rc == 7
    assert len(killed_under) == 3
    assert all(not path.exists() for path in killed_under)
    assert killed_pids == [4201, 4202, 4203]

    captured = capsys.readouterr()
    assert "boom in worker for test_f1_uno.py" in captured.out
    assert "failed (exit 7)" in captured.err
    assert "tests/writer/test_f1_uno.py" in captured.err


def test_main_all_discovers_uno_files_and_skips_probe_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for rel in (
        "tests/writer/test_a_uno.py",
        "tests/writer/test_b_uno.py",
        "tests/_wa_probe_1234/test_temp_uno.py",
        "tests/demo/test_demo_video_uno.py",
        "tests/writer/test_unit.py",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")

    seen: list[list[str]] = []

    def _fake_run(files: list[str], *, lo_python: str, repo_root: Path) -> int:
        seen.append(list(files))
        assert lo_python == sys.executable
        assert repo_root == tmp_path
        return 0

    monkeypatch.setattr(up, "run_lo_uno_files", _fake_run)
    assert up.main(["--lo-python", sys.executable, "--all"], repo_root=tmp_path) == 0
    assert seen == [["tests/writer/test_a_uno.py", "tests/writer/test_b_uno.py"]]
