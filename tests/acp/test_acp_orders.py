# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order runs of ACP agent backends on the chat sidebar.

A pretend person sends, stops, clears, and answers permission boxes while
the real ACP connection talks to a pretend CLI on the cooperative scheduler.
"""

from __future__ import annotations

import pytest

from plugin.acp.acp_backend import ACPBackend
from plugin.acp.acp_connection import ACPConnection
from plugin.chatbot.send_handlers import SendHandlersMixin
from tests.harness.acp_sim import run_acp_order
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderFailure, OrderRun, planted, run_orders

# 60 orders of each scenario pass; the file stays under 25 s at this count.
_DEFAULT_ORDERS = 10


def _run_scenario(scenario: str, orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    run_orders(
        lambda run: run_acp_order(run, scenario),
        orders,
        respect_env=respect_env,
        seed_env=CHAT_SEED_ENV,
        orders_env=CHAT_ORDERS_ENV,
        replay=f".venv/bin/python -m pytest tests/acp/test_acp_orders.py::test_{scenario}_orders",
    )


def test_calm_orders() -> None:
    _run_scenario("calm", _DEFAULT_ORDERS, respect_env=True)


def test_faults_orders() -> None:
    _run_scenario("faults", _DEFAULT_ORDERS, respect_env=True)


def test_killed_orders() -> None:
    _run_scenario("killed", _DEFAULT_ORDERS, respect_env=True)


def test_two_orders() -> None:
    _run_scenario("two", _DEFAULT_ORDERS, respect_env=True)


def test_close_orders() -> None:
    _run_scenario("close", _DEFAULT_ORDERS, respect_env=True)


def test_away_orders() -> None:
    _run_scenario("away", _DEFAULT_ORDERS, respect_env=True)


def test_same_seed_gives_identical_trace() -> None:
    seen: set[tuple[tuple[float, str, str], ...]] = set()
    for seed in (0, 1, 7):
        r1 = OrderRun(seed=seed)
        r2 = OrderRun(seed=seed)
        t1 = run_acp_order(r1, "calm")
        t2 = run_acp_order(r2, "calm")
        assert t1 == t2, f"seed {seed} traces differ"
        assert r1.events == r2.events, f"seed {seed} event logs differ"
        assert t1
        assert r1.events
        seen.add(tuple(t1))
    assert len(seen) > 1


def test_planted_cancel_wire_skips_session_cancel() -> None:
    with planted(ACPBackend, "_cancel_wire", 'conn.send_notification("session/cancel", {"sessionId": session_id})', "pass"):
        with pytest.raises(OrderFailure, match="session/cancel"):
            _run_scenario("faults", (0, 53))


def test_planted_submit_approval_always_allows() -> None:
    with planted(ACPBackend, "submit_approval", "result=_permission_result(options, approved)", "result=_permission_result(options, True)"):
        with pytest.raises(OrderFailure, match="permission"):
            _run_scenario("calm", (18, 20))


def test_planted_cancel_pending_permissions_sends_nothing() -> None:
    with planted(ACPBackend, "_cancel_pending_permissions", "conn.send_response(request_id, result=cancelled_permission())", "pass"):
        with pytest.raises(OrderFailure, match="permission"):
            _run_scenario("faults", (23, 27))


def test_planted_cancel_grace_skips_kill() -> None:
    with planted(ACPBackend, "_arm_cancel_grace", "self._kill_turn_if_still_inflight(token, conn)", "pass"):
        with pytest.raises(OrderFailure):
            _run_scenario("faults", (0, 53))


def test_planted_ensure_connection_keeps_dead_agent() -> None:
    with planted(ACPBackend, "_ensure_connection", "if existing is not None and existing.is_healthy and self._ready:", "if existing is not None and self._ready:"):
        with pytest.raises(OrderFailure):
            _run_scenario("calm", (4, 6))


def test_planted_ensure_session_ignores_address() -> None:
    with planted(
        ACPBackend,
        "_ensure_session",
        "self._session_id and self._session_url == url_key and self._session_mcp_url == effective_mcp",
        "self._session_id and self._session_mcp_url == effective_mcp",
    ):
        with pytest.raises(OrderFailure, match="address"):
            _run_scenario("calm", (26, 27))


def test_planted_retained_backend_skips_shutdown() -> None:
    with planted(SendHandlersMixin, "_retained_agent_backend", 'best_effort(held.shutdown, "ACP shutdown on backend switch")', "pass"):
        with pytest.raises(OrderFailure):
            _run_scenario("calm", (0, 11))


def test_planted_reader_keeps_long_line_tail() -> None:
    with planted(
        ACPConnection,
        "_reader_loop",
        "                    while True:\n                        chunk = proc.stdout.readline(_STDOUT_LINE_MAX)\n                        if not chunk or b\"\\n\" in chunk:\n                            break\n                    continue",
        "                    continue",
    ):
        with pytest.raises(OrderFailure, match="too long"):
            _run_scenario("faults", (3, 12))


def test_planted_dispatch_skips_unknown_request_answer() -> None:
    with planted(
        ACPBackend,
        "_dispatch_notification",
        'conn.send_response(msg_id, error={"code": -32601, "message": f"Method not found: {method}"})',
        "pass",
    ):
        with pytest.raises(OrderFailure):
            _run_scenario("faults", (12, 27))
