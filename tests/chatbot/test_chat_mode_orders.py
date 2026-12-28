# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order runs of the other sidebar modes and entry points.

Covers Web Research mode, direct Image mode, async voice transcription,
``/compact``, Edit Selection, peer messaging between documents, panel
disposal, and nested VCL repaints on :mod:`tests.harness.chat_sim`.
"""

from __future__ import annotations

import pytest

from plugin.chatbot.panel_voice import PanelVoiceController
from plugin.framework import async_drain_guard, async_stream, vcl_pumping
from tests.harness.chat_sim import run_chat_order
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderFailure, planted, run_orders
from tests.harness.voice_sim import run_voice_order, voice_seed_skipped

_DEFAULT_ORDERS = 60


def _run_scenario(scenario: str, orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    run_orders(
        lambda run: run_chat_order(run, scenario),
        orders,
        respect_env=respect_env,
        seed_env=CHAT_SEED_ENV,
        orders_env=CHAT_ORDERS_ENV,
        replay=f".venv/bin/python -m pytest tests/chatbot/test_chat_mode_orders.py::test_{scenario}_orders",
    )


def test_web_orders() -> None:
    _run_scenario("web", _DEFAULT_ORDERS, respect_env=True)


def test_web_approval_orders() -> None:
    _run_scenario("web_approval", _DEFAULT_ORDERS, respect_env=True)


def test_image_orders() -> None:
    _run_scenario("image", _DEFAULT_ORDERS, respect_env=True)


def test_image_and_chat_orders() -> None:
    _run_scenario("image_and_chat", _DEFAULT_ORDERS, respect_env=True)


def test_voice_orders() -> None:
    _run_scenario("voice", _DEFAULT_ORDERS, respect_env=True)


def test_voice_two_orders() -> None:
    _run_scenario("voice_two", _DEFAULT_ORDERS, respect_env=True)


def _run_voice_scenario(scenario: str) -> None:
    run_orders(
        lambda run: run_voice_order(run, scenario),
        _DEFAULT_ORDERS,
        respect_env=True,
        seed_env=CHAT_SEED_ENV,
        orders_env=CHAT_ORDERS_ENV,
        replay=f".venv/bin/python -m pytest tests/chatbot/test_voice_orders.py::test_{scenario}_orders",
        skip=lambda seed, scenario=scenario: voice_seed_skipped(scenario, seed),
    )


def test_voice_rec_one_orders() -> None:
    _run_voice_scenario("voice_rec_one")


def test_voice_rec_two_orders() -> None:
    _run_voice_scenario("voice_rec_two")


def test_voice_rec_local_orders() -> None:
    _run_voice_scenario("voice_rec_local")


def test_voice_rec_endpoint_orders() -> None:
    _run_voice_scenario("voice_rec_endpoint")


def test_voice_rec_native_orders() -> None:
    _run_voice_scenario("voice_rec_native")


def test_voice_rec_refused_orders() -> None:
    _run_voice_scenario("voice_rec_refused")


def test_voice_rec_unknown_orders() -> None:
    _run_voice_scenario("voice_rec_unknown")


def test_compact_orders() -> None:
    _run_scenario("compact", _DEFAULT_ORDERS, respect_env=True)


def test_compact_two_orders() -> None:
    _run_scenario("compact_two", _DEFAULT_ORDERS, respect_env=True)


def test_selection_orders() -> None:
    _run_scenario("selection", _DEFAULT_ORDERS, respect_env=True)


def test_selection_and_chat_orders() -> None:
    _run_scenario("selection_and_chat", _DEFAULT_ORDERS, respect_env=True)


def test_peer_both_orders() -> None:
    _run_scenario("peer_both", _DEFAULT_ORDERS, respect_env=True)


def test_peer_a_only_orders() -> None:
    _run_scenario("peer_a_only", _DEFAULT_ORDERS, respect_env=True)


def test_close_orders() -> None:
    _run_scenario("close", _DEFAULT_ORDERS, respect_env=True)


def test_close_with_chat_orders() -> None:
    _run_scenario("close_with_chat", _DEFAULT_ORDERS, respect_env=True)


def test_repaint_orders() -> None:
    _run_scenario("repaint", _DEFAULT_ORDERS, respect_env=True)


def test_repaint_two_orders() -> None:
    _run_scenario("repaint_two", _DEFAULT_ORDERS, respect_env=True)


def test_planted_drain_idle_callbacks_without_send_scope() -> None:
    with planted(
        async_drain_guard,
        "_notify_drain_idle",
        "                    with send_scope(None):\n                        cb()",
        "                    cb()",
    ):
        with pytest.raises(OrderFailure, match="still busy after"):
            _run_scenario("selection_and_chat", 100)


def test_planted_stt_continuation_without_send_scope() -> None:
    with planted(
        PanelVoiceController,
        "start_stt_worker",
        "            with send_scope(cancel_scope):\n                on_done(cancel_scope, transcript, err)",
        "            on_done(cancel_scope, transcript, err)",
    ):
        with pytest.raises(OrderFailure, match="was not attributed to a send"):
            _run_scenario("voice", 400)


def test_planted_vcl_pump_without_send_scope() -> None:
    with planted(
        vcl_pumping,
        "pump_vcl_events",
        "                with send_scope(None):\n                    toolkit.processEventsToIdle()",
        "                toolkit.processEventsToIdle()",
    ):
        with pytest.raises(OrderFailure, match="still busy after"):
            _run_scenario("repaint_two", 400)


@pytest.mark.parametrize(
    ("scenario", "seeds", "failure"),
    [("image_and_chat", (88, 240), "neither an answer nor a chosen tool failure"), ("selection_and_chat", (117, 237), "errored unexpectedly")],
)
def test_planted_late_drain_owner_release(scenario: str, seeds: tuple[int, ...], failure: str) -> None:
    # The other chat's send has closed but still owns the pump, so the refusal is a fault.
    with planted(
        async_stream._EventDrain,
        "_finish",
        "release_drain_owner()",
        "main.post(release_drain_owner, bound_scope=None)",
    ):
        with pytest.raises(OrderFailure, match=failure):
            _run_scenario(scenario, seeds)
