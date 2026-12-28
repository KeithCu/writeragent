# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for the recording and read-aloud order-run harness."""

from __future__ import annotations

from typing import Any

import pytest

from plugin.audio import tts_service
from tests.harness import voice_sim
from tests.harness.thread_scheduler import Scheduler, random_chooser
from tests.harness.voice_sim import _live_speech, _mic_watch, _press_clear


class _LiveProc:
    def poll(self) -> None:
        return None


class _ClearBtn:
    Enabled = True

    def getModel(self) -> _ClearBtn:
        return self


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now


class _ClearVoice:
    def __init__(self) -> None:
        self.cleared_at: dict[str, float] = {}
        self.typed: dict[str, list[str]] = {"A": ["hello"]}


class _ClearWorld:
    def __init__(self) -> None:
        self.sched = _Clock(1.0)
        self.voice = _ClearVoice()


class _ClearChat:
    def __init__(self) -> None:
        self.world = _ClearWorld()
        self.letter = "A"
        self.clear_btn = _ClearBtn()


class _WatchVoice:
    watching = False


class _WatchWorld:
    def __init__(self, sched: Scheduler) -> None:
        self.sched = sched
        self.voice = _WatchVoice()
        self.chats: dict[str, Any] = {}


def test_live_speech_skips_process_not_yet_in_procs() -> None:
    listed = _LiveProc()
    unlisted = _LiveProc()
    orig = tts_service._procs
    tts_service._procs = [listed]
    try:
        assert _live_speech() == [listed]
        assert unlisted not in _live_speech()
    finally:
        tts_service._procs = orig


def test_press_clear_notes_time_when_click_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = _ClearChat()

    def _post_and_wait(world: Any, fn: Any) -> None:
        world.sched.now = 2.0
        fn()

    monkeypatch.setattr(voice_sim, "_post_and_wait", _post_and_wait)
    monkeypatch.setattr(voice_sim, "_click_clear", lambda _chat: None)
    _press_clear(chat)  # type: ignore[arg-type]
    assert chat.world.voice.cleared_at["A"] == 2.0


def test_mic_watch_waits_for_tts_speak() -> None:
    with Scheduler(random_chooser(0), max_steps=400, max_virtual_sec=60.0) as sched:
        world = _WatchWorld(sched)
        returned_at: list[float] = []

        def _watch() -> None:
            _mic_watch(world)  # type: ignore[arg-type]
            returned_at.append(sched.now)

        sched.spawn(lambda: sched.sleep(5.0), "tts-speak")
        sched.spawn(_watch, "mic-watch")
        sched.run()
        assert returned_at[0] >= 5.0
