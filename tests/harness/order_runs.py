# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Shared seeded order-run runner, diagnostics, planted-fault helper, child-pid recorder, and kill_live_pids.

Used by compute-service, chat/main-thread, Harper, and Python worker concurrency fuzz tests.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
import inspect
import os
import signal
import sys
import textwrap
from typing import Any

import pytest

from plugin.framework.managed_subprocess import ManagedSubprocess
from tests.harness.thread_scheduler import Scheduler

COMPUTE_SEED_ENV = "WRITERAGENT_COMPUTE_SEED"
COMPUTE_ORDERS_ENV = "WRITERAGENT_COMPUTE_ORDERS"
CHAT_SEED_ENV = "WRITERAGENT_CHAT_SEED"
CHAT_ORDERS_ENV = "WRITERAGENT_CHAT_ORDERS"
_TRACE_TAIL = 40


class OrderFailure(AssertionError):
    """Failure raised by :func:`run_orders` with seed, log, trace, and replay info."""


@dataclass
class OrderRun:
    """Mutable per-seed state shared between :func:`run_orders` and a scenario."""

    seed: int
    events: list[str] = field(default_factory=list)
    scheduler: Scheduler | None = None

    def record(self, entry: str) -> None:
        self.events.append(entry)


@contextmanager
def planted(owner: Any, method: str, old: str, new: str) -> Generator[None, None, None]:
    """Temporarily replace *old* with *new* in ``owner.method`` for a planted-fault test.

    Verifies *old* appears exactly once so upstream refactors fail loudly with a
    message naming the fault rather than silently running an unpatched method.
    Compiles the replacement at module level, so methods using zero-argument
    ``super()`` or ``__class__`` are not supported.
    """
    raw_orig = owner.__dict__[method]
    func = raw_orig.__func__ if isinstance(raw_orig, (staticmethod, classmethod)) else raw_orig
    src = textwrap.dedent(inspect.getsource(func))
    count = src.count(old)
    owner_name = getattr(owner, "__name__", repr(owner))
    if count != 1:
        raise AssertionError(
            f"Planted fault on {owner_name}.{method} ({old!r} -> {new!r}) expects {old!r} exactly once, found {count} times"
        )
    patched_src = "from __future__ import annotations\n" + src.replace(old, new, 1)
    mod = sys.modules[func.__module__]
    local_ns: dict[str, Any] = {}
    code_obj = compile(patched_src, f"<planted:{owner_name}.{method}>", "exec")
    exec(code_obj, mod.__dict__, local_ns)
    replacement: Any = local_ns[func.__name__]
    if isinstance(raw_orig, staticmethod) and not isinstance(replacement, staticmethod):
        replacement = staticmethod(replacement)
    elif isinstance(raw_orig, classmethod) and not isinstance(replacement, classmethod):
        replacement = classmethod(replacement)
    setattr(owner, method, replacement)
    try:
        yield
    finally:
        setattr(owner, method, raw_orig)


@contextmanager
def record_started_pids() -> Generator[list[int], None, None]:
    """Record every ``ManagedSubprocess`` pid started while this context is open.

    Harper and the Python worker both spawn through ``ManagedSubprocess.start``.
    Reading ``popen.pid`` after that call catches a child that the manager later
    drops, including a worker retired by a venv path change.
    """
    started: list[int] = []
    orig = ManagedSubprocess.start

    def start(self: ManagedSubprocess, *args: Any, **kwargs: Any) -> None:
        orig(self, *args, **kwargs)
        popen = self.popen
        if popen is not None:
            started.append(int(popen.pid))

    ManagedSubprocess.start = start  # type: ignore[method-assign]
    try:
        yield started
    finally:
        ManagedSubprocess.start = orig  # type: ignore[method-assign]


def kill_live_pids(pids: Iterable[int]) -> list[int]:
    """SIGKILL every pid in *pids* and return those that were still alive. POSIX only."""
    # Do not import tests.testing_utils here for pid_is_alive: scripts/fuzz_orders.py loads this
    # module before tests.conftest, and make chat-fuzz then crashes in pyuno.
    live: list[int] = []
    for pid in set(pids):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue
        live.append(pid)
    return live


def _take_seeds(count: int, skip: Callable[[int], bool] | None) -> list[int]:
    if skip is None:
        return list(range(count))
    selected: list[int] = []
    seed = 0
    while len(selected) < count:
        if not skip(seed):
            selected.append(seed)
        seed += 1
    return selected


def resolve_seeds(
    seeds: Iterable[int] | int,
    *,
    respect_env: bool = True,
    seed_env: str = COMPUTE_SEED_ENV,
    orders_env: str = COMPUTE_ORDERS_ENV,
    skip: Callable[[int], bool] | None = None,
) -> list[int]:
    """Resolve the seed sequence, applying *seed_env*, *orders_env*, and *skip*.

    *skip* filters counts (an int or *orders_env*); an explicit seed list and
    *seed_env* are used as given.
    """
    if respect_env:
        seed_raw = os.environ.get(seed_env, "").strip()
        if seed_raw:
            return [int(seed_raw)]
        orders_raw = os.environ.get(orders_env, "").strip()
        if orders_raw:
            return _take_seeds(int(orders_raw), skip)
    if isinstance(seeds, int):
        return _take_seeds(seeds, skip)
    return list(seeds)


def _replay_command(seed: int, replay: str | None, *, seed_env: str = COMPUTE_SEED_ENV) -> str:
    if replay is not None:
        return f"{seed_env}={seed} {replay}"
    current = os.environ.get("PYTEST_CURRENT_TEST", "").strip()
    if current:
        target = current.split(" ", 1)[0]
        return f"{seed_env}={seed} .venv/bin/python -m pytest {target}"
    return f"{seed_env}={seed} .venv/bin/python -m pytest"


def format_order_diagnostics(run: OrderRun) -> str:
    """Format the event log and trailing scheduler trace for a failure message."""
    events_text = "\n".join(f"  {line}" for line in run.events) if run.events else "  (none)"
    trace_rows = run.scheduler.trace[-_TRACE_TAIL:] if run.scheduler is not None else []
    trace_text = (
        "\n".join(f"  t={t:.4f}s {name} @ {where}" for t, name, where in trace_rows)
        if trace_rows
        else "  (none)"
    )
    return (
        f"Events ({len(run.events)}):\n{events_text}\n"
        f"Last {len(trace_rows)} trace steps:\n{trace_text}"
    )


def run_orders(
    scenario: Callable[[OrderRun], object],
    seeds: Iterable[int] | int,
    *,
    respect_env: bool = True,
    replay: str | None = None,
    seed_env: str = COMPUTE_SEED_ENV,
    orders_env: str = COMPUTE_ORDERS_ENV,
    skip: Callable[[int], bool] | None = None,
) -> None:
    """Run *scenario* for each seed, stopping at the first failure with full diagnostics."""
    for seed in resolve_seeds(seeds, respect_env=respect_env, seed_env=seed_env, orders_env=orders_env, skip=skip):
        run = OrderRun(seed=seed)
        try:
            scenario(run)
        except (Exception, pytest.fail.Exception) as exc:
            # pytest-timeout's signal method (the pyproject.toml default for a direct
            # pytest run) raises Failed, so the seed is named. make pytest uses thread,
            # which ends the process without naming it.
            msg = (
                f"Order failed on seed={seed}\n"
                f"Failed check: {type(exc).__name__}: {exc}\n"
                f"{format_order_diagnostics(run)}\n"
                f"Replay: {_replay_command(seed, replay, seed_env=seed_env)}"
            )
            if isinstance(exc, pytest.fail.Exception):
                raise pytest.fail.Exception(msg) from exc
            raise OrderFailure(msg) from exc
