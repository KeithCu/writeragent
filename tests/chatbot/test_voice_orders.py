# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order runs of recording, transcription, and read-aloud.

The Record button, AudioRecorder, hands-free hold, silence auto-stop, STT,
native-audio fallback, and the TTS sentence queue run on
:mod:`tests.harness.voice_sim`. Scenario order tests live in
:mod:`tests.chatbot.test_chat_mode_orders` because the fuzzer reads that module.
"""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Any
from unittest.mock import MagicMock

import pytest

from plugin.chatbot.audio_recorder import AudioRecorder
from plugin.chatbot.panel_voice import PanelVoiceController
from plugin.chatbot import tool_loop
from tests.harness.order_runs import OrderRun, planted
from tests.harness.voice_sim import run_voice_order


def _order_fails(scenario: str, seed: int) -> bool:
    try:
        run_voice_order(OrderRun(seed=seed), scenario)
    except Exception:
        return True
    return False


def _plant_is_caught(owner: Any, method: str, old: str, new: str, scenario: str, orders: int) -> None:
    """Some order must fail with the plant and pass without it."""
    for seed in range(orders):
        with planted(owner, method, old, new):
            failed = _order_fails(scenario, seed)
        if failed and not _order_fails(scenario, seed):
            return
    pytest.fail(f"no order of {scenario} in {orders} fails only with the plant")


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
    _plant_is_caught(
        PanelVoiceController,
        "exit_hands_free_record",
        "    self._panel._record_gesture = exit_sticky(self._panel._record_gesture)",
        "    self._panel._record_gesture = self._panel._record_gesture",
        "voice_rec_one",
        40,
    )


def test_planted_native_fallback_misses_user_row() -> None:
    _plant_is_caught(
        tool_loop,
        "finish_native_audio_stt_fallback",
        '    user_row = next(m for m in reversed(turn_session.messages) if m.get("role") == "user")',
        "    user_row = turn_session.messages[-1]",
        "voice_rec_refused",
        20,
    )


def test_planted_auto_stop_does_not_dispatch() -> None:
    _plant_is_caught(
        PanelVoiceController,
        "on_audio_auto_stop",
        "    self._panel.dispatch(SendEvent(SendEventKind.STOP_REC_CLICKED))",
        "    pass",
        "voice_rec_one",
        100,
    )


@pytest.mark.nightly
def test_planted_stt_drops_pre_record_text() -> None:
    _plant_is_caught(
        PanelVoiceController,
        "_apply_stt_transcript",
        "        query_text = join_voice_text(query_text, transcript)",
        "        query_text = transcript",
        "voice_rec_local",
        180,
    )


def test_planted_discarded_take_does_not_report(tmp_path: Path) -> None:
    old = (
        "        if committed:\n"
        "            delivered = None if discard else path\n"
        "            callback = self._on_capture_stopped\n"
        "            if callback is not None:\n"
        '                best_effort(lambda: callback(delivered), "on_capture_stopped")'
    )
    new = (
        "        if committed and not discard:\n"
        "            delivered = path\n"
        "            callback = self._on_capture_stopped\n"
        "            if callback is not None:\n"
        '                best_effort(lambda: callback(delivered), "on_capture_stopped")'
    )

    def _check(name: str) -> None:
        wav_path = tmp_path / name
        wav_path.write_bytes(b"RIFF")
        take_discard = threading.Event()
        delivered: list[str | None] = []
        recording = MagicMock()
        recording.monitor_started = True

        def _finish() -> str:
            take_discard.set()
            return str(wav_path)

        recording.finish.side_effect = _finish
        recorder = AudioRecorder()
        recorder.set_auto_stop_callbacks(on_capture_stopped=delivered.append)
        recorder._finish_stop(recording, None, str(wav_path), take_discard, committed=True)
        assert not wav_path.exists()
        assert delivered == [None]

    # A committed take discarded during finish must delete the WAV and still
    # report None so the waiting caller does not stay busy; the plant drops
    # that None delivery.
    _check("clean.wav")
    with planted(AudioRecorder, "_finish_stop", old, new):
        with pytest.raises(AssertionError):
            _check("planted.wav")
