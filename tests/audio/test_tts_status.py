# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for TTS status and progress notification helpers."""

from __future__ import annotations

from plugin.audio.tts_status import clear_tts_status, notify_tts_status


def test_notify_tts_status_progress_prefers_progress_method():
    calls: list[str] = []

    class Sink:
        def progress(self, text: str) -> None:
            calls.append(f"progress:{text}")

        def __call__(self, text: str) -> None:
            calls.append(f"call:{text}")

        def clear(self) -> None:
            calls.append("clear")

    sink = Sink()
    notify_tts_status("Downloading…", sink, progress=True)
    assert calls == ["progress:Downloading…"]

    notify_tts_status("Speech request failed.", sink)
    assert calls == ["progress:Downloading…", "call:Speech request failed."]

    plain_calls: list[str] = []
    notify_tts_status("Downloading…", plain_calls.append, progress=True)
    assert plain_calls == ["Downloading…"]

    clear_tts_status(plain_calls.append)
    assert plain_calls == ["Downloading…"]

    clear_tts_status(sink)
    assert calls == ["progress:Downloading…", "call:Speech request failed.", "clear"]


def test_notify_tts_status_final_prefers_final_method():
    calls: list[str] = []

    class Sink:
        def __call__(self, text: str) -> None:
            calls.append(f"call:{text}")

        def final(self, text: str) -> None:
            calls.append(f"final:{text}")

    notify_tts_status("No speech program.", Sink(), final=True)
    assert calls == ["final:No speech program."]

    plain_calls: list[str] = []
    notify_tts_status("No speech program.", plain_calls.append, final=True)
    assert plain_calls == ["No speech program."]
