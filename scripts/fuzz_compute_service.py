#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Overnight multi-process concurrency fuzzer for the compute service.

Runs in two phases across ``spawn`` worker processes:
1. Sweeps every non-excluded event pair in ``tests/compute_service/test_event_pairs.py``
   at every landing step ``k``.
2. Loops rounds of ``pass orders``, ``pool orders``, ``chains of 10``, ``chains of 20``,
   and ``chains of 50`` with fresh seeds (enabling ``Scheduler`` ``line_files`` on 1 in 10
   runs) until the time budget expires or Ctrl+C arrives.

Failures do not stop the run. Distinct failures (grouped by scenario, exception class,
and message with numbers stripped) are saved once under ``build/compute-fuzz/``, then
shrunk for at most 60 seconds (fewer events, then fewer threads).
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import dataclass
import importlib
import json
import multiprocessing
import os
from pathlib import Path
import queue
import random
import re
import signal
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any, ContextManager, cast

if TYPE_CHECKING:
    from multiprocessing.context import SpawnProcess
    from multiprocessing.queues import Queue
    from multiprocessing.synchronize import Event as MpEvent

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.compute_service import test_event_pairs, test_pass_orders, test_pool_orders
from tests.harness.compute_events import EVENTS, exclusion_reason
from tests.harness.compute_sim import OrderFailure, OrderRun, planted, run_orders
from tests.harness.thread_scheduler import random_chooser

SCENARIO_EVENT_PAIRS = "event pairs"
SCENARIO_PASS_ORDERS = "pass orders"
SCENARIO_POOL_ORDERS = "pool orders"
SCENARIO_CHAINS_10 = "chains of 10"
SCENARIO_CHAINS_20 = "chains of 20"
SCENARIO_CHAINS_50 = "chains of 50"

SCENARIOS: tuple[str, ...] = (
    SCENARIO_EVENT_PAIRS,
    SCENARIO_PASS_ORDERS,
    SCENARIO_POOL_ORDERS,
    SCENARIO_CHAINS_10,
    SCENARIO_CHAINS_20,
    SCENARIO_CHAINS_50,
)

# Pass-order scenario configurations mirroring tests/compute_service/test_pass_orders.py.
PASS_MODES: tuple[dict[str, Any], ...] = (
    {"mode": "healthy"},
    {"mode": "other_wb"},
    {"mode": "other_crash", "workers": 1},
    {"mode": "external_reset"},
    {"mode": "own_faults"},
    {"mode": "healthy", "separate_poller": False, "mirror_idle_sec": 0.15},
)

POOL_MODES: tuple[test_pool_orders.RunMode, ...] = (
    "healthy",
    "recycling",
    "faults",
    "idle",
    "shutdown",
    "line_trace",
)

_DEFAULT_OUT_DIR = Path("build/compute-fuzz")
_MAX_SHRINK_SEC = 60.0
_LINE_SHARE = 0.25
_LINE_TRACE_ONE_IN = 10
_MAX_SAVED_TRACE = 500
_MAX_REPORT_MSG_LEN = 72
_ROUND_BATCH_SIZE = 10
_CHAIN_50_BATCH_SIZE = 4
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_WS_RE = re.compile(r"\s+")

FailureKey = tuple[str, str, str]


@dataclass
class FailureRecord:
    """One deduplicated failure kind tracked by the coordinator."""

    key: FailureKey
    scenario: str
    check: str
    message: str
    path: Path
    replay: str
    count: int = 1


def normalize_failure_message(message: str) -> str:
    """Strip numbers and collapse whitespace so failures differing only in numbers match."""
    first_line = message.splitlines()[0] if message else ""
    stripped = _NUMBER_RE.sub("", first_line)
    return _WS_RE.sub(" ", stripped).strip()


def failure_key(scenario: str, check: str, message: str) -> FailureKey:
    """Return the deduplication key for a failure."""
    return (scenario, check, normalize_failure_message(message))


def format_duration(seconds: float) -> str:
    """Format elapsed seconds for the one-screen report header."""
    total = max(0, int(round(seconds)))
    if total >= 3600:
        hours, rem = divmod(total, 3600)
        return f"{hours} h {rem // 60} min"
    if total >= 60:
        return f"{total // 60} min"
    return f"{total} s"


def _default_jobs() -> int:
    return max(1, (os.cpu_count() or 2) - 1)


def _git_commit() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except OSError:
        return "unknown"
    out = proc.stdout.strip()
    return out if proc.returncode == 0 and out else "unknown"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _allocate_artifact_path(out_dir: Path, payload: dict[str, Any]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    scenario_slug = _slug(str(payload["scenario"]))
    if payload["scenario"] == SCENARIO_EVENT_PAIRS:
        stem = f"{scenario_slug}-{_slug(str(payload['event_a']))}-{_slug(str(payload['event_b']))}-{payload['step']}"
    else:
        stem = f"{scenario_slug}-{payload['seed']}"
    candidate = out_dir / f"{stem}.json"
    suffix = 2
    while candidate.exists():
        candidate = out_dir / f"{stem}-{suffix}.json"
        suffix += 1
    return candidate


def _replay_command_for(path: Path) -> str:
    try:
        rel = path.resolve().relative_to(REPO_ROOT.resolve())
        target = rel.as_posix()
    except ValueError:
        target = str(path)
    return f"make compute-fuzz REPLAY={target}"


def _write_artifact(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def _resolve_owner(spec: str) -> Any:
    module_name, attr_path = spec.split(":", 1)
    obj: Any = importlib.import_module(module_name)
    for part in attr_path.split("."):
        obj = getattr(obj, part)
    return obj


def _planted_context(planted_spec: dict[str, str] | None) -> ContextManager[None]:
    if planted_spec is None:
        return nullcontext()
    owner = _resolve_owner(planted_spec["owner"])
    return planted(owner, planted_spec["method"], planted_spec["old"], planted_spec["new"])


def _line_trace_kwargs(use_line_trace: bool, seed: int) -> dict[str, Any]:
    if not use_line_trace:
        return {}
    return {
        "line_files": test_pool_orders._LINE_FILES,  # noqa: SLF001
        "line_share": _LINE_SHARE,
        "line_seed": seed,
    }


def _chain_length(scenario: str) -> int:
    if scenario == SCENARIO_CHAINS_10:
        return 10
    if scenario == SCENARIO_CHAINS_20:
        return 20
    if scenario == SCENARIO_CHAINS_50:
        return 50
    raise ValueError(f"Not a chain scenario: {scenario!r}")


def _run_one_order(
    scenario: str,
    mode_config: dict[str, Any],
    seed: int,
    *,
    use_line_trace: bool,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Execute one order through ``run_orders``. Returns a failure payload or ``None``."""
    ovr = overrides or {}
    lt_kwargs = _line_trace_kwargs(use_line_trace, seed)
    captured: list[OrderRun] = []

    def _run_scenario(run: OrderRun) -> None:
        captured.append(run)
        if scenario == SCENARIO_PASS_ORDERS:
            test_pass_orders._run_pass_order_scenario(  # noqa: SLF001
                random_chooser(run.seed),
                run,
                mode=mode_config["mode"],
                workers=ovr.get("workers", mode_config.get("workers")),
                separate_poller=ovr.get("separate_poller", mode_config.get("separate_poller")),
                mirror_idle_sec=mode_config.get("mirror_idle_sec"),
                steps_override=ovr.get("steps"),
                **lt_kwargs,
            )
        elif scenario == SCENARIO_POOL_ORDERS:
            pool_mode = cast("test_pool_orders.RunMode", mode_config["mode"])
            test_pool_orders._run_pool_order_scenario(  # noqa: SLF001
                run,
                mode=pool_mode,
                workers_override=ovr.get("workers"),
                clients_override=ovr.get("clients"),
                calls_override=ovr.get("calls"),
                **({} if pool_mode == "line_trace" else lt_kwargs),
            )
        else:
            length = int(ovr.get("length", _chain_length(scenario)))
            test_event_pairs._run_event_chain(run, length, **lt_kwargs)  # noqa: SLF001

    try:
        run_orders(_run_scenario, [seed], respect_env=False)
    except OrderFailure as exc:
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        run_obj = captured[-1] if captured else None
        events = list(run_obj.events) if run_obj is not None else []
        raw_trace = run_obj.scheduler.trace[-_MAX_SAVED_TRACE:] if (run_obj is not None and run_obj.scheduler is not None) else []
        trace = [[t, name, where] for t, name, where in raw_trace]
        return {
            "scenario": scenario,
            "mode_config": mode_config,
            "seed": seed,
            "line_trace": use_line_trace,
            "overrides": dict(ovr),
            "check": type(cause).__name__,
            "message": str(cause),
            "events": events,
            "trace": trace,
        }
    return None


def _parse_pair_failure_sections(text: str) -> tuple[list[str], list[str]]:
    events: list[str] = []
    trace: list[str] = []
    target: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("Requests and replies ("):
            target = events
            continue
        if line.startswith("Last ") and "trace steps:" in line:
            target = trace
            continue
        if line.startswith("Replay:"):
            target = None
            continue
        if target is not None and line.startswith("  "):
            target.append(line[2:])
    return events, trace


def _run_event_pair_sweep(
    event_a: str,
    event_b: str,
    stop_event: MpEvent,
    deadline: float,
) -> tuple[int, dict[str, Any] | None]:
    """Sweep one non-excluded ``(event_a, event_b)`` pair across all steps of ``event_a``."""
    steps_run = 0
    step = 0
    while not stop_event.is_set() and time.monotonic() < deadline:
        steps_run += 1
        try:
            outcome = test_event_pairs.run_event_pair(event_a, event_b, step)
        except test_event_pairs.PairFailure as exc:
            cause = exc.__cause__ if exc.__cause__ is not None else exc
            events, trace = _parse_pair_failure_sections(str(exc))
            return steps_run, {
                "scenario": SCENARIO_EVENT_PAIRS,
                "event_a": event_a,
                "event_b": event_b,
                "step": step,
                "seed": None,
                "line_trace": False,
                "overrides": {},
                "check": type(cause).__name__,
                "message": str(cause),
                "events": events,
                "trace": trace,
            }
        step += 1
        if outcome.b_after_a:
            return steps_run, None
    return steps_run, None


def _shrink_failure(
    payload: dict[str, Any],
    stop_event: MpEvent,
    deadline: float,
    max_sec: float,
) -> dict[str, Any]:
    """Try fewer events, then fewer threads, keeping the same failure key."""
    scenario = str(payload["scenario"])
    if scenario == SCENARIO_EVENT_PAIRS:
        return payload

    target_key = failure_key(scenario, str(payload["check"]), str(payload["message"]))
    shrink_end = min(deadline, time.monotonic() + max_sec)
    mode_config = dict(payload["mode_config"])
    seed = int(payload["seed"])
    use_line_trace = bool(payload["line_trace"])
    best_ovr = dict(payload.get("overrides") or {})
    best_payload = payload

    def _try(candidate: dict[str, Any]) -> bool:
        nonlocal best_ovr, best_payload
        if stop_event.is_set() or time.monotonic() >= shrink_end:
            return False
        res = _run_one_order(
            scenario,
            mode_config,
            seed,
            use_line_trace=use_line_trace,
            overrides=candidate,
        )
        if res is None:
            return False
        res_key = failure_key(scenario, str(res["check"]), str(res["message"]))
        if res_key != target_key:
            return False
        best_ovr = dict(candidate)
        best_payload = res
        return True

    if scenario == SCENARIO_PASS_ORDERS:
        for steps in range(0, 12):
            if stop_event.is_set() or time.monotonic() >= shrink_end:
                break
            if _try({**best_ovr, "steps": steps}):
                break
        if "separate_poller" not in mode_config or mode_config["separate_poller"] is not False:
            _try({**best_ovr, "separate_poller": False})
        if mode_config.get("workers") != 1:
            _try({**best_ovr, "workers": 1})
    elif scenario == SCENARIO_POOL_ORDERS:
        default_calls = 6 if mode_config["mode"] == "recycling" else 4
        for calls in range(1, default_calls):
            if stop_event.is_set() or time.monotonic() >= shrink_end:
                break
            if _try({**best_ovr, "calls": calls}):
                break
        for clients in range(1, 4):
            if stop_event.is_set() or time.monotonic() >= shrink_end:
                break
            if _try({**best_ovr, "clients": clients}):
                break
        _try({**best_ovr, "workers": 1})
    else:
        max_len = _chain_length(scenario)
        for length in range(1, max_len):
            if stop_event.is_set() or time.monotonic() >= shrink_end:
                break
            if _try({**best_ovr, "length": length}):
                break

    return best_payload


def _worker_main(
    task_queue: Queue[Any],
    result_queue: Queue[Any],
    stop_event: MpEvent,
    deadline: float,
    planted_spec: dict[str, str] | None,
) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    with _planted_context(planted_spec):
        while not stop_event.is_set() and time.monotonic() < deadline:
            try:
                task = task_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if task is None:
                return
            kind = task[0]
            if kind == "pair":
                _unused, event_a, event_b = task
                steps_run, failure = _run_event_pair_sweep(event_a, event_b, stop_event, deadline)
                result_queue.put(("batch_done", {SCENARIO_EVENT_PAIRS: steps_run}, [failure] if failure else []))
            elif kind == "batch":
                _unused, items = task
                counts: dict[str, int] = {}
                failures: list[dict[str, Any]] = []
                for scenario, mode_config, seed, use_line_trace in items:
                    if stop_event.is_set() or time.monotonic() >= deadline:
                        break
                    counts[scenario] = counts.get(scenario, 0) + 1
                    failure = _run_one_order(scenario, mode_config, seed, use_line_trace=use_line_trace)
                    if failure is not None:
                        failures.append(failure)
                result_queue.put(("batch_done", counts, failures))
            elif kind == "shrink":
                _unused, path_str, payload, max_sec = task
                shrunk = _shrink_failure(payload, stop_event, deadline, max_sec)
                result_queue.put(("shrink_done", path_str, shrunk))


def _build_pair_tasks() -> list[tuple[str, str, str]]:
    return [
        ("pair", a.name, b.name)
        for a in EVENTS
        for b in EVENTS
        if exclusion_reason(a.name, b.name) is None
    ]


def _make_round_tasks(rng: random.Random, seed_box: list[int], round_idx: int) -> list[tuple[str, list[tuple[str, dict[str, Any], int, bool]]]]:
    """Build one round of pass orders, pool orders, and chains of 10, 20, and 50."""
    def _next_seed() -> int:
        seed = seed_box[0]
        seed_box[0] += 1
        return seed

    def _pick_lt() -> bool:
        return rng.randrange(_LINE_TRACE_ONE_IN) == 0

    pass_mode = PASS_MODES[round_idx % len(PASS_MODES)]
    pool_mode = POOL_MODES[round_idx % len(POOL_MODES)]
    pass_items = [(SCENARIO_PASS_ORDERS, dict(pass_mode), _next_seed(), _pick_lt()) for _idx in range(_ROUND_BATCH_SIZE)]
    pool_items = [(SCENARIO_POOL_ORDERS, {"mode": pool_mode}, _next_seed(), _pick_lt()) for _idx in range(_ROUND_BATCH_SIZE)]
    c10_items = [(SCENARIO_CHAINS_10, {}, _next_seed(), _pick_lt()) for _idx in range(_ROUND_BATCH_SIZE)]
    c20_items = [(SCENARIO_CHAINS_20, {}, _next_seed(), _pick_lt()) for _idx in range(_ROUND_BATCH_SIZE)]
    c50_items = [(SCENARIO_CHAINS_50, {}, _next_seed(), _pick_lt()) for _idx in range(_CHAIN_50_BATCH_SIZE)]
    return [
        ("batch", pass_items),
        ("batch", pool_items),
        ("batch", c10_items),
        ("batch", c20_items),
        ("batch", c50_items),
    ]


def _short_msg(message: str) -> str:
    first = _WS_RE.sub(" ", message.splitlines()[0] if message else "").strip()
    if len(first) <= _MAX_REPORT_MSG_LEN:
        return first
    return first[: _MAX_REPORT_MSG_LEN - 3].rstrip() + "..."


def format_report(
    elapsed_sec: float,
    jobs: int,
    commit: str,
    orders: dict[str, int],
    failures: dict[FailureKey, FailureRecord],
) -> str:
    """Format the one-screen fuzzing summary report."""
    header = f"Compute service fuzz, {format_duration(elapsed_sec)}, {jobs} processes, commit {commit}"
    kinds_by_scenario: dict[str, int] = {name: 0 for name in SCENARIOS}
    for rec in failures.values():
        kinds_by_scenario[rec.scenario] = kinds_by_scenario.get(rec.scenario, 0) + 1

    lines = [header, f"{'':<16}{'orders':>10}  {'failed':>9}"]
    for name in SCENARIOS:
        lines.append(f"{name:<16}{orders.get(name, 0):>10,}  {kinds_by_scenario[name]:>9,}")

    n_kinds = len(failures)
    noun = "kind" if n_kinds == 1 else "kinds"
    lines.append("")
    lines.append(f"{n_kinds} {noun} of failure")
    for rec in failures.values():
        times = "1 time" if rec.count == 1 else f"{rec.count} times"
        lines.append(f"  {rec.scenario}: {_short_msg(rec.message)}, {times}")
        lines.append(f"    {rec.replay}")
    return "\n".join(lines)


def _save_new_failure(
    out_dir: Path,
    payload: dict[str, Any],
    *,
    commit: str,
    planted_spec: dict[str, str] | None,
) -> tuple[Path, dict[str, Any], str]:
    path = _allocate_artifact_path(out_dir, payload)
    replay = _replay_command_for(path)
    full_payload = {
        **payload,
        "normalized_message": normalize_failure_message(str(payload["message"])),
        "commit": commit,
        "replay": replay,
        "planted": planted_spec,
    }
    _write_artifact(path, full_payload)
    return path, full_payload, replay


def run_fuzz(
    *,
    minutes: float,
    jobs: int,
    out_dir: Path,
    planted_spec: dict[str, str] | None = None,
    shrink_sec: float = _MAX_SHRINK_SEC,
) -> tuple[int, str]:
    """Run the two-phase multi-process fuzzing session and return ``(exit_code, report)``."""
    commit = _git_commit()
    started = time.monotonic()
    deadline = started + max(0.0, minutes * 60.0)
    orders: dict[str, int] = {name: 0 for name in SCENARIOS}
    failures: dict[FailureKey, FailureRecord] = {}
    meta_by_path: dict[str, tuple[str, str, dict[str, str] | None]] = {}

    ctx = multiprocessing.get_context("spawn")
    task_queue: Queue[Any] = ctx.Queue()
    result_queue: Queue[Any] = ctx.Queue()
    stop_event: MpEvent = ctx.Event()

    workers: list[SpawnProcess] = []
    for idx in range(jobs):
        proc = ctx.Process(
            target=_worker_main,
            args=(task_queue, result_queue, stop_event, deadline, planted_spec),
            name=f"compute-fuzz-{idx}",
        )
        proc.start()
        workers.append(proc)

    pair_tasks = _build_pair_tasks()
    pair_cursor = 0
    round_tasks: list[Any] = []
    round_idx = 0
    seed_box = [random.SystemRandom().randrange(0, 2**30)]
    rng = random.Random(seed_box[0])
    inflight = 0

    def _next_task() -> Any | None:
        nonlocal pair_cursor, round_tasks, round_idx
        if pair_cursor < len(pair_tasks):
            task = pair_tasks[pair_cursor]
            pair_cursor += 1
            return task
        if not round_tasks:
            round_tasks = _make_round_tasks(rng, seed_box, round_idx)
            round_idx += 1
        return round_tasks.pop(0)

    def _fill_queue() -> None:
        nonlocal inflight
        while inflight < jobs and not stop_event.is_set() and time.monotonic() < deadline:
            task = _next_task()
            if task is None:
                return
            task_queue.put(task)
            inflight += 1

    def _record_failure(payload: dict[str, Any]) -> None:
        nonlocal inflight
        scenario = str(payload["scenario"])
        check = str(payload["check"])
        message = str(payload["message"])
        key = failure_key(scenario, check, message)
        existing = failures.get(key)
        if existing is not None:
            existing.count += 1
            return
        path, full_payload, replay = _save_new_failure(out_dir, payload, commit=commit, planted_spec=planted_spec)
        failures[key] = FailureRecord(
            key=key,
            scenario=scenario,
            check=check,
            message=message,
            path=path,
            replay=replay,
            count=1,
        )
        if scenario != SCENARIO_EVENT_PAIRS and shrink_sec > 0.0 and not stop_event.is_set() and time.monotonic() < deadline:
            meta_by_path[str(path)] = (commit, replay, planted_spec)
            task_queue.put(("shrink", str(path), full_payload, shrink_sec))
            inflight += 1

    def _handle_result(msg: Any) -> None:
        nonlocal inflight
        kind = msg[0]
        inflight = max(0, inflight - 1)
        if kind == "batch_done":
            _unused, counts, batch_failures = msg
            for scenario_name, delta in counts.items():
                orders[scenario_name] = orders.get(scenario_name, 0) + int(delta)
            for payload in batch_failures:
                _record_failure(payload)
        elif kind == "shrink_done":
            _unused, path_str, shrunk = msg
            meta = meta_by_path.pop(path_str, None)
            if meta is not None:
                saved_commit, replay, saved_planted = meta
                full_payload = {
                    **shrunk,
                    "normalized_message": normalize_failure_message(str(shrunk["message"])),
                    "commit": saved_commit,
                    "replay": replay,
                    "planted": saved_planted,
                }
                _write_artifact(Path(path_str), full_payload)

    def _drain_results() -> None:
        while True:
            try:
                msg = result_queue.get_nowait()
            except queue.Empty:
                return
            _handle_result(msg)

    try:
        _fill_queue()
        while not stop_event.is_set() and time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                msg = result_queue.get(timeout=min(0.2, max(0.01, remaining)))
            except queue.Empty:
                if all(not p.is_alive() for p in workers):
                    break
                continue
            _handle_result(msg)
            _fill_queue()
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        stop_event.set()
        for _idx in workers:
            task_queue.put(None)
        join_deadline = time.monotonic() + 5.0
        for proc in workers:
            proc.join(timeout=max(0.0, join_deadline - time.monotonic()))
        for proc in workers:
            if proc.is_alive():
                proc.terminate()
        for proc in workers:
            proc.join(timeout=2.0)
        _drain_results()
        task_queue.close()
        result_queue.close()

    elapsed = time.monotonic() - started
    report = format_report(elapsed, jobs, commit, orders, failures)
    exit_code = 1 if failures else 0
    return exit_code, report


def run_replay(replay_path: Path) -> int:
    """Replay a single saved failure JSON file and return 1 if it fails, 0 if it passes."""
    data = json.loads(replay_path.read_text(encoding="utf-8"))
    scenario = str(data["scenario"])
    planted_spec = data.get("planted")
    with _planted_context(planted_spec):
        if scenario == SCENARIO_EVENT_PAIRS:
            event_a = str(data["event_a"])
            event_b = str(data["event_b"])
            step = int(data["step"])
            seed = data.get("seed")
            try:
                test_event_pairs.run_event_pair(event_a, event_b, step, seed=seed)
            except test_event_pairs.PairFailure as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(f"Replay passed: ({event_a}, {event_b}) step={step} seed={seed}")
            return 0

        failure = _run_one_order(
            scenario,
            dict(data["mode_config"]),
            int(data["seed"]),
            use_line_trace=bool(data.get("line_trace", False)),
            overrides=dict(data.get("overrides") or {}),
        )
        if failure is not None:
            print(
                f"Replay failed ({scenario}, seed={failure['seed']}): "
                f"{failure['check']}: {failure['message']}",
                file=sys.stderr,
            )
            return 1
        print(f"Replay passed: {scenario} seed={data['seed']}")
        return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fuzz the compute service across processes.")
    parser.add_argument("--minutes", type=float, default=480.0, help="Run duration in minutes (default: 480).")
    parser.add_argument("--jobs", type=int, default=_default_jobs(), help="Worker process count (default: cores - 1).")
    parser.add_argument("--out-dir", type=Path, default=_DEFAULT_OUT_DIR, help="Directory for saved failures.")
    parser.add_argument("--replay", type=Path, default=None, help="Replay one saved failure JSON file.")
    # Hidden option used by tests to inject a planted fault inside each worker process.
    parser.add_argument("--planted", type=str, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--shrink-sec", type=float, default=_MAX_SHRINK_SEC, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.replay is not None:
        return run_replay(args.replay)
    if args.jobs < 1:
        print("error: --jobs must be at least 1", file=sys.stderr)
        return 2
    planted_spec = json.loads(args.planted) if args.planted else None
    exit_code, report = run_fuzz(
        minutes=args.minutes,
        jobs=args.jobs,
        out_dir=args.out_dir,
        planted_spec=planted_spec,
        shrink_sec=args.shrink_sec,
    )
    print(report)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
