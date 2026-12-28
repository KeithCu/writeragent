# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Deterministic cooperative thread scheduler for concurrency fuzzing tests.

Each controlled thread is a real OS thread parked on its own semaphore while the
test's thread acts as the controller. One controlled thread runs at a time;
every synchronization primitive and sleep yields via :meth:`Scheduler.block`,
and a caller-supplied ``choose(n, kind)`` picks who runs next.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
import contextvars
import os
import queue as _queue
import random
import sys
import threading as _threading
import types
from typing import Any

from plugin.framework.errors import WorkerPoolError

_BASE_EPOCH = 1_700_000_000.0
_EARLY_JUMP_MAX_SEC = 1.0
_EARLY_JUMP_SCALE = 1000
_SELF_FILE = os.path.realpath(__file__)
_THREADING_PASSTHROUGH_NAMES = ("current_thread", "main_thread", "Thread", "_DummyThread", "local")


def _never() -> bool:
    return False


class SchedulerError(RuntimeError):
    """Base error for scheduler-detected failures."""


class Deadlock(SchedulerError):
    """No live thread is ready and none has a pending deadline."""


class StepLimitError(SchedulerError):
    """Live threads remained after ``max_steps`` controller turns."""


class VirtualTimeLimitError(SchedulerError):
    """Virtual clock exceeded ``max_virtual_sec``."""


class _Closed(BaseException):
    """Unwinds parked controlled threads during :meth:`Scheduler.close`."""


def random_chooser(seed: int) -> Callable[[int, str], int]:
    """Return a deterministic ``choose(n, kind)`` backed by ``random.Random(seed)``."""
    rng = random.Random(seed)
    return lambda n, _kind: rng.randrange(n)


class _Thread:
    __slots__ = ("tid", "name", "go", "done", "where", "predicate", "deadline", "timed_out", "exc", "thread")

    def __init__(self, tid: int, name: str) -> None:
        self.tid = tid
        self.name = name
        self.go = _threading.Semaphore(0)
        self.done = False
        self.where = "start"
        self.predicate: Callable[[], bool] | None = None
        self.deadline: float | None = None
        self.timed_out = False
        self.exc: BaseException | None = None
        self.thread: _threading.Thread


class ThreadHandle:
    """Handle matching :class:`plugin.framework.worker_pool.BackgroundHandle`."""

    __slots__ = ("_sched", "_th")

    def __init__(self, sched: Scheduler, th: _Thread) -> None:
        self._sched = sched
        self._th = th

    def join(self, timeout: float | None = None) -> None:
        if self.is_current_thread():
            raise RuntimeError("cannot join current thread")
        deadline = None if timeout is None else self._sched.now + max(0.0, float(timeout))
        self._sched.block(lambda: self._th.done, deadline, f"join({self._th.name})")

    def is_alive(self) -> bool:
        return not self._th.done

    def is_current_thread(self) -> bool:
        return self._sched._current_or_none() is self._th


def _lock_deadline(sched: Scheduler, blocking: bool, timeout: float) -> float | None:
    if not blocking and timeout != -1:
        raise ValueError("can't specify a timeout for a non-blocking call")
    if timeout < 0 and timeout != -1:
        raise ValueError("timeout value must be a non-negative number")
    return None if timeout == -1 else sched.now + float(timeout)


class _ContextAcquirable:
    __slots__ = ()

    def acquire(self, *args: Any, **kwargs: Any) -> bool:  # pragma: no cover - overridden
        raise NotImplementedError

    def release(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_exc: Any) -> None:
        self.release()


class _Lock(_ContextAcquirable):
    __slots__ = ("_sched", "_owner")

    def __init__(self, sched: Scheduler) -> None:
        self._sched = sched
        self._owner: int | None = None

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        deadline = _lock_deadline(self._sched, blocking, timeout)
        if not self._sched._wait_acquire(lambda: self._owner is None, blocking, deadline, "Lock.acquire"):
            return False
        self._owner = self._sched._owner_id()
        return True

    def release(self) -> None:
        if self._owner is None:
            # During close(), Condition.wait unwinds without reacquiring, so the
            # enclosing `with cond:` releases an unlocked lock; skip RuntimeError
            # so the in-flight _Closed keeps unwinding past `except Exception:`.
            if self._sched._closing:
                return
            raise RuntimeError("release unlocked lock")
        self._owner = None

    def locked(self) -> bool:
        return self._owner is not None

    def _is_owned(self) -> bool:
        return self._owner is not None

    def _release_save(self) -> None:
        self.release()

    def _acquire_restore(self, _state: Any) -> None:
        self.acquire()


class _RLock(_ContextAcquirable):
    __slots__ = ("_sched", "_owner", "_count")

    def __init__(self, sched: Scheduler) -> None:
        self._sched = sched
        self._owner: int | None = None
        self._count = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        deadline = _lock_deadline(self._sched, blocking, timeout)
        me = self._sched._owner_id()
        if self._owner == me:
            self._count += 1
            return True
        if not self._sched._wait_acquire(lambda: self._owner is None, blocking, deadline, "RLock.acquire"):
            return False
        self._owner = me
        self._count = 1
        return True

    def release(self) -> None:
        if self._owner != self._sched._owner_id():
            if self._sched._closing:
                return
            raise RuntimeError("cannot release un-acquired lock")
        self._count -= 1
        if self._count == 0:
            self._owner = None

    def _is_owned(self) -> bool:
        return self._owner == self._sched._owner_id()

    def _release_save(self) -> Any:
        owner = self._owner
        if owner is None or owner != self._sched._owner_id():
            raise RuntimeError("cannot release un-acquired lock")
        saved = (self._count, owner)
        self._count = 0
        self._owner = None
        return saved

    def _acquire_restore(self, state: Any) -> None:
        count, owner = state
        self._sched._wait_acquire(lambda: self._owner is None, True, None, "RLock.acquire")
        self._owner = owner
        self._count = count


class _Waiter:
    """Identity-compared waiter token for :class:`_Condition`."""

    __slots__ = ("notified",)

    def __init__(self) -> None:
        self.notified = False


class _Condition(_ContextAcquirable):
    __slots__ = ("_sched", "_lock", "_waiters", "acquire", "release")

    def __init__(self, sched: Scheduler, lock: _Lock | _RLock | None = None) -> None:
        self._sched = sched
        self._lock: _Lock | _RLock = _RLock(sched) if lock is None else lock
        self._waiters: list[_Waiter] = []
        self.acquire = self._lock.acquire
        self.release = self._lock.release

    def _remove_waiter(self, waiter: _Waiter) -> None:
        for idx, item in enumerate(self._waiters):
            if item is waiter:
                del self._waiters[idx]
                return

    def wait(self, timeout: float | None = None) -> bool:
        if not self._lock._is_owned():
            raise RuntimeError("cannot wait on un-acquired lock")
        waiter = _Waiter()
        self._waiters.append(waiter)
        saved = self._lock._release_save()
        deadline = None if timeout is None else self._sched.now + max(0.0, float(timeout))
        gotit = False
        try:
            gotit = self._sched.block(lambda: waiter.notified, deadline, "Condition.wait")
            return gotit
        finally:
            if not gotit:
                self._remove_waiter(waiter)
            self._lock._acquire_restore(saved)

    def notify(self, n: int = 1) -> None:
        if not self._lock._is_owned():
            raise RuntimeError("cannot notify on un-acquired lock")
        if n <= 0:
            return
        for waiter in self._waiters[:n]:
            waiter.notified = True
        del self._waiters[:n]

    def notify_all(self) -> None:
        self.notify(len(self._waiters))


class _Event:
    # No __slots__: approval code stores extra answer attributes on Event instances.

    def __init__(self, sched: Scheduler) -> None:
        self._sched = sched
        self._flag = False

    def is_set(self) -> bool:
        return self._flag

    def set(self) -> None:
        self._flag = True

    def clear(self) -> None:
        self._flag = False

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else self._sched.now + max(0.0, float(timeout))
        return self._sched.block(lambda: self._flag, deadline, "Event.wait")


class _Queue:
    """Scheduler-backed FIFO queue built on :class:`_Condition`."""

    __slots__ = ("_sched", "_items", "_cond")

    def __init__(self, sched: Scheduler) -> None:
        self._sched = sched
        self._items: deque[Any] = deque()
        self._cond = _Condition(sched, _Lock(sched))

    def put(self, item: Any, block: bool = True, timeout: float | None = None) -> None:
        del block, timeout
        with self._cond:
            self._items.append(item)
            self._cond.notify()

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        with self._cond:
            if not block:
                if not self._items:
                    raise _queue.Empty
            elif timeout is None:
                while not self._items:
                    self._cond.wait()
            elif timeout < 0:
                raise ValueError("'timeout' must be a non-negative number")
            else:
                endtime = self._sched.now + float(timeout)
                while not self._items:
                    remaining = endtime - self._sched.now
                    if remaining <= 0.0:
                        raise _queue.Empty
                    self._cond.wait(remaining)
            return self._items.popleft()

    def get_nowait(self) -> Any:
        return self.get(block=False)

    def empty(self) -> bool:
        with self._cond:
            return not self._items

    def qsize(self) -> int:
        with self._cond:
            return len(self._items)


class _Semaphore(_ContextAcquirable):
    __slots__ = ("_sched", "_value")

    def __init__(self, sched: Scheduler, value: int = 1) -> None:
        if value < 0:
            raise ValueError("semaphore initial value must be >= 0")
        self._sched = sched
        self._value = value

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        if not blocking and timeout is not None:
            raise ValueError("can't specify timeout for non-blocking acquire")
        deadline = None if timeout is None else self._sched.now + max(0.0, float(timeout))
        if not self._sched._wait_acquire(lambda: self._value > 0, blocking, deadline, "Semaphore.acquire"):
            return False
        self._value -= 1
        return True

    def release(self, n: int = 1) -> None:
        if n < 1:
            raise ValueError("n must be one or more")
        self._value += n


class Scheduler:
    """Deterministic cooperative thread scheduler with virtual time."""

    def __init__(
        self,
        choose: Callable[[int, str], int],
        *,
        max_steps: int = 10_000,
        max_virtual_sec: float = 3600.0,
        line_files: Iterable[str | os.PathLike[str]] = (),
        line_share: float = 0.0,
        line_seed: int = 0,
        early_jump: float = 0.0,
        close_join_sec: float = 5.0,
    ) -> None:
        self._choose = choose
        self._max_steps = max_steps
        self._max_virtual_sec = float(max_virtual_sec)
        self._line_files = frozenset(os.path.realpath(os.fspath(p)) for p in line_files) - {_SELF_FILE}
        self._line_share = float(line_share)
        self._line_rng = random.Random(line_seed)
        self._file_match_cache: dict[str, bool] = {}
        self._early_jump = float(early_jump)
        self._close_join_sec = float(close_join_sec)

        self.now: float = 0.0
        self.trace: list[tuple[float, str, str]] = []

        self._threads: list[_Thread] = []
        self._next_tid = 1
        self._local = _threading.local()
        self._back = _threading.Semaphore(0)
        self._closing = False
        self._steps = 0
        self._choose_req: tuple[int, str] | None = None
        self._choose_ans = 0

        sched = self

        class _BoundEvent(_Event):
            def __init__(self) -> None:
                super().__init__(sched)

        _BoundEvent.__name__ = "Event"
        _BoundEvent.__qualname__ = "Event"
        self._event_cls: type[_Event] = _BoundEvent

        class _BoundQueue(_Queue):
            def __init__(self) -> None:
                super().__init__(sched)

        _BoundQueue.__name__ = "Queue"
        _BoundQueue.__qualname__ = "Queue"
        self._queue_cls: type[_Queue] = _BoundQueue

    def __enter__(self) -> Scheduler:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _current_or_none(self) -> _Thread | None:
        return getattr(self._local, "thread", None)

    def _owner_id(self) -> int:
        th = self._current_or_none()
        return 0 if th is None else th.tid

    def _wait_acquire(self, ready: Callable[[], bool], blocking: bool, deadline: float | None, where: str) -> bool:
        if not blocking:
            self.block(None, None, where)
            return ready()
        return self.block(ready, deadline, where)

    def _count_step(self) -> None:
        if self._steps >= self._max_steps:
            raise StepLimitError(f"Step limit {self._max_steps} reached at t={self.now:.3f}s: {self._format_live()}")
        self._steps += 1

    def _format_live(self) -> str:
        return ", ".join(f"{t.name}@{t.where}" for t in self._threads if not t.done)

    def _pick(self, n: int, kind: str) -> int:
        if n <= 0:
            raise ValueError(f"choose requires n >= 1, got {n}")
        if n == 1:
            return 0
        idx = self._choose(n, kind)
        if not 0 <= idx < n:
            raise ValueError(f"choose({n}, {kind!r}) returned {idx}")
        return idx

    def _advance_clock(self, target: float) -> None:
        if target > self.now:
            self.now = target
        if self.now > self._max_virtual_sec:
            raise VirtualTimeLimitError(f"Virtual time {self.now:.3f}s exceeded limit {self._max_virtual_sec:.3f}s: {self._format_live()}")

    def _should_early_jump(self) -> bool:
        if self._early_jump >= 1.0:
            return True
        threshold = max(1, min(_EARLY_JUMP_SCALE - 1, round(self._early_jump * _EARLY_JUMP_SCALE)))
        return self._pick(_EARLY_JUMP_SCALE, "early_jump") < threshold

    def _make_tracer(self) -> Callable[[Any, str, Any], Any]:
        def _local(frame: Any, event: str, _arg: Any) -> Any:
            if self._closing:
                return None
            if event == "line" and self._line_rng.random() < self._line_share:
                self.block(None, None, f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}")
            return _local

        def _global(frame: Any, event: str, _arg: Any) -> Any:
            if self._closing or event != "call":
                return None
            filename = frame.f_code.co_filename
            matched = self._file_match_cache.get(filename)
            if matched is None:
                matched = os.path.realpath(filename) in self._line_files
                self._file_match_cache[filename] = matched
            return _local if matched else None

        return _global

    def _entry(self, th: _Thread, fn: Callable[[], Any]) -> None:
        self._local.thread = th
        th.go.acquire()
        try:
            if self._closing:
                return
            if self._line_files and self._line_share > 0.0:
                sys.settrace(self._make_tracer())
            fn()
        except _Closed:
            pass
        except BaseException as exc:
            if not self._closing:
                th.exc = exc
        finally:
            sys.settrace(None)
            th.done = True
            self._local.thread = None
            if not self._closing:
                self._back.release()

    def spawn(self, fn: Callable[[], Any], name: str = "") -> ThreadHandle:
        """Start *fn* as a controlled thread parked until :meth:`run` picks it."""
        if self._closing:
            raise _Closed()
        tid = self._next_tid
        self._next_tid += 1
        th = _Thread(tid, name or f"thread-{tid}")
        self._threads.append(th)
        th.thread = _threading.Thread(target=self._entry, args=(th, fn), name=th.name, daemon=True)
        th.thread.start()
        return ThreadHandle(self, th)

    def is_running(self, name: str) -> bool:
        """Return True while a controlled thread named *name* has not finished."""
        return any(th.name == name and not th.done for th in self._threads)

    def choose(self, n: int, kind: str = "choice") -> int:
        """Return an integer in ``0..n-1`` using the chooser on the controller thread."""
        th = self._current_or_none()
        if th is None:
            return self._pick(n, kind)
        if self._closing:
            raise _Closed()
        if n <= 0:
            raise ValueError(f"choose requires n >= 1, got {n}")
        if n == 1:
            return 0
        th.where = f"choose({kind})"
        self._choose_req = (n, kind)
        self._back.release()
        th.go.acquire()
        if self._closing:
            raise _Closed()
        return self._choose_ans

    def block(self, predicate: Callable[[], bool] | None, deadline: float | None, where: str) -> bool:
        """Hand the turn back to the controller until *predicate* holds or *deadline* passes."""
        th = self._current_or_none()
        if th is None:
            # On the controller thread no controlled thread can run to satisfy
            # predicate: ready calls succeed, timed calls advance virtual time
            # and time out, and untimed waits deadlock.
            if predicate is None or predicate():
                return True
            if deadline is not None:
                self._advance_clock(deadline)
                return False
            raise Deadlock(f"Deadlock at t={self.now:.3f}s: controller@{where}")
        if self._closing:
            raise _Closed()
        th.predicate, th.deadline, th.where, th.timed_out = predicate, deadline, where, False
        self._back.release()
        th.go.acquire()
        if self._closing:
            raise _Closed()
        th.predicate = th.deadline = None
        return not th.timed_out

    def sleep(self, seconds: float) -> None:
        """Sleep for *seconds* on the virtual clock."""
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        self.block(_never, self.now + float(seconds), "time.sleep")

    def run(self) -> None:
        """Drive spawned threads one turn at a time until all finish or a limit trips."""
        if self._closing:
            raise RuntimeError("Scheduler is closed")
        if self._current_or_none() is not None:
            raise RuntimeError("run() cannot be called from a controlled thread")
        while live := [t for t in self._threads if not t.done]:
            self._count_step()
            ready = [t for t in live if t.predicate is None or t.predicate()]
            timed = [(t, t.deadline) for t in live if t not in ready and t.deadline is not None]
            due = [t for t, deadline in timed if deadline <= self.now]
            if not ready and not due:
                if not timed:
                    raise Deadlock(f"Deadlock at t={self.now:.3f}s: {self._format_live()}")
                self._advance_clock(min(deadline for _th, deadline in timed))
                due = [t for t, deadline in timed if deadline <= self.now]
            elif ready and not due and timed and self._early_jump > 0.0:
                next_deadline = min(deadline for _th, deadline in timed)
                if next_deadline - self.now < _EARLY_JUMP_MAX_SEC and self._should_early_jump():
                    self._advance_clock(next_deadline)
                    due = [t for t, deadline in timed if deadline <= self.now]
            candidates = ready + due
            th = candidates[self._pick(len(candidates), "thread")]
            th.timed_out = th in due
            self.trace.append((self.now, th.name, th.where))
            th.go.release()
            self._back.acquire()
            while self._choose_req is not None:
                self._count_step()
                req_n, req_kind = self._choose_req
                self._choose_req = None
                self._choose_ans = self._pick(req_n, req_kind)
                th.go.release()
                self._back.acquire()
            if th.exc is not None:
                raise th.exc

    def close(self) -> None:
        """Unwind every parked thread one at a time and join all controlled OS threads."""
        self._closing = True
        # Each join is bounded in real time because real time is the only clock
        # a thread that left the scheduler still obeys.
        for th in self._threads:
            if not th.done:
                th.go.release()
            th.thread.join(timeout=self._close_join_sec)
        stuck = [f"{t.name}@{t.where}" for t in self._threads if t.thread.is_alive()]
        if stuck:
            raise SchedulerError("Controlled threads did not unwind during close: " + ", ".join(stuck))

    def threading_facade(self, *, passthrough: bool = False) -> types.SimpleNamespace:
        """Return a drop-in ``threading`` namespace backed by this scheduler."""
        attrs: dict[str, Any] = {
            "Lock": lambda: _Lock(self),
            "RLock": lambda: _RLock(self),
            "Condition": lambda lock=None: _Condition(self, lock),
            "Event": self._event_cls,
            "Semaphore": lambda value=1: _Semaphore(self, value),
            "get_ident": self._owner_id,
        }
        if passthrough:
            for name in _THREADING_PASSTHROUGH_NAMES:
                attrs[name] = getattr(_threading, name)
        return types.SimpleNamespace(**attrs)

    def queue_facade(self) -> types.SimpleNamespace:
        """Return a drop-in ``queue`` namespace backed by this scheduler."""
        return types.SimpleNamespace(
            Queue=self._queue_cls,
            Empty=_queue.Empty,
        )

    def time_facade(self) -> types.SimpleNamespace:
        """Return a drop-in ``time`` namespace backed by the virtual clock."""
        return types.SimpleNamespace(
            monotonic=lambda: self.now,
            perf_counter=lambda: self.now,
            time=lambda: _BASE_EPOCH + self.now,
            sleep=self.sleep,
        )

    def run_in_background(
        self,
        func: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        error_callback: Callable[[WorkerPoolError], None] | None = None,
        dedicated: bool = False,
        **kwargs: Any,
    ) -> ThreadHandle:
        """Same signature and handle as :func:`plugin.framework.worker_pool.run_in_background`.

        Runs *func* (and *error_callback*) inside a copy of the caller's
        ``contextvars`` context, matching the real pool. Unlike the real pool,
        which only logs uncaught failures, a failure with no *error_callback*
        (or raised by *error_callback* itself) propagates out of :meth:`run`;
        a failure handled by *error_callback* is not raised.
        """
        # Every job gets its own controlled thread, so there is no pool slot to keep free.
        del dedicated
        task_name = name or getattr(func, "__name__", "anon")
        caller_ctx = contextvars.copy_context()

        def _runner() -> None:
            if error_callback is None:
                func(*args, **kwargs)
                return
            try:
                func(*args, **kwargs)
            except Exception as exc:
                error_callback(WorkerPoolError(f"Task '{task_name}' failed", code="WORKER_TASK_FAILED", details={"task_name": task_name, "original_error": str(exc), "error_type": type(exc).__name__}))

        return self.spawn(lambda: caller_ctx.run(_runner), name=task_name)


@contextmanager
def patched(
    scheduler: Scheduler,
    modules: Iterable[Any],
    *,
    passthrough_threading: bool = False,
    patch_queue: bool = False,
) -> Generator[None, None, None]:
    """Swap ``threading``, ``time``, ``run_in_background``, and optionally ``queue`` where present on *modules*."""
    replacements: list[tuple[str, Any]] = [
        ("threading", scheduler.threading_facade(passthrough=passthrough_threading)),
        ("time", scheduler.time_facade()),
        ("run_in_background", scheduler.run_in_background),
    ]
    if patch_queue:
        replacements.append(("queue", scheduler.queue_facade()))
    saved: list[tuple[Any, str, Any]] = []
    try:
        for mod in modules:
            for attr, value in replacements:
                if hasattr(mod, attr):
                    saved.append((mod, attr, getattr(mod, attr)))
                    setattr(mod, attr, value)
        yield
    finally:
        for mod, attr, orig in reversed(saved):
            setattr(mod, attr, orig)
