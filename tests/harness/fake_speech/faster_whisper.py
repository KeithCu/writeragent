# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stand-in for faster-whisper. The transcript comes from ``plan.json``."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import voicebox


class WhisperModel:
    def __init__(self, model_name: str, device: str = "cpu", compute_type: str = "int8") -> None:
        self.model_name = model_name
        fault = voicebox.apply_fault("whisper")
        self._fault = fault

    def transcribe(self, wav_path: str, **kwargs: Any) -> tuple[Any, None]:
        fault = self._fault
        if fault in ("nothing", "empty", "broken", "half"):
            raise RuntimeError(f"whisper {fault}")
        text = voicebox.whisper_transcript()
        return iter((SimpleNamespace(text=text),)), None
