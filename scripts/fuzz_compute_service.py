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
and normalized message) are saved once under ``build/compute-fuzz/``, then shrunk for
at most 60 seconds (fewer events, then fewer threads). A worker that dies or gets stuck
also makes the run exit 1 and is listed under ``worker errors`` (with what it was
running when available).
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import dataclass
import importlib
import json
import logging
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
import typing
from typing import TYPE_CHECKING, Any, ContextManager, cast

if TYPE_CHECKING:
    from collections.abc import Callable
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

# line_trace is omitted because the 1-in-10 draw already enables line tracing across all modes.
POOL_MODES: tuple[test_pool_orders.RunMode, ...] = tuple(
    m for m in typing.get_args(test_pool_orders.RunMode) if m != "line_trace"
)

_DEFAULT_OUT_DIR = Path("build/compute-fuzz")
_MAX_SHRINK_SEC = 60.0
_LINE_SHARE = 0.25
_LINE_TRACE_ONE_IN = 10
_MAX_SAVED_TRACE = 500
_MAX_REPORT_MSG_LEN = 72
_MAX_REPORT_KINDS = 10
_ROUND_BATCH_SIZE = 10
_CHAIN_50_BATCH_SIZE = 4
_JOIN_GRACE_SEC = 5.0
_CURRENT_ITEM_BYTES = 256
_HEX_DIGEST_RE = re.compile(r"\b(?:0x[0-9a-f]+|[0-9a-f]{16})\b")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_WS_RE = re.compile(r"\s+")
_BRACKET_LIST_RE = re.compile(r"\[[^\[\]]*\]")
_REPEATED_ITEM_RE = re.compile(r"(?<!\S)([^\s,]+)(?:, \1)+(?![^\s,])")

FailureKey = tuple[str, str, str]
FailureCount = tuple[dict[str, Any], int]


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
    """Strip hex digests, numbers, bracketed lists, and repeated items so one bug counts once."""
    first_line = message.splitlines()[0] if message else ""
    # Cell values are 16-char hex digests whose letters differ across seeds.
    stripped = _HEX_DIGEST_RE.sub("", first_line)
    stripped = _NUMBER_RE.sub("", stripped)
    collapsed = _WS_RE.sub(" ", stripped).strip()
    return _REPEATED_ITEM_RE.sub(r"\1", _BRACKET_LIST_RE.sub("[…]", collapsed))


def is_worker_error(exitcode: int | None, now: float, deadline: float) -> bool:
    """Return True when a finished worker indicates an error rather than a deadline stop."""
    return exitcode != 0 or now < deadline


def _set_current_item(slot: Any, text: str) -> None:
    slot.value = text.encode("utf-8", errors="replace")[: _CURRENT_ITEM_BYTES - 1]


def _read_current_item(slot: Any) -> str:
    raw: bytes = slot.value
    return raw.decode("utf-8", errors="replace").strip()


def _format_worker_error(name: str, detail: str, slot: Any) -> str:
    current = _read_current_item(slot)
    if current:
        return f"worker {name} {detail} (running: {current})"
    return f"worker {name} {detail}"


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


def _display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def _replay_command_for(path: Path) -> str:
    return f"make compute-fuzz REPLAY={_display_path(path)}"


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
        "line_files": test_pool_orders.LINE_FILES,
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


def _extract_run_logs(run_obj: OrderRun | None) -> tuple[list[str], list[list[Any]]]:
    events = list(run_obj.events) if run_obj is not None else []
    raw_trace = (
        run_obj.scheduler.trace[-_MAX_SAVED_TRACE:]
        if (run_obj is not None and run_obj.scheduler is not None)
        else []
    )
    trace: list[list[Any]] = [[t, name, where] for t, name, where in raw_trace]
    return events, trace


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
            test_pass_orders.run_pass_order(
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
            test_pool_orders.run_pool_order(
                run,
                mode=pool_mode,
                workers_override=ovr.get("workers"),
                clients_override=ovr.get("clients"),
                calls_override=ovr.get("calls"),
                **lt_kwargs,
            )
        else:
            length = int(ovr.get("length", _chain_length(scenario)))
            test_event_pairs.run_event_chain(run, length, **lt_kwargs)

    try:
        run_orders(_run_scenario, [seed], respect_env=False)
    except OrderFailure as exc:
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        events, trace = _extract_run_logs(captured[-1] if captured else None)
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


def _group_failure(by_key: dict[FailureKey, FailureCount], payload: dict[str, Any]) -> None:
    key = failure_key(str(payload["scenario"]), str(payload["check"]), str(payload["message"]))
    existing = by_key.get(key)
    if existing is not None:
        by_key[key] = (existing[0], existing[1] + 1)
    else:
        by_key[key] = (payload, 1)


def _run_event_pair_sweep(
    event_a: str,
    event_b: str,
    should_stop: Callable[[], bool],
) -> tuple[int, list[FailureCount]]:
    """Sweep one non-excluded ``(event_a, event_b)`` pair across all steps of ``event_a``."""
    by_key: dict[FailureKey, FailureCount] = {}

    def _on_failure(step: int, exc: test_event_pairs.PairFailure) -> None:
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        events, trace = _extract_run_logs(exc.order_run)
        _group_failure(
            by_key,
            {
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
            },
        )

    row = test_event_pairs.sweep_event_pair(
        event_a,
        event_b,
        stop_on_failure=False,
        stop_check=should_stop,
        on_failure=_on_failure,
    )
    return row.steps_tried, list(by_key.values())


def _shrink_failure(
    payload: dict[str, Any],
    should_stop: Callable[[], bool],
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
        if should_stop() or time.monotonic() >= shrink_end:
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
            if should_stop() or time.monotonic() >= shrink_end:
                break
            if _try({**best_ovr, "steps": steps}):
                break
        if mode_config.get("separate_poller") is not False:
            _try({**best_ovr, "separate_poller": False})
        if mode_config.get("workers") != 1:
            _try({**best_ovr, "workers": 1})
    elif scenario == SCENARIO_POOL_ORDERS:
        default_calls = 6 if mode_config["mode"] == "recycling" else 4
        for calls in range(1, default_calls):
            if should_stop() or time.monotonic() >= shrink_end:
                break
            if _try({**best_ovr, "calls": calls}):
                break
        for clients in range(1, 4):
            if should_stop() or time.monotonic() >= shrink_end:
                break
            if _try({**best_ovr, "clients": clients}):
                break
        _try({**best_ovr, "workers": 1})
    else:
        max_len = _chain_length(scenario)
        for length in range(1, max_len):
            if should_stop() or time.monotonic() >= shrink_end:
                break
            if _try({**best_ovr, "length": length}):
                break

    return best_payload


def _parent_alive() -> bool:
    parent = multiprocessing.parent_process()
    return parent is None or parent.is_alive()


def _worker_main(
    task_queue: Queue[Any],
    result_queue: Queue[Any],
    stop_event: MpEvent,
    deadline: float,
    planted_spec: dict[str, str] | None,
    current_slot: Any,
) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # Keep expected service warnings (e.g. during shutdown tests) off stderr during healthy runs.
    logging.disable(logging.CRITICAL)

    def _should_stop() -> bool:
        return stop_event.is_set() or time.monotonic() >= deadline or not _parent_alive()

    with _planted_context(planted_spec):
        while not _should_stop():
            try:
                task = task_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if task is None:
                return
            kind = task[0]
            if kind == "pair":
                _unused, event_a, event_b = task
                _set_current_item(current_slot, f"pair ({event_a}, {event_b})")
                steps_run, failures = _run_event_pair_sweep(event_a, event_b, _should_stop)
                _set_current_item(current_slot, "")
                result_queue.put(("batch_done", {SCENARIO_EVENT_PAIRS: steps_run}, failures))
            elif kind == "batch":
                _unused, items = task
                counts: dict[str, int] = {}
                by_key: dict[FailureKey, FailureCount] = {}
                for scenario, mode_config, seed, use_line_trace in items:
                    if _should_stop():
                        break
                    _set_current_item(
                        current_slot,
                        f"{scenario} mode={mode_config.get('mode', '-')} seed={seed} line_trace={use_line_trace}",
                    )
                    counts[scenario] = counts.get(scenario, 0) + 1
                    failure = _run_one_order(scenario, mode_config, seed, use_line_trace=use_line_trace)
                    if failure is not None:
                        _group_failure(by_key, failure)
                _set_current_item(current_slot, "")
                result_queue.put(("batch_done", counts, list(by_key.values())))
            elif kind == "shrink":
                _unused, path_str, payload, max_sec = task
                _set_current_item(current_slot, f"shrink {payload.get('scenario')} seed={payload.get('seed')}")
                shrunk = _shrink_failure(payload, _should_stop, deadline, max_sec)
                _set_current_item(current_slot, "")
                result_queue.put(("shrink_done", path_str, shrunk))


def _build_pair_tasks() -> list[tuple[str, str, str]]:
    return [
        ("pair", a.name, b.name)
        for a in EVENTS
        for b in EVENTS
        if exclusion_reason(a.name, b.name) is None
    ]


def _make_round_tasks(
    rng: random.Random,
    seed_box: list[int],
    round_idx: int,
) -> list[tuple[str, list[tuple[str, dict[str, Any], int, bool]]]]:
    """Build one round of pass orders, pool orders, and chains of 10, 20, and 50."""

    def _next_seed() -> int:
        seed = seed_box[0]
        seed_box[0] += 1
        return seed

    def _pick_lt() -> bool:
        return rng.randrange(_LINE_TRACE_ONE_IN) == 0

    pass_mode = test_pass_orders.PASS_MODES[round_idx % len(test_pass_orders.PASS_MODES)]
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
    *,
    out_dir: Path = _DEFAULT_OUT_DIR,
    worker_errors: list[str] | None = None,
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
    records = list(failures.values())
    for rec in records[:_MAX_REPORT_KINDS]:
        times = "1 time" if rec.count == 1 else f"{rec.count} times"
        lines.append(f"  {rec.scenario}: {_short_msg(rec.message)}, {times}")
        lines.append(f"    {rec.replay}")
    if n_kinds > _MAX_REPORT_KINDS:
        lines.append(f"  and {n_kinds - _MAX_REPORT_KINDS} more in {_display_path(out_dir)}")

    if worker_errors:
        lines.append("")
        noun_w = "worker error" if len(worker_errors) == 1 else "worker errors"
        lines.append(f"{len(worker_errors)} {noun_w}")
        for err in worker_errors:
            lines.append(f"  {err}")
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


def _wind_down_workers(
    workers: list[SpawnProcess],
    task_queue: Queue[Any],
    result_queue: Queue[Any],
    stop_event: MpEvent,
    handle_result: Callable[[Any], None],
    *,
    current_by_name: dict[str, Any],
    reported_workers: set[str],
    worker_errors: list[str],
    join_grace_sec: float,
) -> None:
    """Stop workers while draining ``result_queue`` so full pipes cannot block exit."""
    stop_event.set()
    join_deadline = time.monotonic() + join_grace_sec
    while any(proc.is_alive() for proc in workers) and time.monotonic() < join_deadline:
        try:
            msg = result_queue.get(timeout=0.05)
        except queue.Empty:
            continue
        handle_result(msg)

    terminated_any = False
    for proc in workers:
        if proc.is_alive():
            terminated_any = True
            if proc.name not in reported_workers:
                reported_workers.add(proc.name)
                worker_errors.append(
                    _format_worker_error(
                        proc.name,
                        "did not exit before join deadline (terminated)",
                        current_by_name[proc.name],
                    )
                )
            proc.terminate()
    for proc in workers:
        proc.join(timeout=2.0)
        if proc.exitcode not in (0, None) and proc.name not in reported_workers:
            reported_workers.add(proc.name)
            worker_errors.append(
                _format_worker_error(
                    proc.name,
                    f"exited with code {proc.exitcode}",
                    current_by_name[proc.name],
                )
            )
    # In this final drain, never read after terminate() or a signal kill, which can leave a half message.
    killed_by_signal = any(proc.exitcode is not None and proc.exitcode < 0 for proc in workers)
    if not terminated_any and not killed_by_signal:
        while True:
            try:
                msg = result_queue.get_nowait()
            except queue.Empty:
                break
            handle_result(msg)
    task_queue.cancel_join_thread()
    task_queue.close()
    result_queue.cancel_join_thread()
    result_queue.close()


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
    worker_errors: list[str] = []
    reported_workers: set[str] = set()
    meta_by_path: dict[str, tuple[str, str, dict[str, str] | None]] = {}

    ctx = multiprocessing.get_context("spawn")
    task_queue: Queue[Any] = ctx.Queue()
    result_queue: Queue[Any] = ctx.Queue()
    stop_event: MpEvent = ctx.Event()
    workers: list[SpawnProcess] = []
    current_by_name: dict[str, Any] = {}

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

    def _check_dead_workers() -> int:
        nonlocal inflight
        now = time.monotonic()
        alive = 0
        for proc in workers:
            if proc.is_alive():
                alive += 1
                continue
            if proc.name not in reported_workers:
                reported_workers.add(proc.name)
                inflight = max(0, inflight - 1)
                if is_worker_error(proc.exitcode, now, deadline):
                    worker_errors.append(
                        _format_worker_error(
                            proc.name,
                            f"exited early with code {proc.exitcode}",
                            current_by_name[proc.name],
                        )
                    )
        return alive

    def _fill_queue(alive_workers: int) -> None:
        nonlocal inflight
        while inflight < alive_workers and not stop_event.is_set() and time.monotonic() < deadline:
            task = _next_task()
            if task is None:
                return
            task_queue.put(task)
            inflight += 1

    def _record_failure(payload: dict[str, Any], count: int) -> None:
        nonlocal inflight
        scenario = str(payload["scenario"])
        check = str(payload["check"])
        message = str(payload["message"])
        key = failure_key(scenario, check, message)
        existing = failures.get(key)
        if existing is not None:
            existing.count += count
            return
        path, full_payload, replay = _save_new_failure(out_dir, payload, commit=commit, planted_spec=planted_spec)
        failures[key] = FailureRecord(
            key=key,
            scenario=scenario,
            check=check,
            message=message,
            path=path,
            replay=replay,
            count=count,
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
            for payload, count in batch_failures:
                _record_failure(payload, int(count))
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

    try:
        for idx in range(jobs):
            name = f"compute-fuzz-{idx}"
            slot = ctx.Array("c", _CURRENT_ITEM_BYTES, lock=False)
            current_by_name[name] = slot
            proc = ctx.Process(
                target=_worker_main,
                args=(task_queue, result_queue, stop_event, deadline, planted_spec, slot),
                name=name,
            )
            proc.start()
            workers.append(proc)

        _fill_queue(len(workers))
        while not stop_event.is_set() and time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                msg = result_queue.get(timeout=min(0.2, max(0.01, remaining)))
            except queue.Empty:
                if _check_dead_workers() == 0:
                    break
                continue
            _handle_result(msg)
            alive = _check_dead_workers()
            if alive == 0:
                break
            _fill_queue(alive)
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        _wind_down_workers(
            workers,
            task_queue,
            result_queue,
            stop_event,
            _handle_result,
            current_by_name=current_by_name,
            reported_workers=reported_workers,
            worker_errors=worker_errors,
            join_grace_sec=_JOIN_GRACE_SEC,
        )

    elapsed = time.monotonic() - started
    report = format_report(
        elapsed,
        jobs,
        commit,
        orders,
        failures,
        out_dir=out_dir,
        worker_errors=worker_errors,
    )
    exit_code = 1 if (failures or worker_errors) else 0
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
