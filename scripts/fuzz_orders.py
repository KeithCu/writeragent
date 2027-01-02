#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Overnight multi-process concurrency fuzzer for compute and chat orders.

``python scripts/fuzz_orders.py compute`` runs the compute suite in two phases
across ``spawn`` worker processes:
1. Sweeps every non-excluded event pair in ``tests/compute_service/test_event_pairs.py``
   at every landing step ``k``.
2. Loops rounds of ``pass orders``, ``pool orders``, ``chains of 10``, ``chains of 20``,
   and ``chains of 50`` with fresh seeds (enabling ``Scheduler`` ``line_files`` on 1 in 10
   runs) until the time budget expires or Ctrl+C arrives.

``python scripts/fuzz_orders.py chat`` takes turns between every ``test_*_orders``
scenario in the main-thread, chat, chat-mode (including ``voice_rec_*``),
compaction, chat-failure, sub-agent, ACP agent backend (prefixed ``acp_``),
MCP-server, MCP-client, and (on Linux) MCP-tunnel test files, with
new seeds. For the scheduler-based scenarios, one order in four runs with line
switching; one in ten also uses ``early_jump=0.03``.

Failures do not stop the run. Distinct failures (grouped by scenario, exception class,
and normalized message) are saved once under the suite folder. Compute failures are
then shrunk for at most 60 seconds (fewer events, then fewer threads). Chat failures
are replayed from seed, scenario, and options. The MCP orders use real sockets,
so a replay may need several tries, and one pass does not prove a fix. A worker
that dies or gets stuck also makes the run exit 1 and is listed under
``worker errors`` (with what it was running when available).
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import dataclass
import importlib
import inspect
import itertools
import json
import logging
import multiprocessing
import os
from pathlib import Path
import queue
import random
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import typing
from typing import TYPE_CHECKING, Any, ContextManager, Protocol, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from multiprocessing.context import SpawnProcess
    from multiprocessing.queues import Queue
    from multiprocessing.synchronize import Event as MpEvent

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.compute_service import test_event_pairs, test_pass_orders, test_pool_orders
from tests.harness.compute_events import EVENTS, exclusion_reason
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderFailure, OrderRun, planted, run_orders
from tests.harness.thread_scheduler import random_chooser

SCENARIO_EVENT_PAIRS = "event pairs"
SCENARIO_PASS_ORDERS = "pass orders"
SCENARIO_POOL_ORDERS = "pool orders"
SCENARIO_CHAINS_10 = "chains of 10"
SCENARIO_CHAINS_20 = "chains of 20"
SCENARIO_CHAINS_50 = "chains of 50"
SCENARIO_MAIN_THREAD = "main_thread"
SCENARIO_SUB_AGENT = "sub_agent"
SCENARIO_MCP_SERVER = "mcp_server"
SCENARIO_MCP_CLIENT = "mcp_client"
SCENARIO_TUNNEL = "tunnel"
_ACP_PREFIX = "acp_"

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
_CHAT_OUT_DIR = Path("build/chat-fuzz")
_MAX_SHRINK_SEC = 60.0
_LINE_SHARE = 0.25
_LINE_TRACE_ONE_IN = 10
_CHAT_SHARE_DRAW = 20
_CHAT_EARLY_JUMP = 0.03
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
_QUOTED_RE = re.compile(r"'[^']*'")
# These assertions quote a real product error; collapsing quotes or brackets would merge distinct crashes.
_CHAT_KEEP_QUOTED_ERROR_MARKERS = (
    "errored unexpectedly",
    "neither an answer",
    "unexpectedly raised",
    "got wrong error",
)

FailureKey = tuple[str, str, str]


@dataclass
class FailureRecord:
    """One deduplicated failure kind tracked by the coordinator."""

    scenario: str
    message: str
    replay: str
    count: int = 1


class FuzzSuite(Protocol):
    """Suite-specific scenarios, warmup, execution, shrink, and replay."""

    name: str
    make_target: str
    default_out_dir: Path
    report_title: str
    worker_prefix: str
    scenarios: tuple[str, ...]

    def warmup_tasks(self) -> list[Any]: ...

    def warmup_label(self, task: Any) -> str: ...

    def run_warmup(
        self,
        task: Any,
        should_stop: Callable[[], bool],
        report_failure: Callable[[dict[str, Any]], None],
    ) -> dict[str, int]: ...

    def make_round_tasks(
        self,
        rng: random.Random,
        seeds: Iterator[int],
        round_idx: int,
    ) -> list[tuple[str, list[tuple[str, dict[str, Any], int, bool]]]]: ...

    def run_one(
        self,
        scenario: str,
        mode_config: dict[str, Any],
        seed: int,
        *,
        use_line_trace: bool,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None: ...

    def can_shrink(self, payload: dict[str, Any]) -> bool: ...

    def shrink_failure(
        self,
        payload: dict[str, Any],
        should_stop: Callable[[], bool],
        deadline: float,
        max_sec: float,
    ) -> dict[str, Any]: ...

    def replay(self, data: dict[str, Any]) -> int: ...

    def artifact_stem(self, payload: dict[str, Any]) -> str: ...

    def current_item_text(self, scenario: str, mode_config: dict[str, Any], seed: int, use_line_trace: bool) -> str: ...

    def normalize_message(self, check: str, message: str) -> str: ...


def _strip_hex_numbers_and_spaces(message: str) -> str:
    """Keep the first line and drop hex digests, numbers, and extra spaces."""
    first_line = message.splitlines()[0] if message else ""
    # Cell values are 16-char hex digests whose letters differ across seeds.
    stripped = _HEX_DIGEST_RE.sub("", first_line)
    stripped = _NUMBER_RE.sub("", stripped)
    return _WS_RE.sub(" ", stripped).strip()


def normalize_failure_message(message: str) -> str:
    """Strip hex digests, numbers, bracketed lists, and repeated items so one bug counts once."""
    collapsed = _strip_hex_numbers_and_spaces(message)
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


def failure_key(suite: FuzzSuite, payload: dict[str, Any]) -> FailureKey:
    """Return the suite's deduplication key: scenario, check, and normalized message."""
    check = str(payload["check"])
    return (str(payload["scenario"]), check, suite.normalize_message(check, str(payload["message"])))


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


def _allocate_artifact_path(out_dir: Path, payload: dict[str, Any], suite: FuzzSuite) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = suite.artifact_stem(payload)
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


def _replay_command_for(path: Path, make_target: str) -> str:
    return f"make {make_target} REPLAY={shlex.quote(_display_path(path))}"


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


def _failure_payload(
    scenario: str,
    mode_config: dict[str, Any],
    seed: int,
    use_line_trace: bool,
    overrides: dict[str, Any],
    exc: BaseException,
    captured: list[OrderRun],
) -> dict[str, Any]:
    cause = exc.__cause__ if exc.__cause__ is not None else exc
    events, trace = _extract_run_logs(captured[-1] if captured else None)
    return {
        "scenario": scenario,
        "mode_config": mode_config,
        "seed": seed,
        "line_trace": use_line_trace,
        "overrides": dict(overrides),
        "check": type(cause).__name__,
        "message": str(cause),
        "events": events,
        "trace": trace,
    }


def _ensure_plugin_manifest() -> None:
    """Chat orders import ``plugin._manifest``, which ``make manifest`` writes and git ignores."""
    if (REPO_ROOT / "plugin" / "_manifest.py").is_file():
        return
    subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "generate_manifest.py")],
        cwd=REPO_ROOT,
        check=True,
    )


def order_scenarios_from_module(module: Any) -> tuple[str, ...]:
    """Return scenario ids from ``test_<id>_orders`` functions defined in *module*."""
    names: list[str] = []
    for attr, obj in inspect.getmembers(module, inspect.isfunction):
        if obj.__module__ != module.__name__:
            continue
        if attr.startswith("test_") and attr.endswith("_orders"):
            names.append(attr[len("test_") : -len("_orders")])
    return tuple(names)


def _import_chat_order_modules() -> tuple[tuple[str, ...], dict[str, Callable[[OrderRun, bool, float], Any]], Callable[..., Any]]:
    """Write the plugin manifest and load the chat-order test modules.

    Chat simulation imports the sidebar, which imports ``com.sun.star``. The
    nightly fuzz job has no linked LibreOffice, so ``tests.conftest`` supplies
    the same pretend UNO modules the chat tests run with. Keep these imports
    off the compute-fuzz path.
    """
    _ensure_plugin_manifest()
    importlib.import_module("tests.conftest")
    from tests.acp import test_acp_orders
    from tests.chatbot import (
        test_chat_failure_orders,
        test_chat_mode_orders,
        test_chat_orders,
        test_compaction_orders,
        test_sub_agent_orders,
    )
    from tests.framework import test_main_thread_orders
    from tests.harness.acp_sim import run_acp_order
    from tests.harness.chat_sim import run_chat_order
    from tests.mcp_client import test_mcp_client_orders
    from tests.mcp_server import test_mcp_server_orders

    modules: tuple[Any, ...] = (
        test_main_thread_orders,
        test_chat_orders,
        test_chat_mode_orders,
        test_compaction_orders,
        test_chat_failure_orders,
        test_sub_agent_orders,
        test_mcp_server_orders,
        test_mcp_client_orders,
    )
    scenarios: list[str] = []
    for module in modules:
        scenarios.extend(order_scenarios_from_module(module))
    direct_runners: dict[str, Callable[[OrderRun, bool, float], Any]] = {
        SCENARIO_MAIN_THREAD: lambda run, line_trace, early_jump: test_main_thread_orders.run_main_thread_order(
            random_chooser(run.seed),
            run,
            line_trace=line_trace,
            early_jump=early_jump,
        ),
        SCENARIO_SUB_AGENT: lambda run, _line_trace, _early_jump: test_sub_agent_orders.run_sub_agent_order(run),
        SCENARIO_MCP_SERVER: lambda run, _line_trace, _early_jump: test_mcp_server_orders.run_server_order(run),
        SCENARIO_MCP_CLIENT: lambda run, _line_trace, _early_jump: test_mcp_client_orders.run_client_order(run),
    }
    # Prefix ACP scenarios because two and close collide with chat/chat-mode names.
    for acp_name in order_scenarios_from_module(test_acp_orders):
        prefixed = f"{_ACP_PREFIX}{acp_name}"
        scenarios.append(prefixed)
        direct_runners[prefixed] = lambda run, _line_trace, _early_jump, _s=acp_name: run_acp_order(run, _s)
    if sys.platform.startswith("linux"):
        from tests.mcp_server import test_tunnel_orders

        def _run_tunnel_order(run: OrderRun) -> None:
            with tempfile.TemporaryDirectory(prefix="wa-tunnel-fuzz-") as tmp:
                test_tunnel_orders.run_order(run, Path(tmp), settle=test_tunnel_orders.SETTLE_SEC)

        scenarios.append(SCENARIO_TUNNEL)
        direct_runners[SCENARIO_TUNNEL] = lambda run, _line_trace, _early_jump: _run_tunnel_order(run)
    return tuple(scenarios), direct_runners, run_chat_order


def chat_order_scenarios() -> tuple[str, ...]:
    """Collect chat-order scenarios from the order test files so a new one is included."""
    scenarios, _direct_runners, _run_chat_order = _import_chat_order_modules()
    return scenarios


class ComputeSuite:
    """Compute-service scenarios, event-pair sweep, and failure shrinking."""

    name = "compute"
    make_target = "compute-fuzz"
    default_out_dir = _DEFAULT_OUT_DIR
    report_title = "Compute service fuzz"
    worker_prefix = "compute-fuzz"
    scenarios = SCENARIOS

    def warmup_tasks(self) -> list[Any]:
        return [
            ("warmup", f"pair ({a.name}, {b.name})", a.name, b.name)
            for a in EVENTS
            for b in EVENTS
            if exclusion_reason(a.name, b.name) is None
        ]

    def warmup_label(self, task: Any) -> str:
        return str(task[1])

    def sweep_event_pair(
        self,
        event_a: str,
        event_b: str,
        should_stop: Callable[[], bool],
        report_failure: Callable[[dict[str, Any]], None],
    ) -> int:
        """Sweep one non-excluded ``(event_a, event_b)`` pair across all steps of ``event_a``."""

        def _on_failure(step: int, exc: test_event_pairs.PairFailure) -> None:
            cause = exc.__cause__ if exc.__cause__ is not None else exc
            events, trace = _extract_run_logs(exc.order_run)
            report_failure(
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
                }
            )

        row = test_event_pairs.sweep_event_pair(
            event_a,
            event_b,
            stop_on_failure=False,
            stop_check=should_stop,
            on_failure=_on_failure,
        )
        return row.steps_tried

    def run_warmup(
        self,
        task: Any,
        should_stop: Callable[[], bool],
        report_failure: Callable[[dict[str, Any]], None],
    ) -> dict[str, int]:
        _kind, _label, event_a, event_b = task
        steps_run = self.sweep_event_pair(event_a, event_b, should_stop, report_failure)
        return {SCENARIO_EVENT_PAIRS: steps_run}

    def make_round_tasks(
        self,
        rng: random.Random,
        seeds: Iterator[int],
        round_idx: int,
    ) -> list[tuple[str, list[tuple[str, dict[str, Any], int, bool]]]]:
        """Build one round of pass orders, pool orders, and chains of 10, 20, and 50."""

        def _pick_lt() -> bool:
            return rng.randrange(_LINE_TRACE_ONE_IN) == 0

        pass_mode = test_pass_orders.PASS_MODES[round_idx % len(test_pass_orders.PASS_MODES)]
        pool_mode = POOL_MODES[round_idx % len(POOL_MODES)]
        pass_items = [(SCENARIO_PASS_ORDERS, dict(pass_mode), next(seeds), _pick_lt()) for _idx in range(_ROUND_BATCH_SIZE)]
        pool_items = [(SCENARIO_POOL_ORDERS, {"mode": pool_mode}, next(seeds), _pick_lt()) for _idx in range(_ROUND_BATCH_SIZE)]
        c10_items = [(SCENARIO_CHAINS_10, {}, next(seeds), _pick_lt()) for _idx in range(_ROUND_BATCH_SIZE)]
        c20_items = [(SCENARIO_CHAINS_20, {}, next(seeds), _pick_lt()) for _idx in range(_ROUND_BATCH_SIZE)]
        c50_items = [(SCENARIO_CHAINS_50, {}, next(seeds), _pick_lt()) for _idx in range(_CHAIN_50_BATCH_SIZE)]
        return [
            ("batch", pass_items),
            ("batch", pool_items),
            ("batch", c10_items),
            ("batch", c20_items),
            ("batch", c50_items),
        ]

    def run_one(
        self,
        scenario: str,
        mode_config: dict[str, Any],
        seed: int,
        *,
        use_line_trace: bool,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Execute one compute order through ``run_orders``. Returns a failure payload or ``None``."""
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
            return _failure_payload(scenario, mode_config, seed, use_line_trace, ovr, exc, captured)
        return None

    def can_shrink(self, payload: dict[str, Any]) -> bool:
        return str(payload["scenario"]) != SCENARIO_EVENT_PAIRS

    def shrink_failure(
        self,
        payload: dict[str, Any],
        should_stop: Callable[[], bool],
        deadline: float,
        max_sec: float,
    ) -> dict[str, Any]:
        """Try fewer events, then fewer threads, keeping the same failure key."""
        scenario = str(payload["scenario"])
        target_key = failure_key(self, payload)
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
            res = self.run_one(
                scenario,
                mode_config,
                seed,
                use_line_trace=use_line_trace,
                overrides=candidate,
            )
            if res is None:
                return False
            if failure_key(self, res) != target_key:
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

    def replay(self, data: dict[str, Any]) -> int:
        scenario = str(data["scenario"])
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
        failure = self.run_one(
            scenario,
            dict(data["mode_config"]),
            int(data["seed"]),
            use_line_trace=bool(data.get("line_trace", False)),
            overrides=dict(data.get("overrides") or {}),
        )
        return _print_replay_result(scenario, data, failure)

    def artifact_stem(self, payload: dict[str, Any]) -> str:
        scenario_slug = _slug(str(payload["scenario"]))
        if payload["scenario"] == SCENARIO_EVENT_PAIRS:
            return f"{scenario_slug}-{_slug(str(payload['event_a']))}-{_slug(str(payload['event_b']))}-{payload['step']}"
        return f"{scenario_slug}-{payload['seed']}"

    def current_item_text(self, scenario: str, mode_config: dict[str, Any], seed: int, use_line_trace: bool) -> str:
        return f"{scenario} mode={mode_config.get('mode', '-')} seed={seed} line_trace={use_line_trace}"

    def normalize_message(self, check: str, message: str) -> str:
        del check
        return normalize_failure_message(message)


class ChatSuite:
    """Chat, main-thread, sub-agent, ACP agent backend, MCP, and tunnel order scenarios, discovered from the test files."""

    name = "chat"
    make_target = "chat-fuzz"
    default_out_dir = _CHAT_OUT_DIR
    report_title = "Chat orders fuzz"
    worker_prefix = "chat-fuzz"

    def __init__(self) -> None:
        self.scenarios = chat_order_scenarios()

    def warmup_tasks(self) -> list[Any]:
        return []

    def warmup_label(self, task: Any) -> str:
        raise RuntimeError(f"chat suite has no warmup task: {task!r}")

    def run_warmup(
        self,
        task: Any,
        should_stop: Callable[[], bool],
        report_failure: Callable[[dict[str, Any]], None],
    ) -> dict[str, int]:
        raise RuntimeError(f"chat suite has no warmup task: {task!r}")

    def make_round_tasks(
        self,
        rng: random.Random,
        seeds: Iterator[int],
        round_idx: int,
    ) -> list[tuple[str, list[tuple[str, dict[str, Any], int, bool]]]]:
        del round_idx
        tasks: list[tuple[str, list[tuple[str, dict[str, Any], int, bool]]]] = []
        for scenario in self.scenarios:
            # One draw in 20: 0-1 early jump (and line switching), 2-4 line switching, else plain.
            draw = rng.randrange(_CHAT_SHARE_DRAW)
            use_early = draw < 2
            use_line = draw < 5
            early_jump = _CHAT_EARLY_JUMP if use_early else 0.0
            tasks.append(("batch", [(scenario, {"early_jump": early_jump}, next(seeds), use_line)]))
        return tasks

    def run_one(
        self,
        scenario: str,
        mode_config: dict[str, Any],
        seed: int,
        *,
        use_line_trace: bool,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Execute one chat or main-thread order. Returns a failure payload or ``None``."""
        ovr = overrides or {}
        early_jump = float(mode_config.get("early_jump", 0.0) or 0.0)
        captured: list[OrderRun] = []
        _scenarios, direct_runners, run_chat_order = _import_chat_order_modules()

        def _run_scenario(run: OrderRun) -> None:
            captured.append(run)
            direct = direct_runners.get(scenario)
            if direct is not None:
                direct(run, use_line_trace, early_jump)
            else:
                run_chat_order(run, scenario, line_trace=use_line_trace, early_jump=early_jump)

        try:
            run_orders(
                _run_scenario,
                [seed],
                respect_env=False,
                seed_env=CHAT_SEED_ENV,
                orders_env=CHAT_ORDERS_ENV,
            )
        except OrderFailure as exc:
            return _failure_payload(scenario, mode_config, seed, use_line_trace, ovr, exc, captured)
        return None

    def can_shrink(self, payload: dict[str, Any]) -> bool:
        del payload
        return False

    def shrink_failure(
        self,
        payload: dict[str, Any],
        should_stop: Callable[[], bool],
        deadline: float,
        max_sec: float,
    ) -> dict[str, Any]:
        del should_stop, deadline, max_sec
        return payload

    def replay(self, data: dict[str, Any]) -> int:
        scenario = str(data["scenario"])
        failure = self.run_one(
            scenario,
            dict(data.get("mode_config") or {}),
            int(data["seed"]),
            use_line_trace=bool(data.get("line_trace", False)),
            overrides=dict(data.get("overrides") or {}),
        )
        return _print_replay_result(scenario, data, failure)

    def artifact_stem(self, payload: dict[str, Any]) -> str:
        return f"{_slug(str(payload['scenario']))}-{payload['seed']}"

    def current_item_text(self, scenario: str, mode_config: dict[str, Any], seed: int, use_line_trace: bool) -> str:
        early_jump = mode_config.get("early_jump", 0.0)
        return f"{scenario} seed={seed} line_trace={use_line_trace} early_jump={early_jump}"

    def normalize_message(self, check: str, message: str) -> str:
        """Group chat assertions that differ only in quoted simulator text.

        Some assertions quote a real product error, and image answers look like
        ``[image_generate: …]``, so those keep quotes and brackets and stay
        distinct kinds. ``exception reached LibreOffice`` and non-assertion
        checks keep their quoted names for the same reason.
        """
        first_line = message.splitlines()[0] if message else ""
        if check == "AssertionError" and any(marker in first_line for marker in _CHAT_KEEP_QUOTED_ERROR_MARKERS):
            return _strip_hex_numbers_and_spaces(message)
        normalized = normalize_failure_message(message)
        if check == "AssertionError" and not first_line.startswith("exception reached LibreOffice"):
            return _QUOTED_RE.sub("'…'", normalized)
        return normalized


def _print_replay_result(scenario: str, data: dict[str, Any], failure: dict[str, Any] | None) -> int:
    if failure is not None:
        print(
            f"Replay failed ({scenario}, seed={failure['seed']}): "
            f"{failure['check']}: {failure['message']}",
            file=sys.stderr,
        )
        return 1
    print(f"Replay passed: {scenario} seed={data['seed']}")
    return 0


def suite_for(name: str) -> FuzzSuite:
    if name == "compute":
        return ComputeSuite()
    if name == "chat":
        return ChatSuite()
    raise ValueError(f"Unknown fuzz suite: {name!r}")


def _parent_alive() -> bool:
    parent = multiprocessing.parent_process()
    return parent is None or parent.is_alive()


def _worker_main(
    suite_name: str,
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
    suite = suite_for(suite_name)

    def _should_stop() -> bool:
        return stop_event.is_set() or time.monotonic() >= deadline or not _parent_alive()

    def _report_failure(payload: dict[str, Any]) -> None:
        # Sent before the task goes on, so a later hang or crash in the same task cannot lose it.
        result_queue.put(("failure", payload))

    with _planted_context(planted_spec):
        while not _should_stop():
            try:
                task = task_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            kind = task[0]
            if kind == "warmup":
                _set_current_item(current_slot, suite.warmup_label(task))
                counts = suite.run_warmup(task, _should_stop, _report_failure)
                _set_current_item(current_slot, "")
                result_queue.put(("batch_done", counts))
            elif kind == "batch":
                _unused, items = task
                counts: dict[str, int] = {}
                for scenario, mode_config, seed, use_line_trace in items:
                    if _should_stop():
                        break
                    _set_current_item(current_slot, suite.current_item_text(scenario, mode_config, seed, use_line_trace))
                    counts[scenario] = counts.get(scenario, 0) + 1
                    failure = suite.run_one(scenario, mode_config, seed, use_line_trace=use_line_trace)
                    if failure is not None:
                        _report_failure(failure)
                _set_current_item(current_slot, "")
                result_queue.put(("batch_done", counts))
            elif kind == "shrink":
                _unused, path_str, payload, max_sec = task
                _set_current_item(current_slot, f"shrink {payload.get('scenario')} seed={payload.get('seed')}")
                shrunk = suite.shrink_failure(payload, _should_stop, deadline, max_sec)
                _set_current_item(current_slot, "")
                result_queue.put(("shrink_done", path_str, shrunk))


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
    out_dir: Path,
    worker_errors: list[str] | None = None,
    title: str,
    scenarios: Sequence[str],
) -> str:
    """Format the one-screen fuzzing summary report."""
    header = f"{title}, {format_duration(elapsed_sec)}, {jobs} processes, commit {commit}"
    kinds_by_scenario: dict[str, int] = {name: 0 for name in scenarios}
    for rec in failures.values():
        kinds_by_scenario[rec.scenario] = kinds_by_scenario.get(rec.scenario, 0) + 1

    name_width = max(16, max((len(name) for name in scenarios), default=16))
    lines = [header, f"{'':<{name_width}}{'orders':>10}  {'failed':>9}"]
    for name in scenarios:
        lines.append(f"{name:<{name_width}}{orders.get(name, 0):>10,}  {kinds_by_scenario[name]:>9,}")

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


def _save_failure(
    path: Path,
    payload: dict[str, Any],
    *,
    commit: str,
    planted_spec: dict[str, str] | None,
    suite: FuzzSuite,
) -> str:
    replay = _replay_command_for(path, suite.make_target)
    full_payload = {
        **payload,
        "suite": suite.name,
        "normalized_message": suite.normalize_message(str(payload["check"]), str(payload["message"])),
        "commit": commit,
        "replay": replay,
        "planted": planted_spec,
    }
    _write_artifact(path, full_payload)
    return replay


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
    suite: FuzzSuite,
    planted_spec: dict[str, str] | None = None,
    shrink_sec: float = _MAX_SHRINK_SEC,
    seed: int | None = None,
) -> tuple[int, str]:
    """Run the multi-process fuzzing session and return ``(exit_code, report)``."""
    commit = _git_commit()
    started = time.monotonic()
    deadline = started + max(0.0, minutes * 60.0)
    orders: dict[str, int] = {name: 0 for name in suite.scenarios}
    failures: dict[FailureKey, FailureRecord] = {}
    worker_errors: list[str] = []
    reported_workers: set[str] = set()

    ctx = multiprocessing.get_context("spawn")
    task_queue: Queue[Any] = ctx.Queue()
    result_queue: Queue[Any] = ctx.Queue()
    stop_event: MpEvent = ctx.Event()
    workers: list[SpawnProcess] = []
    current_by_name: dict[str, Any] = {}

    warmup_tasks = suite.warmup_tasks()
    warmup_cursor = 0
    round_tasks: list[Any] = []
    round_idx = 0
    start_seed = seed if seed is not None else random.SystemRandom().randrange(0, 2**30)
    seeds = itertools.count(start_seed)
    rng = random.Random(start_seed)
    inflight = 0

    def _next_task() -> Any:
        nonlocal warmup_cursor, round_tasks, round_idx
        if warmup_cursor < len(warmup_tasks):
            task = warmup_tasks[warmup_cursor]
            warmup_cursor += 1
            return task
        if not round_tasks:
            round_tasks = list(suite.make_round_tasks(rng, seeds, round_idx))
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
            task_queue.put(_next_task())
            inflight += 1

    def _record_failure(payload: dict[str, Any]) -> None:
        nonlocal inflight
        scenario = str(payload["scenario"])
        message = str(payload["message"])
        key = failure_key(suite, payload)
        existing = failures.get(key)
        if existing is not None:
            existing.count += 1
            return
        path = _allocate_artifact_path(out_dir, payload, suite)
        replay = _save_failure(path, payload, commit=commit, planted_spec=planted_spec, suite=suite)
        failures[key] = FailureRecord(
            scenario=scenario,
            message=message,
            replay=replay,
        )
        if suite.can_shrink(payload) and shrink_sec > 0.0 and not stop_event.is_set() and time.monotonic() < deadline:
            task_queue.put(("shrink", str(path), payload, shrink_sec))
            inflight += 1

    def _handle_result(msg: Any) -> None:
        nonlocal inflight
        kind = msg[0]
        if kind == "failure":
            # The task that found it is still running, so it stays counted in ``inflight``.
            _record_failure(msg[1])
            return
        inflight = max(0, inflight - 1)
        if kind == "batch_done":
            _unused, counts = msg
            for scenario_name, delta in counts.items():
                orders[scenario_name] = orders.get(scenario_name, 0) + int(delta)
        elif kind == "shrink_done":
            _unused, path_str, shrunk = msg
            _save_failure(Path(path_str), shrunk, commit=commit, planted_spec=planted_spec, suite=suite)

    try:
        for idx in range(jobs):
            name = f"{suite.worker_prefix}-{idx}"
            slot = ctx.Array("c", _CURRENT_ITEM_BYTES, lock=False)
            current_by_name[name] = slot
            proc = ctx.Process(
                target=_worker_main,
                args=(suite.name, task_queue, result_queue, stop_event, deadline, planted_spec, slot),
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
        title=suite.report_title,
        scenarios=suite.scenarios,
    )
    exit_code = 1 if (failures or worker_errors) else 0
    return exit_code, report


def run_replay(replay_path: Path, suite: FuzzSuite) -> int:
    """Replay a single saved failure JSON file and return 1 if it fails, 0 if it passes."""
    data = json.loads(replay_path.read_text(encoding="utf-8"))
    saved_suite = str(data["suite"])
    if saved_suite != suite.name:
        other = suite_for(saved_suite)
        print(
            f"This failure belongs to {other.make_target}; replay it with: "
            f"{_replay_command_for(replay_path, other.make_target)}",
            file=sys.stderr,
        )
        return 2
    planted_spec = data.get("planted")
    with _planted_context(planted_spec):
        return suite.replay(data)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fuzz compute or chat orders across processes.")
    parser.add_argument("suite", choices=("compute", "chat"), help="Which order suite to run.")
    parser.add_argument("--minutes", type=float, default=480.0, help="Run duration in minutes (default: 480).")
    parser.add_argument("--jobs", type=int, default=_default_jobs(), help="Worker process count (default: cores - 1).")
    parser.add_argument("--out-dir", type=Path, default=None, help="Directory for saved failures.")
    parser.add_argument("--replay", type=Path, default=None, help="Replay one saved failure JSON file.")
    # Hidden option used by tests to inject a planted fault inside each worker process.
    parser.add_argument("--planted", type=str, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--shrink-sec", type=float, default=_MAX_SHRINK_SEC, help=argparse.SUPPRESS)
    # Hidden option used by tests so a short run starts from a fixed seed.
    parser.add_argument("--seed", type=int, default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    suite = suite_for(args.suite)
    if args.replay is not None:
        return run_replay(args.replay, suite)
    if args.jobs < 1:
        print("error: --jobs must be at least 1", file=sys.stderr)
        return 2
    planted_spec = json.loads(args.planted) if args.planted else None
    out_dir = args.out_dir if args.out_dir is not None else suite.default_out_dir
    exit_code, report = run_fuzz(
        minutes=args.minutes,
        jobs=args.jobs,
        out_dir=out_dir,
        planted_spec=planted_spec,
        shrink_sec=args.shrink_sec,
        suite=suite,
        seed=args.seed,
    )
    print(report)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
