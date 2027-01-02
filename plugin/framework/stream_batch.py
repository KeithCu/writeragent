# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Producer-side batcher for chat display text.

``CHUNK`` and ``THINKING`` are joined on a 250 ms burst timer. Every other
``StreamQueueKind`` flushes first. The drain loop never names this class.
Stop reaches it through ``flush_pending`` on ``run_async_worker_with_drain``.

``StreamQueueKind`` lives here so this module does not import ``async_stream``.
Callers import ``StreamQueueKind`` from this module.
"""

from __future__ import annotations

import logging
import threading
import weakref
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    import queue

from plugin.framework.deadline_thread import DeadlineThread

log = logging.getLogger(__name__)


class StreamQueueKind(str, Enum):
    """First element of stream queue tuples (producers must use these enum members)."""

    CHUNK = "chunk"
    THINKING = "thinking"
    STATUS = "status"
    STREAM_DONE = "stream_done"
    NEXT_TOOL = "next_tool"
    TOOL_DONE = "tool_done"
    TOOL_THINKING = "tool_thinking"
    APPROVAL_REQUIRED = "approval_required"
    FINAL_DONE = "final_done"
    STOPPED = "stopped"
    ERROR = "error"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"


def split_stream_item(item: Any) -> tuple[Any, Any]:
    """Kind and payload. A bare kind or a length-1 tuple has no payload."""
    if isinstance(item, (list, tuple)):
        return (item[0] if item else None, item[1] if len(item) > 1 else None)
    return (item, None)


class BatchingStreamQueue:
    """Producer-side batcher for chat display text (CHUNK / THINKING).

    Intended to be created in the background reader thread (LLM streaming loop,
    web research, librarian, ACP backends, etc.). Callers that produce small
    display deltas should feed them through this wrapper (via .put() or the
    convenience callbacks returned by content_cb() / thinking_cb()).

    Contract:
    - Simple append: internal buffers just do buf.append(delta).
    - **Hard 250 ms max latency ("every 250 ms max, or when done")**:
      The *first* display delta that starts a new burst arms the batcher's
      reusable timer for exactly `batch_interval` (default 0.25 s) from the
      moment that first fragment arrived. Subsequent deltas during the burst
      are appended but do *not* push the deadline, and they do not start
      another thread. When the timer fires we emit one joined string per
      contiguous CHUNK or THINKING run, in arrival order. This guarantees the
      UI sees an update at least every 250 ms during a long fast stream.
    - Explicit `.flush()`, or any control/boundary item (STREAM_DONE, ERROR,
      STOPPED, APPROVAL_REQUIRED, TOOL_*, NEXT_TOOL, FINAL_DONE, etc.),
      also causes immediate emission of whatever has accumulated so far
      (and cancels the pending timer).
    - No main-thread sleeps. All timer work happens in the producer thread(s).
    - The blocking drain and the idle re-arm use 0.1 s (`_DRAIN_IDLE_REARM_SEC` /
      `_drain_batch`); this class does not wait on that timeout.
    - `put` is for one producer thread. The lock makes one boundary `put` atomic
      with its flush; a second producer is not the supported use.
    """

    def __init__(self, raw_q: queue.Queue[Any], batch_interval: float) -> None:
        self._raw: queue.Queue[Any] = raw_q
        self._batch_interval: float = batch_interval
        # Contiguous runs in arrival order, so a reply never shows before the [Thinking] text that came first.
        self._runs: list[tuple[StreamQueueKind, list[str]]] = []
        self._lock: threading.Lock = threading.Lock()
        self._dropped: bool = False
        owner_ref = weakref.ref(self)

        def _fire() -> None:
            owner = owner_ref()
            if owner is not None:
                owner.flush()

        self._timer: DeadlineThread = DeadlineThread(_fire, name="batch-stream-timer")

    def __del__(self) -> None:
        # The timer thread holds only a weakref, and only while flushing.
        # Stop it when this batcher is released so a chat send does not leave
        # a waiting thread behind.
        try:
            self._timer.stop()
        except Exception:
            return

    def _append_display_locked(self, kind: StreamQueueKind, data: str) -> None:
        """Append one display fragment. Caller holds lock. Arms the burst timer once."""
        if self._runs and self._runs[-1][0] == kind:
            self._runs[-1][1].append(data)
            return
        self._runs.append((kind, [data]))
        if len(self._runs) == 1:
            self._timer.arm(self._batch_interval)

    def _emit_pending_locked(self) -> None:
        """Emit each contiguous display run, in arrival order. Caller holds lock."""
        # Snapshot-first makes emit atomic wrt _runs.
        runs = self._runs
        self._runs = []
        self._timer.cancel()
        for kind, parts in runs:
            try:
                self._raw.put((kind, "".join(parts)))
            except Exception:
                log.exception("BatchingStreamQueue emit run failed")

    def put(self, item: Any) -> None:
        """Batch CHUNK/THINKING. Any other item flushes those runs first."""
        # Use `is` to match enum members and reject bare string tags.
        kind, data = split_stream_item(item)
        if isinstance(item, (list, tuple)) and (kind is StreamQueueKind.CHUNK or kind is StreamQueueKind.THINKING):
            with self._lock:
                # Abort sealed this batcher. A later put must not arm the timer.
                if self._dropped:
                    return
                self._append_display_locked(kind, data or "")
            return

        # Any other kind (including bare kinds or control tuples) is a boundary.
        # Emit, the dropped check, and the put share this lock. Releasing the
        # lock between flush and raw.put lets seal()/discard() set _dropped in
        # that gap, and the control item (STREAM_DONE) still lands on the queue.
        # seal()/discard() then either runs wholly before (item dropped) or
        # wholly after (item already queued). Unbounded Queue.put does not take
        # this lock, so the timer flush cannot deadlock.
        with self._lock:
            if self._dropped:
                return
            self._emit_pending_locked()
            self._raw.put(item)

    def flush(self) -> None:
        """Force immediate emission of any pending display text (one joined string per contiguous run).

        Stop calls this after ``seal()`` so the 250 ms buffer still reaches
        the drain. ``discard()`` clears ``_runs`` first, so a later flush
        emits nothing.
        """
        with self._lock:
            self._emit_pending_locked()

    def seal(self) -> None:
        """Reject later puts and stop the timer, but keep pending runs for ``flush()``.

        Stop aborts the turn before the drain's ``flush_pending`` runs. Clearing
        ``_runs`` here would drop that tail. The drain then flushes once, in
        arrival order. ``drop_turn`` discards afterwards so a leftover timer
        cannot emit onto a later send.
        """
        with self._lock:
            self._dropped = True
            self._timer.stop()

    def discard(self) -> None:
        """Drop pending display text without emitting it.

        The tool-loop ``finally`` can clear the host's batcher reference
        while the 250 ms timer can still flush those runs. After the drain
        finishes, that flush would apply the first turn's tail onto the next
        queue. Discard under the same lock as emit, and stay dropped so a
        later ``put`` cannot arm the timer again.
        """
        with self._lock:
            self._dropped = True
            self._runs.clear()
            self._timer.stop()

    # Convenience factories for append_callback / append_thinking_callback.
    def content_cb(self) -> Callable[[str], None]:
        """Return a callback suitable for append_callback=... that feeds through the batcher."""
        def cb(text: str) -> None:
            self.put((StreamQueueKind.CHUNK, text))

        return cb

    def thinking_cb(self) -> Callable[[str], None]:
        """Return a callback suitable for append_thinking_callback=..."""
        def cb(text: str) -> None:
            self.put((StreamQueueKind.THINKING, text))

        return cb

    @property
    def raw(self) -> queue.Queue[Any]:
        """The underlying raw queue (for the rare legacy direct use or for the drain loop itself)."""
        return self._raw
