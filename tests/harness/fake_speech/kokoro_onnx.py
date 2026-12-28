# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stand-in for kokoro-onnx. ``create`` returns the utterance text as samples."""

from __future__ import annotations

from typing import Any

import voicebox


class _Voices:
    def __contains__(self, name: object) -> bool:
        return True

    def __iter__(self) -> Any:
        return iter(("af_sky",))


class Kokoro:
    def __init__(self, model_path: str, voices_path: str) -> None:
        self.model_path = model_path
        self.voices_path = voices_path
        self.voices = _Voices()

    def create(
        self,
        text: str,
        voice: str = "af_sky",
        speed: float = 1.0,
        lang: str = "en-us",
        is_phonemes: bool = False,
    ) -> tuple[str, int]:
        fault = voicebox.apply_fault("kokoro")
        voicebox.last_kokoro_fault = fault
        if fault in ("nothing", "empty"):
            return "", 24000
        return text, 24000
