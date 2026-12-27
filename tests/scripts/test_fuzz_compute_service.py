# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for ``scripts/fuzz_compute_service.py``."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

from scripts import fuzz_compute_service as fuzzer

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT_ROOT / "scripts" / "fuzz_compute_service.py"


def test_fuzz_short_run_prints_every_scenario(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--minutes",
            "0.05",
            "--jobs",
            "1",
            "--out-dir",
            str(tmp_path),
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Compute service fuzz," in proc.stdout
    for name in fuzzer.SCENARIOS:
        assert any(line.startswith(name) for line in proc.stdout.splitlines()), (
            f"Missing scenario {name!r} in report:\n{proc.stdout}"
        )
    assert "0 kinds of failure" in proc.stdout


def test_planted_fault_reports_once_saves_file_and_replays(tmp_path: Path) -> None:
    planted_spec = json.dumps(
        {
            "owner": "compute_service.formula_mirror:GeometricSessionManager",
            "method": "sync",
            "old": "        session.cond.notify_all()",
            "new": "        pass",
        }
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--minutes",
            "0.06",
            "--jobs",
            "2",
            "--out-dir",
            str(tmp_path),
            "--planted",
            planted_spec,
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "1 kind of failure" in proc.stdout, proc.stdout
    assert "not quiet within" in proc.stdout, proc.stdout

    saved = list(tmp_path.glob("*.json"))
    assert len(saved) == 1, f"Expected 1 saved failure file, got {saved}\n{proc.stdout}"
    data = json.loads(saved[0].read_text(encoding="utf-8"))
    assert data["check"] == "AssertionError"
    assert "not quiet within" in data["message"]
    assert data["replay"].startswith("make compute-fuzz REPLAY=")
    assert data["replay"] in proc.stdout

    replay_target = data["replay"].split("REPLAY=", 1)[1]
    replay_cmd = (
        ["make", "compute-fuzz", f"REPLAY={replay_target}"]
        if shutil.which("make") is not None
        else [sys.executable, str(SCRIPT), "--replay", replay_target]
    )
    replay_proc = subprocess.run(
        replay_cmd,
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert replay_proc.returncode != 0, replay_proc.stdout + replay_proc.stderr
    assert "not quiet within" in replay_proc.stderr, replay_proc.stdout + replay_proc.stderr


def test_failures_differing_only_in_numbers_count_as_one_kind() -> None:
    msg_a = "Sheet not quiet within 4.0s after last edit (elapsed=4.012s, running=True, after=3)"
    msg_b = "Sheet not quiet within 4.0s after last edit (elapsed=5.901s, running=True, after=17)"
    msg_other = "Cell (0, 1, 0) ended with status='error'"

    key_a = fuzzer.failure_key(fuzzer.SCENARIO_POOL_ORDERS, "AssertionError", msg_a)
    key_b = fuzzer.failure_key(fuzzer.SCENARIO_POOL_ORDERS, "AssertionError", msg_b)
    key_other = fuzzer.failure_key(fuzzer.SCENARIO_POOL_ORDERS, "AssertionError", msg_other)
    key_diff_scenario = fuzzer.failure_key(fuzzer.SCENARIO_PASS_ORDERS, "AssertionError", msg_a)
    key_diff_check = fuzzer.failure_key(fuzzer.SCENARIO_POOL_ORDERS, "RuntimeError", msg_a)

    assert key_a == key_b
    assert key_a != key_other
    assert key_a != key_diff_scenario
    assert key_a != key_diff_check


def test_planted_option_is_hidden_from_help() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    assert "--planted" not in proc.stdout
    assert "--replay" in proc.stdout
