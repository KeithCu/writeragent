# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""TTS status and progress notification helpers.

Kept as a leaf module so kokoro_g2p and the venv worker avoid importing
tts_models or voice_catalog.
"""

from __future__ import annotations

import logging
from typing import Callable

from plugin.framework.errors import best_effort

log = logging.getLogger(__name__)


def notify_tts_status(
    text: str,
    on_status: Callable[[str], None] | None,
    *,
    progress: bool = False,
    final: bool = False,
) -> None:
    """Log *text* and pass it to *on_status*; with ``progress=True`` use the callback's ``progress`` method when it has one, and with ``final=True`` use its ``final`` method when it has one. Use ``progress=True`` only for in-flight updates; outcomes must go to ``__call__`` or ``final`` because ``clear()`` closes the progress box. A failing callback never breaks speech."""
    if not text:
        return
    log.info("%s", text)
    if on_status is None:
        return
    try:
        if progress:
            prog = getattr(on_status, "progress", None)
            if callable(prog):
                prog(text)
                return
        if final:
            fin = getattr(on_status, "final", None)
            if callable(fin):
                fin(text)
                return
        on_status(text)
    except Exception:
        log.debug("TTS status callback failed", exc_info=True)


def clear_tts_status(on_status: Callable[[str], None] | None) -> None:
    """Dismiss a transient download/progress status when the callback supports it."""
    if on_status is None:
        return
    clear = getattr(on_status, "clear", None)
    if callable(clear):
        best_effort(clear, "TTS status clear failed")
