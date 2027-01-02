# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for ``scripts/fuzz_orders.py``."""

from __future__ import annotations

import itertools
import json
import multiprocessing
from pathlib import Path
import random
import re
import shlex
import shutil
import subprocess
import sys
import types
import typing
from typing import Any

import pytest

from compute_service.formula_mirror import GeometricSessionManager
from scripts import fuzz_orders as fuzzer
from tests.compute_service import test_event_pairs, test_pool_orders
from tests.harness.order_runs import planted

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT_ROOT / "scripts" / "fuzz_orders.py"
_NEED_RESET_SPEC = {
    "owner": "compute_service.formula_mirror:GeometricSessionManager",
    "method": "_run_pass",
    "old": "need_reset_to_init = reset_namespace_per_pass and not did_reset",
    "new": "need_reset_to_init = False",
}


def _put_large_payload_and_exit(result_queue: Any, size_bytes: int, marker: str) -> None:
    result_queue.put((marker, "x" * size_bytes))


def _scenario_order_count(report: str, scenario: str) -> int:
    for line in report.splitlines():
        if line.startswith(scenario):
            match = re.search(r"(\d[\d,]*)\s+\d[\d,]*$", line)
            assert match is not None, f"Could not parse count from line: {line!r}"
            return int(match.group(1).replace(",", ""))
    raise AssertionError(f"Missing scenario {scenario!r} in report:\n{report}")


def test_fuzz_short_run_prints_every_scenario(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "compute",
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
    assert _scenario_order_count(proc.stdout, fuzzer.SCENARIO_EVENT_PAIRS) > 0, proc.stdout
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
            "compute",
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
    assert data["events"]
    assert data["trace"]
    assert data["replay"].startswith("make compute-fuzz REPLAY=")
    assert data["replay"] in proc.stdout

    replay_target = data["replay"].split("REPLAY=", 1)[1]
    replay_cmd = (
        ["make", "compute-fuzz", f"REPLAY={replay_target}"]
        if shutil.which("make") is not None
        else [sys.executable, str(SCRIPT), "compute", "--replay", replay_target]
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


def test_is_worker_error() -> None:
    assert fuzzer.is_worker_error(0, now=1.0, deadline=5.0) is True
    assert fuzzer.is_worker_error(0, now=6.0, deadline=5.0) is False
    assert fuzzer.is_worker_error(-9, now=6.0, deadline=5.0) is True


def test_failures_differing_only_in_numbers_hex_or_list_length_count_as_one_kind() -> None:
    suite = fuzzer.ComputeSuite()
    msg_a = "Sheet not quiet within 4.0s after last edit (elapsed=4.012s, running=True, after=3)"
    msg_b = "Sheet not quiet within 4.0s after last edit (elapsed=5.901s, running=True, after=17)"
    msg_hex_a = "Cell (0, 0, 0) value mismatch: got 'f9357da76459ed42', expected '5f701a2b3c4d5e6f'"
    msg_hex_b = "Cell (0, 1, 0) value mismatch: got '735ffb8a611b2fea', expected '7512deadbeef0001'"
    msg_list_a = "Session 'wb-main' lost names ['c0_1', 'c2_3'] before c1_0 without session_reset: true"
    msg_list_b = "Session 'wb-main' lost names ['c0_1', 'c2_3', 'c3_4', 'c4_0'] before c5_0 without session_reset: true"
    msg_cells_a = "Cells missing an answer: [(0, 0, 0)]"
    msg_cells_b = "Cells missing an answer: [(0, 0, 0), (0, 1, 0)]"
    msg_deadlock_a = "Deadlock at t=1.2s: client-0@Condition.wait"
    msg_deadlock_b = "Deadlock at t=3.4s: client-0@Condition.wait, client-1@Condition.wait"
    msg_dict = "call c1 answered QUEUE_TIMEOUT: {'status': 'error', 'code': 'QUEUE_TIMEOUT', 'error': 'x'}"
    msg_other = "Cell (0, 1, 0) ended with status='error'"

    def _key(scenario: str, check: str, message: str) -> fuzzer.FailureKey:
        return fuzzer.failure_key(suite, {"scenario": scenario, "check": check, "message": message})

    key_a = _key(fuzzer.SCENARIO_POOL_ORDERS, "AssertionError", msg_a)
    key_b = _key(fuzzer.SCENARIO_POOL_ORDERS, "AssertionError", msg_b)
    key_hex_a = _key(fuzzer.SCENARIO_EVENT_PAIRS, "AssertionError", msg_hex_a)
    key_hex_b = _key(fuzzer.SCENARIO_EVENT_PAIRS, "AssertionError", msg_hex_b)
    key_list_a = _key(fuzzer.SCENARIO_POOL_ORDERS, "AssertionError", msg_list_a)
    key_list_b = _key(fuzzer.SCENARIO_POOL_ORDERS, "AssertionError", msg_list_b)
    key_cells_a = _key(fuzzer.SCENARIO_PASS_ORDERS, "AssertionError", msg_cells_a)
    key_cells_b = _key(fuzzer.SCENARIO_PASS_ORDERS, "AssertionError", msg_cells_b)
    key_deadlock_a = _key(fuzzer.SCENARIO_POOL_ORDERS, "Deadlock", msg_deadlock_a)
    key_deadlock_b = _key(fuzzer.SCENARIO_POOL_ORDERS, "Deadlock", msg_deadlock_b)
    key_other = _key(fuzzer.SCENARIO_POOL_ORDERS, "AssertionError", msg_other)
    key_diff_scenario = _key(fuzzer.SCENARIO_PASS_ORDERS, "AssertionError", msg_a)
    key_diff_check = _key(fuzzer.SCENARIO_POOL_ORDERS, "RuntimeError", msg_a)

    assert key_a == key_b
    assert key_hex_a == key_hex_b
    assert key_list_a == key_list_b
    assert key_cells_a == key_cells_b
    assert key_deadlock_a == key_deadlock_b
    assert fuzzer.normalize_failure_message(msg_cells_a) == "Cells missing an answer: […]"
    assert fuzzer.normalize_failure_message(msg_deadlock_b) == "Deadlock at t=s: client-@Condition.wait"
    assert "'status': 'error', 'code': 'QUEUE_TIMEOUT', 'error': 'x'" in fuzzer.normalize_failure_message(msg_dict)
    assert key_a != key_other
    assert key_a != key_diff_scenario
    assert key_a != key_diff_check


def test_replay_command_quotes_a_path_with_spaces(tmp_path: Path) -> None:
    path = tmp_path / "fuzz results" / "a.json"
    assert shlex.split(fuzzer._replay_command_for(path, "compute-fuzz")) == ["make", "compute-fuzz", f"REPLAY={path}"]


def test_format_report_caps_printed_kinds_at_ten(tmp_path: Path) -> None:
    failures: dict[fuzzer.FailureKey, fuzzer.FailureRecord] = {}
    for idx in range(12):
        key = (fuzzer.SCENARIO_POOL_ORDERS, "AssertionError", f"failure kind {chr(ord('a') + idx)}")
        failures[key] = fuzzer.FailureRecord(
            scenario=fuzzer.SCENARIO_POOL_ORDERS,
            message=f"failure kind {chr(ord('a') + idx)}",
            replay=f"make compute-fuzz REPLAY=f-{idx}.json",
            count=1,
        )
    report = fuzzer.format_report(
        60.0,
        2,
        "abc1234",
        {},
        failures,
        out_dir=tmp_path,
        title="Compute service fuzz",
        scenarios=fuzzer.SCENARIOS,
    )
    assert "12 kinds of failure" in report
    assert "REPLAY=f-9.json" in report
    assert "REPLAY=f-10.json" not in report
    assert f"and 2 more in {tmp_path}" in report


def test_dead_worker_fails_run_and_names_worker(tmp_path: Path) -> None:
    bad_spec = json.dumps(
        {
            "owner": "compute_service.formula_mirror:GeometricSessionManager",
            "method": "sync",
            "old": "no such text",
            "new": "",
        }
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "compute",
            "--minutes",
            "0.1",
            "--jobs",
            "2",
            "--out-dir",
            str(tmp_path),
            "--planted",
            bad_spec,
        ],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "worker error" in proc.stdout, proc.stdout
    assert "compute-fuzz-" in proc.stdout, proc.stdout
    assert "code 1" in proc.stdout, proc.stdout


def test_wind_down_drains_large_worker_messages() -> None:
    ctx = multiprocessing.get_context("spawn")
    task_queue: Any = ctx.Queue()
    result_queue: Any = ctx.Queue()
    stop_event: Any = ctx.Event()
    size_bytes = 300_000
    workers = []
    current_by_name: dict[str, Any] = {}
    for idx in range(2):
        name = f"large-msg-{idx}"
        current_by_name[name] = ctx.Array("c", fuzzer._CURRENT_ITEM_BYTES, lock=False)
        proc = ctx.Process(target=_put_large_payload_and_exit, args=(result_queue, size_bytes, name), name=name)
        proc.start()
        workers.append(proc)

    received: list[tuple[str, int]] = []
    reported: set[str] = set()
    worker_errors: list[str] = []
    fuzzer._wind_down_workers(
        workers,
        task_queue,
        result_queue,
        stop_event,
        lambda msg: received.append((msg[0], len(msg[1]))),
        current_by_name=current_by_name,
        reported_workers=reported,
        worker_errors=worker_errors,
        join_grace_sec=5.0,
    )
    assert worker_errors == []
    assert sorted(received) == [("large-msg-0", size_bytes), ("large-msg-1", size_bytes)]


def test_stuck_worker_reports_current_pair(tmp_path: Path) -> None:
    stuck_spec = {
        "owner": "compute_service.formula_mirror:GeometricSessionManager",
        "method": "_run_pass",
        "old": "            if gen_changed and not pass_obj.kernel_restarted:",
        "new": "            while True:\n                pass\n            if False:",
    }
    driver = (
        "import json, sys; from pathlib import Path; "
        "from scripts import fuzz_orders as f; "
        'f.ComputeSuite.warmup_tasks = lambda self: [("warmup", "pair (run, other_crash)", "run", "other_crash")]; '
        "f._JOIN_GRACE_SEC = 0.5; "
        f"spec = json.loads({json.dumps(json.dumps(stuck_spec))}); "
        f"rc, report = f.run_fuzz(minutes=1.5/60, jobs=2, out_dir=Path({str(tmp_path)!r}), planted_spec=spec, shrink_sec=0, suite=f.ComputeSuite()); "
        "print(report); sys.exit(rc)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", driver],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "worker error" in proc.stdout, proc.stdout
    assert "did not exit before join deadline (terminated)" in proc.stdout, proc.stdout
    assert "pair (run, other_crash)" in proc.stdout, proc.stdout


def test_failure_is_saved_when_a_later_order_in_the_batch_hangs(tmp_path: Path) -> None:
    spec = {
        "owner": "scripts.fuzz_orders:ComputeSuite",
        "method": "run_one",
        "old": "    ovr = overrides or {}\n",
        "new": (
            "    globals()['_N'] = n = globals().get('_N', 0) + 1\n"
            "    while n == 2:\n"
            "        pass\n"
            "    if n == 1:\n"
            "        return {'scenario': scenario, 'mode_config': mode_config, 'seed': seed, 'line_trace': False,\n"
            "                'overrides': {}, 'check': 'AssertionError', 'message': 'first order failed',\n"
            "                'events': [], 'trace': []}\n"
            "    ovr = overrides or {}\n"
        ),
    }
    driver = (
        "import json, sys; from pathlib import Path; "
        "from scripts import fuzz_orders as f; "
        "f.ComputeSuite.warmup_tasks = lambda self: []; "
        "f._JOIN_GRACE_SEC = 0.5; "
        f"spec = json.loads({json.dumps(json.dumps(spec))}); "
        f"rc, report = f.run_fuzz(minutes=1.5/60, jobs=1, out_dir=Path({str(tmp_path)!r}), planted_spec=spec, shrink_sec=0, suite=f.ComputeSuite()); "
        "print(report); sys.exit(rc)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", driver],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "1 kind of failure" in proc.stdout, proc.stdout
    assert "terminated" in proc.stdout, proc.stdout
    saved = list(tmp_path.glob("*.json"))
    assert len(saved) == 1, f"Expected 1 saved failure file, got {saved}\n{proc.stdout}"


def test_planted_option_is_hidden_from_help() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "compute", "--help"],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    assert "--planted" not in proc.stdout
    assert "--replay" in proc.stdout


def test_pool_modes_exclude_line_trace() -> None:
    expected = tuple(m for m in typing.get_args(test_pool_orders.RunMode) if m != "line_trace")
    assert "line_trace" not in fuzzer.POOL_MODES
    assert fuzzer.POOL_MODES == expected


@pytest.mark.parametrize(
    ("scenario", "mode_config"),
    [
        (fuzzer.SCENARIO_PASS_ORDERS, {"mode": "healthy"}),
        (fuzzer.SCENARIO_POOL_ORDERS, {"mode": "healthy"}),
        (fuzzer.SCENARIO_CHAINS_10, {}),
        (fuzzer.SCENARIO_CHAINS_20, {}),
        (fuzzer.SCENARIO_CHAINS_50, {}),
    ],
)
@pytest.mark.parametrize("use_line_trace", [False, True])
def test_run_one_order_each_round_scenario(scenario: str, mode_config: dict[str, object], use_line_trace: bool) -> None:
    res = fuzzer.ComputeSuite().run_one(scenario, mode_config, seed=3, use_line_trace=use_line_trace)
    assert res is None, res


def test_planted_value_mismatch_two_seeds_give_one_key() -> None:
    suite = fuzzer.ComputeSuite()
    keys: set[fuzzer.FailureKey] = set()
    hits = 0
    with planted(
        GeometricSessionManager,
        "_run_pass",
        "need_reset_to_init = reset_namespace_per_pass and not did_reset",
        "need_reset_to_init = False",
    ):
        for seed in range(40):
            res = suite.run_one(fuzzer.SCENARIO_PASS_ORDERS, {"mode": "healthy"}, seed, use_line_trace=False)
            if res is None:
                continue
            keys.add(fuzzer.failure_key(suite, res))
            hits += 1
            if hits >= 2:
                break
    assert hits == 2
    assert len(keys) == 1, keys


def test_shrunk_payload_has_overrides_and_replays(tmp_path: Path) -> None:
    with planted(
        GeometricSessionManager,
        "_run_pass",
        "need_reset_to_init = reset_namespace_per_pass and not did_reset",
        "need_reset_to_init = False",
    ):
        initial = None
        for seed in range(40):
            res = fuzzer.ComputeSuite().run_one(fuzzer.SCENARIO_PASS_ORDERS, {"mode": "healthy"}, seed, use_line_trace=False)
            if res is not None:
                initial = res
                break
        assert initial is not None
        shrunk = fuzzer.ComputeSuite().shrink_failure(initial, lambda: False, float("inf"), max_sec=30.0)
    assert shrunk["overrides"], shrunk

    artifact = tmp_path / "shrunk.json"
    artifact.write_text(json.dumps({**shrunk, "suite": "compute", "planted": _NEED_RESET_SPEC}), encoding="utf-8")
    assert fuzzer.run_replay(artifact, fuzzer.ComputeSuite()) == 1


def test_pair_sweep_continues_past_first_failing_step() -> None:
    failures: list[dict[str, Any]] = []
    with planted(
        GeometricSessionManager,
        "_run_pass",
        "if gen_changed and not pass_obj.kernel_restarted:",
        "if False:",
    ):
        steps_run = fuzzer.ComputeSuite().sweep_event_pair("run", "other_crash", lambda: False, failures.append)
    assert steps_run > 22, f"Expected sweep to continue past step 21, ran {steps_run} steps"
    assert len(failures) > 1, failures
    first_payload = failures[0]
    assert first_payload["events"]
    assert first_payload["trace"]


def test_pair_sweep_stops_when_event_a_is_broken() -> None:
    failures: list[dict[str, Any]] = []
    with planted(
        GeometricSessionManager,
        "sync",
        "        session.cond.notify_all()",
        "        pass",
    ):
        steps_run = fuzzer.ComputeSuite().sweep_event_pair("edit_code", "edit_data", lambda: False, failures.append)
    assert steps_run == 1, f"Expected bound failure to stop sweep at 1 step, ran {steps_run}"
    assert len(failures) == 1
    assert "not quiet within" in str(failures[0]["message"])


def test_pair_failure_carries_order_run() -> None:
    with planted(
        GeometricSessionManager,
        "sync",
        "        session.cond.notify_all()",
        "        pass",
    ):
        with pytest.raises(test_event_pairs.PairFailure) as exc_info:
            test_event_pairs.run_event_pair("edit_code", "edit_code", 0)
    run_obj = exc_info.value.order_run
    assert run_obj is not None
    assert run_obj.events
    assert run_obj.scheduler is not None
    assert run_obj.scheduler.trace


def test_chat_scenarios_come_from_order_test_functions() -> None:
    from tests.acp import test_acp_orders
    from tests.harness.chat_sim import SCENARIOS
    from tests.harness.voice_sim import VOICE_SCENARIOS

    expected = (
        {"main_thread", "sub_agent", "mcp_server", "mcp_client"}
        | set(SCENARIOS)
        | set(VOICE_SCENARIOS)
        | {f"acp_{name}" for name in fuzzer.order_scenarios_from_module(test_acp_orders)}
    )
    if sys.platform.startswith("linux"):
        expected.add("tunnel")
    names = fuzzer.chat_order_scenarios()
    assert len(names) == len(set(names))
    assert set(names) == expected


@pytest.mark.parametrize("scenario", ["sub_agent", "mcp_server", "mcp_client", "acp_calm"])
def test_chat_run_one_direct_scenarios(scenario: str, capsys: pytest.CaptureFixture[str]) -> None:
    res = fuzzer.ChatSuite().run_one(scenario, {"early_jump": 0.0}, seed=0, use_line_trace=False)
    assert res is None, res
    assert capsys.readouterr().out == ""


def test_order_scenarios_from_module_keeps_matching_functions() -> None:
    module = types.ModuleType("fake_orders")

    def test_keep_orders() -> None:
        return None

    def test_skip_other() -> None:
        return None

    test_keep_orders.__module__ = module.__name__
    test_skip_other.__module__ = module.__name__
    module.test_keep_orders = test_keep_orders
    module.test_skip_other = test_skip_other
    assert fuzzer.order_scenarios_from_module(module) == ("keep",)


def test_chat_fuzz_short_run_prints_report(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "chat",
            "--minutes",
            "0.08",
            "--jobs",
            "1",
            "--seed",
            "17",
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
    assert "Chat orders fuzz," in proc.stdout
    assert "0 kinds of failure" in proc.stdout
    assert _scenario_order_count(proc.stdout, "main_thread") + _scenario_order_count(proc.stdout, "one") > 0, proc.stdout


def test_chat_planted_fault_saves_file_and_replays(tmp_path: Path) -> None:
    planted_spec = json.dumps(
        {
            "owner": "plugin.framework.stream_batch:BatchingStreamQueue",
            "method": "_emit_pending_locked",
            "old": "self._runs = []",
            "new": "self._runs = self._runs[-1:]",
        }
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "chat",
            "--minutes",
            "0.12",
            "--jobs",
            "1",
            "--seed",
            "17",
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
    assert "of failure" in proc.stdout, proc.stdout
    assert "stored piece" in proc.stdout, proc.stdout

    saved = sorted(tmp_path.glob("*.json"))
    assert saved, f"Expected a saved failure file, got {saved}\n{proc.stdout}"
    data = json.loads(saved[0].read_text(encoding="utf-8"))
    assert data["seed"] is not None
    assert data["scenario"]
    assert "line_trace" in data
    assert data["replay"].startswith("make chat-fuzz REPLAY=")
    assert "make chat-fuzz REPLAY=" in proc.stdout

    replay_target = data["replay"].split("REPLAY=", 1)[1]
    replay_cmd = (
        ["make", "chat-fuzz", f"REPLAY={replay_target}"]
        if shutil.which("make") is not None
        else [sys.executable, str(SCRIPT), "chat", "--replay", replay_target]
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
    assert f"seed={data['seed']}" in replay_proc.stderr, replay_proc.stdout + replay_proc.stderr
    assert data["check"] in replay_proc.stderr, replay_proc.stdout + replay_proc.stderr
    assert data["message"].splitlines()[0][:48] in replay_proc.stderr, replay_proc.stdout + replay_proc.stderr


def test_chat_suite_builds_without_uno() -> None:
    code = (
        "import sys; "
        "sys.modules['uno'] = None; "
        "sys.modules['pyuno'] = None; "
        "from scripts.fuzz_orders import suite_for; "
        "suite_for('chat'); "
        "sys.exit(0)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_chat_quoted_assertions_count_as_one_kind() -> None:
    suite = fuzzer.ChatSuite()
    painted_a = "piece 'A2.2 ' painted twice"
    painted_b = "piece 'B9.9 ' painted twice"
    edit_a = "Edit Selection 1 task 'hi' applied 'a' != sent 'ab'"
    edit_b = "Edit Selection 1 task 'hi' applied 'abcdef' != sent 'abcdefgh'"
    stored_once = "stopped send 1 stored piece 'A1.1 ' more than once"
    lo_a = "exception reached LibreOffice: AttributeError(\"'NoneType' object has no attribute 'cancel'\")"
    lo_b = "exception reached LibreOffice: AttributeError(\"'SendCancellation' object has no attribute 'turn'\")"
    attr_a = "AttributeError(\"'NoneType' object has no attribute 'cancel'\")"
    attr_b = "AttributeError(\"'SendCancellation' object has no attribute 'turn'\")"
    errored_a = (
        "Edit Selection 1 task 'As1t0' errored unexpectedly "
        "(idx=0, other_chat_busy=False, error=\"'NoneType' object has no attribute 'cancel'\")"
    )
    errored_b = (
        "Edit Selection 1 task 'As1t0' errored unexpectedly "
        "(idx=0, other_chat_busy=False, error=\"'SendCancellation' object has no attribute 'turn'\")"
    )
    image_a = (
        'image send 1 produced neither an answer nor a chosen tool failure '
        '(got "[image_generate: Tool execution failed: \'NoneType\' object has no attribute \'cancel\']")'
    )
    image_b = (
        'image send 1 produced neither an answer nor a chosen tool failure '
        '(got "[image_generate: Tool execution failed: \'SendCancellation\' object has no attribute \'turn\']")'
    )

    def _key(check: str, message: str) -> fuzzer.FailureKey:
        return fuzzer.failure_key(suite, {"scenario": "one", "check": check, "message": message})

    assert _key("AssertionError", painted_a) == _key("AssertionError", painted_b)
    assert _key("AssertionError", edit_a) == _key("AssertionError", edit_b)
    assert _key("AssertionError", painted_a) != _key("AssertionError", stored_once)
    assert _key("AssertionError", lo_a) != _key("AssertionError", lo_b)
    assert _key("AttributeError", attr_a) != _key("AttributeError", attr_b)
    assert _key("AssertionError", errored_a) != _key("AssertionError", errored_b)
    assert _key("AssertionError", image_a) != _key("AssertionError", image_b)


def test_chat_line_and_early_jump_shares() -> None:
    suite = fuzzer.ChatSuite()
    rng = random.Random(1)
    seeds = itertools.count(0)
    n = 0
    line = 0
    early = 0
    for round_idx in range(400):
        for _kind, items in suite.make_round_tasks(rng, seeds, round_idx):
            for _scenario, mode_config, _seed, use_line in items:
                n += 1
                if use_line:
                    line += 1
                if mode_config["early_jump"]:
                    early += 1
    assert abs(line / n - 0.25) < 0.03
    assert abs(early / n - 0.10) < 0.03


def test_replay_wrong_suite_prints_make_target_and_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "one-1.json"
    path.write_text(json.dumps({"suite": "chat", "scenario": "one", "seed": 1}), encoding="utf-8")
    assert fuzzer.run_replay(path, fuzzer.ComputeSuite()) == 2
    err = capsys.readouterr().err
    assert "make chat-fuzz REPLAY=" in err
