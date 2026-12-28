# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the shared order-run runner and custom environment variable overrides."""

from __future__ import annotations

import os
import signal
import subprocess
import sys

import pytest

from plugin.framework.managed_subprocess import ManagedSubprocess
from tests.harness.order_runs import (
    CHAT_ORDERS_ENV,
    CHAT_SEED_ENV,
    COMPUTE_ORDERS_ENV,
    COMPUTE_SEED_ENV,
    OrderFailure,
    OrderRun,
    kill_live_pids,
    record_started_pids,
    resolve_seeds,
    run_orders,
)


def test_custom_env_vars_override_seeds_and_replay_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(COMPUTE_SEED_ENV, "99")
    monkeypatch.setenv(COMPUTE_ORDERS_ENV, "50")
    monkeypatch.delenv(CHAT_SEED_ENV, raising=False)
    monkeypatch.delenv(CHAT_ORDERS_ENV, raising=False)

    assert resolve_seeds(3, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV) == [0, 1, 2]

    monkeypatch.setenv(CHAT_ORDERS_ENV, "5")
    assert resolve_seeds(3, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV) == [0, 1, 2, 3, 4]

    monkeypatch.setenv(CHAT_SEED_ENV, "11")
    assert resolve_seeds(3, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV) == [11]
    assert resolve_seeds(3, respect_env=False, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV) == [0, 1, 2]

    def failing(run: OrderRun) -> None:
        if run.seed == 11:
            raise AssertionError("boom")

    with pytest.raises(OrderFailure) as exc_info:
        run_orders(
            failing,
            3,
            replay="pytest tests/framework/test_main_thread_orders.py::test_x",
            seed_env=CHAT_SEED_ENV,
            orders_env=CHAT_ORDERS_ENV,
        )

    assert f"Replay: {CHAT_SEED_ENV}=11 pytest tests/framework/test_main_thread_orders.py::test_x" in str(exc_info.value)

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with pytest.raises(OrderFailure) as exc_info_no_target:
        run_orders(
            failing,
            3,
            seed_env=CHAT_SEED_ENV,
            orders_env=CHAT_ORDERS_ENV,
        )
    msg_no_target = str(exc_info_no_target.value)
    assert f"Replay: {CHAT_SEED_ENV}=11 .venv/bin/python -m pytest" in msg_no_target
    assert "test_pass_orders.py" not in msg_no_target
    assert "Events (0):" in msg_no_target


def test_run_orders_timeout_names_the_seed() -> None:
    """pytest-timeout raises Failed, which is not an Exception, so the seed must still be named."""
    from _pytest.outcomes import Failed

    def timed_out(run: OrderRun) -> None:
        run.record("started")
        raise Failed("Timeout (>1.0s) from pytest-timeout.")

    with pytest.raises(OrderFailure, match="seed=42") as exc_info:
        run_orders(timed_out, [42], respect_env=False)
    assert "Timeout (>1.0s) from pytest-timeout." in str(exc_info.value)


def test_skip_predicate_filters_counts_but_not_explicit_seed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CHAT_SEED_ENV, raising=False)
    monkeypatch.delenv(CHAT_ORDERS_ENV, raising=False)

    def _is_even(seed: int) -> bool:
        return seed % 2 == 0

    assert resolve_seeds(4, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV, skip=_is_even) == [1, 3, 5, 7]

    monkeypatch.setenv(CHAT_ORDERS_ENV, "3")
    assert resolve_seeds(10, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV, skip=_is_even) == [1, 3, 5]

    monkeypatch.setenv(CHAT_SEED_ENV, "4")
    assert resolve_seeds(10, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV, skip=_is_even) == [4]

    monkeypatch.delenv(CHAT_SEED_ENV, raising=False)
    seen: list[int] = []
    run_orders(
        lambda run: seen.append(run.seed),
        10,
        seed_env=CHAT_SEED_ENV,
        orders_env=CHAT_ORDERS_ENV,
        skip=_is_even,
    )
    assert seen == [1, 3, 5]


def test_record_started_pids_lists_child_and_restores_start() -> None:
    orig = ManagedSubprocess.start
    proc = ManagedSubprocess(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        register=False,
    )
    try:
        with record_started_pids() as started:
            proc.start()
            assert proc.popen is not None
            assert int(proc.popen.pid) in started
        assert ManagedSubprocess.start is orig
    finally:
        proc.kill_tree()
        popen = proc.popen
        if popen is not None:
            popen.wait(timeout=5)
        proc.join_stderr(1.0)
        proc.unregister()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_kill_live_pids_kills_a_stopped_child_and_skips_a_reaped_one() -> None:
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait(timeout=30)
    stopped = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        os.kill(stopped.pid, signal.SIGSTOP)
        assert kill_live_pids([gone.pid, stopped.pid, stopped.pid]) == [stopped.pid]
        assert stopped.wait(timeout=30) == -signal.SIGKILL
    finally:
        stopped.kill()
        stopped.communicate()
