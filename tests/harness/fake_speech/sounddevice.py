# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stand-in for sounddevice. Feeds int16 silence into the recorder callback."""

from __future__ import annotations

import os
import signal
import threading
import time
from typing import Callable

import voicebox

_FAULT = voicebox.record_fault()
if _FAULT == "noportaudio":
    raise OSError("PortAudio library not found")


class RawInputStream:
    def __init__(
        self,
        samplerate: int = 16000,
        channels: int = 1,
        dtype: str = "int16",
        callback: Callable[..., None] | None = None,
        finished_callback: Callable[[], None] | None = None,
    ) -> None:
        self.samplerate = samplerate
        self.channels = channels
        self.dtype = dtype
        self.callback = callback
        self.finished_callback = finished_callback
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        fault = voicebox.record_fault()
        voicebox.log_call("record_start", fault=fault)
        if fault == "slow_open":
            time.sleep(0.6)
        if fault == "nodevice":
            raise OSError("No input device")
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        frames = 1600
        silence = b"\x00\x00" * frames
        fault = voicebox.record_fault()
        n = 0
        while not self._stop.is_set():
            if self.callback is not None:
                self.callback(silence, frames, None, None)
            n += 1
            if fault == "crash" and n >= 3:
                os.kill(os.getpid(), signal.SIGSEGV)
                time.sleep(30.0)
            if fault == "unplugged" and n >= 3:
                if self.finished_callback is not None:
                    self.finished_callback()
                return
            time.sleep(0.05)

    def stop(self) -> None:
        if voicebox.record_fault() == "slow_stop":
            time.sleep(0.6)
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def close(self) -> None:
        self.stop()
