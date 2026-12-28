# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order runs of the chat sidebar.

A pretend person clicks Send, Stop, and Clear on one or two documents while
the real send path, tool loop, stream drain, and main-thread queue run on
the cooperative scheduler.
"""

from __future__ import annotations

import pytest

from plugin.chatbot.chat_session import ChatSession
from plugin.chatbot.panel import ClearButtonListener, SendButtonListener
from plugin.chatbot.tool_loop_actions import TurnController
from plugin.framework.async_stream import _EventDrain
from plugin.framework.stream_batch import BatchingStreamQueue
from tests.harness.chat_sim import run_chat_order
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderFailure, OrderRun, planted, run_orders

_DEFAULT_ORDERS = 100


def _run_scenario(scenario: str, orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    run_orders(lambda run: run_chat_order(run, scenario), orders, respect_env=respect_env, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV, replay=f".venv/bin/python -m pytest tests/chatbot/test_chat_orders.py::test_{scenario}_orders")


def test_one_orders() -> None:
    _run_scenario("one", _DEFAULT_ORDERS, respect_env=True)


def test_one_mcp_orders() -> None:
    _run_scenario("one_mcp", _DEFAULT_ORDERS, respect_env=True)


def test_two_orders() -> None:
    _run_scenario("two", _DEFAULT_ORDERS, respect_env=True)


def test_two_calm_orders() -> None:
    _run_scenario("two_calm", _DEFAULT_ORDERS, respect_env=True)


def test_approval_orders() -> None:
    _run_scenario("approval", _DEFAULT_ORDERS, respect_env=True)


def test_same_seed_gives_identical_trace() -> None:
    seen: set[tuple[tuple[float, str, str], ...]] = set()
    for seed in (0, 1, 7):
        r1 = OrderRun(seed=seed)
        r2 = OrderRun(seed=seed)
        t1 = run_chat_order(r1, "one")
        t2 = run_chat_order(r2, "one")
        assert t1 == t2
        assert r1.events == r2.events
        assert t1
        assert r1.events
        seen.add(tuple(t1))
    assert len(seen) > 1


def test_planted_event_drain_slice_without_send_scope() -> None:
    with planted(_EventDrain, "_schedule_next", "        with send_scope(self._scope):\n            self._slice()", "        self._slice()"):
        with pytest.raises(OrderFailure, match="was not attributed to a send"):
            _run_scenario("two", 250)


def test_planted_close_stopped_skips_cancelled_tool_rows() -> None:
    with planted(TurnController, "close_stopped", "closed = _append_cancelled_tool_rows(self.messages)", "closed = 0"):
        with pytest.raises(OrderFailure, match="has 0 results"):
            _run_scenario("one", 60)


def test_planted_batcher_keeps_last_run() -> None:
    with planted(BatchingStreamQueue, "_emit_pending_locked", "self._runs = []", "self._runs = self._runs[-1:]"):
        with pytest.raises(OrderFailure, match="stored piece"):
            _run_scenario("one", 20)


def test_planted_close_turn_ui_skips_drop_turn() -> None:
    with planted(SendButtonListener, "_close_turn_ui", "drop_turn(self)", "pass"):
        with pytest.raises(OrderFailure, match="still has a turn"):
            _run_scenario("approval", 5)


def test_planted_clear_leaves_old_text_painted() -> None:
    with planted(ClearButtonListener, "on_action_performed", "sl.render_session_messages(self.session, greeting=greeting)", "pass"):
        with pytest.raises(OrderFailure, match="is still in the chat"):
            _run_scenario("one", 20)


def test_planted_close_stopped_reorders_text() -> None:
    with planted(TurnController, "close_stopped", "persist_assistant_on_turn(host, content=chosen)", "persist_assistant_on_turn(host, content=' '.join(reversed(chosen.split())))"):
        with pytest.raises(OrderFailure, match="out of order"):
            _run_scenario("one", 60)


def test_planted_doubled_user_message_in_a_stopped_send() -> None:
    # In these seeds only stopped sends make a request, so skipping them would hide the fault.
    with planted(ChatSession, "messages_for_request", "for m in messages_for_llm(self)]", "for m in messages_for_llm(self) for _idx in range(1 + (m['role'] == 'user'))]"):
        with pytest.raises(OrderFailure, match="two user messages in a row"):
            _run_scenario("one", (7, 14, 16))


def test_planted_event_drain_runs_under_the_newest_drains_send() -> None:
    with planted(_EventDrain, "_schedule_next", "        with send_scope(self._scope):\n            self._slice()", "        with send_scope((_event_drain or self)._scope):\n            self._slice()"):
        with pytest.raises(OrderFailure, match="under another chat's send"):
            _run_scenario("two", 20)
