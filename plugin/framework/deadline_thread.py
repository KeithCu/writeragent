# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Single reusable timer thread that waits for a deadline and fires once."""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from plugin.framework.worker_pool import run_in_background

log = logging.getLogger(__name__)


class DeadlineThread:
    """One dedicated thread that waits for a deadline, fires once, and waits again.

    ``arm(delay)`` sets or moves the deadline. ``cancel()`` drops the deadline
    without stopping the thread. ``stop()`` wakes the thread so it exits.
    """

    def __init__(self, fire: Callable[[], None], name: str = "deadline-timer") -> None:
        self._fire: Callable[[], None] = fire
        self._name: str = name
        self._cv: threading.Condition = threading.Condition()
        self._deadline: float | None = None
        self._started: bool = False
        self._stopped: bool = False

    def arm(self, delay: float) -> None:
        """Start the interval or move the deadline to now + delay."""
        with self._cv:
            if self._stopped:
                return
            if not self._started:
                run_in_background(self._run, name=self._name, dedicated=True)
                self._started = True
            self._deadline = time.monotonic() + delay
            self._cv.notify()

    def cancel(self) -> None:
        """Drop the deadline without leaving the thread."""
        with self._cv:
            self._deadline = None
            self._cv.notify()

    def stop(self) -> None:
        """Wake the thread so it exits."""
        with self._cv:
            self._stopped = True
            self._deadline = None
            self._fire = lambda: None
            self._cv.notify()

    def _run(self) -> None:
        while True:
            with self._cv:
                while self._deadline is None and not self._stopped:
                    self._cv.wait()
                deadline = self._deadline
                if self._stopped or deadline is None:
                    return
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    self._cv.wait(timeout=remaining)
                    continue
                self._deadline = None
            try:
                self._fire()
            except Exception:
                log.exception("DeadlineThread fire failed")
