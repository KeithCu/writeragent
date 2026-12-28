# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""LLM request lane and concurrency gates.

Serializes HTTP requests to local or concurrency-limited LLM providers.
``LlmRequestLaneHold`` can drop that lock while a send waits for the user
and take it again afterwards.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Callable

from plugin.framework import config
from plugin.framework.errors import BlockingWaitStopped
from plugin.framework.i18n import _
# One-way import: send_cancellation must not import this module (cycle). Call its getter; the ContextVar stays in that module.
from plugin.framework.send_cancellation import get_current_send_cancellation

if TYPE_CHECKING:
    from collections.abc import Generator

log = logging.getLogger(__name__)

_LLM_REQUEST_LOCK = threading.Lock()
_GRAMMAR_INFLIGHT_CV = threading.Condition(threading.Lock())
_GRAMMAR_INFLIGHT_COUNT = 0

# Stop is checked between acquires. Cap each acquire by the time left so a
# short timeout cannot block for a full poll slice.
_LLM_LANE_POLL_SEC = 0.25


def _acquire_llm_request_lock(timeout: float | None, status_callback: Callable[[str], None] | None, resume_status: str | None, still_wanted: Callable[[], bool] | None = None) -> bool:
    """Take ``_LLM_REQUEST_LOCK``. The caller must release it.

    Returns True when this call took the lock. When *still_wanted* is given,
    it is tested before each acquire, including the first; a False result
    returns False without taking the lock.

    `status_callback` must not block, marshal (`main.call`/`main.run`/`main.post`),
    or take a lock another thread can hold while waiting on this lane (this
    lane's lock, or SolarMutex via marshalling). Short leaf locks such as a
    queue's mutex are fine. Waiting text runs after a failed acquire, while this
    call does not hold the lock (another thread may). Resume text runs after
    this call has acquired the lock; it means the request is starting. Resume
    text also runs when this call gives up after showing the waiting text, so
    the sidebar does not keep that waiting line. The lock is not reentrant, so
    acquiring it from the callback deadlocks. Callers only enqueue a status
    item or log.
    """
    wait_seconds: float = config.get_config("request_timeout") if timeout is None else timeout

    deadline = time.monotonic() + wait_seconds
    notified_status = False

    while True:
        cancellation = get_current_send_cancellation()
        if cancellation and cancellation.is_cancelled():
            raise BlockingWaitStopped("stopped")
        if still_wanted is not None and not still_wanted():
            if notified_status and status_callback is not None:
                status_callback(resume_status or "")
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log.warning("llm_request_lane timed out after %ss waiting for LLM lock", wait_seconds)
            raise TimeoutError("Timed out waiting for LLM request lane lock after %ss" % wait_seconds)
        if _LLM_REQUEST_LOCK.acquire(timeout=min(_LLM_LANE_POLL_SEC, remaining)):
            break
        if not notified_status and status_callback is not None:
            status_callback(_("Waiting for another document's reply..."))
            notified_status = True

    try:
        # Run resume callback before returning so exceptions do not leak the acquired lock.
        if notified_status and status_callback is not None:
            status_callback(resume_status or "")
    except Exception:
        _LLM_REQUEST_LOCK.release()
        raise
    return True


@contextmanager
def llm_request_lane(timeout: float | None = None, status_callback: Callable[[str], None] | None = None, resume_status: str | None = None) -> Generator[None, None, None]:
    """Serialize LLM requests when callers choose to opt in.

    A single global lock exists for single-slot local servers (like Ollama or llama.cpp)
    that can only process one request at a time process-wide.
    Wait and ``status_callback`` rules are on ``_acquire_llm_request_lock``.
    """
    _acquire_llm_request_lock(timeout, status_callback, resume_status)
    try:
        yield
    finally:
        _LLM_REQUEST_LOCK.release()


class LlmRequestLaneHold:
    """One send's hold on the process-wide LLM lane.

    ``pause`` drops the lock so another document can chat while this send waits
    for the user. ``resume`` takes it again. ``close`` releases only if this
    hold still owns the lock, so a pause cannot free a later caller's hold.
    The drain thread may pause; resume waits off the UI thread. The worker
    that opened the hold closes it.
    Wait and ``status_callback`` rules are on ``_acquire_llm_request_lock``.
    """

    def __init__(self, timeout: float | None = None, status_callback: Callable[[str], None] | None = None, resume_status: str | None = None) -> None:
        self._timeout: float | None = timeout
        self._status_callback: Callable[[str], None] | None = status_callback
        self._resume_status: str | None = resume_status
        self._mu: threading.Lock = threading.Lock()
        self._owned: bool = False
        self._closed: bool = False
        self._pause_no: int = 0

    def __enter__(self) -> LlmRequestLaneHold:
        self.acquire()
        return self

    def __exit__(self, _exc_type: type[BaseException] | None, _exc: BaseException | None, _tb: object) -> None:
        self.close()

    def acquire(self) -> None:
        """Take the lane for this hold. Same wait rules as ``llm_request_lane``."""
        _acquire_llm_request_lock(self._timeout, self._status_callback, self._resume_status)
        with self._mu:
            self._owned = True

    def pause(self) -> int:
        """Release the lane while this send waits for the user.

        Always returns a new pause number. A later pause cancels an earlier
        retake: ``resume`` keeps the lock only when its number is still the
        latest.
        """
        with self._mu:
            self._pause_no += 1
            if self._owned:
                self._owned = False
                _LLM_REQUEST_LOCK.release()
            return self._pause_no

    def resume(self, pause_no: int) -> None:
        """Retake the lane after the user answers this pause.

        Stops waiting when *pause_no* is no longer the latest pause or this
        hold is closed: this send's own later retake may already hold the
        lane, and waiting for that lock would stall until the timeout. Keeps
        the lock only when *pause_no* is still the latest pause and this hold
        is not closed. Otherwise a lock taken just as a newer pause landed is
        released so that later box can wait without this send holding the lane.
        """
        def still_wanted() -> bool:
            with self._mu:
                return not self._closed and pause_no == self._pause_no

        if not _acquire_llm_request_lock(self._timeout, self._status_callback, self._resume_status, still_wanted):
            return
        with self._mu:
            if self._closed or pause_no != self._pause_no:
                _LLM_REQUEST_LOCK.release()
                return
            self._owned = True

    def close(self) -> None:
        """Drop this hold. A paused hold leaves the lane with whoever has it now."""
        with self._mu:
            self._closed = True
            if self._owned:
                self._owned = False
                _LLM_REQUEST_LOCK.release()


@contextmanager
def grammar_llm_request_gate(max_in_flight: int, timeout: float = 60.0) -> Generator[None, None, None]:
    """Gate grammar proofreader HTTP: limit=1 uses global lane; limit>1 allows N parallel grammar calls.

    Callers resolve the limit (Writer ``grammar_max_in_flight()``) and pass it in —
    this module must not import ``plugin.writer``.
    """
    if max_in_flight <= 1:
        # Intentional: share the global LLM lane so grammar yields to chat.
        # Local models (llama.cpp, Ollama) can only serve one request at a
        # time; concurrent calls would queue at the server or OOM the GPU.
        with llm_request_lane(timeout=timeout):
            yield
        return
    global _GRAMMAR_INFLIGHT_COUNT
    with _GRAMMAR_INFLIGHT_CV:
        # wait_for enforces a single overall deadline across wakeups.
        if not _GRAMMAR_INFLIGHT_CV.wait_for(lambda: _GRAMMAR_INFLIGHT_COUNT < max_in_flight, timeout):
            log.warning("grammar_llm_request_gate timed out after %ss waiting for slot", timeout)
            raise TimeoutError("Timed out waiting for grammar request gate slot after %ss" % timeout)
        _GRAMMAR_INFLIGHT_COUNT += 1
    try:
        yield
    finally:
        with _GRAMMAR_INFLIGHT_CV:
            _GRAMMAR_INFLIGHT_COUNT -= 1
            # One release frees one slot, so wake one waiter; notify_all() would
            # wake the rest only to recheck the count and sleep. CPython's
            # condition deque is FIFO, so the oldest waiter runs.
            _GRAMMAR_INFLIGHT_CV.notify()
