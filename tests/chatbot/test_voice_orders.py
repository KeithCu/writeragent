# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order runs of recording, transcription, and read-aloud.

The Record button, AudioRecorder, hands-free hold, silence auto-stop, STT,
native-audio fallback, and the TTS sentence queue run on
:mod:`tests.harness.voice_sim`.
"""

from __future__ import annotations

import pytest

from plugin.chatbot.audio_recorder import AudioRecorder
from plugin.chatbot.panel_voice import PanelVoiceController
from plugin.chatbot import tool_loop
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderFailure, OrderRun, planted, run_orders
from tests.harness.voice_sim import run_voice_order, voice_seed_skipped

_DEFAULT_ORDERS = 60


def _run_scenario(scenario: str, orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    run_orders(
        lambda run: run_voice_order(run, scenario),
        orders,
        respect_env=respect_env,
        seed_env=CHAT_SEED_ENV,
        orders_env=CHAT_ORDERS_ENV,
        replay=f".venv/bin/python -m pytest tests/chatbot/test_voice_orders.py::test_{scenario}_orders",
        skip=lambda seed, scenario=scenario: voice_seed_skipped(scenario, seed),
    )


def test_voice_rec_one_orders() -> None:
    _run_scenario("voice_rec_one", _DEFAULT_ORDERS, respect_env=True)


def test_voice_rec_two_orders() -> None:
    _run_scenario("voice_rec_two", _DEFAULT_ORDERS, respect_env=True)


def test_voice_rec_local_orders() -> None:
    _run_scenario("voice_rec_local", _DEFAULT_ORDERS, respect_env=True)


def test_voice_rec_endpoint_orders() -> None:
    _run_scenario("voice_rec_endpoint", _DEFAULT_ORDERS, respect_env=True)


def test_voice_rec_native_orders() -> None:
    _run_scenario("voice_rec_native", _DEFAULT_ORDERS, respect_env=True)


def test_voice_rec_refused_orders() -> None:
    _run_scenario("voice_rec_refused", _DEFAULT_ORDERS, respect_env=True)


def test_voice_rec_unknown_orders() -> None:
    _run_scenario("voice_rec_unknown", _DEFAULT_ORDERS, respect_env=True)


def test_same_seed_gives_identical_trace() -> None:
    seen: set[tuple[tuple[float, str, str], ...]] = set()
    for seed in (0, 1, 7):
        r1 = OrderRun(seed=seed)
        r2 = OrderRun(seed=seed)
        t1 = run_voice_order(r1, "voice_rec_one")
        t2 = run_voice_order(r2, "voice_rec_one")
        assert t1 == t2
        assert r1.events == r2.events
        assert t1
        seen.add(tuple(t1))
    assert len(seen) > 1


def test_planted_exit_hands_free_keeps_sticky() -> None:
    with planted(
        PanelVoiceController,
        "exit_hands_free_record",
        "    self._panel._record_gesture = exit_sticky(self._panel._record_gesture)",
        "    self._panel._record_gesture = self._panel._record_gesture",
    ):
        with pytest.raises(OrderFailure):
            _run_scenario("voice_rec_one", 20)


def test_planted_native_fallback_misses_user_row() -> None:
    with planted(
        tool_loop,
        "finish_native_audio_stt_fallback",
        '    user_row = next(m for m in reversed(turn_session.messages) if m.get("role") == "user")',
        "    user_row = turn_session.messages[-1]",
    ):
        with pytest.raises(OrderFailure):
            _run_scenario("voice_rec_refused", 20)


def test_planted_auto_stop_does_not_dispatch() -> None:
    with planted(
        PanelVoiceController,
        "on_audio_auto_stop",
        "    self._panel.dispatch(SendEvent(SendEventKind.STOP_REC_CLICKED))",
        "    pass",
    ):
        with pytest.raises(OrderFailure):
            _run_scenario("voice_rec_one", 100)


def test_planted_stt_drops_pre_record_text() -> None:
    with planted(
        PanelVoiceController,
        "_apply_stt_transcript",
        "        query_text = join_voice_text(query_text, transcript)",
        "        query_text = transcript",
    ):
        with pytest.raises(OrderFailure):
            _run_scenario("voice_rec_local", 100)


def test_planted_discarded_take_does_not_report() -> None:
    with planted(
        AudioRecorder,
        "_finish_stop",
        "        if committed:\n            delivered = None if discard else path\n            callback = self._on_capture_stopped\n            if callback is not None:\n                best_effort(lambda: callback(delivered), \"on_capture_stopped\")",
        "        if committed and not discard:\n            delivered = path\n            callback = self._on_capture_stopped\n            if callback is not None:\n                best_effort(lambda: callback(delivered), \"on_capture_stopped\")",
    ):
        seed = 0
        while seed < 400:
            try:
                _run_scenario("voice_rec_one", (seed,))
            except OrderFailure:
                return
            seed += 1
        raise AssertionError("discarded-take plant did not fail within 400 seeds")
