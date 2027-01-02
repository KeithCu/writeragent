# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order runs of chat with history, tool, and model faults.

``fail_one``, ``fail_two``, ``fail_voice``, and ``fail_compact`` run with a
pretend history database, failing ``doc_edit`` / ``fetch_insert`` calls,
malformed tool calls, and model errors. ``fail_web`` is Web Research plus
history faults: that mode runs ``web_research`` without a model reply.
``fail_approval`` forces ``web_research`` (or a malformed call), so it
covers history, odd calls, and model errors. The simulator checks still apply.
"""

from __future__ import annotations

import pytest

from plugin.chatbot import tool_loop_state
from plugin.chatbot.chat_session import ChatSession
from tests.harness.chat_sim import run_chat_order
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderFailure, planted, run_orders

_DEFAULT_ORDERS = 40


def _run_scenario(scenario: str, orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    run_orders(
        lambda run: run_chat_order(run, scenario),
        orders,
        respect_env=respect_env,
        seed_env=CHAT_SEED_ENV,
        orders_env=CHAT_ORDERS_ENV,
        replay=f".venv/bin/python -m pytest tests/chatbot/test_chat_failure_orders.py::test_{scenario}_orders",
    )


def test_fail_one_orders() -> None:
    _run_scenario("fail_one", _DEFAULT_ORDERS, respect_env=True)


def test_fail_two_orders() -> None:
    _run_scenario("fail_two", _DEFAULT_ORDERS, respect_env=True)


def test_fail_web_orders() -> None:
    _run_scenario("fail_web", _DEFAULT_ORDERS, respect_env=True)


def test_fail_voice_orders() -> None:
    _run_scenario("fail_voice", _DEFAULT_ORDERS, respect_env=True)


def test_fail_compact_orders() -> None:
    _run_scenario("fail_compact", _DEFAULT_ORDERS, respect_env=True)


def test_fail_approval_orders() -> None:
    _run_scenario("fail_approval", _DEFAULT_ORDERS, respect_env=True)


def test_planted_history_save_catches_only_keyerror() -> None:
    with planted(ChatSession, "_save", "    except Exception:", "    except KeyError:"):
        with pytest.raises(OrderFailure):
            _run_scenario("fail_one", 5)


def test_planted_blank_tool_call_keeps_empty_name() -> None:
    # Even seed 308 (line_trace=False) hits a nameless call with text followed by another request without depending on line numbers.
    with planted(
        tool_loop_state,
        "with_ids_and_names",
        "            safe_name = _non_blank_name(name)\n            if safe_name != name:\n                tc = {**tc, \"function\": {**func, \"name\": safe_name}}",
        "            safe_name = name if isinstance(name, str) else \"\"",
    ):
        with pytest.raises(OrderFailure, match="request ends with the assistant's own answer"):
            _run_scenario("fail_one", (308,))
