# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order runs of automatic chat compaction.

The real ``compact_session`` and ``run_slash_compact_sync`` run on
:mod:`tests.harness.chat_sim` with compaction enabled, a small context
window, and Stop or Clear landing while a summary is being written.
"""

from __future__ import annotations

import pytest

from plugin.chatbot import compaction
from tests.harness.chat_sim import run_chat_order
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderFailure, OrderRun, planted, run_orders

_DEFAULT_ORDERS = 80


def _run_scenario(scenario: str, orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    run_orders(
        lambda run: run_chat_order(run, scenario),
        orders,
        respect_env=respect_env,
        seed_env=CHAT_SEED_ENV,
        orders_env=CHAT_ORDERS_ENV,
    )


def test_auto_orders() -> None:
    _run_scenario("auto", _DEFAULT_ORDERS, respect_env=True)


def test_auto_two_orders() -> None:
    _run_scenario("auto_two", _DEFAULT_ORDERS, respect_env=True)


def test_same_seed_gives_identical_trace() -> None:
    seen: set[tuple[tuple[float, str, str], ...]] = set()
    for seed in (0, 1, 7):
        r1 = OrderRun(seed=seed)
        r2 = OrderRun(seed=seed)
        t1 = run_chat_order(r1, "auto")
        t2 = run_chat_order(r2, "auto")
        assert t1 == t2
        assert r1.events == r2.events
        assert t1
        assert r1.events
        seen.add(tuple(t1))
    assert len(seen) > 1


def test_planted_omit_ack_always_true() -> None:
    with planted(
        compaction,
        "messages_for_llm",
        'omit_ack = bool(tail) and tail[0].get("role") == "assistant"',
        "omit_ack = True",
    ):
        with pytest.raises(OrderFailure, match="two user messages in a row") as exc_info:
            _run_scenario("auto", 60)

    # The replay must name this test: test_auto_orders runs without the planted fault.
    assert "test_compaction_orders.py::test_planted_omit_ack_always_true" in str(exc_info.value)


def test_planted_summarized_part_ends_one_message_early() -> None:
    old = "slice_to_summarize = messages[prev_kept:new_cut]"
    new = "slice_to_summarize = messages[prev_kept:new_cut - 1]"
    with planted(compaction, "compact_session", old, new):
        with pytest.raises(OrderFailure, match="lost stored word"):
            _run_scenario("auto", 80)


def test_planted_every_row_is_a_legal_cut() -> None:
    with planted(
        compaction,
        "find_cut_index",
        "if _is_legal_cut_row(messages[i])",
        "if True",
    ):
        with pytest.raises(OrderFailure, match="two user messages in a row"):
            _run_scenario("auto", 400)


def test_planted_summarize_only_first_part() -> None:
    with planted(
        compaction,
        "_summarize_bounded",
        "        running = _cap_running_summary(content, window)\n        idx = next_idx",
        "        running = _cap_running_summary(content, window)\n        idx = len(lines)",
    ):
        with pytest.raises(OrderFailure, match="lost stored word"):
            _run_scenario("auto", 100)


def test_planted_ok_compact_still_over_window() -> None:
    with planted(
        compaction,
        "compact_session",
        "if after > window - reserve:",
        "if False:",
    ), planted(
        compaction,
        "_summarize_bounded",
        '    return running, "ok"',
        '    return running + " pad" * 5000, "ok"',
    ):
        with pytest.raises(OrderFailure, match="request after compact ok"):
            _run_scenario("auto", 5)
