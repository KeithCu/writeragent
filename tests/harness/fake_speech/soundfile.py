# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stand-in for soundfile. Writes the pretend sentence-name sound."""

from __future__ import annotations

import voicebox


def write(path: str, samples: object, rate: int) -> None:
    text = samples if isinstance(samples, str) else str(samples)
    fault = voicebox.last_kokoro_fault
    voicebox.write_sound(path, [text] if text else [], fault)
